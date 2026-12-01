"""Check the agent wait and ack routes and the gyld-agent client.

A fake supplier stands in for gyldan-glade-api. The end-to-end path through
Glade and a catalog is covered in gyld-gyldan-db.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from gyldan_viewer import agent_client, agents  # noqa: E402
from gyldan_viewer.agent_server import AgentServer  # noqa: E402

OFFERING = "11111111-1111-4111-8111-111111111111"
QUIET = "22222222-2222-4222-8222-222222222222"
UNKNOWN = "33333333-3333-4333-8333-333333333333"

FAKE_SUPPLIER = f"""
import json, sys, time
mode = sys.argv[1]
if mode == "stream":
    print("stream ready", file=sys.stderr, flush=True)
    for line in sys.stdin:
        frame = json.loads(line)
        command = frame["command"]
        args = command["args"]
        if command["op"] == "agent.offer" and args["session"] == "{OFFERING}":
            reply = {{"v": 1, "ok": True, "result": {{"status": "offer", "session": args["session"], "sequence": 7,
                     "nonce": "abc", "repeated": False, "reset": args.get("reset", False),
                     "delivery": {{"sequence": 7, "mode": "full", "payload": {{}}}}}}}}
        elif command["op"] == "agent.offer" and args["session"] == "{QUIET}":
            reply = {{"v": 1, "ok": True, "result": {{"status": "current", "acknowledged": 3}}}}
        elif command["op"] == "agent.resolve" and args["session"] in ("Director", "{OFFERING}"):
            reply = {{"v": 1, "ok": True, "result": {{"session": "{OFFERING}", "name": "Director",
                     "folder": args.get("folder")}}}}
        elif command["op"] == "agent.ack" and args["session"] != "{UNKNOWN}":
            reply = {{"v": 1, "ok": True, "result": {{"acknowledged": args["sequence"]}}}}
        elif command["op"] == "agent.task" and args["session"] == "{OFFERING}":
            reply = {{"v": 1, "ok": True, "result": {{"action": args["action"], "request_id": args["request_id"]}}}}
        else:
            reply = {{"v": 1, "ok": False, "error": {{"code": "session_unavailable", "message": "no such session"}}}}
        print(json.dumps({{"id": frame["id"], "reply": reply}}), flush=True)
elif mode == "watch":
    request = json.loads(sys.stdin.readline())
    assert request["op"] == "agent.watch"
    print(json.dumps({{"v": 1, "ok": True, "result": {{"type": "change"}}}}), flush=True)
    time.sleep(3600)
"""


class AgentRouteTest(unittest.TestCase):
    token = "agent-" + secrets.token_hex(8)

    @classmethod
    def setUpClass(cls):
        cls.directory = Path(tempfile.mkdtemp(prefix="gyldan-agents-test-"))
        supplier = cls.directory / "fake-supplier.py"
        supplier.write_text(FAKE_SUPPLIER, encoding="utf-8")
        if sys.platform == "win32":
            command = cls.directory / "fake-supplier.cmd"
            command.write_text(f'@"{sys.executable}" "{supplier}" %*\r\n', encoding="utf-8")
            supplier = command
        else:
            supplier.write_text(f"#!{sys.executable}\n" + FAKE_SUPPLIER, encoding="utf-8")
            supplier.chmod(supplier.stat().st_mode | stat.S_IXUSR)
        key = cls.directory / "channel.key"
        key.write_bytes(secrets.token_bytes(32))
        cls.hub = agents.AgentHub(supplier, key, "ws-gyldan", "ws://127.0.0.1:1",
                                  "ws-gyldan-concepts", "ws://127.0.0.1:2")
        cls.server = AgentServer(cls.hub, cls.token, frozenset({OFFERING}))
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.hub.close()

    def post(self, route, body, headers=None, token=True, timeout=30):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        sent = {"Content-Type": "application/json", **(headers or {})}
        if token:
            sent.setdefault("Authorization", f"Bearer {self.token}")
        connection.request("POST", route, body=json.dumps(body), headers=sent)
        response = connection.getresponse()
        data = json.loads(response.read())
        connection.close()
        return response.status, data

    def test_wait_returns_an_offer(self):
        status, reply = self.post(agents.WAIT, {"session": OFFERING, "timeout": 5, "reset": True})
        self.assertEqual(status, 200)
        self.assertEqual((reply["result"]["status"], reply["result"]["sequence"]), ("offer", 7))
        self.assertTrue(reply["result"]["reset"])

    def test_agent_listener_cannot_execute_viewer_commands(self):
        status, _ = self.post("/api/gyld/command", {"v": 1, "op": "task.list", "args": {}})
        self.assertEqual(status, 404)

    def test_task_tools_require_host_agent_credentials_and_an_enabled_session(self):
        body = {"session": OFFERING, "action": "list", "arguments": {}, "request_id": str(uuid.uuid4())}
        self.assertEqual(self.post(agents.TASK, body, token=False)[0], 401)
        self.assertEqual(self.post(agents.TASK, body, {"Origin": "http://localhost"})[0], 403)
        self.assertEqual(self.post(agents.TASK, {**body, "session": QUIET})[0], 403)
        self.assertEqual(self.post(agents.TASK, {**body, "action": "ack"})[0], 400)
        status, reply = self.post(agents.TASK, body)
        self.assertEqual(status, 200)
        self.assertEqual(reply["result"], {"action": "list", "request_id": body["request_id"]})

    def test_wait_times_out_when_nothing_changes(self):
        started = time.monotonic()
        status, reply = self.post(agents.WAIT, {"session": QUIET, "timeout": 1.5})
        self.assertEqual((status, reply["result"]), (200, {"status": "timeout"}))
        self.assertGreaterEqual(time.monotonic() - started, 1.4)

    def test_newer_wait_supersedes_the_older_one(self):
        older = {}
        thread = threading.Thread(target=lambda: older.update(
            reply=self.post(agents.WAIT, {"session": QUIET, "timeout": 20})))
        thread.start()
        time.sleep(1.0)
        status, reply = self.post(agents.WAIT, {"session": QUIET, "timeout": 1})
        thread.join(10)
        self.assertEqual(older["reply"], (200, {"v": 1, "ok": True, "result": {"status": "superseded"}}))
        self.assertEqual(reply["result"], {"status": "timeout"})

    def test_resolve_finds_a_session_by_name(self):
        status, reply = self.post(agents.RESOLVE, {"session": "Director"})
        self.assertEqual((status, reply["result"]["session"]), (200, OFFERING))
        folder = str(uuid.uuid4())
        self.assertEqual(self.post(agents.RESOLVE, {"session": "Director", "folder": folder})[1]["result"]["folder"],
                         folder)
        status, reply = self.post(agents.RESOLVE, {"session": "Nobody"})
        self.assertEqual((status, reply["error"]["code"]), (409, "session_unavailable"))
        for body in ({}, {"session": ""}, {"session": "Director", "folder": "x"}, {"session": "D", "other": 1}):
            self.assertEqual(self.post(agents.RESOLVE, body)[0], 400, body)

    def endpoint(self, directory):
        path = directory / "endpoint.json"
        path.write_text(json.dumps({"v": 1, "url": f"http://127.0.0.1:{self.port}", "token": self.token,
                                    "catalog": str(directory / "catalog")}), encoding="utf-8")
        return path

    def client(self, argv, hook=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps(hook or {}))
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                unittest.mock.patch.object(sys, "stdin", stdin):
            code = agent_client.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_bind_then_wait_from_a_subdirectory(self):
        directory = Path(tempfile.mkdtemp(prefix="gyld-agent-bind-"))
        endpoint, work, state = self.endpoint(directory), directory / "checkout", directory / "state"
        (work / "src").mkdir(parents=True)
        code, out, _ = self.client(["bind", "--endpoint", str(endpoint), "--session", "Director",
                                    "--dir", str(work), "--state-dir", str(state)])
        self.assertEqual(code, 0)
        self.assertIn(OFFERING, out)
        binding = json.loads((work / ".gyld" / "agent.json").read_text(encoding="utf-8"))
        self.assertEqual((binding["session"], binding["name"]), (OFFERING, "Director"))
        self.assertEqual(Path(binding["catalog"]), (directory / "catalog").resolve())
        self.assertEqual((work / ".gyld" / ".gitignore").read_text(encoding="utf-8").splitlines()[-1], "*")
        code, _, err = self.client(["wait", "--endpoint", str(endpoint), "--state-dir", str(state),
                                    "--timeout", "10"], hook={"cwd": str(work / "src")})
        self.assertEqual(code, agent_client.WAKE)
        self.assertIn(f'session="{OFFERING}"', err)
        self.assertIn('nonce="abc"', err)

    def test_wait_by_name_and_without_a_binding(self):
        directory = Path(tempfile.mkdtemp(prefix="gyld-agent-name-"))
        endpoint, state = self.endpoint(directory), directory / "state"
        code, _, err = self.client(["wait", "--endpoint", str(endpoint), "--session", "Director",
                                    "--state-dir", str(state), "--timeout", "10"])
        self.assertEqual(code, agent_client.WAKE)
        self.assertIn(f'session="{OFFERING}"', err)
        argv = ["wait", "--endpoint", str(endpoint), "--session", "Nobody", "--state-dir", str(state),
                "--timeout", "10"]
        self.assertEqual(self.client(argv)[0], agent_client.WAKE)
        self.assertEqual(self.client(argv)[0], agent_client.QUIET)  # reported once
        lonely = directory / "unbound"
        lonely.mkdir()
        argv = ["wait", "--endpoint", str(endpoint), "--state-dir", str(state), "--timeout", "10"]
        code, _, err = self.client(argv, hook={"cwd": str(lonely)})
        self.assertEqual(code, agent_client.WAKE)
        self.assertIn("gyld-agent bind", err)
        self.assertEqual(self.client(argv, hook={"cwd": str(lonely)})[0], agent_client.QUIET)

    def test_ack_and_unknown_session(self):
        self.assertEqual(self.post(agents.ACK, {"session": OFFERING, "sequence": 7})[1]["result"],
                         {"acknowledged": 7})
        status, reply = self.post(agents.WAIT, {"session": UNKNOWN, "timeout": 2})
        self.assertEqual((status, reply["error"]["code"]), (409, "session_unavailable"))

    def test_rejects_browsers_bad_tokens_and_bad_bodies(self):
        self.assertEqual(self.post(agents.WAIT, {"session": OFFERING}, token=False)[0], 401)
        self.assertEqual(self.post(agents.WAIT, {"session": OFFERING},
                                   headers={"Authorization": "Bearer wrong"})[0], 401)
        self.assertEqual(self.post(agents.WAIT, {"session": OFFERING},
                                   headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 403)
        for body in ({}, {"session": "x"}, {"session": OFFERING, "timeout": 0},
                     {"session": OFFERING, "timeout": agents.MAX_WAIT + 1}, {"session": OFFERING, "reset": 1},
                     {"session": OFFERING, "other": 1}):
            self.assertEqual(self.post(agents.WAIT, body)[0], 400, body)
        for body in ({"session": OFFERING}, {"session": OFFERING, "sequence": 0},
                     {"session": OFFERING, "sequence": True}):
            self.assertEqual(self.post(agents.ACK, body)[0], 400, body)


class ClientTest(unittest.TestCase):
    def test_only_model_visible_entries_confirm_a_delivery(self):
        nonce = "f00dcafe"
        directory = Path(tempfile.mkdtemp(prefix="gyld-agent-client-"))
        transcript = directory / "t.jsonl"
        invisible = [
            {"type": "assistant", "message": {"role": "assistant", "content": nonce}},
            {"type": "queue-operation", "content": nonce},
            {"type": "attachment", "attachment": {"type": "hook_success", "stdout": nonce}},
            {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": nonce}},
        ]
        transcript.write_text("".join(json.dumps(entry) + "\n" for entry in invisible), encoding="utf-8")
        self.assertFalse(agent_client.delivered(str(transcript), nonce))
        with transcript.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "user", "promptSource": "system",
                                   "message": {"role": "user", "content": f"nonce={nonce}"}}) + "\n")
        self.assertTrue(agent_client.delivered(str(transcript), nonce))
        self.assertFalse(agent_client.delivered(str(directory / "missing.jsonl"), nonce))

    def test_long_deliveries_are_saved_to_a_file(self):
        directory = Path(tempfile.mkdtemp(prefix="gyld-agent-client-"))
        offer = {"session": OFFERING, "sequence": 9, "nonce": "n0nce", "delivery": {
            "sequence": 9, "mode": "delta", "base_sequence": 4, "payload": {"text": "x" * 20000}}}
        text = agent_client._render(offer, directory)
        self.assertLessEqual(len(text), agent_client.TEXT_LIMIT)
        self.assertIn('nonce="n0nce"', text)
        saved = directory / "deliveries" / f"{OFFERING}-9.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), offer)
        self.assertIn(str(saved), text)

    def test_endpoint_path_names_the_catalog(self):
        first = agents.endpoint_path(Path("some") / "catalog")
        self.assertEqual(first, agents.endpoint_path(Path("some") / "." / "catalog"))
        self.assertNotEqual(first, agents.endpoint_path(Path("other")))


if __name__ == "__main__":
    unittest.main()
