"""Loopback endpoints for host agents that connect to Gyldan through Glade."""

from __future__ import annotations

from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json

from gyldan_viewer import agents


REQUEST_LIMIT = 1024 * 1024 + 256


def _unique_members(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate member")
        result[name] = value
    return result


class _AgentHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: AgentServer

    def log_message(self, format, *args):
        if self.server.log_requests:
            super().log_message(format, *args)

    def do_GET(self):
        self._route()

    def do_POST(self):
        self._route()

    def _reply(self, status, value, *, error=False):
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if error:
            self.close_connection = True
            self.send_header("Connection", "close")
        if status == 405:
            self.send_header("Allow", "POST")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        if self.headers.get_content_type() != "application/json":
            raise agents.AgentError(415, "invalid_request", "Send the command as application/json.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise agents.AgentError(411, "invalid_request", "Send the request with a Content-Length.") from None
        if not 0 <= length <= REQUEST_LIMIT:
            raise agents.AgentError(413, "request_too_large", "Commands are limited to 1 MiB of JSON.")
        try:
            data = self.rfile.read(length).decode("utf-8")
            return json.loads(data, object_pairs_hook=_unique_members)
        except ValueError:
            raise agents.AgentError(400, "invalid_request", "Send a valid JSON request.") from None

    def _route(self):
        path, _, query = self.path.partition("?")
        hub = self.server.hub
        try:
            if path not in agents.ROUTES:
                raise agents.AgentError(404, "not_found", "This listener only serves agent endpoints.")
            if self.headers.get("Origin") is not None or self.headers.get("Sec-Fetch-Site") is not None:
                raise agents.AgentError(403, "forbidden", "Browsers cannot use the agent API.")
            if not agents.authorized(self.server.token_digest, self.headers.get("Authorization")):
                raise agents.AgentError(401, "unauthorized", "Send the agent token from the endpoint file.")
            if self.command != "POST" or query:
                raise agents.AgentError(405, "invalid_request", "Use POST without a query.")

            body = self._body()
            if path == agents.WAIT:
                result = hub.wait(*agents.parse_wait(body))
            elif path == agents.RESOLVE:
                result = hub.resolve(*agents.parse_resolve(body))
            elif path == agents.TASK:
                command = agents.parse_task(body)
                if command["session"] not in self.server.work_sessions:
                    raise agents.AgentError(403, "forbidden", "Task tools are disabled for this session.")
                result = hub.task(command)
            else:
                result = hub.ack(*agents.parse_ack(body))
        except agents.AgentError as error:
            self._reply(error.status, {"v": 1, "ok": False, "error": {"code": error.code, "message": str(error)}},
                        error=True)
            return
        self._reply(200, {"v": 1, "ok": True, "result": result})


class AgentServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, hub: agents.AgentHub, token: str, work_sessions: frozenset[str], *, log_requests=False):
        self.hub = hub
        self.token_digest = sha256(token.encode()).digest()
        self.work_sessions = work_sessions
        self.log_requests = log_requests
        super().__init__(("127.0.0.1", 0), _AgentHandler)
