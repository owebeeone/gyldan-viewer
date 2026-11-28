"""Check the gateway's HTTP contract against a fake supplier.

The fake stands in for gyldan-glade-api, so these tests need neither Glade nor
a catalog. They cover the routes the frontend relies on and the checks that
keep other origins and malformed commands out.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import threading
import unittest
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from gyldan_viewer.gateway import Gateway, GatewayConfig, Server  # noqa: E402

FAKE_SUPPLIER = f"""#!{sys.executable}
import json, sys
mode = sys.argv[1]
if mode == "stream":
    print("stream ready", file=sys.stderr, flush=True)
    for line in sys.stdin:
        frame = json.loads(line)
        command = frame["command"]
        handle = command.get("handle_id")
        if command["op"] == "task.list":
            result = {{"tasks": [{{"id": "a", "status": "pending"}}, {{"id": "b", "status": "obsolete"}}]}}
        elif command["op"] == "workspace.get":
            result = {{"handle": {{"id": handle}}}}
        else:
            result = {{"op": command["op"], "args": command["args"], "handle": handle}}
        print(json.dumps({{"id": frame["id"], "reply": {{"v": 1, "ok": True, "result": result}}}}), flush=True)
elif mode == "watch":
    request = json.loads(sys.stdin.readline())
    print(json.dumps({{"v": 1, "ok": True, "result": {{"type": "change", "op": request["op"]}}}}), flush=True)
    sys.stdin.read()
"""


class GatewayTest(unittest.TestCase):
    token = None

    @classmethod
    def setUpClass(cls):
        cls.directory = Path(tempfile.mkdtemp(prefix="gyldan-viewer-test-"))
        supplier = cls.directory / "fake-supplier"
        supplier.write_text(FAKE_SUPPLIER, encoding="utf-8")
        supplier.chmod(supplier.stat().st_mode | stat.S_IXUSR)
        if sys.platform == "win32":
            # Windows cannot run a #! script; run it through a command wrapper.
            script = supplier.with_suffix(".py")
            supplier.replace(script)
            supplier = cls.directory / "fake-supplier.cmd"
            supplier.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
        key = cls.directory / "channel.key"
        key.write_bytes(secrets.token_bytes(32))
        web = cls.directory / "web"
        (web / "assets").mkdir(parents=True)
        (web / "index.html").write_text("<!doctype html><title>viewer</title>", encoding="utf-8")
        (web / "assets" / "app.js").write_text("console.log('viewer')", encoding="utf-8")
        cls.key = key
        config = GatewayConfig(
            supplier=supplier, key_file=key, command_node="ws://127.0.0.1:1", watch_node="ws://127.0.0.1:2",
            label="Test project", roles=[{"id": str(uuid.uuid4()), "label": "Builder"}], web=web, token=cls.token,
        )
        cls.server = Server(("127.0.0.1", 0), Gateway(config))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.session = str(uuid.uuid4())

    def request(self, method, path, body=None, headers=None, session=True):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        sent = dict(headers or {})
        if session:
            sent.setdefault("X-Gyld-Viewer-Session", self.session)
        if self.token is not None:
            sent.setdefault("Authorization", f"Bearer {self.token}")
        if body is not None:
            sent.setdefault("Content-Type", "application/json")
            body = body if isinstance(body, (bytes, str)) else json.dumps(body)
        connection.request(method, path, body=body, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def json_request(self, method, path, body=None, headers=None):
        response, data = self.request(method, path, body, headers)
        return response.status, json.loads(data)

    def open_stream(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"X-Gyld-Viewer-Session": self.session}
        if self.token is not None:
            headers["Authorization"] = f"Bearer {self.token}"
        connection.request("GET", "/api/gyld/stream", headers=headers)
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        ready = json.loads(response.readline())
        self.assertEqual(ready["type"], "ready")
        self.addCleanup(connection.close)
        return ready["streamId"], response

    def submit(self, stream_id, command, revision, desktop=1):
        return self.json_request("POST", "/api/gyld/command", {
            "streamId": stream_id, "id": str(uuid.uuid4()), "desktopId": desktop,
            "selectionRevision": revision, "command": command,
        })

    def selection(self, desktop=1):
        status, value = self.json_request("GET", f"/api/gyld/selection?desktopId={desktop}")
        self.assertEqual(status, 200)
        return value


class LocalAccessTest(GatewayTest):
    def test_static_files_and_single_page_fallback(self):
        response, data = self.request("GET", "/", session=False)
        self.assertEqual(response.status, 200)
        self.assertIn(b"<title>viewer</title>", data)
        response, _ = self.request("GET", "/assets/app.js", session=False)
        self.assertEqual(response.getheader("Content-Type"), "text/javascript; charset=utf-8")
        self.assertIn("immutable", response.getheader("Cache-Control"))
        response, data = self.request("GET", "/tasks/123", session=False)
        self.assertIn(b"<title>viewer</title>", data)
        self.assertEqual(self.request("GET", "/missing.js", session=False)[0].status, 404)
        self.assertEqual(self.request("GET", "/../channel.key", session=False)[0].status, 404)
        self.assertEqual(self.request("GET", "/%2e%2e/channel.key", session=False)[0].status, 404)

    def test_config_reports_local_access_and_mount(self):
        status, config = self.json_request("GET", "/api/gyld/config")
        self.assertEqual(status, 200)
        expected = hmac.new(self.key.read_bytes(), b"gyld-viewer-mount:v1\0ws-gyldan", hashlib.sha256).hexdigest()
        self.assertEqual(config["mountId"], expected)
        self.assertIs(config["requiresToken"], False)
        self.assertTrue(config["conceptsWatch"] and config["workspaceWatch"])
        self.assertEqual(config["label"], "Test project")

    def test_rejects_other_hosts_and_origins(self):
        self.assertEqual(self.request("GET", "/api/gyld/config", headers={"Host": "example.com"})[0].status, 403)
        self.assertEqual(self.request("GET", "/api/gyld/config",
                                      headers={"Origin": "http://example.com"})[0].status, 403)
        self.assertEqual(self.request("GET", "/api/gyld/config",
                                      headers={"Sec-Fetch-Site": "cross-site"})[0].status, 403)

    def test_requires_a_viewer_session(self):
        response, _ = self.request("GET", "/api/gyld/selection?desktopId=1", session=False)
        self.assertEqual(response.status, 400)

    def test_rejects_wrong_methods_and_queries(self):
        response, _ = self.request("POST", "/api/gyld/config", body={})
        self.assertEqual(response.status, 405)
        self.assertEqual(self.request("GET", "/api/gyld/selection?desktopId=0")[0].status, 400)
        self.assertEqual(self.request("GET", "/api/gyld/selection?desktopId=1&x=2")[0].status, 400)

    def test_command_round_trip_and_obsolete_filter(self):
        stream_id, stream = self.open_stream()
        revision = self.selection()["revision"]
        status, queued = self.submit(stream_id, {"v": 1, "op": "handle.list", "args": {}}, revision)
        self.assertEqual((status, queued["type"]), (202, "queued"))
        frame = json.loads(stream.readline())
        self.assertEqual((frame["type"], frame["id"]), ("reply", queued["id"]))
        self.assertEqual(frame["reply"]["result"]["op"], "handle.list")

        self.submit(stream_id, {"v": 1, "op": "task.list", "args": {"hide_obsolete": True}}, revision)
        tasks = json.loads(stream.readline())["reply"]["result"]["tasks"]
        self.assertEqual([task["id"] for task in tasks], ["a"])

    def test_rejects_invalid_commands(self):
        stream_id, _ = self.open_stream()
        revision = self.selection()["revision"]
        invalid = [
            {"v": 1, "op": "task.create", "args": {"title": "No request ID"}},
            {"v": 1, "op": "unknown.op", "args": {}},
            {"v": 2, "op": "handle.list", "args": {}},
            {"v": 1, "op": "handle.list", "args": {"unexpected": 1}},
            {"v": 1, "op": "workspace.list", "args": {"view": "folders", "folder_id": "not-a-uuid"}},
        ]
        for command in invalid:
            with self.subTest(command=command):
                status, reply = self.submit(stream_id, command, revision)
                self.assertEqual((status, reply["error"]["code"]), (400, "invalid_request"))
        duplicate = ('{"streamId":"%s","id":"%s","id":"%s","desktopId":1,"selectionRevision":%d,'
                     '"command":{"v":1,"op":"handle.list","args":{}}}') % (
            stream_id, uuid.uuid4(), uuid.uuid4(), revision)
        self.assertEqual(self.request("POST", "/api/gyld/command", duplicate)[0].status, 400)
        response, _ = self.request("POST", "/api/gyld/command", "{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(response.status, 415)

    def test_rejects_unknown_streams(self):
        revision = self.selection()["revision"]
        status, reply = self.submit(str(uuid.uuid4()), {"v": 1, "op": "handle.list", "args": {}}, revision)
        self.assertEqual((status, reply["error"]["code"]), (409, "stream_unavailable"))

    def test_selection_change_targets_commands_and_closes_watches(self):
        stream_id, stream = self.open_stream()
        before = self.selection(desktop=2)

        watch = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        watch.request("GET", f"/api/gyld/workspace/stream?desktopId=2&selectionRevision={before['revision']}",
                      headers={"X-Gyld-Viewer-Session": self.session})
        watch_response = watch.getresponse()
        self.assertEqual(watch_response.status, 200)
        first = json.loads(watch_response.readline())
        self.assertEqual((first["op"], first["selectionRevision"]), ("workspace.watch", before["revision"]))

        handle = str(uuid.uuid4())
        status, after = self.json_request("PUT", "/api/gyld/selection?desktopId=2", {
            "streamId": stream_id, "expectedRevision": before["revision"], "handleId": handle})
        self.assertEqual((status, after["handleId"]), (200, handle))
        self.assertGreater(after["revision"], before["revision"])
        self.assertEqual(watch_response.read(), b"")
        watch.close()

        status, reply = self.submit(stream_id, {"v": 1, "op": "handle.list", "args": {}}, after["revision"],
                                    desktop=2)
        self.assertEqual((status, reply["error"]["code"]), (409, "selection_changed"))
        status, _ = self.submit(stream_id, {"v": 1, "op": "handle.list", "args": {}, "handle_id": handle},
                                after["revision"], desktop=2)
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(stream.readline())["reply"]["result"]["handle"], handle)

        status, reply = self.json_request("PUT", "/api/gyld/selection?desktopId=2", {
            "streamId": stream_id, "expectedRevision": before["revision"], "handleId": None})
        self.assertEqual((status, reply["error"]["code"]), (409, "selection_changed"))


class TokenAccessTest(GatewayTest):
    token = secrets.token_urlsafe(16)

    def test_config_without_a_token_is_unauthorized(self):
        response, data = self.request("GET", "/api/gyld/config", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(json.loads(data), {"available": True, "authorized": False})
        response, _ = self.request("GET", "/api/gyld/selection?desktopId=1", headers={"Authorization": "Bearer wrong"})
        self.assertEqual(response.status, 401)

    def test_token_allows_other_hosts(self):
        status, config = self.json_request("GET", "/api/gyld/config", headers={"Host": "viewer.example:8080"})
        self.assertEqual(status, 200)
        self.assertTrue(config["authorized"])
        self.assertNotIn("requiresToken", config)

    def test_token_still_rejects_other_origins(self):
        response, _ = self.request("GET", "/api/gyld/config", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    unittest.main()
