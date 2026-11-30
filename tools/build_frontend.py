"""Build the viewer frontend from the pinned sources.

    python tools/build_frontend.py OUT [--build DIR] [--local NAME=PATH ...] [--glade-workspace PATH] [--update-lock]

The frontend is the same on every platform, so a release builds it once and
hands it to each wheel build. The build workspace in frontend/ lists the pinned
sources as pnpm workspace packages; its lockfile fixes every other package.
`--update-lock` regenerates frontend/pnpm-lock.yaml instead of requiring it to
match, after a change to the pinned sources.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

from _files import remove_tree

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == "win32"


def run(command, cwd, *, env=None):
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], cwd=cwd, check=True, shell=WINDOWS, env=env)


def link_directory(link: Path, target: Path):
    if link.exists() or link.is_symlink():
        return
    if WINDOWS:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path, help="where to write the built frontend")
    parser.add_argument("--build", type=Path, default=ROOT / "build" / "frontend")
    parser.add_argument("--local", action="append", default=[], metavar="NAME=PATH",
                        help="export this source from a local checkout instead of fetching it")
    parser.add_argument("--glade-workspace", type=Path,
                        default=os.environ.get("GYLD_DIRECT_GLADE_WORKSPACE"),
                        help="local Glade workspace with browser channel support")
    parser.add_argument("--update-lock", action="store_true",
                        help="regenerate frontend/pnpm-lock.yaml instead of requiring it to match")
    args = parser.parse_args()

    workspace = args.build.resolve()
    remove_tree(workspace)
    workspace.mkdir(parents=True)
    for name in ("package.json", "pnpm-workspace.yaml", "pnpm-lock.yaml"):
        source = ROOT / "frontend" / name
        if source.exists():
            shutil.copy2(source, workspace / name)
    sources = workspace / "sources"
    fetch = [sys.executable, ROOT / "tools" / "fetch_sources.py", sources, "--for", "frontend"]
    for item in args.local:
        fetch += ["--local", item]
    run(fetch, ROOT)
    # The browser build uses the same layout as a Glade development workspace.
    (sources / "glade-browser").rename(sources / "glade")
    link_directory(sources / "glial", sources / "glial-runtime")

    if args.update_lock:
        run(["pnpm", "install", "--lockfile-only", "--ignore-scripts"], workspace)
        shutil.copy2(workspace / "pnpm-lock.yaml", ROOT / "frontend" / "pnpm-lock.yaml")
    run(["pnpm", "install", "--frozen-lockfile", "--ignore-scripts"], workspace)
    # grip-core and grip-react are consumed through their built dist/ output.
    for package in ("@owebeeone/grip-core", "@owebeeone/grip-react"):
        run(["pnpm", "--filter", package, "run", "build"], workspace)

    ui = sources / "gyld-gyldan-ui"
    link_directory(ui / "node_modules", workspace / "node_modules")
    run(["npm", "ci", "--ignore-scripts", "--prefix", ui / "src" / "graphviz"], workspace)
    out = args.out.resolve()
    glade_workspace = args.glade_workspace.resolve() if args.glade_workspace else sources
    run(["node", workspace / "node_modules" / "vite" / "bin" / "vite.js", "build", "--configLoader", "native",
         "--outDir", out, "--emptyOutDir"], ui,
        env=dict(os.environ, GYLD_DIRECT_GLADE_WORKSPACE=str(glade_workspace)))
    if not (out / "index.html").is_file() or not (out / "direct-viewer.txt").is_file():
        raise SystemExit("The pinned frontend did not build a Glade-only viewer. "
                         "Update the frontend and Glade source pins together.")
    print(f"Built the frontend in {out}")


if __name__ == "__main__":
    main()
