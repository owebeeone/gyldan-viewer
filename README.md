# Gyldan viewer

Open a Gyld project stored in a Gyldan catalog in a web browser.

```sh
python -m pip install gyldan-viewer
gyldan-viewer --catalog PATH
```

The command finds the project in the catalog and starts everything it needs.
It then prints the viewer's address. Press Ctrl+C to stop it. Close any other
program that has the catalog open first, because only one program can write to
a catalog at a time.

## Choose a project

When the catalog holds one Gyld project, the viewer opens it. Otherwise it
lists the projects it found. Choose one with `--database`, `--project` or
`--handle`. `--list` prints the projects without starting the viewer.

## Choose an address

The viewer listens on loopback at `127.0.0.1` and chooses a free port by
default. Use `--port` to pick a port.

## Other options

| Option | Effect |
| --- | --- |
| `--read-only` | Open the project without write access |
| `--actor NAME` | The name recorded with saved changes (default `gyldan-viewer`) |
| `--no-watch` | Skip live Concepts and workspace updates |
| `--no-agents` | Do not serve agent context waits |
| `--keep-run-directory` | Keep the run's logs and keys after exit, and print where they are |

## Serve agents

A viewer that can write also serves coding agents. Each agent works in a Gyld
session, and the viewer sends it the session's lens context whenever a commit
changes it. The viewer's worker is the project's one writer, so agents and the
browser share it.

At startup the viewer writes an endpoint file and prints its path after
`Agents:`. The file holds the address and a new agent token, and is removed
at exit. Its name comes from the catalog path, so `gyld-agent` finds it from
`--catalog`. On Windows it is under `%LOCALAPPDATA%\gyld\agents`, elsewhere
under `$XDG_STATE_HOME/gyld/agents` or `~/.local/state/gyld/agents`.

Bind the agent's working directory to its session once:

```sh
gyld-agent bind --catalog /path/to/catalog --session "Session name" --dir /path/to/checkout
```

`--session` takes the session's UUID or its name. A name must match exactly
one session in the project; add `--folder FOLDER_UUID` to look it up among the
sessions filed in one Gyld folder. `bind` saves the session's UUID and the
catalog in `.gyld/agent.json` in that directory, with a `.gitignore` that keeps
the folder out of commits. Bind each checkout or worktree that an agent works
in, since two agents in one directory would share a session.

`gyld-agent wait` then waits for the session's next delivery. Without
`--session` it uses the binding at or above the `cwd` in the hook input, so
the same hook works in every bound directory. Run it as a Claude Code
`asyncRewake` hook on `Stop`, so the agent wakes when its context changes:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "async": true, "asyncRewake": true,
  "timeout": 600, "command": "gyld-agent wait --timeout 540"}]}]}}
```

`--catalog` and `--session` override the binding, for example
`gyld-agent wait --catalog /path/to/catalog --session SESSION_UUID`.

The wait exits with code 2 and writes the delivery to stderr, which wakes the
agent. It also exits with code 2 when it gives up after `--timeout` seconds, so
the wait re-arms when that turn ends. Keep `--timeout` below the hook timeout,
because a hook that the harness stops cannot re-arm.

Each delivery carries a nonce. The next wait reads the agent's transcript from
the hook input and acknowledges the delivery only if the model saw it. Until
then the viewer offers the same delivery again, and after two misses it sends
the full context. After four misses the wait reports the problem and stops.
`--no-confirm` acknowledges a delivery as soon as it is printed, for use
without a transcript. A newer wait for the same session ends the older one
with exit code 0. A session the viewer cannot serve, a name it cannot find,
and a directory with no binding are each reported once, then the wait stays
quiet. `gyld-agent ack --sequence N` acknowledges a delivery by
hand.

Any program that can read the endpoint file can wait on any session in the
project.

## How it works

The wheel contains the Glade node, a CPython 3.12 stable-ABI supplier
extension, the standalone Glade API client, and the viewer. The launcher
starts a loopback Glade node, opens the catalog in Python, and imports
the supplier extension into that process.
The static site serves the app and a short-lived launch grant. The browser
uses a Glade WebSocket for catalog reads, writes, selection, and live updates.
The first task-history page stays live over a subscription. Active history
subscriptions can share a channel and return results independently.
Use `--no-watch` for ordinary task-history reads and to disable live Concepts
and workspace updates.

Host agents use a separate loopback endpoint that calls the supplier through
Glade. When agent watching is enabled, the launcher starts a separate
Glade watch node for agent context updates.

Stopping the viewer stops every process and deletes the run directory.

## Build

Building needs Rust 1.91 or newer, Node 22.18 or newer with pnpm, and Python
3.12 or newer with the `wheel` package. The sources are the commits recorded in
`sources.lock.json`. `gyld-gyldan-db` is private, so fetching it needs its
deploy key in `GYLD_SOURCE_KEY`, or a local checkout through `--local`.

```sh
python tools/build_frontend.py build/web
python tools/fetch_sources.py build/sources --for wheel \
  --local gyld-gyldan-db=/path/to/gyld-gyldan-db
python tools/build_wheel.py --sources build/sources --web build/web
```

The frontend is the same on every platform. `--local NAME=PATH` exports the
recorded commit from a local checkout, so uncommitted edits are never included.
After changing a pinned frontend source, regenerate the frontend lockfile with
`python tools/build_frontend.py build/web --update-lock`.

The wheel-only build above needs a catalog pin with the embedded supplier
extension. While testing that change locally, use the UI checkout's `npm run build` with
`GYLD_DIRECT_GLADE_WORKSPACE` set to a Glade workspace with browser channel
support. Fetch the wheel sources as above, then build with a compatible
Gyldan catalog checkout.

```sh
python tools/build_wheel.py --sources build/sources --web /path/to/web \
  --catalog-worktree /path/to/gyld-gyldan-db
```

The resulting wheel's `gyldan-viewer` command prints the loopback website.
Open that address in a browser. The page includes a short-lived, one-time
grant that Glial redeems over the direct connection to Glade. Opening the
address again or reloading gets a new grant. The launcher keeps its signing
key private. Agent endpoints, when enabled, use a separate loopback listener.
Publishing this viewer requires browser-channel-capable frontend, Glade
client, and supplier sources in `sources.lock.json`.

To smoke-test an installed wheel in Chrome, pass
`--direct-browser /path/to/gyld-gyldan-ui/scripts/test-direct-website.mjs` and
`--chrome /path/to/chrome` to `tools/smoke.py`. Use a fixture work directory
on a volume that supports Gyldan's directory durability.

Run the tests with `python -m unittest discover -s tests`.

## Release

Releases use [Gearu](https://owebeeone.github.io/gearu/); see `RELEASE.md`.
Publishing the GitHub Release that Gearu creates starts
`.github/workflows/publish.yml`. It builds the frontend once, builds and
smoke-tests a wheel for each platform, and publishes them to PyPI through
Trusted Publishing. A manual run of the workflow builds and tests without
publishing.
