# Coding agents

A running viewer can keep coding agents up to date with a Gyld project. Each
agent works in a Gyld **session**. The session names a **lens**, which decides
what of the project the agent sees. Whenever a commit changes what the lens
shows, the viewer sends the agent a **delivery**, and an idle agent wakes up to
read it.

This works with Claude Code today. Other agent harnesses are not supported yet.

## What you need

- A viewer that can write, started without `--read-only` or `--no-agents`.
- A session for the agent, with a role, an agent record and a lens.
- A working directory for the agent, bound to that session.
- A `Stop` hook in that directory's Claude Code settings.

## Sessions and lenses

A session is a record in the project. It holds:

- a **name**, used to find the session;
- a **role**, which decides which tasks reach the agent;
- an **agent** record, the identity the agent works under;
- a **lens**;
- its own private storage, where its deliveries and acknowledgements are kept.

A lens is a saved query. It always includes the role's task queue: tasks
assigned to the session's role, either with no agent named or with the
session's agent. It can add other records too:

| Part | What it says |
| --- | --- |
| Record selections | Which record types to start from, optionally with their subtypes |
| Axes | Which reference fields to follow from those records, in which direction and how far |
| Predicates | Keep only records whose field exists, is missing, equals a value or references a record |
| Field selections | Which fields to include. With none, every field is included |
| Order | How to sort the records |

Only records that belong to the session's project are included. The viewer
cannot create or edit lenses or sessions yet. Create them with the Gyld
Python API; see [the design notes](../dev-docs/AGENT_CONTEXT_DESIGN.md#creating-a-lens-and-a-session).

## Start the viewer

```sh
gyldan-viewer --catalog PATH
```

At startup the viewer prints an `Agents:` line. It names an endpoint file
holding the viewer's address and an agent token. Agents find the file from the
catalog path. The viewer makes a new token each time it starts and removes the
file when it stops.

## Bind a directory to a session

Run this once for each directory an agent works in:

```sh
gyld-agent bind --catalog PATH --session "Session name" --dir /path/to/checkout
```

`--session` takes the session's name or its UUID. A name must match exactly one
session in the project. If it matches more than one, use the UUID, or add
`--folder FOLDER_UUID` to look the name up only among the sessions filed in
one Gyld folder.

`bind` asks the running viewer for the session, then writes
`.gyld/agent.json` in the directory. The file holds the session's UUID and the
catalog path, so renaming the session later does not break it. `bind` also
writes `.gyld/.gitignore`, which keeps the folder out of commits.

Give each agent its own directory, such as its own checkout or worktree. Two
agents in one directory would share a session.

## Add the hook

Add a `Stop` hook to the directory's `.claude/settings.local.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "async": true, "asyncRewake": true,
  "timeout": 600, "command": "gyld-agent wait --timeout 540"}]}]}}
```

The hook runs each time the agent finishes a turn. It finds the binding at or
above the agent's working directory, so the same hook line works in every
bound directory. `--catalog` and `--session` override the binding.

## What the agent sees

The first delivery holds the whole context. Later deliveries hold only what
changed since the last one the agent saw. A delivery looks like this:

```text
Your Gyld session context changed. This is the full context. Read it and act on
anything it asks of you. Then carry on with whatever you were doing; if you were
not doing anything, end your turn.
<gyld-context session="…" sequence="1" nonce="3de2a659f875466d" mode="full">
{ "tasks": {…}, "records": {"project": {…}}, "order": […], … }
</gyld-context>
```

A delivery longer than 9,000 characters is saved to a file, and the agent is
told to read it from there.

The wait starts when a turn ends. Start the agent with a first message, such as
"Hello", so that its first turn ends and the first delivery arrives.

## How a wait behaves

| Situation | What the agent sees |
| --- | --- |
| The context changed | It wakes with the delivery |
| Nothing changed for `--timeout` seconds | It wakes with "No Gyld context change"; the wait starts again when that turn ends |
| The viewer is not running | The wait retries every 5 seconds, then wakes with the problem when `--timeout` runs out |
| The session cannot be found, or the directory has no binding | It wakes once with the problem, then stays quiet until it is fixed |
| A newer wait started for the same session | The older wait ends quietly |
| A delivery did not reach the model | The same delivery is offered again. After two misses the full context is sent. After four misses the wait reports the problem and stops |

The agent's transcript shows whether a delivery reached it. The next wait
looks for the delivery's nonce in the transcript and acknowledges the delivery
only if it finds it there. `--no-confirm` acknowledges each delivery as soon
as it is printed, for use without a transcript.

Keep `--timeout` below the hook's `timeout`. If Claude Code stops the hook
itself, the wait cannot start again until the agent's next turn.

## Commands

| Command | What it does |
| --- | --- |
| `gyld-agent bind --session NAME\|UUID --dir DIR` | Bind a directory to a session |
| `gyld-agent wait` | Wait for the next delivery (the hook command) |
| `gyld-agent ack --sequence N` | Acknowledge a delivery by hand |

Every command takes `--catalog PATH` or `--endpoint FILE`, `--session`,
`--folder` and `--state-dir`. `wait` also takes `--timeout` (default 540
seconds), `--reset` to ask for the full context, and `--no-confirm`.

## Files

| File | Where | What it holds |
| --- | --- | --- |
| Endpoint file | `%LOCALAPPDATA%\gyld\agents\` on Windows; `$XDG_STATE_HOME/gyld/agents/` or `~/.local/state/gyld/agents/` elsewhere | The viewer's address, agent token, process ID and catalog |
| Wait state | `state/` under the endpoint folder, one file per session | The delivery waiting to be confirmed |
| Saved deliveries | `state/deliveries/` | Deliveries too long to show in full |
| Binding | `.gyld/agent.json` in the agent's directory | The session UUID and the catalog path |

## Security

Only the agent token opens the agent API, and requests from web pages are
refused. Anyone who can read the endpoint file can wait on any session in the
project and read its context. Keep the file in a folder only you can read; on
macOS and Linux the viewer creates it with permissions for you alone.
