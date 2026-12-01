"""Start the Glade nodes and Gyldan suppliers that serve one project."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import ExitStack
from dataclasses import dataclass
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from typing import Callable

from gyldan_viewer.discovery import Mount

SURFACE = "gyldan.api"
COMMAND_SHARE = "ws-gyldan"
WATCH_SHARE = "ws-gyldan-concepts"
READY_TIMEOUT = 60
WINDOWS = sys.platform == "win32"
EXE = ".exe" if WINDOWS else ""
# Child processes receive no environment unless it is named here. Windows
# needs these for sockets, temporary files and its loader.
WORKER_ENVIRONMENT = ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8")


class StartupError(Exception):
    pass


@dataclass(frozen=True)
class Bundle:
    """Files that ship inside the wheel."""

    root: Path

    @classmethod
    def installed(cls) -> "Bundle":
        bundle = cls(Path(__file__).resolve().parent / "_bundle")
        missing = [path for path in (bundle.node, bundle.supplier, bundle.plugin, bundle.worker, bundle.app,
                                     bundle.web / "index.html", bundle.web / "direct-viewer.txt")
                   if not path.is_file()]
        if missing:
            raise StartupError("This gyldan-viewer installation is incomplete. Missing: "
                               + ", ".join(str(path) for path in missing))
        return bundle

    @property
    def node(self) -> Path:
        return self.root / "bin" / f"glade-node{EXE}"

    @property
    def supplier(self) -> Path:
        return self.root / "bin" / f"gyldan-glade-api{EXE}"

    @property
    def worker(self) -> Path:
        return self.root / "client" / "glade_api.py"

    @property
    def plugin(self) -> Path:
        return self.root / ("gyldan_glade.pyd" if WINDOWS else "gyldan_glade.abi3.so")

    @property
    def app(self) -> Path:
        return self.root / "gyldan-api.glade"

    @property
    def web(self) -> Path:
        return self.root / "web"


@dataclass(frozen=True)
class Services:
    """Addresses and credentials for the launched Glade services."""

    supplier: Path
    key_file: Path
    command_node: str
    watch_node: str | None
    viewer_launch_key_file: Path
    database_tool: Callable[[str, dict], dict] | None = None


class _KillOnExitJob:
    """A Windows job object that kills its processes when this process ends.

    Windows does not stop child processes when their parent exits, and a
    console close or Ctrl+Break can end the viewer before its cleanup runs.
    Processes a child starts, such as the supplier's worker, join the job too.
    """

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self._handle = self._kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._kernel32.SetInformationJobObject(self._handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

    def add(self, process: subprocess.Popen):
        if not self._kernel32.AssignProcessToJobObject(self._handle, int(process._handle)):
            import ctypes
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")


_job = None
_job_lock = threading.Lock()


def _contain(process: subprocess.Popen):
    """On Windows, make the process end when the viewer does."""
    global _job
    if not WINDOWS:
        return
    with _job_lock:
        if _job is None:
            _job = _KillOnExitJob()
    _job.add(process)


class _Child:
    """A child process that announces readiness on one line of output."""

    def __init__(self, name: str, command: list, log: Path, ready: str, on_stderr: bool, env: dict):
        self.name = name
        self._log = log.open("a", encoding="utf-8", errors="replace")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if WINDOWS else 0
        pipes = {"stderr": subprocess.PIPE, "stdout": self._log} if on_stderr else {
            "stdout": subprocess.PIPE, "stderr": self._log}
        self.process = subprocess.Popen(
            [str(part) for part in command], stdin=subprocess.DEVNULL, env=env, text=True,
            encoding="utf-8", errors="replace", creationflags=flags, **pipes,
        )
        try:
            _contain(self.process)
        except OSError:
            self.process.kill()
            raise
        self._announcement = Future()
        self._ready = ready
        self._reader = threading.Thread(
            target=self._drain, args=(self.process.stderr if on_stderr else self.process.stdout,), daemon=True)
        self._reader.start()

    def _drain(self, stream):
        tail = ""
        for line in stream:
            self._log.write(line)
            self._log.flush()
            if not self._announcement.done() and line.startswith(self._ready):
                self._announcement.set_result(line[len(self._ready):].strip())
            tail = line.strip() or tail
        if not self._announcement.done():
            self._announcement.set_exception(StartupError(f"{self.name} exited before it was ready: {tail}"))

    def wait_ready(self) -> str:
        try:
            return self._announcement.result(timeout=READY_TIMEOUT)
        except FutureTimeout:
            raise StartupError(f"{self.name} did not start within {READY_TIMEOUT} seconds") from None

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self._reader.join(timeout=5)
        self._log.close()


def _private_directory(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    if not WINDOWS:
        path.chmod(0o700)
    return path


def _private_key(path: Path) -> Path:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(secrets.token_bytes(32))
    return path


class Runtime:
    """Owns the run directory and every child process. Use as a context manager."""

    def __init__(self, bundle: Bundle, catalog: Path, mount: Mount, *, actor: str, read_only: bool, watch: bool,
                 agents: bool = False, python: str = sys.executable, keep_run_directory: bool = False,
                 database_mcp: bool = False):
        self.bundle = bundle
        self.catalog = catalog
        self.mount = mount
        self.actor = actor
        self.read_only = read_only
        self.watch = watch
        self.agents = agents
        self.python = python
        self.keep = keep_run_directory
        self.database_mcp = database_mcp
        self._database_tool: Callable[[str, dict], dict] | None = None
        self.directory: Path | None = None
        self._stack = ExitStack()

    def __enter__(self) -> Services:
        try:
            return self._start()
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def close(self):
        self._stack.close()
        if self.directory is not None and not self.keep:
            shutil.rmtree(self.directory, ignore_errors=True)

    def _environment(self) -> dict:
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GLADE_")}
        environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        return environment

    def _child(self, name, command, ready, *, on_stderr=False, env=None) -> _Child:
        child = _Child(name, command, self.directory / "logs" / f"{name}.log", ready, on_stderr,
                       env or self._environment())
        self._stack.callback(child.stop)
        return child

    def _node(self, name: str, share: str, provider_key: Path) -> str:
        home = self.directory / name
        home.mkdir()
        environment = {**self._environment(), "GLADE_HOME": str(home / "home")}
        node = self._child(name, [
            self.bundle.node, "--profile", "local", "--name", "gyldan-viewer",
            "--app", self.bundle.app,
            "--local-channel", f"{share}/{SURFACE}", "--local-channel-provider-key-file", provider_key,
            "0", home / "store",
        ], "listening ", env=environment)
        port = node.wait_ready()
        if not port.isdigit():
            raise StartupError(f"{name} announced an unexpected port: {port!r}")
        return f"ws://127.0.0.1:{int(port)}"

    def _worker_command(self) -> list:
        worker = [self.python, self.bundle.worker, "--catalog", self.catalog.resolve(),
                  "--database", self.mount.database, "--project", self.mount.project_id,
                  "--actor", self.actor, "--storage-handle", self.mount.handle_id,
                  "--handle-label", self.mount.title]
        for role in self.mount.roles:
            worker += ["--allow-role", role.id]
        if self.read_only:
            worker.append("--read-only")
        elif self.agents:
            worker.append("--agents")
        return worker

    def _supplier(self, name: str, mode: str, node: str, share: str, key: Path, provider_key: Path,
                  viewer_launch_key: Path | None = None):
        passed = [argument for variable in WORKER_ENVIRONMENT if variable in self._environment()
                  for argument in ("--worker-env", variable)]
        if viewer_launch_key is not None:
            passed += ["--viewer-launch-key-file", viewer_launch_key]
            if not self.watch:
                passed.append("--no-viewer-watch")
        supplier = self._child(name, [
            self.bundle.supplier, mode, "--node", node, "--key-file", key, "--provider-key-file", provider_key,
            "--share", share, *passed, "--", *self._worker_command(),
        ], f"serving {share}/{SURFACE}", on_stderr=True)
        supplier.wait_ready()

    def _embedded_supplier(self, plugin: Path):
        client = str(self.bundle.worker.parent)
        if client not in sys.path:
            sys.path.insert(0, client)
            self._stack.callback(sys.path.remove, client)
        try:
            from glade_embedded import EmbeddedCatalog

            spec = spec_from_file_location("gyldan_glade", plugin)
            extension = module_from_spec(spec)
            spec.loader.exec_module(extension)
            publication = extension.Provider()
            service = EmbeddedCatalog(
                self.catalog.resolve(), self.mount.database, self.mount.handle_id,
                publication=publication,
                project_id=self.mount.project_id, actor=self.actor, handle_label=self.mount.title,
                allowed_roles=[role.id for role in self.mount.roles], read_only=self.read_only,
                agents=self.agents and not self.read_only,
            )
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            raise StartupError(f"Could not start the embedded Gyldan supplier. {error}") from error
        self._stack.callback(service.close)
        if self.database_mcp:
            database_tool = getattr(service, "database_tool", None)
            if not callable(database_tool):
                raise StartupError("Database MCP requires an embedded supplier with database tools.")
            self._database_tool = database_tool

        def start(node, share, key, provider_key, launch_key=None):
            try:
                supplier = extension.start(node, share, key.read_bytes(), provider_key.read_bytes(), service, publication,
                                           launch_key=None if launch_key is None else launch_key.read_bytes(),
                                           watches=self.watch)
            except (OSError, RuntimeError) as error:
                raise StartupError(f"Could not register the embedded Gyldan supplier. {error}") from error
            self._stack.callback(supplier.close)

        return start

    def _start(self) -> Services:
        plugin = getattr(self.bundle, "plugin", None)
        if self.database_mcp and plugin is None:
            raise StartupError("Database MCP requires the embedded catalog supplier.")
        self.directory = _private_directory("gyldan-viewer-")
        (self.directory / "logs").mkdir()
        keys = self.directory / "keys"
        keys.mkdir()
        channel_key = _private_key(keys / "channel.key")
        command_provider = _private_key(keys / "command-provider.key")
        viewer_launch_key = _private_key(keys / "viewer-launch.key")

        embedded = self._embedded_supplier(plugin) if plugin is not None else None
        command_node = self._node("command-node", COMMAND_SHARE, command_provider)
        if embedded is None:
            self._supplier("command-supplier", "serve", command_node, COMMAND_SHARE, channel_key, command_provider,
                           viewer_launch_key)
        else:
            embedded(command_node, COMMAND_SHARE, channel_key, command_provider, viewer_launch_key)

        watch_node = None
        if self.watch and self.agents:
            watch_provider = _private_key(keys / "watch-provider.key")
            watch_node = self._node("watch-node", WATCH_SHARE, watch_provider)
            if embedded is None:
                self._supplier("watch-supplier", "serve-watch", watch_node, WATCH_SHARE, channel_key, watch_provider)
            else:
                embedded(watch_node, WATCH_SHARE, channel_key, watch_provider)
        return Services(self.bundle.supplier, channel_key, command_node, watch_node, viewer_launch_key,
                        self._database_tool)
