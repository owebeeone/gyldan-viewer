"""gyldan-viewer: open a Gyld project in a Gyldan catalog in a web browser."""

from __future__ import annotations

import argparse
import ipaddress
from pathlib import Path
import secrets
import signal
import sys
import threading

from gyldan_viewer import __version__
from gyldan_viewer.agents import Endpoint
from gyldan_viewer.discovery import DiscoveryError, choose_mount, find_mounts
from gyldan_viewer.gateway import Gateway, GatewayConfig, Server
from gyldan_viewer.runtime import Bundle, Runtime, StartupError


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
    parser.add_argument("--host", default="127.0.0.1",
                        help="the address to listen on (default: 127.0.0.1). Any other address requires a token")
    parser.add_argument("--port", type=int, default=0, help="the port to listen on (default: 0, any free port)")
    parser.add_argument("--token-file", type=Path, help="read the browser access token from this file")
    parser.add_argument("--actor", default="gyldan-viewer", help="the actor recorded with saved changes")
    parser.add_argument("--read-only", action="store_true", help="open the project without write access")
    parser.add_argument("--no-watch", action="store_true", help="do not start live Concepts and workspace updates")
    parser.add_argument("--no-agents", action="store_true", help="do not serve agent context waits")
    parser.add_argument("--log-requests", action="store_true", help="print each API request and its duration")
    parser.add_argument("--keep-run-directory", action="store_true", help="keep logs and keys after exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _token(args, parser) -> str | None:
    if args.token_file is not None:
        token = args.token_file.read_text(encoding="utf-8").strip()
        if not token or len(token) > 1024 or any(not "!" <= char <= "~" for char in token):
            parser.error("the token file must hold 1 to 1024 printable ASCII characters without spaces")
        return token
    if _is_loopback(args.host):
        return None
    return secrets.token_urlsafe(32)


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    catalog = args.catalog.expanduser().resolve()
    token = _token(args, parser)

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
            config = GatewayConfig(
                supplier=services.supplier, key_file=services.key_file, command_node=services.command_node,
                watch_node=services.watch_node, label=mount.title,
                roles=[{"id": role.id, "label": role.label} for role in mount.roles],
                web=bundle.web, token=token, agent_token=secrets.token_urlsafe(32) if serve_agents else None,
            )
            gateway = Gateway(config, args.log_requests)
            try:
                server = Server((args.host, args.port), gateway)
            except OSError as error:
                gateway.close()
                print(f"gyldan-viewer: cannot listen on {args.host}:{args.port}: {error}", file=sys.stderr)
                return 1
            host, port = server.server_address[:2]
            shown = f"[{host}]" if ":" in host else host
            print(f"Gyldan viewer listening at http://{shown}:{port}/", flush=True)
            local = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
            local = f"[{local}]" if ":" in local else local
            endpoint = Endpoint(catalog, f"http://{local}:{port}", config.agent_token) if serve_agents else None
            if token is not None and args.token_file is None:
                print(f"Access token: {token}", flush=True)
            if token is not None:
                print("This connection is not encrypted. Use it only on a trusted network.", flush=True)
            if args.keep_run_directory:
                print(f"Logs and keys: {runtime.directory}", flush=True)
            print("Press Ctrl+C to stop.", flush=True)
            try:
                if endpoint is None:
                    _serve(server)
                else:
                    with endpoint:
                        print(f"Agents: {endpoint.path}", flush=True)
                        _serve(server)
            finally:
                gateway.close()
    except StartupError as error:
        print(f"gyldan-viewer: {error}", file=sys.stderr)
        if runtime.directory is not None:
            print(f"Logs: {runtime.directory / 'logs'}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


def _serve(server: Server):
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
