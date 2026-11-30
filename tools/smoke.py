"""Smoke-test an installed gyldan-viewer against a fresh fixture catalog.

    python tools/smoke.py --venv VENV --db-source SOURCES/gyld-gyldan-db --work DIR

VENV must already have the wheel installed. The script creates a catalog with
one Gyld project and one task and starts `gyldan-viewer`.
Pass --direct-browser with the UI's test-direct-website.mjs and --chrome with
the Chrome executable to verify the catalog through the browser.
"""

from __future__ import annotations

import argparse
import http.client
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time

from _files import remove_tree

WINDOWS = sys.platform == "win32"
SEED = """
import sys
from gyldan import ObjectHandle
from gyldan_shared import Catalog
from ontology import install_ontology
# The disposable Windows fixture may be on a volume without directory flush support.
options = {"directory_durability": "allow_best_effort"} if sys.platform == "win32" else {}
with Catalog(sys.argv[1]).create("smoke", **options) as database:
    objects = ObjectHandle(database.get_handle("main"))
    install_ontology(objects)
    with objects.transaction():
        project = objects.create("Project", title="Smoke project")
        task = objects.create("WorkItem", project=project, title="Smoke task")
        role = objects.create("Manager", title="Build manager")
        agent = objects.create("Agent", title="Builder")
        objects.create("Assignment", task=task, role=role, agent=agent)
"""


def executable(venv: Path, name: str) -> Path:
    return venv / ("Scripts" if WINDOWS else "bin") / (name + (".exe" if WINDOWS else ""))


def request(port, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def check(port):
    status, page = request(port, "/")
    node = re.search(rb'<meta name="gyldan-glade-node" content="(ws://127\.0\.0\.1:\d+/)">', page)
    if status != 200 or node is None:
        raise SystemExit("The packaged site did not advertise its Glade node")
    for path in ("/api/gyld/config", "/api/gyld/stream", "/api/gyld/selection", "/api/gyld/command"):
        status, _ = request(port, path)
        if status != 404:
            raise SystemExit(f"The viewer served a retired catalog endpoint: GET {path} returned {status}")
    return node[1].decode("ascii")


def check_direct(port, node, browser_test, chrome):
    subprocess.run(["node", str(browser_test), f"http://127.0.0.1:{port}/", node,
                    "--automatic", str(chrome)], check=True, timeout=90)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--venv", type=Path, required=True)
    parser.add_argument("--db-source", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--direct-browser", type=Path)
    parser.add_argument("--chrome", type=Path)
    args = parser.parse_args()
    if (args.direct_browser is None) != (args.chrome is None):
        parser.error("--direct-browser and --chrome must be provided together")
    work = args.work.resolve()
    remove_tree(work)
    work.mkdir(parents=True)
    catalog = work / "catalog"
    python = executable(args.venv, "python")
    env = dict(os.environ, PYTHONPATH=str(args.db_source.resolve()))
    subprocess.run([str(python), "-c", SEED, str(catalog)], check=True, env=env)

    viewer = executable(args.venv, "gyldan-viewer")
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {}
    command = [str(viewer), "--catalog", str(catalog), "--port", "0"]
    if args.direct_browser:
        command.append("--read-only")
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options)
    lines: queue.Queue = queue.Queue()

    def pump():
        for line in process.stdout:
            print("viewer:", line.rstrip(), flush=True)
            lines.put(line)

    threading.Thread(target=pump, daemon=True).start()
    try:
        deadline = time.monotonic() + 180
        port = None
        while port is None:
            if process.poll() is not None and lines.empty():
                raise SystemExit(f"gyldan-viewer exited with {process.returncode} before listening")
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                raise SystemExit("gyldan-viewer did not start listening within 180 s") from None
            match = re.search(r"listening at http://127\.0\.0\.1:(\d+)/", line)
            if match:
                port = int(match.group(1))
        node = check(port)
        if args.direct_browser:
            check_direct(port, node, args.direct_browser.resolve(), args.chrome.resolve())
    finally:
        if process.poll() is None:
            process.send_signal(signal.CTRL_BREAK_EVENT if WINDOWS else signal.SIGINT)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                raise SystemExit("gyldan-viewer did not stop within 30 s of an interrupt")
    leftovers = []
    for _ in range(20):
        leftovers = bundled_processes(args.venv.resolve())
        if not leftovers:
            break
        time.sleep(0.5)
    if leftovers:
        raise SystemExit(f"Processes outlived gyldan-viewer: {leftovers}")
    print("Smoke test passed", flush=True)


def bundled_processes(venv: Path) -> list[str]:
    """The bundled Glade node and supplier processes started from this venv."""
    if WINDOWS:
        script = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'glade-node|gyldan-glade-api' "
                  f"-and $_.ExecutablePath -like '{venv}*' }} | ForEach-Object {{ \"$($_.ProcessId) $($_.Name)\" }}")
        output = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                                capture_output=True, text=True).stdout
    else:
        output = subprocess.run(["pgrep", "-fl", str(venv)], capture_output=True, text=True).stdout
        output = "\n".join(line for line in output.splitlines() if "glade-node" in line or "gyldan-glade-api" in line)
    return [line.strip() for line in output.splitlines() if line.strip()]


if __name__ == "__main__":
    main()
