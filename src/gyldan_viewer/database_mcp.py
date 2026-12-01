"""Stateless Streamable HTTP for the opt-in, local catalog tools."""

from collections.abc import Callable
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import re
from threading import BoundedSemaphore
from typing import Any


_ENDPOINT = "/mcp"
_PROTOCOL = "2025-11-25"
_PROTOCOLS = {_PROTOCOL, "2025-06-18", "2025-03-26"}
_REQUEST_LIMIT = 1024 * 1024
_RESPONSE_LIMIT = 2 * 1024 * 1024
_SOCKET_TIMEOUT = 10
_MAX_CONNECTIONS = 16
_BEARER = re.compile(r"[A-Za-z0-9\-._~+/]+=*")


def _object(properties: dict | None = None, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties or {}, "required": list(required),
            "additionalProperties": False}


_NAME = {"type": "string", "minLength": 1}
_UUID = {"type": "string", "format": "uuid"}
_HANDLE = {"handle_id": _UUID}
_FIELDS = {"type": "object", "description": "Fields keyed by name. Values must match the effective schema."}
_VALUE = {"description": "A scalar JSON value, or a typed reference or large integer value.",
          "anyOf": [{"type": ["string", "number", "boolean"]},
                    _object({"$ref": _UUID}, ("$ref",)),
                    _object({"$bigint": {"type": "string", "pattern": "^-?[0-9]+$"}}, ("$bigint",))]}
_REVISION = {"type": "string", "pattern": "^[0-9]+$"}
_TOOLS = (
    ("list_handles", "List visible handles and identify the mounted handle.", _object()),
    ("describe_schema", "Read the effective schema of a handle or one of its concepts.",
     _object({**_HANDLE, "concept": _NAME}, ("handle_id",))),
    ("query_records", "Read a bounded page of records on a handle using typed filters and ordering.",
     _object({**_HANDLE, "concept": _NAME,
              "where": {"type": "array", "maxItems": 16,
                        "items": _object({"field": _NAME, "op": {"enum": ["eq", "ne", "lt", "le", "gt", "ge"]},
                                          "value": _VALUE}, ("field", "op", "value"))},
              "fields": {"type": "array", "items": _NAME, "maxItems": 100},
              "order": {"type": "array", "maxItems": 4,
                        "items": _object({"field": _NAME, "direction": {"enum": ["asc", "desc"]}},
                                         ("field", "direction"))},
              "after": _UUID, "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
             ("handle_id", "concept"))),
    ("get_record", "Read a record and its revision from a handle.",
     _object({**_HANDLE, "record_id": _UUID}, ("handle_id", "record_id"))),
    ("transact", "Atomically create or update records on a handle. Updates require the last read revision.",
     _object({**_HANDLE, "operations": {"type": "array", "minItems": 1, "maxItems": 50, "items": {"oneOf": [
         _object({"op": {"const": "create"}, "concept": _NAME, "fields": _FIELDS}, ("op", "concept", "fields")),
         _object({"op": {"const": "update"}, "record_id": _UUID, "expected_revision": _REVISION, "fields": _FIELDS},
                 ("op", "record_id", "expected_revision", "fields")),
     ]}}}, ("handle_id", "operations"))),
)
_TOOL_NAMES = {name for name, _, _ in _TOOLS}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    value: dict = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON property")
        value[key] = item
    return value


def _finite_number(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise ValueError("Nonfinite number")
    return value


class _ProtocolError(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        super().__init__(message)


def _rpc_error(request_id: str | int | None, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class DatabaseMcpServer(ThreadingHTTPServer):
    """A loopback MCP endpoint owned by the running viewer process."""

    daemon_threads = False

    def __init__(self, bind_port: int, token: str,
                 call: Callable[[str, dict], dict]):
        if not isinstance(token, str) or not _BEARER.fullmatch(token):
            raise ValueError("The database MCP service requires a bearer token")
        self._token = token.encode("ascii")
        self._call = call
        self._connection_slots = BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(("127.0.0.1", bind_port), _DatabaseMcpHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(_SOCKET_TIMEOUT)
        return connection, address

    def process_request(self, request, client_address):
        if not self._connection_slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()

    def handle_error(self, request, client_address):
        # Socket exceptions must not log request data or exception text.
        pass

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "initialize":
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                raise _ProtocolError(-32602, "initialize requires a protocol version")
            return {
                "protocolVersion": requested if requested in _PROTOCOLS else _PROTOCOL,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gyldan-database", "version": "1.0.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            if params.get("cursor") is not None:
                raise _ProtocolError(-32602, "There is no tool list continuation")
            return {"tools": [{"name": name, "description": description, "inputSchema": schema}
                              for name, description, schema in _TOOLS]}
        if method != "tools/call":
            raise _ProtocolError(-32601, "Method not found")
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOL_NAMES or not isinstance(arguments, dict):
            raise _ProtocolError(-32602, "Expected a listed database tool and an arguments object")
        outcome = self._call(name, arguments)
        if isinstance(outcome, dict) and outcome.get("ok") is True and isinstance(outcome.get("result"), dict):
            structured = outcome["result"]
            is_error = False
        elif isinstance(outcome, dict) and outcome.get("ok") is False and isinstance(outcome.get("error"), dict):
            error = outcome["error"]
            if not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
                raise _ProtocolError(-32603, "The database returned an invalid error")
            structured = {"error": {"code": error["code"], "message": error["message"]}}
            is_error = True
        else:
            raise _ProtocolError(-32603, "The database returned an invalid result")
        return {"content": [{"type": "text", "text": _json(structured)}],
                "structuredContent": structured, "isError": is_error}


class _DatabaseMcpHandler(BaseHTTPRequestHandler):
    server: DatabaseMcpServer

    def log_message(self, format, *args):
        pass

    def _send(self, status: int, body: bytes = b"", **headers):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _json_response(self, status: int, envelope: dict):
        try:
            body = _json(envelope).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            body = _json(_rpc_error(envelope.get("id"), -32603, "The response is not serializable")).encode("utf-8")
        if len(body) > _RESPONSE_LIMIT:
            error = _rpc_error(envelope.get("id"), -32603, "The database response exceeds the MCP size limit")
            body = _json(error).encode("utf-8")
            if len(body) > _RESPONSE_LIMIT:
                error["id"] = None
                body = _json(error).encode("utf-8")
        self._send(status, body, **{"Content-Type": "application/json"})

    def _authorize(self) -> bool:
        if (self.headers.get_all("Host") != [f"127.0.0.1:{self.server.server_address[1]}"]
                or "Origin" in self.headers or any(key.lower().startswith("sec-fetch-") for key in self.headers)):
            self._send(403)
            return False
        if self.path != _ENDPOINT:
            self._send(404)
            return False
        auth = self.headers.get_all("Authorization", [])
        scheme, _, credential = auth[0].partition(" ") if len(auth) == 1 else ("", "", "")
        if scheme.lower() != "bearer" or not compare_digest(credential.encode("latin-1"), self.server._token):
            self._send(401, **{"WWW-Authenticate": "Bearer"})
            return False
        versions = self.headers.get_all("MCP-Protocol-Version", ["2025-03-26"])
        if len(versions) != 1 or versions[0] not in _PROTOCOLS:
            self._send(400)
            return False
        return True

    def _unsupported(self):
        if self._authorize():
            self._send(405, Allow="POST")

    do_GET = do_HEAD = do_DELETE = do_OPTIONS = do_PUT = do_PATCH = _unsupported

    def do_POST(self):
        if not self._authorize():
            return
        accept = self.headers.get_all("Accept", ["*/*"])
        ranges = {item.split(";", 1)[0].strip().lower() for value in accept for item in value.split(",")}
        if ranges.isdisjoint({"application/json", "application/*", "*/*"}):
            self._send(406)
            return
        if self.headers.get_content_type() != "application/json":
            self._send(415)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            self._send(400)
            return
        try:
            length = int(lengths[0])
        except ValueError:
            self._send(413)
            return
        if length > _REQUEST_LIMIT:
            self._send(413)
            return
        try:
            body = self.rfile.read(length)
        except TimeoutError:
            self._send(408)
            return
        if len(body) != length:
            self._send(400)
            return
        try:
            request = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                                 parse_float=_finite_number, parse_constant=_finite_number)
        except (ValueError, RecursionError):
            self._json_response(400, _rpc_error(None, -32700, "Invalid JSON"))
            return
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)):
            self._json_response(400, _rpc_error(None, -32600, "Invalid JSON-RPC request"))
            return
        method, params = request["method"], request.get("params", {})
        if "id" not in request:
            if method in {"notifications/initialized", "notifications/cancelled"} and isinstance(params, dict):
                self._send(202)
            else:
                self._send(400)
            return
        request_id = request["id"]
        if type(request_id) not in (str, int):
            self._json_response(400, _rpc_error(None, -32600, "A string or integer request ID is required"))
            return
        try:
            if not isinstance(params, dict):
                raise _ProtocolError(-32602, "Expected a JSON-RPC params object")
            result = self.server._dispatch(method, params)
            envelope = {"jsonrpc": "2.0", "id": request_id, "result": result}
        except _ProtocolError as error:
            envelope = _rpc_error(request_id, error.code, str(error))
        except Exception:
            # The caller handles domain errors. Unexpected exceptions stay private.
            envelope = _rpc_error(request_id, -32603, "The database request failed")
        self._json_response(200, envelope)
