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

The viewer listens on `127.0.0.1` and a free port by default. Use `--port` to
choose the port.

`--host` sets another address, such as `0.0.0.0` for every network interface.
On an address other than loopback, the viewer requires an access token. It
prints a new token at startup, or reads one from `--token-file`. Enter the
token in the browser when the viewer asks for it. The connection is not
encrypted, so use it only on a trusted network.

## Other options

| Option | Effect |
| --- | --- |
| `--read-only` | Open the project without write access |
| `--actor NAME` | The name recorded with saved changes (default `gyldan-viewer`) |
| `--no-watch` | Skip live Concepts and workspace updates |
| `--keep-run-directory` | Keep the run's logs and keys after exit, and print where they are |

## How it works

The wheel contains a Glade node, the Gyldan supplier for Glade, the Gyld
worker modules, the built viewer frontend and a Python gateway. At startup the
viewer:

1. Creates a private run directory with new channel and provider keys.
2. Starts one Glade node for commands and one for live updates, each on a free
   loopback port.
3. Starts a supplier for each node. The supplier runs the Gyld worker, which
   opens the catalog with the installed `gyldan` package.
4. Serves the frontend and the gateway's API on the chosen address.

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

Run the tests with `python -m unittest discover -s tests`.

## Release

Releases use [Gearu](https://owebeeone.github.io/gearu/); see `RELEASE.md`.
Publishing the GitHub Release that Gearu creates starts
`.github/workflows/publish.yml`. It builds the frontend once, builds and
smoke-tests a wheel for each platform, and publishes them to PyPI through
Trusted Publishing. A manual run of the workflow builds and tests without
publishing.
