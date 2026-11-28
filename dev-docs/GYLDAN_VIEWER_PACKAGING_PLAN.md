# Gyldan viewer packaging: design and phased plan

Status: proposal, 28 November 2026; implemented for the first alpha on
29 November 2026. The launcher, Python gateway and token access exist. The
wheel is written by `tools/build_wheel.py` rather than maturin. Releases use
Gearu and `.github/workflows/publish.yml`, which builds the frontend once from
pinned public sources and one `py3-none` wheel per platform. Glade is pinned
to its `v0.0.1-alpha.1` tag. The Gyldan supplier reaches Glade through git
dependencies on that tag.

## Goal

A user installs the viewer from PyPI and opens an existing catalog:

```sh
python -m pip install gyldan-viewer
gyldan-viewer --catalog PATH [--host 127.0.0.1] [--port 0]
```

The command starts everything it needs, prints the viewer URL and runs until
interrupted. `--port 0`, the default, lets the operating system choose a free
port. The package appears next to `gyldan` on PyPI and in searches.

## Scope

**Deliverables.**

- A release tag on `glade`, with release notes. Glade is not published as a
  package.
- A new `gyldan-viewer` repository that builds the `gyldan-viewer` PyPI
  package. It was first registered as a `gyldan-wz` member. On 28 November
  2026 it moved to `gyld-gyldan-wz`, because it builds from `gyld-gyldan-db`
  and `gyld-gyldan-ui` and Gyldan must not depend on Gyld. Its wheels include the Glade node
  binary, built from that tag.
- A release workflow for `gyldan-viewer` and a documentation page.

**Repositories that may change.**

- `glade` (a release tag and its notes only).
- The new `gyldan-viewer` member.
- `gyldan` docs, to link the viewer from the product documentation.
- `gyld-gyldan-ui` and `gyld-gyldan-db`, only if decision D1 moves code into
  the viewer. Otherwise they stay sources that the release pins.

**Reference only.** `gyldan` component repositories, the ChopStitch workzone
packages (Gryth, GRIP, Glial) and the existing local launchers.

## Current state (checked 28 November 2026)

**Glade has no releases.**

- `owebeeone/glade` is public with no GitHub releases.
- Its only tags are working tags (`glade/discover-preimpl`,
  `glade/discover-impl-stage1`).
- Every Cargo package is at version `0.0.0` and none is on crates.io.
- `glade-node` depends on about ten internal `contracts/*` crates by path.
- Nothing from Glade is on PyPI.
- On npm, only `@owebeeone/glade-decl` (0.2.0) and `@owebeeone/grip-react`
  (0.3.0) are published. `@owebeeone/glial-runtime` and `@grythjs/desktop` are
  not.

**The viewer runs from workzone checkouts.** It has three parts.

1. **Glade node (Rust).**
   - Source: `glade/node`, binary `glade-node`.
   - Needs Rust 1.91 or newer. It uses tokio and iroh, and `ring` for crypto.
   - Only a debug build exists locally.
2. **Gyldan supplier (Rust).**
   - Source: `gyld-gyldan-db/glade-api`, binary `gyldan-glade-api`.
   - It is marked `publish = false`.
   - It reaches Glade through relative path dependencies
     (`../../../glade-wz/glade/client-rs`, `wire-rs`).
   - Modes: `serve`, `serve-watch`, `call`, `stream` and `watch`.
   - In `serve` mode it runs a Python worker (`glade_api.py`) that opens the
     catalog with `gyldan_shared`.
   - The node loads the app declaration `gyldan-api.glade`.
3. **Viewer.**
   - Source: `gyld-gyldan-ui`.
   - A React frontend served by the Vite dev server.
   - A Node gateway (`server/gateway.mjs`, 875 lines) that starts the
     supplier. It serves `/api/gyld/config`, `command`, `stream`, `selection`,
     `concepts/stream` and `workspace/stream`.
   - The dependencies come from a linked ChopStitch `node_modules` tree.

**The existing launchers are machine-local.**

- zt-dabeest's `serve.mjs`.
- The Mac's `project-server.py` under Application Support.
- Neither is in a repository.
- Each fixes its catalog, project and handle in a file and binds a fixed port
  on `127.0.0.1`.
- `serve.mjs` bypasses Glade entirely and talks to the Python worker over
  stdio.

**The gateway is loopback-only.** `localRequest` in `gateway.mjs` rejects every
API request whose socket address or Host header is not loopback. This holds even
when an access token is configured, so binding another address serves the page
but refuses all data.

## Design

### Packages

```mermaid
flowchart LR
    T[glade release tag] -. built from .-> N
    T -. built from .-> S
    V[gyldan-viewer<br/>platform wheel] --> G[gyldan<br/>platform wheels]
    V -. contains .-> N[glade-node binary]
    V -. contains .-> S[gyldan-glade-api binary]
    V -. contains .-> F[built frontend]
    V -. contains .-> P[Python launcher, gateway and worker]
```

**Glade.** Glade is released as a tag on the public `glade` repository, for
example `v0.0.1a1`, with release notes. A GitHub release on the tag is
optional. Glade is not published to PyPI or crates.io. The viewer's release
build compiles it from the tagged commit.

**`gyldan-viewer`.** One maturin package, using `bindings = "bin"`.

- **Supplier.** Maturin builds `gyldan-glade-api` as the package's binary.
- **Node.** The build script compiles `glade-node` with `cargo build --release`
  from the same `glade` checkout. It copies the executable into the package's
  `data/scripts` folder, which maturin installs next to the supplier.
- **Python modules and data.** The wheel also ships:
  - the launcher (`gyldan_viewer.cli`);
  - the Python gateway;
  - the catalog worker;
  - the built frontend as package data;
  - the `gyldan-api.glade` declaration.
- **Dependencies.** It depends on `gyldan`, pinned to a compatible alpha.
- **Wheels.** Neither binary links Python, so each wheel is tagged
  `py3-none-<platform>`. That gives one wheel per platform, not one per CPython
  version, and each wheel carries both executables.
- **Shared commit.** The node and the supplier always come from the same
  Glade commit, so their wire versions cannot drift apart.

**Trade-offs.**

- `glade-node` cannot be installed on its own.
- Every viewer release recompiles Glade.
- A standalone `glade-node` package can be split out later without changing
  how the sources are pinned.

**Platforms.** Both packages use the platforms `gyldan` already releases (the wheel set is the same, but there is one package
instead of two):

- Windows AMD64;
- macOS 26 Intel and Apple Silicon;
- manylinux 2.34 x86_64 and aarch64.

`PyO3/maturin-action` builds them on GitHub runners, using manylinux containers
for Linux. Publishing uses PyPI Trusted Publishing, as `gyldan` does.

### Source pinning

Releases must not depend on sibling checkouts. `gyldan-viewer`'s
`sources.lock.json` records:

- the `glade` release tag and the commit it points to;
- exact revisions of `gyld-gyldan-db` and `gyld-gyldan-ui`.

They are fetched before the build in the same way as
`gyldan/tools/fetch_sources.py`. A tag can be moved and a commit hash cannot,
so the fetch fails if the tag no longer resolves to the recorded commit.

The supplier's path dependencies on Glade become git dependencies on the tag:

```toml
glade-client = { git = "https://github.com/owebeeone/glade", tag = "v0.0.1a1" }
```

`Cargo.lock` records the resolved commit. This avoids publishing Glade's
internal crates to crates.io. `glade` is public, so fetching it needs no deploy
keys. The private Gyld repositories still need deploy keys, as `gyldan`'s
components do.

### Runtime

`gyldan-viewer --catalog PATH` does the following, in order:

1. **Selects the database.** It reads the catalog's databases, projects and
   handles. With exactly one candidate it proceeds. Otherwise it lists them and
   asks for `--database`, `--project` or `--handle`.
2. **Creates a private run directory.** It goes under the user's state
   directory, holds generated channel and provider keys, and is created with
   owner-only permissions.
3. **Starts the Glade node** on loopback port 0 with `gyldan-api.glade` and the
   provider key, then reads its "listening" line to learn the port.
4. **Starts the supplier** in `serve` mode against that node, with the bundled
   worker and the current Python interpreter.
5. **Starts the HTTP server** on `--host`/`--port`. It serves the built
   frontend and the gateway routes, and prints `http://HOST:PORT/`.
6. **Shuts down** the node, the supplier and the server on SIGINT or SIGTERM,
   or when the console closes on Windows.

### Gateway in Python

The packaged viewer cannot depend on Node or Vite at runtime, so the gateway
moves to Python. It keeps today's HTTP contract:

- the same routes and session header;
- the same desktop selection revisions and stream frames.

The frontend is then unchanged. The existing gateway tests in
`gyld-gyldan-ui/tests` become the conformance suite: the same requests and
expected replies run against both implementations until the Node gateway is
retired.

### Network access

- **Default: loopback, no token.** This is today's behavior.
- **Any other `--host`: a token is required.** The viewer refuses to start
  without one. It generates a token and prints a URL that carries it once, or
  accepts `--token-file`.
- **Loopback check.** Whenever a token is set, the gateway accepts requests from
  any address, but only with a valid bearer token. Without a token, today's
  loopback-only check stays.
- **Transport security.** Plain HTTP with a token is for trusted networks.
  `--tls-cert`/`--tls-key` can follow later, and is not part of this plan.

## Decisions needed

| ID | Decision | Proposal |
| --- | --- | --- |
| D1 | Is `gyldan-viewer` generic or Gyld-specific? Concepts, Handles and Folders work on any catalog. Tasks, Documents, Sessions and the Release checklist need the Gyld ontology and the private Gyld client in `gyld-gyldan-db`. | Generic core with the Gyld panes as an extra (`gyldan-viewer[gyld]`) or a separate plugin package. The name then matches what the base package does. |
| D2 | Is Glade always required, or only for watches, Assistance and remote peers? | Always required, per the owner's direction on 28 November 2026. This document assumes it. A direct-worker mode, as in today's `serve.mjs`, remains possible later. |
| D3 | Package name and Glade distribution | `gyldan-viewer`, unused on PyPI on 28 November 2026. Glade is built from a release tag inside the viewer's release, not published as a package, per the owner's direction on 28 November 2026. |
| D4 | Version scheme | Alpha versions: `gyldan-viewer` `0.0.1aN` and `glade` tags `v0.0.1aN`. `gyldan-viewer` pins a compatible `gyldan` range and one exact Glade tag. |
| D5 | Public source | Decided by the owner on 28 November 2026. The `gyldan-viewer` repository is public. The wheel ships the built frontend from `gyld-gyldan-ui` and the worker modules from `gyld-gyldan-db` under GPL-3.0-only. Both repositories carry that license. `gyld-gyldan-ui` is public; `gyld-gyldan-db` stays private. |
| D6 | Frontend dependencies | `@owebeeone/glial-runtime` and the `@grythjs/*` packages are not on npm. Either publish them, or fetch them as pinned sources for the build. Their sources, `owebeeone/glial-runtime` and `owebeeone/gryth-ui`, are public, so pinned sources need no deploy keys. |

## Phased plan

Each phase is a milestone. Each step has one goal and aims at fewer than 500
changed lines. Steps within a phase are independent unless marked.

### Phase 0: feasibility (no shipped code)

Settles the technical risks before any packaging work.

| Step | Goal | Notes |
| --- | --- | --- |
| 0.1 | Release-build `glade-node` on all five platforms in a throwaway CI workflow. | Confirms Rust 1.91, `ring`, iroh and the Windows toolchain. |
| 0.2 | Release-build `gyldan-glade-api` with git dependencies on a `glade` tag. | Proves the path dependencies can be replaced. |
| 0.3 | Build a local maturin `bindings = "bin"` trial wheel that carries the supplier plus `glade-node` from `data/scripts`, and run both from a clean venv. | Checks that both executables land on PATH on macOS and Windows. |
| 0.4 | Build the frontend outside the ChopStitch workzone from pinned sources. | Answers D6 with evidence. |

### Phase 1: Glade release tag

Depends on 0.1. It is independent of Phases 2 to 4.

| Step | Goal |
| --- | --- |
| 1.1 | Choose the release commit, set the version of `glade-node`, `glade-client` and `glade-wire` to `0.0.1-alpha.1`, and write release notes that cover the wire and declaration versions the node accepts. |
| 1.2 | Create and push the annotated tag `v0.0.1a1`, with a GitHub release if wanted. |

### Phase 2: viewer repository and launcher skeleton

Depends on 0.2. It can run alongside Phase 1 by pinning a `glade` commit until
the tag exists.

| Step | Goal |
| --- | --- |
| 2.1 | Create `gyldan-viewer` with `gwz repo create`, with license, README, `pyproject.toml` (maturin, supplier binary) and `sources.lock.json`. |
| 2.2 | Add a source fetch tool that checks the Glade tag against its commit, and a build script that compiles `glade-node`, places it in `data/scripts` and produces a local wheel. |
| 2.3 | Add the CLI: `--catalog`, `--host`, `--port` with 0 meaning automatic, and database, project and handle selection with clear errors. |
| 2.4 | Add process orchestration: run directory, generated keys, node startup with port discovery, supplier startup, and shutdown on every platform. |

### Phase 3: Python gateway

Depends on 2.3. Its steps can be split between agents by route.

| Step | Goal |
| --- | --- |
| 3.1 | Extract the gateway's HTTP contract from `gateway.mjs` and its tests into a conformance suite that runs against a live server. |
| 3.2 | Implement the config and selection routes and viewer sessions in Python. |
| 3.3 | Implement the command and stream routes over the supplier connection. |
| 3.4 | Implement the concepts and workspace watch streams. |
| 3.5 | Implement token access for non-loopback hosts, as described in "Network access". |

### Phase 4: frontend packaging

Depends on 0.4 and D1. It can run alongside Phase 3.

| Step | Goal |
| --- | --- |
| 4.1 | Add a reproducible production frontend build from pinned sources into the package data. |
| 4.2 | Serve the built files from the Python server, with correct MIME types, caching and an SPA fallback. |
| 4.3 | If D1 chooses a generic core, split the Gyld panes into a separately loadable plugin. |

### Phase 5: release and documentation

Depends on Phases 1 to 4.

| Step | Goal |
| --- | --- |
| 5.1 | Add the release workflow for `gyldan-viewer`: five platforms each building both binaries, a smoke test that starts `glade-node` and opens a fixture catalog and reads tasks through the gateway, and Trusted Publishing. |
| 5.2 | Add a "Viewer" page to the `gyldan` documentation, with installation, the command, network access and the token. |
| 5.3 | Publish `gyldan-viewer` `0.0.1a1`. Replace the machine-local launchers on zt-dabeest and this Mac with the package. |

## Risks

- **Rewriting the gateway** is the largest piece of work. A behavior drift
  would break the frontend in quiet ways. The conformance suite in 3.1 guards
  against it.
- **Windows process handling.** Starting and stopping child processes, and Ctrl+C
  delivery, differ on Windows. Today's restarts needed a desktop-session
  workaround, because SSH sessions could not traverse a `node_modules`
  junction. The packaged viewer has no `node_modules`, but process shutdown
  still needs Windows tests.
- **Version skew** between `gyldan` and the viewer. Pin a compatible range,
  and smoke-test the exact set in 5.1. The node and the supplier come from
  one Glade tag, so they cannot skew against each other.
- **Build time.** Compiling Glade on every platform adds to each viewer
  release. Cache Cargo's output between runs.
- **Catalog upgrades.** Opening a catalog with a newer `gyldan` can rebuild it,
  as 0.0.0a6 does. The viewer should report the installed `gyldan` version at
  startup and point to the upgrade notes.
