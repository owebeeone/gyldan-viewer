"""gyldan-viewer: open a Gyld project in a Gyldan catalog in a web browser."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading

from gyldan_viewer import __version__
from gyldan_viewer.agent_server import AgentServer
from gyldan_viewer.agents import AgentHub, Endpoint, UUID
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
    parser.add_argument("--database-mcp", action="store_true", help="serve the embedded catalog over local MCP")
    parser.add_argument("--agent-work-session", action="append", default=[], metavar="SESSION_UUID",
                        help="enable task tools for this agent session; repeat for multiple sessions")
    parser.add_argument("--log-requests", action="store_true", help="log local agent API requests")
    parser.add_argument("--keep-run-directory", action="store_true", help="keep logs and keys after exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv=None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.agent_work_session and (args.read_only or args.no_agents or not all(UUID.fullmatch(value) for value in args.agent_work_session)):
        parser.error("--agent-work-session requires session UUIDs and writable agent service")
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
                      watch=not args.no_watch, agents=serve_agents, keep_run_directory=args.keep_run_directory,
                      database_mcp=args.database_mcp)
    try:
        with runtime as services:
            if args.keep_run_directory:
                print(f"Logs and keys: {runtime.directory}", flush=True)
            _serve_viewer(args, catalog, bundle, services, serve_agents, runtime_directory=runtime.directory)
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


def _restrict_database_mcp_directory(path: Path):
    if sys.platform != "win32":
        path.chmod(0o700)
        return
    try:
        system = Path(os.environ["SystemRoot"]) / "System32"
        quiet = {"timeout": 5, "stderr": subprocess.DEVNULL, "creationflags": subprocess.CREATE_NO_WINDOW}
        user = subprocess.check_output([system / "whoami.exe", "/user", "/fo", "csv", "/nh"], **quiet)
        sid = re.search(rb'"(S-[0-9]+(?:-[0-9]+)+)"', user)
        if sid is None:
            raise ValueError("Current user SID was unavailable")
        permissions = f"*{sid[1].decode('ascii')}:(OI)(CI)F"
        # Python can add explicit ACL entries to a new private directory.
        # Clear them while it is still empty, then install the user-only ACL.
        subprocess.run([system / "icacls.exe", path, "/reset"], check=True, stdout=subprocess.DEVNULL, **quiet)
        subprocess.run([system / "icacls.exe", path, "/inheritance:r", "/grant:r", permissions],
                       check=True, stdout=subprocess.DEVNULL, **quiet)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        raise StartupError("Could not secure the local database MCP endpoint file.") from None


@contextmanager
def _serve_database_mcp(directory, call):
    if directory is None or call is None:
        raise StartupError("Database MCP requires the embedded catalog supplier.")

    from gyldan_viewer.database_mcp import DatabaseMcpServer

    token = secrets.token_urlsafe(32)
    with TemporaryDirectory(prefix="database-mcp-", dir=directory) as private:
        _restrict_database_mcp_directory(Path(private))
        endpoint = Path(private) / "endpoint.json"
        with DatabaseMcpServer(0, token, call) as server:
            url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
            fd = os.open(endpoint, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"url": url, "token": token}, file)
                file.write("\n")
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                                      name="gyldan-database-mcp", daemon=True)
            thread.start()
            try:
                yield url, endpoint
            finally:
                server.shutdown()
                thread.join()


def _serve_viewer(args, catalog, bundle, services, serve_agents, *, runtime_directory):
    with StaticViewerServer(bundle.web, services.command_node, args.port,
                            launch_key=services.viewer_launch_key_file.read_bytes()) as site, ExitStack() as stack:
        if args.database_mcp:
            url, endpoint = stack.enter_context(_serve_database_mcp(runtime_directory, services.database_tool))
            print(f"Database MCP listening at {url}", flush=True)
            print(f"Database MCP credentials: {endpoint}", flush=True)
        host, port = site.server_address
        print(f"Gyldan viewer listening at http://{host}:{port}/", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
        if not serve_agents:
            _serve(site)
            return
        token = secrets.token_urlsafe(32)
        work_sessions = frozenset(value.lower() for value in args.agent_work_session)
        hub = AgentHub(services.supplier, services.key_file, COMMAND_SHARE, services.command_node,
                       WATCH_SHARE, services.watch_node)
        try:
            with AgentServer(hub, token, work_sessions, log_requests=args.log_requests) as agent_server:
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
