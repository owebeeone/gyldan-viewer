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

Building needs Rust 1.91 or newer, Node 22.18 or newer and Python 3.12 or
newer with the `wheel` package. It also needs local checkouts of `glade`,
`gyld-gyldan-db` and `gyld-gyldan-ui`, with the frontend dependencies set up as
described in `gyld-gyldan-ui`.

```sh
python tools/build_wheel.py \
  --source glade=/path/to/glade \
  --source gyld-gyldan-db=/path/to/gyld-gyldan-db \
  --source gyld-gyldan-ui=/path/to/gyld-gyldan-ui
```

The build exports the commits recorded in `sources.lock.json`, so uncommitted
edits in those checkouts are not included. `--working-tree NAME` builds one
source as it stands instead. Such a wheel records that source as unpinned in
`gyldan_viewer/_bundle/BUILD.json` and is for local testing only.

Run the tests with `python -m unittest discover -s tests`.
