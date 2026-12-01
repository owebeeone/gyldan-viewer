"""Codex App Server tool definitions and the session-bound task transport."""

from uuid import NAMESPACE_URL, uuid4, uuid5

from gyldan_viewer.agent_client import Refused, Unavailable, _post
from gyldan_viewer.agents import TASK

TEXT = {"type": "string", "minLength": 1}
ID = {**TEXT, "format": "uuid"}
NOTE = {**TEXT, "maxLength": 1000}
IDENTITY = {"task_id": ID}
REVISION = {**IDENTITY, "revision": {**TEXT, "description": "Revision from the most recent task read or claim."}}
RESULT = {**REVISION, "note": NOTE}
SUBMISSION_RECORD = {
    "type": "object", "properties": {
        "concept": TEXT, "key": TEXT, "fields": {"type": "object"},
        "id": ID, "expected_change": {"type": "integer", "minimum": 0},
    }, "required": ["concept", "key", "fields"], "additionalProperties": False,
}


def _tool(action, description, required, optional=None):
    return {"type": "function", "name": "gyld_task_" + action, "description": description, "inputSchema": {
        "type": "object", "properties": {**required, **(optional or {})},
        "required": list(required), "additionalProperties": False,
    }}


TOOLS = [
    _tool("list", "List pending and current tasks in this session's work queue.", {}),
    _tool("get", "Read a task's current instructions, revision, ownership, and history.", IDENTITY),
    _tool("claim", "Claim the selected task before working on it, then read its fresh revision.", REVISION),
    _tool("add_note", "Record progress or a blocker on the current task's history.", RESULT),
    _tool("complete", "Save the final response and complete the claimed task in one action. Reviewed tasks use the review workflow.", RESULT),
    _tool("release", "Return the current task to its role's queue and record why.", RESULT),
    _tool("publish_output", "Publish Gyld submission records for the current task and link artifacts to it. "
          "Fields take scalars or reference objects. Edits require both the record ID and expected change number.", {
        **REVISION, "records": {"type": "array", "minItems": 1, "items": SUBMISSION_RECORD},
    }),
    _tool("create", "Create and optionally preassign a task. Requires a manager or director session.", {
        "title": TEXT, "instructions": TEXT, "role_id": ID,
    }, {"agent_id": ID, "parent_id": ID, "expected_output": TEXT, "review_required": {"type": "boolean"}}),
    _tool("assign", "Reassign a pending task and record why. Requires a manager or director session.",
          {**RESULT, "role_id": ID}, {"agent_id": ID}),
    _tool("obsolete", "Retire a task while retaining its history. Requires a manager or director session.", RESULT),
]
ACTION_BY_TOOL = {tool["name"]: tool["name"].removeprefix("gyld_task_") for tool in TOOLS}


def task_call(args, action, arguments, request_id=None):
    return _post(args, TASK, {"session": args.session, "action": action, "arguments": arguments,
                             "request_id": str(request_id or uuid4())}, 35)


class TaskTools:
    def __init__(self, args, task_id):
        self.args = args
        self.task_id = task_id
        self.outcome = None
        self.note = getattr(args, "task_note", None)

    def invoke(self, params):
        action = ACTION_BY_TOOL.get(params.get("tool"))
        arguments = params.get("arguments")
        call_id = params.get("callId")
        if action is None or not isinstance(arguments, dict) or not isinstance(call_id, str):
            return False, {"error": "Invalid Gyld task tool call"}
        if self.note is not None and (action not in {"get", "add_note"}
                                      or (action == "add_note" and arguments.get("note") != self.note)):
            return False, {"error": "This turn may only read the task and save the exact requested note"}
        # A targeted run can only work on the operator's chosen task.
        if self.args.task:
            if action == "list" and not arguments:
                arguments = {"task_id": self.task_id}
            elif arguments.get("task_id") != self.task_id or action in {"create", "assign", "obsolete"}:
                return False, {"error": "This run is limited to the selected task"}
        elif action in {"claim", "add_note", "complete", "release", "publish_output"} and arguments.get("task_id") != self.task_id:
            return False, {"error": "This turn is working on a different task"}
        invocation = "note-only" if self.note is not None and action == "add_note" else call_id
        request_id = uuid5(NAMESPACE_URL, f"gyld:{self.args.session}:{params['threadId']}:{params['turnId']}:{invocation}")
        restricted_list = bool(self.args.task and action == "list")
        if restricted_list:
            action = "get"
        try:
            try:
                result = task_call(self.args, action, arguments, request_id)
            except Unavailable:
                result = task_call(self.args, action, arguments, request_id)
        except (Refused, Unavailable) as error:
            return False, {"error": str(error)}
        if (action in {"complete", "release", "obsolete"} or (self.note is not None and action == "add_note")) and arguments.get("task_id") == self.task_id:
            self.outcome = result
        return True, {"tasks": [result["task"]]} if restricted_list else result
