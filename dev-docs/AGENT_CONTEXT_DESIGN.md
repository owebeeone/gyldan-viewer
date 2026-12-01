# Agent context delivery: design

Status: implemented on 29 November 2026 in `gyld-gyldan-db` and
`gyldan-viewer`, and tried with a live Claude Code 2.1.332 session against the
dabeest catalog. Not yet in a release: the viewer's `sources.lock.json` still
pins a `gyld-gyldan-db` commit without the agent operations.

The user guide is [`docs/agents.md`](../docs/agents.md). The requirements and
the probe this design rests on are in the workspace repository:
`dev-docs/AgentLiveRequirements.md` and `dev-docs/AgentWaitProbeResults.md`.

## Goal

A coding agent works in a Gyld session. While the agent runs, the context its
session's lens shows must reach it whenever a commit changes it, including when
the agent is idle. The agent must reconnect to the right session, and no change
may be lost silently.

## Decisions

- **One server.** The viewer that serves the browser also serves agents. There
  is no separate agent host. The viewer's command worker is already the
  project's single writer, so agents reuse it and never compete with the
  browser for the write lock.
- **The harness waits, not the model.** Waking an idle agent uses Claude Code's
  `asyncRewake` hook convention. A `Stop` hook runs `gyld-agent wait`, which
  blocks until there is something to deliver. Exit code 2 with text on stderr
  wakes the agent with that text as the prompt. The probe showed this needs no
  cooperation from the model and survives long idles, crashes and resume.
- **One outstanding delivery per session.** The database keeps at most one
  unacknowledged delivery for a session. A wait is offered that delivery until
  it is acknowledged or a newer change replaces it.
- **Acknowledge only what the model saw.** A printed delivery is not proof that
  it reached the model. The next wait looks for the delivery's nonce in the
  agent's transcript before it acknowledges anything.
- **Blocking happens in the gateway.** Worker calls stay short. A wait holds a
  thread in the Python gateway, not in the worker.

## Parts

```text
Claude Code ── Stop hook ── gyld-agent wait ──HTTP──┐
                                                    │  token
browser ──────────────────────────HTTP──────────────┤
                                                    ▼
                              gyldan-viewer gateway (Python)
                               │ AgentHub          │ browser API
                               │                   │
                  stream child │      watch child  │
                               ▼                   ▼
                        command node         watch node      (Glade)
                               │                   │
                               ▼                   ▼
                   glade_api.py worker      glade_api.py watch worker
                   (--agents, one writer)   (agent.watch)
                               │                   │
                               └──── Gyldan catalog ┘
```

| Part | Repository | File |
| --- | --- | --- |
| Offers and acknowledgements | `gyld-gyldan-db` | `workflow_session.py` (`offer_context`, `_ack`) |
| Worker operations | `gyld-gyldan-db` | `glade_api.py` (`agent.resolve`, `agent.offer`, `agent.ack`, `agent.watch`) |
| Session lookup | `gyld-gyldan-db` | `lens_session.py` (`find_session`) |
| Change watch | `gyld-gyldan-db` | `glade_agent_watch.py` |
| Waits and routes | `gyldan-viewer` | `src/gyldan_viewer/agents.py`, `gateway.py` |
| Startup and endpoint file | `gyldan-viewer` | `src/gyldan_viewer/cli.py`, `runtime.py` |
| Hook client | `gyldan-viewer` | `src/gyldan_viewer/agent_client.py` (`gyld-agent`) |

## Sessions, lenses and deliveries

A `Session` record names a project, a role, an agent, a lens and a `Handle`
record for the session's private overlay. The overlay is a direct child of the
project handle. Everything the agent protocol writes goes into that overlay as
`SessionMessage` rows:

- `direction="out", kind="context"`: a delivery. `payload` holds
  `{"sequence", "mode", "base_sequence", "payload"}` and `snapshot_json` holds
  the full lens result it was built from.
- `direction="in", kind="ack"`: an acknowledgement. `payload` is the delivered
  sequence.

Sequences count up per session across all message kinds.

The lens runner (`lens_runner.run_lens`) returns:

```json
{"lens_id": "…", "project_id": "…",
 "tasks": {"<id>": {"title": "…", "instructions": "…", "status": "…", …}},
 "records": {"project": {"<id>": {"id": "…", "concept": "Design", "fields": {…}}}},
 "order": [["project", "<id>"]],
 "sources": {"project": [{"handle_id": "…", "change_number": 0}]},
 "coverage": {"partial": false, "limits": []}}
```

`tasks` is always the role's queue. `records` comes from the lens's record
selections, axes, predicates and field selections, read from the project
handle and from any active `LensSource` overlays unless the lens is
`shared_only`. A full delivery's payload is this result. A delta's payload is
`context_delta(acknowledged snapshot, current result)`: changed tasks and
records, plus `removed_tasks` and `removed_records`.

## Offers

`WorkflowRuntime.offer_context(session, reset=False)` never blocks. Under the
runtime's command lock it:

1. Captures the project view and the session overlay at one consistent
   version.
2. Reads the newest acknowledged sequence and its snapshot.
3. Runs the lens. The base is the acknowledged snapshot, or none when `reset`
   is set.
4. Finds the newest outgoing context message after the acknowledgement.
5. Offers that message again (`repeated: true`) if all of these hold:
   - it was built against the current acknowledgement;
   - `reset` is off, or it is a full delivery;
   - its snapshot equals the current lens result.
6. Otherwise, if `reset` is off and the lens result equals the acknowledged
   snapshot, returns `{"status": "current", "acknowledged": N}`.
7. Otherwise writes a new delivery against the acknowledgement and offers it.

An offer is:

```json
{"status": "offer", "session": "…", "sequence": 2, "nonce": "…", "repeated": false,
 "delivery": {"sequence": 2, "mode": "delta", "base_sequence": 1, "payload": {…}}}
```

The nonce is `sha256("gyld-delivery:v1\0{session}\0{sequence}")[:16]`. It
depends only on the session and sequence, so a restarted viewer offers the same
nonce for the same delivery.

Snapshots compare equal when every field but `sources` matches and the source
handles are the same. Change numbers are ignored, so a commit the lens cannot
see does not produce a delivery.

`_ack(session, sequence)` records an acknowledgement for an existing context
message. An older sequence than the newest acknowledgement is accepted and
changes nothing.

## Worker operations

The command worker serves the agent operations only when started with
`--agents`, which the viewer passes when it can write and agents are on. A
read-only worker refuses them. They are not in the browser's command table, and
they take no `handle_id`.

| Operation | Arguments | Result |
| --- | --- | --- |
| `agent.resolve` | `session` (UUID or name), optional `folder` | `{"session": UUID, "name": …}` |
| `agent.offer` | `session`, optional `reset` | An offer, or `{"status": "current"}` |
| `agent.ack` | `session`, `sequence` | `{"acknowledged": N}` |

`agent.resolve` calls `find_session`. A string that parses as a UUID is looked
up as a record first. Otherwise the name must match exactly one `Session` in the
project, or exactly one session filed in `folder`. Failures and ambiguous names
come back as `session_unavailable`.

On the watch node, `agent.watch` takes no arguments. It runs
`glade_agent_watch.watch_agents`, which watches the project handle's version
and the head version of every direct child overlay. It sends
`{"type": "change"}` at startup and after each change, and
`{"type": "heartbeat"}` after 15 quiet seconds.

The watch fires on every commit, including the agent protocol's own writes to
session overlays. That costs one lens run per waiting session and delivers
nothing, because the offer is idempotent.

## Gateway

`AgentHub` in `agents.py` owns the agent side of the gateway.

**Command channel.** One persistent supplier child in `stream` mode, connected
to the command node. Calls go through it one at a time under a lock. Each call
sends `{"id", "command"}` and waits up to 120 seconds for the reply with the
same `id`. On any failure the child is killed and the next call starts a new
one. A `busy` reply is retried every 0.25 seconds.

**Change watch.** A thread runs a supplier child in `watch` mode with one
`agent.watch` request. Each `change` frame increments a generation counter
under a condition variable and wakes every waiter. When the watch child dies,
the hub increments the generation once, in case a commit was missed, and starts
a new child a second later. It starts with the first wait. Without a watch node
(`--no-watch`), waiters poll every 2 seconds instead.

**Waits.** `wait(session, timeout, reset)`:

1. Registers a ticket for the session. A newer wait replaces the older ticket,
   and the older wait returns `{"status": "superseded"}`.
2. Notes the generation, then asks the worker for an offer.
3. Returns the offer if there is one.
4. Otherwise sleeps until the generation changes, the ticket is replaced, the
   hub closes or the timeout passes, then asks again from step 2. The timeout
   returns `{"status": "timeout"}`.

`reset` applies to the first offer of a wait only.

**Routes.** All are `POST` with a JSON body and no query string.

| Route | Body | Result |
| --- | --- | --- |
| `/api/gyld/agent/wait` | `session` (UUID), optional `timeout` (1 to 3300 s, default 600), optional `reset` | An offer, `timeout` or `superseded` |
| `/api/gyld/agent/ack` | `session` (UUID), `sequence` | `{"acknowledged": N}` |
| `/api/gyld/agent/resolve` | `session` (UUID or name), optional `folder` | `{"session", "name"}` |

Replies use `{"v": 1, "ok": true, "result": …}` or the gateway's usual error
shape. `session_unavailable` maps to 409, `invalid_request` to 400 and other
worker failures to 502.

**Access.** The agent routes check, in order:

1. the viewer serves agents, else 404;
2. no `Origin` or `Sec-Fetch-Site` header, else 403, so no web page can call
   them;
3. `Authorization: Bearer <agent token>`, compared with a SHA-256 digest in
   constant time, else 401;
4. `POST` without a query, else 405.

An error reply closes the connection, because the request body may be unread.

The routes are served on the viewer's own address. With `--host` set to an
address other than loopback they are reachable from the network, still behind
the agent token, and the connection is not encrypted.

## Endpoint file

The viewer writes an endpoint file at startup and serves inside its context:

```json
{"v": 1, "url": "http://127.0.0.1:5174", "token": "…", "pid": 1234, "catalog": "E:\\…\\catalog"}
```

- **Path.** `endpoint_directory() / sha256(normcase(resolved catalog))[:20].json`.
  `endpoint_directory()` is `%LOCALAPPDATA%\gyld\agents` on Windows, else
  `$XDG_STATE_HOME/gyld/agents` or `~/.local/state/gyld/agents`.
- **Token.** `secrets.token_urlsafe(32)`, new for every start.
- **Address.** A `0.0.0.0` or `::` listen address is written as the matching
  loopback address.
- **Writing.** The file is written to a temporary name and moved into place.
  On POSIX the folder is `0700` and the file `0600`.
- **Removal.** At exit the file is removed only if its content is still this
  viewer's, so a second viewer that took over the catalog keeps its file.

## Hook client

`gyld-agent` (`agent_client.py`) uses only the standard library, so it runs in
any Python 3.12 environment that has the viewer package.

### Finding the session

1. Explicit `--catalog` or `--endpoint`, and `--session`, win.
2. Otherwise the nearest `.gyld/agent.json` at or above the hook input's `cwd`,
   or the process's working directory, supplies what is missing.
3. A `--session` that is not a UUID, or any `--folder`, is resolved through
   `/api/gyld/agent/resolve` on each run. A UUID without `--folder` is used as
   given.

`gyld-agent bind` resolves the session once and stores its UUID, the catalog
and the name for reference. Renaming the session does not break the binding.

### One run of `wait`

1. Read the hook input from stdin: `transcript_path` and `cwd`.
2. Find the session (above). A missing binding, an unreadable one, or a name
   the viewer cannot resolve is reported once (exit 2), then quiet (exit 0)
   until it changes.
3. Load the session's state file. If a delivery is pending, look for its nonce
   in the transcript:
   - found, or `--no-confirm`: acknowledge it and clear it;
   - not found: count a miss. After two misses ask for the full context
     (`reset`); after four, report the problem once and stop waiting for this
     session.
4. Post a wait with the time left. While the viewer is unreachable, retry every
   5 seconds until `--timeout` runs out.
5. On an offer, save it as pending, render it and exit 2. On `superseded`,
   exit 0. On `timeout`, exit 2 with "No Gyld context change".

A wait the hook times out must never happen, because a harness-killed hook
cannot re-arm. `--timeout` (default 540) should stay well below the hook's
`timeout` (600 in the example).

### Confirming a delivery

`classify(entry, nonce)` names each transcript entry that contains the nonce.
These count as proof that the model saw it: `api_request`, `wake_prompt` (a
user entry from a task notification or with `promptSource: "system"`),
`tool_result`, `hook_context` and `user_text`. These do not: the assistant
quoting it, queue operations, hook records, reattached files and compact
summaries. The classifier is ported from the probe in
`gyld-gyldan-db/probes/agent_wait/`.

### Rendering

The wake text is a short instruction, then a
`<gyld-context session sequence nonce mode [base]>` block holding the payload as
indented JSON. Text longer than 9,000 characters is cut to a preview, and the
whole offer is saved to `state/deliveries/<session>-<sequence>.json` with a
pointer in the text. Claude Code shows up to 10,000 characters of hook output to
the model.

### State

`state/<session>.json` under the endpoint folder holds
`{"pending": {"sequence", "nonce", "attempts"}, "stalled", "refused"}`.
Problems reported once are tracked in `state/selector-<hash>.json` for names
and `state/unbound-<hash>.json` for directories, and removed once the problem
clears.

## Creating a lens and a session

There is no UI or CLI for this yet. The dabeest catalog was set up with Python
along these lines, run with an interpreter that has `gyldan` and with
`gyld-gyldan-db` on `sys.path`:

```python
from gyldan import ObjectHandle, instance_id
from gyldan_shared import Catalog
from glade_api import _storage_handle
from workflow_session import WorkflowRuntime

with Catalog(CATALOG).open(name=DATABASE) as database:
    storage = _storage_handle(database, PROJECT_HANDLE)
    objects = ObjectHandle(storage)
    document = storage.get_concept("Document")
    title = objects.get(document.get_property_definition("title").get_instance_id())
    body = objects.get(document.get_property_definition("body").get_instance_id())
    with objects.transaction():
        lens = objects.get(LENS_ID)  # or objects.create("Lens", title=…, project=…)
        objects.create("LensRecordSelection", lens=lens,
                       record_concept=objects.get(document.get_instance_id()), include_subtypes=True)
        objects.create("LensFieldSelection", lens=lens, field=title)
        objects.create("LensFieldSelection", lens=lens, field=body)
        objects.create("LensOrder", lens=lens, field=title, position=0, descending=False)
        agent = objects.create("Agent", title="Claude")
    session = WorkflowRuntime(database, project_handle=storage).call({
        "op": "start", "name": "Claude UI dev", "project_id": PROJECT_ID, "lens_id": LENS_ID,
        "role_id": ROLE_ID, "agent_id": instance_id(agent)})
```

Start sessions through `WorkflowRuntime`, not `session_cli.py start`. The
runtime creates the session's private overlay and its `Handle` record, which
agent operations require. `session_cli.py start` does not.

## Running from a checkout

Until a release pins the new `gyld-gyldan-db`, the viewer has to run from the
checkouts. The workspace's `.claude/launch.json` entry `gyld-ui-dabeest-agents`
does this with an ignored `.local/dev-viewer/` folder:

- `_bundle/` holds the installed viewer's `bin/`, `web/` and
  `gyldan-api.glade`, with `client/` replaced by the `gyld-gyldan-db` `.py` and
  `.json` files.
- `run_viewer.py` puts `gyldan-viewer/src` first on `sys.path`, points
  `Bundle.installed` at that `_bundle`, and runs the viewer's `main`.
- `gyld_agent.py` runs `gyld-agent` from `gyldan-viewer/src` the same way. The
  hook calls it with the installed viewer's Python.

Rebuild `_bundle/client` after changing `gyld-gyldan-db`.

## Tests

- `gyld-gyldan-db/test_agent_offer.py` covers offers, repeats, replacement,
  reset, stable nonces, the worker operations and their validation, name
  lookup, and the watch, against a real catalog.
- `gyldan-viewer/tests/test_agents.py` covers the routes, access checks, waits,
  supersession, binding and the transcript classifier, against a fake
  supplier.

### Live check, 29 November 2026

The check used Claude Code 2.1.332 on the dabeest catalog, with the session
"Claude UI dev" (Manager role) and the "UI development context" lens (every
document's title and body, sorted by title).

1. After the first turn ended, the hook delivered the full context: 5 tasks and
   5 documents, about 8,100 characters. Claude woke and summarised it.
2. The next wait found the nonce in the transcript and acknowledged delivery 1.
3. A task renamed in the browser produced delivery 2, a delta against 1. The
   idle agent woke and reported the rename.
4. The wait after that acknowledged delivery 2. The viewer logged no errors.

## Limits and next steps

- **Sessions across compact, clear, resume and fork.** A binding maps a
  directory to one session. Following Claude's session id across these events,
  and keeping one live harness per session (R-LIVE-10), is not built.
- **Busy turns.** A delivery arrives only when a turn ends. A `SessionStart`
  hook, and context added after tool calls during a long turn, are next.
- **Credentials.** The agent token opens every session in the project.
  Per-session credentials are not built.
- **Installation.** No installer writes the hook or the binding; both are
  written by hand.
- **Lens and session editing.** These need Python today.
- **Size.** A large context falls back to a file, which the model must choose
  to read.
- **Other harnesses.** Codex, Grok and Antigravity are not supported.
- **Release.** `sources.lock.json` must pin the `gyld-gyldan-db` commit with the
  agent operations before the next viewer release.
