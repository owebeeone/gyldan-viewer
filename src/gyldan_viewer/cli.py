"""gyldan-viewer: open a Gyld project in a Gyldan catalog in a web browser."""

from __future__ import annotations

import argparse
from pathlib import Path
import secrets
import signal
import sys
import threading

from gyldan_viewer import __version__
from gyldan_viewer.agent_server import AgentServer
from gyldan_viewer.agents import AgentHub, Endpoint
from gyldan_viewer.discovery import DiscoveryError, choose_mount, find_mounts
from gyldan_viewer.runtime import Bundle, COMMAND_SHARE, Runtime, StartupError, WATCH_SHARE
from gyldan_viewer.static_site import StaticViewerServer


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gyldan-viewer",
        description="Open a Gyld project stored in a Gyldan catalog in a web browser.",
    )
    parser.add_argument("--catalog", type=Path, required=True, help="the catalog directory")
    parser.add_argument("--database", help="the database name, when the catalog holds more than one")
    parser.add_argument("--project", help="the project UUID, when the database holds more than one")
    parser.add_argument("--handle", help="the handle UUID to serve the project from")
    parser.add_argument("--list", action="store_true", help="list the catalog's projects and exit")
    parser.add_argument("--port", type=int, default=0, help="the port to listen on (default: 0, any free port)")
    parser.add_argument("--actor", default="gyldan-viewer", help="the actor recorded with saved changes")
    parser.add_argument("--read-only", action="store_true", help="open the project without write access")
    parser.add_argument("--no-watch", action="store_true",
                        help="use ordinary reads for task history and disable live Concepts and workspace updates")
    parser.add_argument("--no-agents", action="store_true", help="do not serve agent context waits")
    parser.add_argument("--log-requests", action="store_true", help="log local agent API requests")
    parser.add_argument("--keep-run-directory", action="store_true", help="keep logs and keys after exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    catalog = args.catalog.expanduser().resolve()
    try:
        mounts = find_mounts(catalog, args.database)
        if args.list:
            for mount in mounts:
                print(mount.describe())
            return 0
        mount = choose_mount(mounts, args.project, args.handle)
        bundle = Bundle.installed()
    except (DiscoveryError, StartupError) as error:
        print(f"gyldan-viewer: {error}", file=sys.stderr)
        return 1

    print(f"Opening {mount.title!r} from {catalog}", flush=True)
    serve_agents = not args.read_only and not args.no_agents
    runtime = Runtime(bundle, catalog, mount, actor=args.actor, read_only=args.read_only,
                      watch=not args.no_watch, agents=serve_agents, keep_run_directory=args.keep_run_directory)
    try:
        with runtime as services:
            if args.keep_run_directory:
                print(f"Logs and keys: {runtime.directory}", flush=True)
            _serve_viewer(args, catalog, bundle, services, serve_agents)
    except StartupError as error:
        print(f"gyldan-viewer: {error}", file=sys.stderr)
        if runtime.directory is not None:
            print(f"Logs: {runtime.directory / 'logs'}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"gyldan-viewer: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def _serve_viewer(args, catalog, bundle, services, serve_agents):
    with StaticViewerServer(bundle.web, services.command_node, args.port,
                            launch_key=services.viewer_launch_key_file.read_bytes()) as site:
        host, port = site.server_address
        print(f"Gyldan viewer listening at http://{host}:{port}/", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
        if not serve_agents:
            _serve(site)
            return
        token = secrets.token_urlsafe(32)
        hub = AgentHub(services.supplier, services.key_file, COMMAND_SHARE, services.command_node,
                       WATCH_SHARE, services.watch_node)
        try:
            with AgentServer(hub, token, log_requests=args.log_requests) as agent_server:
                authority = f"http://127.0.0.1:{agent_server.server_address[1]}"
                with Endpoint(catalog, authority, token) as endpoint:
                    thread = threading.Thread(target=agent_server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        print(f"Agents: {endpoint.path}", flush=True)
                        _serve(site)
                    finally:
                        agent_server.shutdown()
                        thread.join()
        finally:
            hub.close()


def _serve(server: StaticViewerServer):
    stopping = threading.Event()

    def stop(*_):
        if not stopping.is_set():
            stopping.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    # SIGBREAK is Windows' Ctrl+Break and console close; by default it ends the
    # process before the run directory and child processes are cleaned up.
    names = ("SIGTERM", "SIGBREAK")
    previous = {name: signal.signal(getattr(signal, name), stop) for name in names if hasattr(signal, name)}
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        for name, handler in previous.items():
            signal.signal(getattr(signal, name), handler)
        server.server_close()
