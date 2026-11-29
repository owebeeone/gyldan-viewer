"""Serve the viewer and bridge browser requests to Gyldan over Glade.

The HTTP contract matches gyld-gyldan-ui's server/gateway.mjs, so the same
frontend runs against either gateway.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl, unquote
import uuid

from gyldan_viewer import agents
from gyldan_viewer.commands import (
    is_command, is_desktop_id, is_reply, is_safe_integer, is_text, is_uuid, is_write,
)
from gyldan_viewer.runtime import WORKER_ENVIRONMENT, _contain as contain

CONFIG = "/api/gyld/config"
COMMAND = "/api/gyld/command"
STREAM = "/api/gyld/stream"
SELECTION = "/api/gyld/selection"
CONCEPTS = "/api/gyld/concepts/stream"
WORKSPACE_WATCH = "/api/gyld/workspace/stream"
API_ROUTES = {CONFIG, COMMAND, STREAM, SELECTION, CONCEPTS, WORKSPACE_WATCH}
SESSION_HEADER = "X-Gyld-Viewer-Session"
REQUEST_LIMIT = 1024 * 1024
REPLY_LIMIT = 2 * 1024 * 1024
SUBMISSION_LIMIT = REQUEST_LIMIT + 256
STREAM_LIMIT = 8
SUBMISSION_COUNT_LIMIT = STREAM_LIMIT * 2
READY_TIMEOUT = 10
REPLY_TIMEOUT = 25
LOOPBACK_ADDRESSES = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
LOOPBACK_HOST = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?$", re.IGNORECASE)
MOUNT_CONTEXT = b"gyld-viewer-mount:v1\0"


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class GatewayConfig:
    supplier: Path
    key_file: Path
    command_node: str
    watch_node: str | None
    label: str
    roles: list
    web: Path
    token: str | None = None
    command_share: str = "ws-gyldan"
    watch_share: str = "ws-gyldan-concepts"
    agent_token: str | None = None

    @property
    def mount_id(self) -> str:
        key = self.key_file.read_bytes()
        if len(key) != 32:
            raise ValueError("The Glade key file must contain exactly 32 bytes")
        return hmac.new(key, MOUNT_CONTEXT + self.command_share.encode("utf-8"), hashlib.sha256).hexdigest()


def _decode_object(data: bytes, unique_members: bool = False):
    def no_duplicates(pairs):
        names = [name for name, _ in pairs]
        if len(names) != len(set(names)):
            raise ValueError("duplicate member")
        return dict(pairs)

    try:
        text = data.decode("utf-8")
        value = json.loads(text, object_pairs_hook=no_duplicates if unique_members else None)
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _filtered_task_page(reply: dict) -> dict:
    if not reply["ok"]:
        return reply
    tasks = reply["result"].get("tasks")
    if not isinstance(tasks, list) or any(not isinstance(task, dict) or not is_text(task.get("status"))
                                          for task in tasks):
        return {"v": 1, "ok": False, "error": {"code": "unavailable", "message": "Gyldan returned an invalid task page."}}
    return {**reply, "result": {**reply["result"], "tasks": [task for task in tasks if task["status"] != "obsolete"]}}


class _Lines:
    """Read newline-terminated byte lines with a length limit."""

    def __init__(self, stream, limit: int):
        self.stream = stream
        self.limit = limit

    def __iter__(self):
        while True:
            line = self.stream.readline(self.limit + 1)
            if not line:
                return
            if len(line) > self.limit or not line.endswith(b"\n"):
                raise OverflowError("line too long")
            yield line[:-1]


class Response:
    """A chunked HTTP response that several threads may write to."""

    def __init__(self, handler: BaseHTTPRequestHandler):
        self.handler = handler
        self.lock = threading.Lock()
        self.closed = threading.Event()

    def start(self, content_type: str):
        handler = self.handler
        handler.send_response(200)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Cache-Control", "no-store, no-transform")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        handler.wfile.flush()
        handler.headers_sent_flag = True

    def write(self, frame: dict) -> bool:
        data = _encode(frame) + b"\n"
        with self.lock:
            if self.closed.is_set():
                return False
            try:
                self.handler.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.handler.wfile.flush()
                return True
            except (OSError, ValueError):
                self.closed.set()
                return False

    def finish(self):
        with self.lock:
            if self.closed.is_set():
                return
            self.closed.set()
            if not self.handler.headers_sent_flag:
                # Nothing was started, so the caller still owes an error reply.
                return
            try:
                self.handler.wfile.write(b"0\r\n\r\n")
                self.handler.wfile.flush()
            except (OSError, ValueError):
                pass

    def wait(self):
        """Block until the response ends or the browser disconnects."""
        connection = self.handler.connection
        while not self.closed.wait(0.5):
            try:
                readable, _, _ = select.select([connection], [], [], 0)
                if readable and connection.recv(1, socket.MSG_PEEK) == b"":
                    self.closed.set()
            except (OSError, ValueError):
                self.closed.set()
        self.handler.close_connection = True


class _Supplier:
    def __init__(self, gateway: "Gateway", mode: str, share: str, node: str):
        config = gateway.config
        try:
            unchanged = hmac.compare_digest(config.mount_id, gateway.mount_id)
        except OSError:
            unchanged = False
        if not unchanged:
            raise HttpError(503, "unavailable", "Restart the viewer to load the current Glade key.")
        self.process = subprocess.Popen(
            [str(config.supplier), mode, "--node", node, "--key-file", str(config.key_file), "--share", share],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={name: os.environ[name] for name in WORKER_ENVIRONMENT if name in os.environ},
        )
        try:
            contain(self.process)
        except OSError:
            self.process.kill()
            raise

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


class Stream:
    """One browser command stream carried by one supplier `stream` channel."""

    def __init__(self, gateway: "Gateway", response: Response, session_id: str):
        self.gateway = gateway
        self.response = response
        self.session_id = session_id
        self.id = str(uuid.uuid4())
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.pending_id = None
        self.pending_call = None
        self.hide_obsolete = False
        self.reply_timer = None
        config = gateway.config
        self.child = _Supplier(gateway, "stream", config.command_share, config.command_node)

    def run(self):
        threading.Thread(target=self._diagnostics, daemon=True).start()
        threading.Thread(target=self._receive, daemon=True).start()
        if not self.ready.wait(READY_TIMEOUT) or self.closed.is_set():
            self.close()
            if not self.response.handler.headers_sent_flag:
                raise HttpError(502, "unavailable", "The gateway could not open a Glade stream.")
            return
        self.response.wait()
        self.close()

    def _diagnostics(self):
        try:
            for line in _Lines(self.child.process.stderr, 8192):
                if line.decode("utf-8", "replace").rstrip() == "stream ready":
                    with self.lock:
                        if self.closed.is_set():
                            return
                        self.response.start("application/x-ndjson; charset=utf-8")
                        self.response.write({"type": "ready", "streamId": self.id})
                        self.gateway.streams[self.id] = self
                        self.ready.set()
                    break
            for _ in self.child.process.stderr:
                pass
        except (OSError, ValueError, OverflowError):
            pass
        finally:
            if not self.ready.is_set():
                self.close()

    def _receive(self):
        try:
            for line in _Lines(self.child.process.stdout, REPLY_LIMIT + 128):
                frame = _decode_object(line)
                with self.lock:
                    if self.closed.is_set():
                        return
                    if (not self.ready.is_set() or self.pending_id is None or frame is None
                            or frame.get("id") != self.pending_id or len(frame) != 2 or not is_reply(frame.get("reply"))
                            or len(_encode(frame["reply"])) > REPLY_LIMIT):
                        break
                    self._cancel_timer()
                    reply = _filtered_task_page(frame["reply"]) if self.hide_obsolete else frame["reply"]
                    self.pending_id, self.hide_obsolete = None, False
                    call, self.pending_call = self.pending_call, None
                if call is not None:
                    call["reply"] = reply
                    call["done"].set()
                elif not self.response.write({"type": "reply", "id": frame["id"], "reply": reply}):
                    break
        except (OSError, ValueError, OverflowError):
            pass
        self.close()

    def _cancel_timer(self):
        if self.reply_timer is not None:
            self.reply_timer.cancel()
            self.reply_timer = None

    def close(self):
        with self.lock:
            if self.closed.is_set():
                return
            self.closed.set()
            self._cancel_timer()
            call, self.pending_call = self.pending_call, None
        self.gateway.streams.pop(self.id, None)
        self.child.kill()
        if call is not None:
            call["error"] = HttpError(502, "unavailable", "The gateway could not read from Gyldan.")
            call["done"].set()
        self.response.finish()

    def submit(self, identity: str, command: dict, call: dict | None = None):
        with self.lock:
            if not self.ready.is_set() or self.closed.is_set():
                raise HttpError(409, "stream_unavailable", "Reconnect to Glade before submitting commands.")
            if self.pending_id is not None:
                raise HttpError(429, "busy", "Another command is in progress. Retry this request.")
            self.pending_id = identity
            self.pending_call = call
            if command["op"] == "task.list" and "hide_obsolete" in command["args"]:
                args = dict(command["args"])
                self.hide_obsolete = args.pop("hide_obsolete")
                command = {**command, "args": args}
            self.reply_timer = threading.Timer(REPLY_TIMEOUT, self.close)
            self.reply_timer.daemon = True
            self.reply_timer.start()
        try:
            self.child.process.stdin.write(_encode({"id": identity, "command": command}) + b"\n")
            self.child.process.stdin.flush()
        except (OSError, ValueError):
            self.close()
            if is_write(command):
                raise HttpError(502, "outcome_unknown", "The save outcome is unknown. Retry with the same request ID.")
            raise HttpError(502, "unavailable", "The gateway could not read from Gyldan.")

    def call(self, command: dict) -> dict:
        call = {"done": threading.Event()}
        self.submit(str(uuid.uuid4()), command, call)
        call["done"].wait(REPLY_TIMEOUT + 5)
        if "error" in call:
            raise call["error"]
        if "reply" not in call:
            raise HttpError(502, "unavailable", "The gateway could not read from Gyldan.")
        return call["reply"]


class Watch:
    def __init__(self, gateway: "Gateway", response: Response, scope: str, selection: dict, path: str):
        self.gateway = gateway
        self.response = response
        self.scope = scope
        self.selection = selection
        self.path = path
        self.closed = threading.Event()
        config = gateway.config
        self.child = _Supplier(gateway, "watch", config.watch_share, config.watch_node)

    def run(self):
        with self.gateway.lock:
            self.gateway.watches.add(self)
        timer = threading.Timer(REPLY_TIMEOUT, self.close)
        timer.daemon = True
        timer.start()
        self.response.start("application/x-ndjson; charset=utf-8")
        request = ({"op": "workspace.list", "args": {"view": "concepts"}} if self.path == CONCEPTS
                   else {"op": "workspace.watch", "args": {}})
        if self.selection["handleId"] is not None:
            request["handle_id"] = self.selection["handleId"]
        try:
            self.child.process.stdin.write(_encode({"v": 1, **request}) + b"\n")
            self.child.process.stdin.close()
        except OSError:
            self.close()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        threading.Thread(target=self._receive, args=(timer,), daemon=True).start()
        self.response.wait()
        timer.cancel()
        self.close()

    def _drain_stderr(self):
        try:
            for _ in self.child.process.stderr:
                pass
        except (OSError, ValueError):
            pass

    def _receive(self, timer):
        revision = self.selection["revision"]
        try:
            for line in _Lines(self.child.process.stdout, REPLY_LIMIT):
                reply = _decode_object(line)
                if not is_reply(reply):
                    break
                timer.cancel()
                if not reply["ok"]:
                    self.response.write({"type": "error", "selectionRevision": revision, **reply["error"]})
                    break
                if not self.response.write({**reply["result"], "selectionRevision": revision}):
                    break
        except (OSError, ValueError, OverflowError):
            pass
        self.close()

    def close(self):
        with self.gateway.lock:
            if self.closed.is_set():
                return
            self.closed.set()
            self.gateway.watches.discard(self)
        self.child.kill()
        self.response.finish()


class Gateway:
    def __init__(self, config: GatewayConfig, log_requests: bool = False):
        self.config = config
        self.log_requests = log_requests
        self.mount_id = config.mount_id
        self.lock = threading.Lock()
        self.streams: dict[str, Stream] = {}
        self.watches: set[Watch] = set()
        self.revision = secrets.randbelow(2**40)
        self.initial_selection = {"handleId": None, "revision": self.revision}
        self.by_scope: dict[str, dict] = {}
        self.submitting = 0
        self.token_digest = None if config.token is None else hashlib.sha256(config.token.encode()).digest()
        self.agent_token_digest = (None if config.agent_token is None
                                   else hashlib.sha256(config.agent_token.encode()).digest())
        self.agents = None if config.agent_token is None else agents.AgentHub(
            config.supplier, config.key_file, config.command_share, config.command_node,
            config.watch_share, config.watch_node)

    def close(self):
        if self.agents is not None:
            self.agents.close()

    def selection(self, scope: str) -> dict:
        with self.lock:
            return self.by_scope.get(scope, self.initial_selection)

    def set_selection(self, scope: str, handle_id: str | None):
        with self.lock:
            self.revision += 1
            self.by_scope[scope] = {"handleId": handle_id, "revision": self.revision}
            stale = [watch for watch in self.watches if watch.scope == scope]
        for watch in stale:
            watch.close()

    def stream(self, stream_id: str, session_id: str) -> Stream:
        stream = self.streams.get(stream_id)
        if stream is None or stream.session_id != session_id:
            raise HttpError(409, "stream_unavailable", "Reconnect to Glade before submitting commands.")
        return stream

    def authorized(self, header: str | None) -> bool:
        if self.token_digest is None:
            return True
        match = re.match(r"^Bearer ([!-~]{1,1024})$", header or "", re.IGNORECASE)
        return bool(match) and hmac.compare_digest(self.token_digest, hashlib.sha256(match.group(1).encode()).digest())


def _require_selection(selection: dict, expected: int):
    if selection["revision"] != expected:
        raise HttpError(409, "selection_changed", "The desktop changed handles. Refresh and try again.")


class Handler(BaseHTTPRequestHandler):
    server_version = "gyldan-viewer"
    protocol_version = "HTTP/1.1"
    gateway: Gateway

    def log_message(self, format, *args):
        pass

    def setup(self):
        super().setup()
        self.headers_sent_flag = False

    # Errors and plain replies -------------------------------------------------

    def send_json(self, status: int, value, extra_headers=()):
        body = _encode(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for name, header in extra_headers:
            self.send_header(name, header)
        self.end_headers()
        self.wfile.write(body)
        self.headers_sent_flag = True

    def send_error_json(self, status: int, code: str, message: str, extra_headers=()):
        self.send_json(status, {"v": 1, "ok": False, "error": {"code": code, "message": message}}, extra_headers)

    def send_failure(self, error: Exception):
        if self.headers_sent_flag:
            return
        if isinstance(error, HttpError):
            headers = [("Connection", "close")] if error.status == 413 else []
            if error.status == 413:
                self.close_connection = True
            self.send_error_json(error.status, error.code, str(error), headers)
        else:
            self.send_error_json(400, "invalid_request", "The gateway could not read the submitted request.")

    # Request checks -----------------------------------------------------------

    def is_local_request(self) -> bool:
        host = self.headers.get("Host")
        if self.client_address[0] not in LOOPBACK_ADDRESSES or host is None or not LOOPBACK_HOST.match(host):
            return False
        return self.same_origin(host)

    def same_origin(self, host: str | None) -> bool:
        origin = self.headers.get("Origin")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        return (origin is None or origin == f"http://{host}") and fetch_site in (None, "same-origin", "none")

    def read_body(self):
        if not re.match(r"^application/json(?:\s*;|$)", self.headers.get("Content-Type", ""), re.IGNORECASE):
            raise HttpError(415, "invalid_request", "Send the command as application/json.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise HttpError(411, "invalid_request", "Send the request with a Content-Length.") from None
        if length < 0 or length > SUBMISSION_LIMIT:
            raise HttpError(413, "request_too_large", "Commands are limited to 1 MiB of JSON.")
        return _decode_object(self.rfile.read(length), unique_members=True)

    # Routing ------------------------------------------------------------------

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def send_response(self, code, message=None):
        self.status_sent = code
        super().send_response(code, message)

    def route(self, method: str):
        path, _, query = self.path.partition("?")
        if path in agents.ROUTES:
            self.agent_api(method, path, query)
        elif path in API_ROUTES:
            started = time.monotonic()
            self.status_sent = None
            try:
                self.api(method, path, query)
            except Exception as error:  # noqa: BLE001 - reply instead of dropping the connection
                self.send_failure(error)
            finally:
                if self.gateway.log_requests:
                    elapsed = (time.monotonic() - started) * 1000
                    print(f"{method} {self.path} {self.status_sent} {elapsed:.0f} ms", file=sys.stderr, flush=True)
        elif method == "GET":
            self.static(path)
        else:
            self.send_error_json(405, "invalid_request", "This route does not support the request method.",
                                 [("Allow", "GET")])

    def api(self, method: str, path: str, query: str):
        gateway = self.gateway
        tokened = gateway.token_digest is not None
        local = self.is_local_request()
        if not tokened and not local:
            self.send_error_json(403, "forbidden", "Use the viewer on its local origin.")
            return
        if tokened and not self.same_origin(self.headers.get("Host")):
            self.send_error_json(403, "forbidden", "Use the viewer on its own origin.")
            return
        required = "POST" if path == COMMAND else "GET"
        if method != required and not (path == SELECTION and method == "PUT"):
            allow = "GET, PUT" if path == SELECTION else required
            self.send_error_json(405, "invalid_request", "This route does not support the request method.",
                                 [("Allow", allow)])
            return
        permitted = gateway.authorized(self.headers.get("Authorization"))
        watch_path = path in (CONCEPTS, WORKSPACE_WATCH)
        config = gateway.config
        if path == CONFIG:
            if permitted:
                reply = {"available": True, "authorized": True, "mountId": gateway.mount_id,
                         "label": config.label, "roles": config.roles}
                if not tokened:
                    reply["requiresToken"] = False
                if config.watch_node is not None:
                    reply["conceptsWatch"] = True
                    reply["workspaceWatch"] = True
            else:
                reply = {"available": True, "authorized": False}
            self.send_json(200, reply)
            return

        desktop_id = expected_revision = None
        if path == SELECTION or watch_path:
            pairs = parse_qsl(query, keep_blank_values=True)
            values = dict(pairs)
            value = values.get("desktopId")
            expected_count = 1 if path == SELECTION else 2
            if (len(pairs) != expected_count or len(values) != expected_count or not value
                    or not re.match(r"^[1-9][0-9]*$", value) or not is_desktop_id(int(value))):
                self.send_error_json(400, "invalid_request", "Choose a valid Gryth desktop.")
                return
            desktop_id = int(value)
            if watch_path:
                revision = values.get("selectionRevision")
                if revision is None or not re.match(r"^[0-9]+$", revision) or not is_safe_integer(int(revision)):
                    self.send_error_json(400, "invalid_request", "Choose a valid selection revision.")
                    return
                expected_revision = int(revision)
        if not permitted:
            self.send_error_json(401, "unauthorized", "Enter the viewer access token.")
            return
        supplied = self.headers.get(SESSION_HEADER)
        if not is_uuid(supplied):
            self.send_error_json(400, "invalid_request", "Send a valid viewer session ID.")
            return
        session_id = supplied.lower()
        scope = None if desktop_id is None else f"{session_id}:{desktop_id}"

        if path == STREAM:
            self.open_stream(session_id)
        elif watch_path:
            selection = gateway.selection(scope)
            if config.watch_node is None:
                self.send_error_json(503, "unavailable", "The Gyldan watch is not configured.")
            elif selection["revision"] != expected_revision:
                self.send_error_json(409, "selection_changed", "The desktop’s active handle changed.")
            else:
                self.open_watch(scope, selection, path)
        elif path == SELECTION and method == "GET":
            self.send_json(200, gateway.selection(scope))
        else:
            with gateway.lock:
                busy = gateway.submitting >= SUBMISSION_COUNT_LIMIT
                if not busy:
                    gateway.submitting += 1
            if busy:
                self.send_error_json(429, "busy", "The gateway is receiving too many commands.")
                return
            try:
                if path == SELECTION:
                    self.change_selection(session_id, scope)
                else:
                    self.run_command(session_id)
            finally:
                with gateway.lock:
                    gateway.submitting -= 1

    def agent_api(self, method: str, path: str, query: str):
        """Agent waits and acks: a bearer agent token, never the browser's session or origin."""
        hub = self.gateway.agents
        try:
            if hub is None:
                raise agents.AgentError(404, "not_found", "This viewer does not serve agents.")
            if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site") is not None:
                raise agents.AgentError(403, "forbidden", "Browsers cannot use the agent API.")
            if not agents.authorized(self.gateway.agent_token_digest, self.headers.get("Authorization")):
                raise agents.AgentError(401, "unauthorized", "Send the agent token from the endpoint file.")
            if method != "POST" or query:
                self.close_connection = True
                self.send_error_json(405, "invalid_request", "Use POST without a query.",
                                     [("Allow", "POST"), ("Connection", "close")])
                return
            body = self.read_body()
            if path == agents.WAIT:
                session, timeout, reset = agents.parse_wait(body)
                result = hub.wait(session, timeout, reset)
            elif path == agents.RESOLVE:
                result = hub.resolve(*agents.parse_resolve(body))
            else:
                session, sequence = agents.parse_ack(body)
                result = hub.ack(session, sequence)
            self.send_json(200, {"v": 1, "ok": True, "result": result})
        except agents.AgentError as error:
            # The body may be unread, so do not parse it as a next request.
            self.close_connection = True
            self.send_error_json(error.status, error.code, str(error), [("Connection", "close")])
        except Exception as error:  # noqa: BLE001 - reply instead of dropping the connection
            self.send_failure(error)

    # Routes -------------------------------------------------------------------

    def open_stream(self, session_id: str):
        if len(self.gateway.streams) >= STREAM_LIMIT:
            self.send_error_json(429, "busy", "Close another live viewer stream before opening one.")
            return
        try:
            stream = Stream(self.gateway, Response(self), session_id)
        except HttpError:
            raise
        except OSError:
            raise HttpError(502, "unavailable", "The gateway could not open a Glade stream.") from None
        stream.run()

    def open_watch(self, scope: str, selection: dict, path: str):
        if len(self.gateway.watches) >= 2 * STREAM_LIMIT:
            self.send_error_json(429, "busy", "Close another Gyldan watch first.")
            return
        try:
            watch = Watch(self.gateway, Response(self), scope, selection, path)
        except OSError:
            raise HttpError(503, "unavailable", "The Gyldan reader could not start.") from None
        watch.run()

    def run_command(self, session_id: str):
        submission = self.read_body()
        if (submission is None or len(submission) != 5 or not is_uuid(submission.get("streamId"))
                or not is_uuid(submission.get("id")) or not is_desktop_id(submission.get("desktopId"))
                or not is_safe_integer(submission.get("selectionRevision")) or not is_command(submission.get("command"))):
            raise HttpError(400, "invalid_request",
                            "Send a stream ID, command ID, desktop, selection revision, and version 1 Gyld command.")
        command = submission["command"]
        if len(_encode(command)) > REQUEST_LIMIT:
            raise HttpError(413, "request_too_large", "Commands are limited to 1 MiB of JSON.")
        stream = self.gateway.stream(submission["streamId"], session_id)
        selection = self.gateway.selection(f"{session_id}:{submission['desktopId']}")
        _require_selection(selection, submission["selectionRevision"])
        target = command.get("handle_id")
        if selection["handleId"] != (target.lower() if target else None):
            raise HttpError(409, "selection_changed", "The command did not target the desktop’s active handle.")
        stream.submit(submission["id"], command)
        self.send_json(202, {"type": "queued", "id": submission["id"]})

    def change_selection(self, session_id: str, scope: str):
        intent = self.read_body()
        if (intent is None or len(intent) != 3 or not is_uuid(intent.get("streamId"))
                or not is_safe_integer(intent.get("expectedRevision"))
                or "handleId" not in intent or (intent["handleId"] is not None and not is_uuid(intent["handleId"]))):
            raise HttpError(400, "invalid_request", "Send a handle ID, expected selection revision, and stream ID.")
        stream = self.gateway.stream(intent["streamId"], session_id)
        _require_selection(self.gateway.selection(scope), intent["expectedRevision"])
        handle_id = intent["handleId"].lower() if intent["handleId"] is not None else None
        if handle_id != self.gateway.selection(scope)["handleId"]:
            if handle_id is not None:
                verified = stream.call({"v": 1, "op": "workspace.get", "args": {}, "handle_id": handle_id})
                if not verified["ok"] and verified["error"]["code"] == "busy":
                    raise HttpError(429, "busy", verified["error"]["message"])
                if not verified["ok"] or (verified["result"].get("handle") or {}).get("id") != handle_id:
                    raise HttpError(409, "unavailable", "This handle is unavailable in the current session.")
            _require_selection(self.gateway.selection(scope), intent["expectedRevision"])
            self.gateway.set_selection(scope, handle_id)
        self.send_json(200, self.gateway.selection(scope))

    # Static files ---------------------------------------------------------------

    def static(self, path: str):
        web = self.gateway.config.web.resolve()
        relative = unquote(path).lstrip("/")
        candidate = (web / relative).resolve() if relative else web / "index.html"
        try:
            candidate.relative_to(web)
        except ValueError:
            self.send_error_json(404, "not_found", "Not found.")
            return
        if not candidate.is_file():
            if "." in relative.rsplit("/", 1)[-1]:
                self.send_error_json(404, "not_found", "Not found.")
                return
            candidate = web / "index.html"
        body = candidate.read_bytes()
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "image/svg+xml"):
            content_type += "; charset=utf-8"
        immutable = relative.startswith("assets/")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if immutable else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address, gateway: Gateway):
        host = address[0]
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        handler = type("BoundHandler", (Handler,), {"gateway": gateway})
        super().__init__(address, handler)


mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("image/svg+xml", ".svg")
