"""Serve agent context waits and acknowledgements beside the viewer.

The viewer's command worker is the project's one writer, so agents use it
too: ``agent.offer`` returns a session's one outstanding context delivery and
``agent.ack`` records that the agent saw it. An ``agent.watch`` on the watch
node reports commits, and a wait asks for a fresh offer after each one.

Agents find the agent server through an endpoint file named for the catalog. It
holds the address and the agent token, and only the user can read it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import threading
import time

from gyldan_viewer.runtime import WORKER_ENVIRONMENT, _contain as contain

WAIT = "/api/gyld/agent/wait"
ACK = "/api/gyld/agent/ack"
RESOLVE = "/api/gyld/agent/resolve"
TASK = "/api/gyld/agent/task"
ROUTES = {WAIT, ACK, RESOLVE, TASK}
TASK_ACTIONS = frozenset({"list", "get", "claim", "add_note", "complete", "release", "publish_output", "create", "assign", "obsolete"})
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
MAX_WAIT = 3300
CALL_TIMEOUT = 120
POLL_WITHOUT_WATCH = 2.0
BUSY_RETRY = 0.25
REPLY_LIMIT = 4 * 1024 * 1024


def endpoint_directory() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "gyld" / "agents"


def endpoint_path(catalog: Path) -> Path:
    """The endpoint file for one catalog, shared by the viewer and its agents."""
    key = os.path.normcase(str(Path(catalog).expanduser().resolve()))
    return endpoint_directory() / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:20] + ".json")


class Endpoint:
    """Write the endpoint file at startup and remove it at exit if it is still ours."""

    def __init__(self, catalog: Path, url: str, token: str):
        self.path = endpoint_path(catalog)
        self.content = json.dumps({"v": 1, "url": url, "token": token, "pid": os.getpid(),
                                   "catalog": str(Path(catalog).resolve())}, indent=2) + "\n"

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            self.path.parent.chmod(0o700)
        temporary = self.path.with_name(f"{self.path.stem}.{os.getpid()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            file.write(self.content)
        os.replace(temporary, self.path)
        return self

    def __exit__(self, *_):
        try:
            if self.path.read_text(encoding="utf-8") == self.content:
                self.path.unlink()
        except OSError:
            pass


class AgentError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _environment() -> dict:
    return {name: os.environ[name] for name in WORKER_ENVIRONMENT if name in os.environ}


def _spawn(command: list) -> subprocess.Popen:
    process = subprocess.Popen([str(part) for part in command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=_environment())
    try:
        contain(process)
    except OSError:
        process.kill()
        raise
    return process


def _kill(process: subprocess.Popen | None):
    if process is None:
        return
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    # Only stdin: on Windows, closing a pipe that a reader thread is blocked on
    # blocks too. The daemon readers end at end of file.
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass


class _CommandChannel:
    """One persistent supplier ``stream`` channel to the command node, used one call at a time."""

    def __init__(self, supplier: Path, key_file: Path, share: str, node: str):
        self.command = [supplier, "stream", "--node", node, "--key-file", key_file, "--share", share]
        self.lock = threading.Lock()
        self.process = None
        self.replies: queue.Queue | None = None

    def _open(self):
        self.process = _spawn(self.command)
        self.replies = queue.Queue()
        ready = threading.Event()

        def diagnostics(process):
            try:
                for line in process.stderr:
                    if line.decode("utf-8", "replace").strip() == "stream ready":
                        ready.set()
            except (OSError, ValueError):
                pass

        def receive(process, replies):
            try:
                while line := process.stdout.readline(REPLY_LIMIT + 1):
                    replies.put(line)
            except (OSError, ValueError):
                pass
            replies.put(None)

        threading.Thread(target=diagnostics, args=(self.process,), daemon=True).start()
        threading.Thread(target=receive, args=(self.process, self.replies), daemon=True).start()
        if not ready.wait(10):
            self._close()
            raise AgentError(502, "unavailable", "The agent server could not open a Glade stream.")

    def _close(self):
        _kill(self.process)
        self.process = self.replies = None

    def call(self, command: dict) -> dict:
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                self._close()
                self._open()
            identity = secrets.token_hex(8)
            try:
                self.process.stdin.write(json.dumps({"id": identity, "command": command}).encode("utf-8") + b"\n")
                self.process.stdin.flush()
                line = self.replies.get(timeout=CALL_TIMEOUT)
            except (OSError, ValueError, queue.Empty):
                line = None
            try:
                frame = None if line is None else json.loads(line)
            except ValueError:
                frame = None
            if not isinstance(frame, dict) or frame.get("id") != identity or not isinstance(frame.get("reply"), dict):
                self._close()
                raise AgentError(502, "unavailable", "The agent server could not read through Glade.")
            return frame["reply"]

    def close(self):
        with self.lock:
            self._close()


class AgentHub:
    """Hold each session's waiter and wake waiters when the project changes."""

    def __init__(self, supplier: Path, key_file: Path, command_share: str, command_node: str,
                 watch_share: str | None, watch_node: str | None):
        self.channel = _CommandChannel(supplier, key_file, command_share, command_node)
        self.watch_command = None if watch_node is None else [
            supplier, "watch", "--node", watch_node, "--key-file", key_file, "--share", watch_share]
        self.changed = threading.Condition()
        self.generation = 0
        self.waiters: dict[str, object] = {}
        self.closed = False
        self.watch_process = None
        self.watcher = None

    # Change notifications --------------------------------------------------------

    def _ensure_watch(self):
        with self.changed:
            if self.watch_command is None or self.watcher is not None or self.closed:
                return
            self.watcher = threading.Thread(target=self._watch, daemon=True)
            self.watcher.start()

    def _bump(self):
        with self.changed:
            self.generation += 1
            self.changed.notify_all()

    def _watch(self):
        while not self.closed:
            try:
                process = self.watch_process = _spawn(self.watch_command)
                threading.Thread(target=lambda: [None for _ in process.stderr], daemon=True).start()
                process.stdin.write(b'{"v":1,"op":"agent.watch","args":{}}\n')
                process.stdin.close()
                while line := process.stdout.readline(REPLY_LIMIT + 1):
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        break
                    if not isinstance(reply, dict) or reply.get("ok") is not True:
                        break
                    if (reply.get("result") or {}).get("type") == "change":
                        self._bump()
            except OSError:
                pass
            finally:
                _kill(self.watch_process)
                self.watch_process = None
            # A restarted watch may have missed a commit, so wake every waiter.
            self._bump()
            time.sleep(1.0)

    # Agent operations ------------------------------------------------------------

    def _offer(self, session: str, reset: bool) -> dict:
        return self._call("agent.offer", {"session": session, **({"reset": True} if reset else {})})

    def wait(self, session: str, timeout: float, reset: bool) -> dict:
        """Return an offer, or ``timeout``, or ``superseded`` when a newer wait took over."""
        self._ensure_watch()
        ticket = object()
        deadline = time.monotonic() + timeout
        with self.changed:
            self.waiters[session] = ticket
            self.changed.notify_all()
        try:
            while True:
                with self.changed:
                    if self.waiters.get(session) is not ticket:
                        return {"status": "superseded"}
                    generation = self.generation
                result = self._offer(session, reset)
                reset = False
                if result.get("status") == "offer":
                    with self.changed:
                        if self.waiters.get(session) is not ticket:
                            return {"status": "superseded"}
                    return result
                with self.changed:
                    while (self.generation == generation and self.waiters.get(session) is ticket
                           and not self.closed):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return {"status": "timeout"}
                        self.changed.wait(min(remaining, POLL_WITHOUT_WATCH) if self.watch_command is None
                                          else remaining)
                        if self.watch_command is None:
                            break
                    if self.closed:
                        return {"status": "timeout"}
                if time.monotonic() >= deadline:
                    return {"status": "timeout"}
        finally:
            with self.changed:
                if self.waiters.get(session) is ticket:
                    del self.waiters[session]

    def _call(self, operation: str, args: dict) -> dict:
        while True:
            reply = self.channel.call({"v": 1, "op": operation, "args": args})
            if reply.get("ok") is True:
                return reply["result"]
            error = reply.get("error") or {}
            if error.get("code") != "busy":
                code = str(error.get("code", "unavailable"))
                status = {"session_unavailable": 409, "task_rejected": 409, "conflict": 409,
                          "forbidden": 403, "invalid_request": 400}.get(code, 502)
                raise AgentError(status, code, str(error.get("message", "")))
            time.sleep(BUSY_RETRY)

    def ack(self, session: str, sequence: int) -> dict:
        return self._call("agent.ack", {"session": session, "sequence": sequence})

    def resolve(self, session: str, folder: str | None) -> dict:
        """Find a session's UUID from its UUID or its name, in the project or one Gyld folder."""
        return self._call("agent.resolve", {"session": session, **({} if folder is None else {"folder": folder})})

    def task(self, command: dict) -> dict:
        return self._call("agent.task", command)

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify_all()
        _kill(self.watch_process)
        self.channel.close()


def parse_wait(body) -> tuple[str, float, bool]:
    if (not isinstance(body, dict) or not body.keys() <= {"session", "timeout", "reset"}
            or not isinstance(body.get("session"), str) or not UUID.match(body["session"])):
        raise AgentError(400, "invalid_request", "Send a session UUID, and optionally timeout and reset.")
    timeout = body.get("timeout", 600)
    reset = body.get("reset", False)
    if type(timeout) not in (int, float) or not 1 <= timeout <= MAX_WAIT or type(reset) is not bool:
        raise AgentError(400, "invalid_request", f"timeout must be 1 to {MAX_WAIT} seconds and reset a boolean.")
    return body["session"].lower(), float(timeout), reset


def parse_ack(body) -> tuple[str, int]:
    if (not isinstance(body, dict) or body.keys() != {"session", "sequence"}
            or not isinstance(body.get("session"), str) or not UUID.match(body["session"])
            or type(body.get("sequence")) is not int or not 0 < body["sequence"] <= 2**53 - 1):
        raise AgentError(400, "invalid_request", "Send a session UUID and a delivery sequence.")
    return body["session"].lower(), body["sequence"]


def parse_resolve(body) -> tuple[str, str | None]:
    if (not isinstance(body, dict) or not {"session"} <= body.keys() <= {"session", "folder"}
            or not isinstance(body.get("session"), str) or not body["session"].strip()
            or len(body["session"]) > 1024
            or ("folder" in body and (not isinstance(body["folder"], str) or not UUID.match(body["folder"])))):
        raise AgentError(400, "invalid_request", "Send a session name or UUID, and optionally a folder UUID.")
    return body["session"], body.get("folder")


def parse_task(body) -> dict:
    if (not isinstance(body, dict) or body.keys() != {"session", "action", "arguments", "request_id"}
            or any(not isinstance(body[key], str) or not UUID.fullmatch(body[key]) for key in ("session", "request_id"))
            or not isinstance(body["action"], str) or body["action"] not in TASK_ACTIONS
            or not isinstance(body["arguments"], dict)):
        raise AgentError(400, "invalid_request", "Send a session, task action, arguments, and request UUID.")
    return {**body, "session": body["session"].lower(), "request_id": body["request_id"].lower()}


def authorized(token_digest: bytes, header: str | None) -> bool:
    match = re.match(r"^Bearer ([!-~]{1,1024})$", header or "", re.IGNORECASE)
    return bool(match) and hmac.compare_digest(token_digest, hashlib.sha256(match.group(1).encode()).digest())
