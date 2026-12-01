# Listen to a Gyld session with Codex

Start a writable viewer with agent delivery enabled. Install the Codex CLI, sign
in, and give the bridge a dedicated Gyld session with the role and lens you want
Codex to see. Run one listener per Gyld session.

```sh
gyld-agent bind --catalog PATH --session "SESSION" --dir PATH_TO_CHECKOUT
gyld-agent codex --cwd PATH_TO_CHECKOUT
```

The bridge starts a local Codex App Server and prints the thread ID. Use
`--model MODEL` to select a model available to your Codex account. Use
`--thread THREAD_ID` to resume the bridge's thread when restarting it.

Each attachment receives a full snapshot. The bridge then waits for committed
changes that affect the lens. Each delivery starts a turn in the same thread.
Codex summarizes it and returns its sequence and nonce. The bridge acknowledges
the delivery after the matching turn completes and returns both values. The
`acknowledged` event records that the viewer accepted the acknowledgement.

The bridge starts read-only Codex turns. If Codex fails to confirm a delivery,
the bridge exits so you can address the error. Restarting asks the viewer for the
current full context. Press Ctrl+C to stop listening.

## Execute tasks

Enable task tools for the working session when starting the viewer. Use the
session UUID printed by `gyld-agent bind`.

```sh
gyldan-viewer --catalog PATH --agent-work-session SESSION_UUID
gyld-agent codex --cwd PATH_TO_CHECKOUT --work --task TASK_UUID
```

With `--task`, the worker processes one selected task and exits after its
completion receipt. With `--work` alone it watches its role queue. Use a new
Codex thread when first enabling work. Resume a thread created in work mode
with `--thread THREAD_ID`. Work uses Codex App Server's experimental dynamic
tools and its workspace-write sandbox.

Agents can read the queue, claim work, add history notes, publish outputs,
complete tasks, and release tasks to the queue. Directors and managers can
also create, reassign, and retire tasks. Review-required tasks continue through
Gyld's review workflow. Each work turn can update its selected task, and Gyld
checks the task revision and ownership on every work write.

The final note and completion event commit together. Replayed tool requests
return the original receipt. The task's **History** shows the agent's note,
and the **Session Inspector** shows the completion receipt. Use `--task-note`
with `--work --task` to have Codex add exact follow-up text to a task that its
session already completed.
