"""Validate the version 1 Gyld commands a browser may send.

This mirrors the command table in gyld-gyldan-ui's server/gateway.mjs. The
gateway forwards only commands that pass these checks.
"""

from __future__ import annotations

import json
import re

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
SECTION_NUMBER = re.compile(r"^[1-9][0-9]*(?:\.[1-9][0-9]*)*$")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
WORKSPACE_VIEWS = {"documents", "folders", "folder-entries", "sessions", "concepts", "activity", "release"}
DOCUMENT_CONCEPTS = {
    "Document", "SectionedDocument", "RequirementsDocument", "Design", "PlanDocument", "InstructionsDocument",
    "NoteDocument",
}
REQUIREMENT_FIELDS = {"statement", "acceptance_criteria", "priority"}


def is_object(value) -> bool:
    return isinstance(value, dict)


def is_text(value) -> bool:
    return isinstance(value, str)


def has_content(value) -> bool:
    return isinstance(value, str) and value.strip() != ""


def is_uuid(value) -> bool:
    return isinstance(value, str) and UUID.match(value) is not None


def is_boolean(value) -> bool:
    return isinstance(value, bool)


def is_desktop_id(value) -> bool:
    return type(value) is int and 0 < value <= 2**53 - 1


def is_safe_integer(value) -> bool:
    return type(value) is int and -(2**53 - 1) <= value <= 2**53 - 1


def is_task_note(value) -> bool:
    return has_content(value) and len(value) <= 1000


def are_requirement_drafts(value) -> bool:
    return isinstance(value, list) and len(value) > 0 and all(
        is_object(row) and set(row) <= REQUIREMENT_FIELDS
        and has_content(row.get("statement")) and has_content(row.get("acceptance_criteria"))
        and ("priority" not in row or is_text(row["priority"]))
        for row in value)


def is_requirement_update(value) -> bool:
    return (is_object(value) and len(value) == 5 and is_uuid(value.get("record_id"))
            and has_content(value.get("expected_revision")) and has_content(value.get("statement"))
            and has_content(value.get("acceptance_criteria")) and is_text(value.get("priority")))


def are_requirement_updates(value) -> bool:
    return (isinstance(value, list) and len(value) > 0 and all(is_requirement_update(row) for row in value)
            and len({row["record_id"].lower() for row in value}) == len(value))


def _is_diagram(diagram, creating: bool) -> bool:
    return (is_object(diagram) and set(diagram) <= {"id", "format", "source"}
            and diagram.get("format") == "graphviz-dot" and has_content(diagram.get("source"))
            and ("id" not in diagram or (not creating and is_uuid(diagram["id"]))))


def are_sections(value, creating: bool = False) -> bool:
    return isinstance(value, list) and len(value) > 0 and all(
        is_object(row) and set(row) <= {"id", "section_number", "title", "body", "diagrams"}
        and is_text(row.get("section_number")) and SECTION_NUMBER.match(row["section_number"]) is not None
        and is_text(row.get("title")) and is_text(row.get("body"))
        and ("id" not in row or (not creating and is_uuid(row["id"])))
        and ("diagrams" not in row or (isinstance(row["diagrams"], list)
                                       and all(_is_diagram(diagram, creating) for diagram in row["diagrams"])))
        for row in value)


def is_section_edit(value) -> bool:
    return (is_object(value) and len(value) == 2 and has_content(value.get("expected_revision"))
            and are_sections(value.get("items")))


def is_task_title_cursor(value) -> bool:
    if not is_text(value):
        return False
    try:
        key = json.loads(value)
    except ValueError:
        return False
    return isinstance(key, list) and len(key) == 2 and is_text(key[0]) and is_uuid(key[1])


def _handle_label(value) -> bool:
    return (has_content(value) and len(value.strip().encode("utf-8")) <= 120
            and CONTROL.search(value.strip()) is None)


COMMANDS = {
    "folder.create": {"write": True, "required": {"name": has_content}, "optional": {"parent_id": is_uuid}},
    "folder.move": {"write": True, "required": {"entry_id": is_uuid, "folder_id": is_uuid},
                    "optional": {"from_folder_id": is_uuid}},
    "folder.remove": {"write": True, "required": {"folder_id": is_uuid}},
    "handle.create": {"write": True, "required": {
        "label": _handle_label, "mode": lambda value: value in ("cow", "overlay")}},
    "task.create": {"write": True, "required": {"title": has_content, "instructions": has_content, "role_id": is_uuid},
                    "optional": {"agent_id": is_uuid, "parent_id": is_uuid, "expected_output": has_content,
                                 "review_required": is_boolean}},
    "document.create": {"write": True, "required": {"title": has_content, "body": is_text}, "optional": {
        "description": is_text, "parent_id": is_uuid, "concept": lambda value: value in DOCUMENT_CONCEPTS,
        "requirements": are_requirement_drafts, "sections": lambda value: are_sections(value, True)}},
    "task.update": {"write": True, "required": {"record_id": is_uuid, "expected_revision": has_content,
                                                "title": has_content, "instructions": has_content}},
    "task.note": {"write": True, "required": {"record_id": is_uuid, "note": is_task_note}},
    "task.transition": {"write": True, "required": {
        "record_id": is_uuid, "expected_revision": has_content,
        "status": lambda value: value in ("completed", "obsolete")}, "optional": {"note": is_task_note}},
    "document.update": {"write": True, "required": {
        "record_id": is_uuid, "expected_revision": has_content, "title": has_content, "body": is_text},
        "optional": {"description": is_text, "requirement_update": is_requirement_update,
                     "requirement_updates": are_requirement_updates, "section_edit": is_section_edit}},
    "task.get": {"required": {"record_id": is_uuid}},
    "task.history": {"required": {"record_id": is_uuid}, "optional": {"after": is_uuid}},
    "task.list": {"required": {}, "optional": {
        "after": is_text, "order": lambda value: value == "title", "hide_obsolete": is_boolean}},
    "handle.list": {"required": {}, "optional": {"after": is_uuid}},
    "document.get": {"required": {"record_id": is_uuid}},
    "document.requirements": {"required": {"record_id": is_uuid},
                              "optional": {"after": is_uuid, "expected_revision": has_content}},
    "document.sections": {"required": {"record_id": is_uuid},
                          "optional": {"after": is_uuid, "expected_revision": has_content}},
    "record.provenance": {"required": {"record_id": is_uuid}},
    "workspace.get": {"required": {}},
    "workspace.list": {"required": {"view": lambda value: value in WORKSPACE_VIEWS},
                       "optional": {"after": is_uuid, "folder_id": is_uuid}},
    "command.status": {"required": {"request_id": is_uuid}},
}


def is_write(command: dict) -> bool:
    return COMMANDS[command["op"]].get("write", False)


def is_command(command) -> bool:
    if (not is_object(command) or command.get("v") != 1 or type(command.get("v")) is not int
            or not is_text(command.get("op")) or command["op"] not in COMMANDS or not is_object(command.get("args"))):
        return False
    spec = COMMANDS[command["op"]]
    write = spec.get("write", False)
    top_level = ["v", "op", "request_id", "args"] if write else ["v", "op", "args"]
    if "handle_id" in command:
        if not is_uuid(command["handle_id"]):
            return False
        top_level.append("handle_id")
    if set(command) != set(top_level) or (write and not is_uuid(command.get("request_id"))):
        return False
    args = command["args"]
    if command["op"] == "workspace.list" and "folder_id" in args and args.get("view") != "folders":
        return False
    if command["op"] == "task.list" and "after" in args:
        valid_cursor = is_task_title_cursor if args.get("order") == "title" else is_uuid
        if not valid_cursor(args["after"]):
            return False
    if command["op"] == "document.create":
        structured = args.get("concept") == "RequirementsDocument"
        if structured != ("requirements" in args) or (
                structured and (not has_content(args.get("description")) or "sections" in args)):
            return False
    if command["op"] == "document.update" and "requirement_update" in args and "requirement_updates" in args:
        return False
    required = spec["required"]
    validators = {**required, **spec.get("optional", {})}
    return all(field in args for field in required) and all(
        field in validators and validators[field](value) for field, value in args.items())


def is_reply(reply) -> bool:
    if not is_object(reply) or reply.get("v") != 1 or len(reply) != 3:
        return False
    if reply.get("ok") is True:
        return is_object(reply.get("result"))
    error = reply.get("error")
    return reply.get("ok") is False and is_object(error) and is_text(error.get("code")) and is_text(error.get("message"))
