"""Smoke-test an installed gyldan-viewer against a fresh fixture catalog.

    python tools/smoke.py --venv VENV --db-source SOURCES/gyld-gyldan-db --work DIR

VENV must already have the wheel installed. The script creates a catalog with
one Gyld project and one task, starts `gyldan-viewer`, loads the page, and
reads the task back through the gateway, the supplier and the Glade node.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from _files import remove_tree

WINDOWS = sys.platform == "win32"
SEED = """
import sys
from gyldan import ObjectHandle
from gyldan_shared import Catalog
from ontology import install_ontology
with Catalog(sys.argv[1]).create("smoke") as database:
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


def request(port, method, path, session, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"X-Gyld-Viewer-Session": session}
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, data


def check(port):
    session = str(uuid.uuid4())
    status, page = request(port, "GET", "/", session)
    if status != 200 or b"<html" not in page.lower():
        raise SystemExit(f"GET / returned {status}")
    status, config = request(port, "GET", "/api/gyld/config", session)
    if status != 200:
        raise SystemExit(f"GET /api/gyld/config returned {status}: {config[:300]!r}")
    print("config:", json.loads(config).get("label"), flush=True)

    stream = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    stream.request("GET", "/api/gyld/stream", headers={"X-Gyld-Viewer-Session": session})
    response = stream.getresponse()
    ready = json.loads(response.readline())
    if ready.get("type") != "ready":
        raise SystemExit(f"The command stream did not start: {ready}")
    status, selection = request(port, "GET", "/api/gyld/selection?desktopId=1", session)
    revision = json.loads(selection)["revision"]
    status, queued = request(port, "POST", "/api/gyld/command", session, {
        "streamId": ready["streamId"], "id": str(uuid.uuid4()), "desktopId": 1,
        "selectionRevision": revision, "command": {"v": 1, "op": "task.list", "args": {}},
    })
    if status != 202:
        raise SystemExit(f"task.list was not queued: {status} {queued[:300]!r}")
    frame = json.loads(response.readline())
    stream.close()
    reply = frame.get("reply", {})
    tasks = reply.get("result", {}).get("tasks", [])
    titles = [task.get("title") for task in tasks]
    if "Smoke task" not in titles:
        raise SystemExit(f"task.list did not return the fixture task: {json.dumps(frame)[:500]}")
    print("tasks:", titles, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--venv", type=Path, required=True)
    parser.add_argument("--db-source", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    work = args.work.resolve()
    remove_tree(work)
    work.mkdir(parents=True)
    catalog = work / "catalog"
    python = executable(args.venv, "python")
    env = dict(os.environ, PYTHONPATH=str(args.db_source.resolve()))
    subprocess.run([str(python), "-c", SEED, str(catalog)], check=True, env=env)

    viewer = executable(args.venv, "gyldan-viewer")
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {}
    process = subprocess.Popen([str(viewer), "--catalog", str(catalog), "--port", "0"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **options)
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
        check(port)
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
