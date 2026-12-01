from http.client import HTTPConnection
import json
from secrets import token_urlsafe
import threading
import unittest
from unittest.mock import patch

from gyldan_viewer.database_mcp import DatabaseMcpServer


class DatabaseMcpTests(unittest.TestCase):
    def setUp(self):
        self.token = token_urlsafe(32)
        self.called = []
        self.server = DatabaseMcpServer(0, self.token, self.call)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def call(self, name, arguments):
        self.called.append((name, arguments))
        if name == "transact":
            return {"ok": False, "error": {"code": "conflict", "message": "Read the row again."}}
        if name == "get_record":
            return {"ok": True, "result": {"large": "x" * 1000}}
        return {"ok": True, "result": {"rows": [{"id": "sample"}]}}

    def http(self, body=b"", *, method="POST", path="/mcp", headers=None):
        request_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        request_headers.update(headers or {})
        request_headers = {name: value for name, value in request_headers.items() if value is not None}
        connection = HTTPConnection(*self.server.server_address, timeout=2)
        try:
            connection.request(method, path, body, request_headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def rpc(self, method, params=None, request_id="request"):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        status, headers, body = self.http(json.dumps(message))
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertNotIn("MCP-Session-Id", headers)
        response = json.loads(body)
        self.assertEqual(response["id"], request_id)
        return response

    def test_initialize_and_discover_tools(self):
        params = {"protocolVersion": "2025-06-18", "capabilities": {},
                  "clientInfo": {"name": "test", "version": "1"}}
        initialize = self.rpc("initialize", params)["result"]
        self.assertEqual(initialize["protocolVersion"], "2025-06-18")
        self.assertEqual(initialize["capabilities"], {"tools": {}})
        self.assertEqual(self.rpc("ping")["result"], {})
        tools = {tool["name"]: tool for tool in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(set(tools), {"list_handles", "describe_schema", "query_records", "get_record", "transact"})
        self.assertEqual(tools["query_records"]["inputSchema"]["properties"]["limit"]["maximum"], 200)
        operations = tools["transact"]["inputSchema"]["properties"]["operations"]["items"]["oneOf"]
        self.assertEqual([item["properties"]["op"]["const"] for item in operations], ["create", "update"])
        self.assertEqual(self.called, [])

    def test_auth_binds_one_host_and_rejects_browser_requests(self):
        cases = (
            ({"Authorization": None}, 401),
            ({"Authorization": "Bearer anything-else"}, 401),
            ({"Host": f"localhost:{self.server.server_port}"}, 403),
            ({"Origin": f"http://127.0.0.1:{self.server.server_port}"}, 403),
            ({"Sec-Fetch-Site": "same-origin"}, 403),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                status, reply_headers, _ = self.http(headers=headers)
                self.assertEqual(status, expected)
                self.assertIsNone(reply_headers.get("Access-Control-Allow-Origin"))
                if expected == 401:
                    self.assertEqual(reply_headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(self.called, [])

    def test_transport_accepts_notifications_and_uses_plain_json(self):
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        status, _, body = self.http(json.dumps(notification), headers={"MCP-Protocol-Version": "2025-11-25"})
        self.assertEqual((status, body), (202, b""))
        status, _, _ = self.http(json.dumps(notification), headers={"MCP-Protocol-Version": "unsupported"})
        self.assertEqual(status, 400)
        status, headers, _ = self.http(method="GET", headers={"Accept": "text/event-stream"})
        self.assertEqual((status, headers["Allow"]), (405, "POST"))
        self.assertEqual(self.http(method="DELETE")[0], 405)
        self.assertEqual(self.http(path="/other")[0], 404)
        self.assertEqual(self.http(headers={"Content-Type": "text/plain"})[0], 415)

    def test_tool_results_and_errors_have_structured_and_text_forms(self):
        args = {"handle_id": "11111111-1111-4111-8111-111111111111", "concept": "Example"}
        result = self.rpc("tools/call", {"name": "query_records", "arguments": args})["result"]
        self.assertEqual(self.called, [("query_records", args)])
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        error = self.rpc("tools/call", {"name": "transact"})["result"]
        self.assertTrue(error["isError"])
        self.assertEqual(error["structuredContent"]["error"]["code"], "conflict")
        unknown = self.rpc("tools/call", {"name": "unlisted"})
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertNotIn(("unlisted", {}), self.called)

    def test_malformed_and_oversized_messages_are_bounded(self):
        status, _, body = self.http(b'{"jsonrpc":"2.0","id":1,"id":2}')
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        status, _, body = self.http(b'[]')
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32600)
        self.assertEqual(self.http(headers={"Content-Length": "1048577"})[0], 413)
        with patch("gyldan_viewer.database_mcp._RESPONSE_LIMIT", 180):
            oversized = self.rpc("tools/call", {"name": "get_record"}, request_id=7)
        self.assertEqual(oversized["error"]["code"], -32603)


if __name__ == "__main__":
    unittest.main()
