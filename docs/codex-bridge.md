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
