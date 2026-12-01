"""gyld-agent: wait for a Gyld session's context from a running gyldan-viewer.

Run ``gyld-agent wait`` as a Claude Code ``asyncRewake`` hook on Stop. It
reads the hook input on stdin, checks whether the previous delivery reached
the model, acknowledges it if it did, and waits for the next one. A delivery
or a give-up is written to stderr with exit code 2, which wakes the agent and
re-arms the wait at the end of that turn. Exit code 0 means stay quiet: a
newer wait took over, or a lasting problem was already reported once.

``--session`` takes a session UUID or a session name. Without it, the command
uses the binding that ``gyld-agent bind`` saved in ``.gyld/agent.json`` in the
agent's working directory or the nearest directory above it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

from gyldan_viewer.agents import MAX_WAIT, endpoint_directory, endpoint_path

WAKE = 2
QUIET = 0
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
# Claude Code shows a hook's model-facing text in full up to 10,000 characters.
TEXT_LIMIT = 9000
RESET_AFTER = 2
GIVE_UP_AFTER = 4
RETRY = 5.0
# Transcript entries that prove a delivery was put in front of the model.
MODEL_VISIBLE = {"api_request", "wake_prompt", "tool_result", "hook_context", "user_text"}
CARRY_ON = ("Then carry on with whatever you were doing; if you were not doing anything, end your turn.")


class Unavailable(Exception):
    """The viewer is not reachable now; try again until the deadline."""


class Refused(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


# Transcript confirmation -----------------------------------------------------------


def classify(entry: dict, nonce: str) -> str:
    """Name a transcript entry that holds a nonce by what it proves."""
    kind = entry.get("type")
    message = entry.get("message") if isinstance(entry.get("message"), dict) else {}
    if kind == "assistant" or message.get("role") == "assistant":
        return "assistant_echo"
    if kind == "api-request-blob":
        return "api_request"
    if kind == "queue-operation":
        return "queued"
    if kind == "attachment":
        inner = str((entry.get("attachment") or {}).get("type"))
        if inner == "hook_additional_context":
            return "hook_context"
        return "reattached_file" if inner == "file" else "hook_record"
    if entry.get("isCompactSummary"):
        return "compact_summary"
    if kind == "user":
        if (entry.get("origin") or {}).get("kind") == "task-notification" or entry.get("promptSource") == "system":
            return "wake_prompt"
        content = message.get("content")
        if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result" and nonce in json.dumps(block)
                for block in content):
            return "tool_result"
        return "user_text"
    return f"other:{kind}"


def delivered(transcript: str, nonce: str) -> bool:
    """True when a model-visible transcript entry carries the nonce."""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as file:
            for line in file:
                if nonce not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and classify(entry, nonce) in MODEL_VISIBLE:
                    return True
    except OSError:
        pass
    return False


# State -------------------------------------------------------------------------------


class State:
    """What this agent was last offered, kept per Gyld session."""

    def __init__(self, directory: Path, session: str):
        self.path = directory / f"{session}.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(self.data), encoding="utf-8")
        os.replace(temporary, self.path)


# Viewer calls ----------------------------------------------------------------------------


def _endpoint(args) -> dict:
    path = args.endpoint or endpoint_path(args.catalog)
    try:
        endpoint = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Unavailable(f"no gyldan-viewer is serving agents for this catalog ({path} is missing)") from None
    except (OSError, ValueError) as error:
        raise Unavailable(f"cannot read {path}: {error}") from None
    if not isinstance(endpoint, dict) or not isinstance(endpoint.get("url"), str) \
            or not isinstance(endpoint.get("token"), str):
        raise Unavailable(f"{path} is not a gyldan-viewer endpoint file")
    return endpoint


def _post(args, route: str, body: dict, timeout: float) -> dict:
    endpoint = _endpoint(args)
    request = urllib.request.Request(
        endpoint["url"].rstrip("/") + route, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {endpoint['token']}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            reply = json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            reply = json.loads(error.read())
        except ValueError:
            reply = {}
        failure = reply.get("error") if isinstance(reply, dict) else None
        if not isinstance(failure, dict):
            raise Unavailable(f"the viewer answered HTTP {error.code}") from None
        if error.code >= 500 or failure.get("code") in ("busy", "unavailable"):
            raise Unavailable(str(failure.get("message") or failure.get("code"))) from None
        raise Refused(error.code, str(failure.get("code")), str(failure.get("message", ""))) from None
    except (OSError, ValueError) as error:
        raise Unavailable(f"cannot reach the viewer at {endpoint['url']}: {error}") from None
    if not isinstance(reply, dict) or reply.get("ok") is not True or not isinstance(reply.get("result"), dict):
        raise Unavailable("the viewer sent an unexpected reply")
    return reply["result"]


# Sessions and bindings ----------------------------------------------------------------

BINDING = Path(".gyld") / "agent.json"


def find_binding(start: Path) -> Path | None:
    """The nearest ``.gyld/agent.json`` at or above a directory."""
    start = Path(start).resolve()
    for directory in (start, *start.parents):
        if (directory / BINDING).is_file():
            return directory / BINDING
    return None


def read_binding(path: Path) -> dict:
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Refused(0, "bad_binding", f"cannot read {path}: {error}") from None
    if (not isinstance(binding, dict) or not isinstance(binding.get("session"), str)
            or not UUID.match(binding["session"]) or not isinstance(binding.get("catalog"), str)):
        raise Refused(0, "bad_binding", f"{path} is not a gyld-agent binding. Run gyld-agent bind again.")
    return binding


def write_binding(directory: Path, catalog: Path, session: str, name) -> Path:
    path = Path(directory).resolve() / BINDING
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Agent bindings are personal; never commit them.\n*\n", encoding="utf-8")
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"v": 1, "catalog": str(Path(catalog).resolve()), "session": session,
                                     "name": name}, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def apply_binding(args, cwd) -> str | None:
    """Fill the catalog and session from the working directory's binding when not given.

    Returns the binding's path, or None when the arguments did not need one.
    """
    if args.session is not None and (args.catalog is not None or args.endpoint is not None):
        return None
    where = Path(cwd) if cwd else Path.cwd()
    path = find_binding(where)
    if path is None:
        raise Refused(0, "unbound", f"no --session was given and no {BINDING.as_posix()} was found at or above "
                                    f"{where}. Run gyld-agent bind in the agent's working directory")
    binding = read_binding(path)
    if args.catalog is None and args.endpoint is None:
        args.catalog = Path(binding["catalog"])
    if args.session is None:
        args.session = binding["session"].lower()
    return str(path)


def resolve(args, timeout: float = 60) -> dict:
    """The session's UUID and name, looked up by the viewer when ``--session`` is a name."""
    if UUID.match(args.session) and args.folder is None:
        return {"session": args.session.lower(), "name": None}
    body = {"session": args.session, **({} if args.folder is None else {"folder": args.folder})}
    return _post(args, "/api/gyld/agent/resolve", body, timeout)


def _ack(args, session: str, sequence: int) -> dict:
    return _post(args, "/api/gyld/agent/ack", {"session": session, "sequence": sequence}, 60)


# Output --------------------------------------------------------------------------------


def _render(offer: dict, state_directory: Path) -> str:
    delivery = offer["delivery"]
    head = (f'<gyld-context session="{offer["session"]}" sequence="{offer["sequence"]}" '
            f'nonce="{offer["nonce"]}" mode="{delivery["mode"]}"')
    if delivery.get("base_sequence"):
        head += f' base="{delivery["base_sequence"]}"'
    body = json.dumps(delivery["payload"], ensure_ascii=False, indent=1, sort_keys=True)
    intro = ("Your Gyld session context changed. "
             + ("This is the full context." if delivery["mode"] == "full"
                else f"This delta applies to delivery {delivery.get('base_sequence')}.")
             + " Read it and act on anything it asks of you. " + CARRY_ON)
    text = f"{intro}\n{head}>\n{body}\n</gyld-context>"
    if len(text) <= TEXT_LIMIT:
        return text
    saved = state_directory / "deliveries" / f"{offer['session']}-{offer['sequence']}.json"
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps(offer, ensure_ascii=False, indent=1), encoding="utf-8")
    preview = body[:TEXT_LIMIT - 1200]
    return (f"{intro}\nThe delivery is too long to show here. Read the whole of it from {saved} before you act.\n"
            f"{head} truncated=\"true\">\n{preview}\n...\n</gyld-context>")


def _wake(text: str) -> int:
    sys.stderr.write(text.rstrip() + "\n")
    sys.stderr.flush()
    return WAKE


# Commands ------------------------------------------------------------------------------


def _hook_input() -> dict:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _report_once(args, key: str, code: str, text: str) -> int:
    """Wake with a lasting problem the first time only; stay quiet while it lasts."""
    state = State(args.state_dir, key)
    reported = state.data.get("refused")
    state.data["refused"] = code
    state.save()
    return QUIET if reported == code else _wake(text + " It will stay quiet until this is fixed. " + CARRY_ON)


def _selector_key(args) -> str:
    where = str(args.endpoint or Path(args.catalog).resolve())
    digest = hashlib.sha256(f"{where}\0{args.folder}\0{args.session}".encode("utf-8")).hexdigest()[:20]
    return f"selector-{digest}"


def wait(args) -> int:
    started = time.monotonic()
    deadline = started + args.timeout
    hook = _hook_input()
    transcript = hook.get("transcript_path") if isinstance(hook.get("transcript_path"), str) else None
    cwd = hook.get("cwd") if isinstance(hook.get("cwd"), str) else None
    unbound = "unbound-" + hashlib.sha256(str(cwd or Path.cwd()).encode("utf-8")).hexdigest()[:20]
    try:
        apply_binding(args, cwd)
    except Refused as error:
        return _report_once(args, unbound, error.code, f"gyld-agent cannot wait: {error}.")
    State(args.state_dir, unbound).path.unlink(missing_ok=True)
    while True:
        try:
            found = resolve(args, max(1.0, min(60.0, deadline - time.monotonic())))
            break
        except Unavailable as error:
            if deadline - time.monotonic() < RETRY + 1:
                return _wake(f"gyld-agent could not reach Gyld for {round(time.monotonic() - started)} seconds: "
                             f"{error}. The wait re-arms when this turn ends. " + CARRY_ON)
            time.sleep(RETRY)
        except Refused as error:
            return _report_once(args, _selector_key(args), error.code,
                                f"gyld-agent cannot find Gyld session {args.session!r}: {error} ({error.code}).")
    State(args.state_dir, _selector_key(args)).path.unlink(missing_ok=True)
    args.session = found["session"]
    state = State(args.state_dir, args.session)
    pending = state.data.get("pending")
    reset = args.reset

    if isinstance(pending, dict) and isinstance(pending.get("sequence"), int):
        seen = args.no_confirm or (transcript is not None and delivered(transcript, str(pending.get("nonce"))))
        if seen:
            try:
                _ack(args, args.session, pending["sequence"])
                state.data.pop("pending", None)
            except Unavailable:
                pass  # The offer stays outstanding; it is confirmed and acknowledged next time.
            except Refused:
                state.data.pop("pending", None)
        else:
            pending["attempts"] = int(pending.get("attempts", 1)) + 1
            if pending["attempts"] > GIVE_UP_AFTER:
                state.data.pop("pending", None)
                state.data["stalled"] = pending["sequence"]
                state.save()
                return _wake(f"Gyld delivery {pending['sequence']} did not reach you after "
                             f"{GIVE_UP_AFTER} tries, so gyld-agent stopped waiting for this session. "
                             "Tell the user. " + CARRY_ON)
            reset = reset or pending["attempts"] > RESET_AFTER
        state.save()
    elif state.data.get("stalled") is not None:
        return QUIET

    problem = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 1:
            break
        try:
            result = _post(args, "/api/gyld/agent/wait",
                           {"session": args.session, "timeout": min(remaining, MAX_WAIT), "reset": reset},
                           remaining + 30)
        except Unavailable as error:
            problem = str(error)
            time.sleep(min(RETRY, max(0.0, deadline - time.monotonic())))
            continue
        except Refused as error:
            reported = state.data.get("refused")
            state.data["refused"] = error.code
            state.save()
            if reported == error.code:
                return QUIET
            return _wake(f"gyld-agent cannot wait on Gyld session {args.session}: {error} ({error.code}). "
                         "It will stay quiet until this is fixed. " + CARRY_ON)
        state.data.pop("refused", None)
        status = result.get("status")
        if status == "superseded":
            return QUIET
        if status == "offer":
            if args.no_confirm:
                text = _render(result, args.state_dir)
                state.data["pending"] = {"sequence": result["sequence"], "nonce": result["nonce"], "attempts": 1}
                state.save()
                code = _wake(text)
                try:
                    _ack(args, args.session, result["sequence"])
                    state.data.pop("pending", None)
                    state.save()
                except (Unavailable, Refused):
                    pass
                return code
            previous = state.data.get("pending") or {}
            attempts = previous.get("attempts", 0) if previous.get("sequence") == result["sequence"] else 0
            state.data["pending"] = {"sequence": result["sequence"], "nonce": result["nonce"],
                                     "attempts": max(1, attempts)}
            state.save()
            return _wake(_render(result, args.state_dir))
        if status != "timeout":
            problem = f"the viewer sent an unknown wait status {status!r}"
        break
    if problem is not None:
        return _wake(f"gyld-agent could not reach Gyld for {round(time.monotonic() - started)} seconds: "
                     f"{problem}. The wait re-arms when this turn ends. " + CARRY_ON)
    return _wake("No Gyld context change. The wait re-arms when this turn ends. " + CARRY_ON)


def ack(args) -> int:
    try:
        apply_binding(args, None)
        args.session = resolve(args)["session"]
        _ack(args, args.session, args.sequence)
    except (Unavailable, Refused) as error:
        print(f"gyld-agent: {error}", file=sys.stderr)
        return 1
    state = State(args.state_dir, args.session)
    if (state.data.get("pending") or {}).get("sequence") == args.sequence:
        state.data.pop("pending", None)
        state.save()
    return 0


def bind(args) -> int:
    """Save which session and catalog an agent working in a directory belongs to."""
    try:
        found = resolve(args)
        catalog = args.catalog or Path(_endpoint(args)["catalog"])
    except (Unavailable, Refused, KeyError, TypeError) as error:
        print(f"gyld-agent: {error}", file=sys.stderr)
        return 1
    path = write_binding(args.dir, catalog, found["session"], found.get("name"))
    label = f"{found['name']} ({found['session']})" if found.get("name") else found["session"]
    print(f"Bound {Path(args.dir).resolve()} to Gyld session {label}.\nSaved {path}")
    return 0


def _session(value: str) -> str:
    if not value.strip() or len(value) > 1024:
        raise argparse.ArgumentTypeError("must be a session UUID or name")
    return value.lower() if UUID.match(value) else value


def _folder(value: str) -> str:
    if not UUID.match(value):
        raise argparse.ArgumentTypeError("must be a Gyld folder UUID")
    return value.lower()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gyld-agent", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    def common(command, required=False, state=True):
        command.add_argument("--catalog", type=Path, help="the catalog the viewer serves")
        command.add_argument("--endpoint", type=Path, help="the viewer's endpoint file, instead of --catalog")
        command.add_argument("--session", type=_session, required=required,
                             help="the Gyld session UUID or name" + (
                                 "" if required else "; by default the working directory's binding"))
        command.add_argument("--folder", type=_folder,
                             help="look the session name up in this Gyld folder instead of the whole project")
        if state:
            command.add_argument("--state-dir", type=Path, default=endpoint_directory() / "state",
                                 help="where to keep what was last offered")

    binding = commands.add_parser("bind", help="make a session the default for agents working in a directory")
    common(binding, required=True)
    binding.add_argument("--dir", type=Path, default=Path("."),
                         help="the agent's working directory (default: the current directory)")

    waiting = commands.add_parser("wait", help="wait for the session's next context delivery")
    common(waiting)
    waiting.add_argument("--timeout", type=float, default=540,
                         help="give up after this many seconds; keep it below the hook timeout (default 540)")
    waiting.add_argument("--reset", action="store_true", help="ask for the full context")
    waiting.add_argument("--no-confirm", action="store_true",
                         help="acknowledge a delivery once printed, without reading a transcript")
    acknowledging = commands.add_parser("ack", help="acknowledge a delivery by its sequence")
    common(acknowledging)
    acknowledging.add_argument("--sequence", type=int, required=True)
    codex = commands.add_parser("codex", help="deliver session changes to a Codex App Server thread")
    common(codex, state=False)
    codex.add_argument("--cwd", type=Path, default=Path.cwd(), help="the Codex working directory and binding lookup")
    codex.add_argument("--thread", help="resume this dedicated Codex thread")
    codex.add_argument("--codex-bin", default="codex", help="the Codex CLI executable")
    codex.add_argument("--model", help="override the default Codex model")
    codex.add_argument("--turn-timeout", type=int, default=180, help="maximum seconds to wait for a Codex confirmation")
    codex.add_argument("--work", action="store_true", help="enable task execution for this session")
    codex.add_argument("--task", type=_folder, help="execute just this task UUID, then exit; requires --work")
    codex.add_argument("--task-note", help="have Codex save this exact follow-up note on a task the session completed")
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.catalog is not None and args.endpoint is not None:
        parser.error("choose --catalog or --endpoint, not both")
    if args.command == "bind":
        if args.catalog is None and args.endpoint is None:
            parser.error("bind needs --catalog or --endpoint")
        return bind(args)
    if args.command == "wait":
        if not 1 <= args.timeout <= MAX_WAIT + 300:
            parser.error(f"--timeout must be 1 to {MAX_WAIT + 300} seconds")
        return wait(args)
    if args.command == "codex":
        if args.turn_timeout < 1:
            parser.error("--turn-timeout must be positive")
        if args.task and not args.work:
            parser.error("--task requires --work")
        if args.task_note is not None and (not args.work or not args.task or not args.task_note.strip() or len(args.task_note) > 1000):
            parser.error("--task-note requires --work and --task, and must contain 1 to 1000 characters")
        from gyldan_viewer.codex_bridge import run
        return run(args)
    return ack(args)


if __name__ == "__main__":
    raise SystemExit(main())
