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
| `--database-mcp` | Serve the opened database through a local MCP endpoint |
| `--keep-run-directory` | Keep the run's logs and keys after exit, and print where they are |

## Database MCP

Start the embedded viewer with database tools enabled.

```sh
gyldan-viewer --catalog PATH --database-mcp
```

Use the printed MCP address in a local Streamable HTTP client. The separate
credential file printed at startup contains `url` and `token`. Use that token
as the HTTP bearer credential. The launcher creates a fresh endpoint for each
run and removes the credential file on shutdown.

The MCP tools and browser use the same open database. Database tools work at
the Gyldan record level and can reach handles outside the viewer's mounted
project. Use `--read-only` to allow inspection and queries while refusing
transactions. Direct transactions use native schema validation. Use the viewer's
workflow controls when an edit needs application-level bookkeeping.

| Tool | Arguments and result |
| --- | --- |
| `list_handles` | List native handles, their parent IDs and versions, and the mounted handle ID. |
| `describe_schema` | Read effective concepts and fields on a `handle_id`. Pass `concept` for one concept. |
| `query_records` | Read records of a `concept` on a `handle_id`. Optional `where` filters, `fields`, `order`, `after`, and `limit` control the result. Continue with the returned `next_after`. |
| `get_record` | Read a `record_id` and its revision on a `handle_id`. |
| `transact` | Submit an atomic `operations` array on one `handle_id`. A `create` has a `concept` and `fields`. An `update` has a `record_id`, `fields`, and `expected_revision` from a read. Returns IDs and revisions after commit. |

Reference values use `{"$ref":"RECORD_ID"}`. Exact large integers use
`{"$bigint":"INTEGER"}`. Re-read a record after a revision conflict to decide
whether the intended update still applies. After a lost or ambiguous commit
response, inspect the database before submitting the transaction again.

## Serve agents

A viewer that can write also serves coding agents. Each agent works in a Gyld
session, and the viewer sends it the session's lens context whenever a commit
changes it. An idle Claude Code agent wakes up to read the change.

```sh
gyld-agent bind --catalog PATH --session "Session name" --dir /path/to/checkout
```

Then add a `Stop` hook to that directory's `.claude/settings.local.json`:

```json
{"hooks": {"Stop": [{"hooks": [{"type": "command", "async": true, "asyncRewake": true,
  "timeout": 600, "command": "gyld-agent wait --timeout 540"}]}]}}
```

See [docs/agents.md](docs/agents.md) for sessions, lenses, what the agent
receives and how waits behave, and
[dev-docs/AGENT_CONTEXT_DESIGN.md](dev-docs/AGENT_CONTEXT_DESIGN.md) for the
design.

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
