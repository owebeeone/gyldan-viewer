"""Verify which Codex events permit the bridge to acknowledge a Gyld delivery."""

from collections import deque
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gyldan_viewer import codex_bridge as bridge  # noqa: E402
from gyldan_viewer import codex_tasks  # noqa: E402


def offer(sequence=7, mode="full"):
    return {"status": "offer", "session": "session-1", "sequence": sequence, "nonce": f"nonce-{sequence}",
            "delivery": {"mode": mode, "payload": {}}}


def notification(method, **params):
    return {"method": method, "params": {"threadId": "thread-1", **params}}


def response(sequence=7):
    return json.dumps({"sequence": sequence, "nonce": f"nonce-{sequence}", "summary": "Task title changed."})


class CodexTurnTest(unittest.TestCase):
    def transport(self, *events):
        server = bridge.AppServer.__new__(bridge.AppServer)
        server._receive = Mock(side_effect=events)
        server._request = Mock(return_value={"turn": {"id": "turn-1"}})
        return server

    def test_confirmation_must_come_from_the_matching_completed_turn(self):
        reply = notification("item/completed", turnId="turn-1",
                             item={"type": "agentMessage", "text": response()})
        other_turn = notification("turn/completed", turn={"id": "turn-2", "status": "completed"})
        current_turn = notification("turn/completed", turn={"id": "turn-1", "status": "completed"})
        server = self.transport(other_turn, current_turn)

        def start(method, params, deadline, queued):
            self.assertEqual(method, "turn/start")
            self.assertEqual(params["input"], [])
            self.assertEqual(json.loads(params["toolOutput"]["output"]), offer())
            self.assertIsInstance(queued, deque)
            queued.append(reply)
            return {"turn": {"id": "turn-1"}}

        server._request.side_effect = start
        self.assertEqual(server.deliver("thread-1", offer(), 10),
                         {"turn": "turn-1", "summary": "Task title changed."})
        self.assertEqual(server._receive.call_count, 2)

    def test_failed_turn_does_not_confirm_even_with_correct_model_output(self):
        server = self.transport(
            notification("item/completed", turnId="turn-1", item={"type": "agentMessage", "text": response()}),
            notification("turn/completed", turn={"id": "turn-1", "status": "failed"}),
        )
        with self.assertRaisesRegex(bridge.BridgeError, "turn-1 failed"):
            server.deliver("thread-1", offer(), 10)

    def test_wrong_sequence_nonce_or_missing_summary_is_rejected(self):
        for reply in (response(8), response().replace("nonce-7", "other"), response().replace("Task title changed.", ""), None):
            with self.subTest(reply=reply), self.assertRaisesRegex(bridge.BridgeError, "did not confirm"):
                bridge.confirm(offer(), reply, "turn-1")


class ListenerTest(unittest.TestCase):
    args = SimpleNamespace(session="session-1", turn_timeout=10)

    def test_listens_for_delta_only_after_confirming_and_acknowledging_the_full_context(self):
        received = iter((offer(), {"status": "timeout"}, offer(9, "delta"), {"status": "superseded"}))
        calls = []

        def waiting(args, route, body, timeout):
            calls.append(("wait", body["reset"]))
            return next(received)

        def deliver(thread, delivery, timeout):
            calls.append(("confirm", delivery["sequence"]))
            return {"turn": "turn-1", "summary": "Delivery read."}

        def acknowledge(args, session, sequence):
            calls.append(("ack", sequence))
            return {"acknowledged": sequence}

        with (patch.object(bridge, "report"), patch.object(bridge, "_post", waiting),
              patch.object(bridge, "_ack", acknowledge), self.assertRaisesRegex(bridge.BridgeError, "took over")):
            bridge.listen(self.args, SimpleNamespace(deliver=deliver), "thread-1")
        self.assertEqual(calls, [("wait", True), ("confirm", 7), ("ack", 7), ("wait", False),
                                 ("wait", False), ("confirm", 9), ("ack", 9), ("wait", False)])

    def test_model_failure_leaves_delivery_unacknowledged(self):
        server = Mock()
        server.deliver.side_effect = bridge.BridgeError("missing confirmation")
        with (patch.object(bridge, "report"), patch.object(bridge, "_post", return_value=offer()),
              patch.object(bridge, "_ack") as ack, self.assertRaisesRegex(bridge.BridgeError, "missing confirmation")):
            bridge.listen(self.args, server, "thread-1")
        ack.assert_not_called()

    def test_lost_ack_reply_retries_without_starting_another_turn(self):
        server = Mock()
        server.deliver.return_value = {"turn": "turn-1", "summary": "Delivery read."}
        with (patch.object(bridge, "report"),
              patch.object(bridge, "_post", side_effect=[offer(), {"status": "superseded"}]),
              patch.object(bridge, "_ack", side_effect=[bridge.Unavailable("lost reply"), {"acknowledged": 7}]) as ack,
              patch.object(bridge.time, "sleep"), patch.object(bridge.sys, "stderr"),
              self.assertRaisesRegex(bridge.BridgeError, "took over")):
            bridge.listen(self.args, server, "thread-1")
        self.assertEqual(ack.call_count, 2)
        ack.assert_called_with(self.args, "session-1", 7)
        server.deliver.assert_called_once_with("thread-1", offer(), 10)


class TaskToolsTest(unittest.TestCase):
    args = SimpleNamespace(session="session-1", task="task-1", task_note=None)

    def call(self, tool, arguments, call_id="call-1"):
        return {"threadId": "thread-1", "turnId": "turn-1", "tool": "gyld_task_" + tool,
                "callId": call_id, "arguments": arguments}

    def test_targeted_tool_rejects_other_tasks_and_retries_the_same_operation(self):
        tools = codex_tasks.TaskTools(self.args, "task-1")
        with patch.object(codex_tasks, "task_call", side_effect=[bridge.Unavailable(), {"status": "completed"}]) as invoke:
            self.assertFalse(tools.invoke(self.call("complete", {"task_id": "task-2"}))[0])
            self.assertEqual(tools.invoke(self.call("complete", {"task_id": "task-1"})), (True, {"status": "completed"}))
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(invoke.call_args_list[0], invoke.call_args_list[1])

    def test_note_only_turn_accepts_exact_text_and_reuses_its_receipt(self):
        args = SimpleNamespace(session="session-1", task="task-1", task_note="test task done")
        tools = codex_tasks.TaskTools(args, "task-1")
        with patch.object(codex_tasks, "task_call", return_value={"status": "completed"}) as invoke:
            self.assertFalse(tools.invoke(self.call("complete", {"task_id": "task-1"}))[0])
            self.assertFalse(tools.invoke(self.call("add_note", {"task_id": "task-1", "note": "test task done!"}))[0])
            for call_id in ("first", "retry"):
                self.assertTrue(tools.invoke(self.call("add_note", {"task_id": "task-1", "note": "test task done"}, call_id))[0])
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(invoke.call_args_list[0], invoke.call_args_list[1])
