"""Build the gyldan-viewer wheel for this platform.

The wheel carries two Rust executables (the Glade node and the Gyldan supplier),
the Gyld worker modules, the built frontend and the Python launcher. Sources
come from the commits recorded in sources.lock.json, exported with `git
archive` from local checkouts so uncommitted edits never reach a build.

    python tools/build_wheel.py \
        --source glade=/path/to/glade \
        --source gyld-gyldan-db=/path/to/gyld-gyldan-db \
        --source gyld-gyldan-ui=/path/to/gyld-gyldan-ui

`--working-tree NAME` builds that source from its checkout as it stands,
including uncommitted edits. Such a build is recorded as unpinned in the
wheel's BUILD.json and is for local testing only.
"""

from __future__ import annotations

import argparse
import ast
from email.message import EmailMessage
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import zipfile

from wheel.wheelfile import WheelFile

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "gyldan_viewer"
SOURCES = ("glade", "gyld-gyldan-db", "gyld-gyldan-ui")
EXE = ".exe" if sys.platform == "win32" else ""
WORKER_ENTRY = "glade_api"
GLADE_PATH_PREFIX = "../../../glade-wz/glade/"


def run(command, **options):
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], check=True, **options)


def git(checkout: Path, *arguments) -> str:
    return subprocess.run(["git", "-C", str(checkout), *arguments], check=True, text=True,
                          capture_output=True).stdout.strip()


def version() -> str:
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "__version__":
            return node.value.value
    raise ValueError("gyldan_viewer.__version__ is missing")


def default_tag() -> str:
    machine = platform.machine().lower()
    if sys.platform == "darwin":
        major = int(platform.mac_ver()[0].split(".")[0])
        return f"py3-none-macosx_{major}_0_{'arm64' if machine == 'arm64' else 'x86_64'}"
    if sys.platform == "win32":
        return "py3-none-win_arm64" if machine in ("arm64", "aarch64") else "py3-none-win_amd64"
    return f"py3-none-linux_{machine}"


def prepare_sources(build: Path, checkouts: dict, working_tree: set) -> tuple[dict, dict]:
    """Return each source's build directory and its provenance."""
    lock = json.loads((ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    exported = build / "sources"
    shutil.rmtree(exported, ignore_errors=True)
    directories, provenance = {}, {}
    for name in SOURCES:
        checkout = checkouts[name]
        commit = lock[name]["commit"]
        if name in working_tree:
            head = git(checkout, "rev-parse", "HEAD")
            changes = git(checkout, "status", "--porcelain")
            diff = subprocess.run(["git", "-C", str(checkout), "diff", "HEAD"], check=True,
                                  capture_output=True).stdout
            directories[name] = checkout
            provenance[name] = {"commit": head, "pinned": False, "uncommitted_changes": bool(changes),
                                "diff_sha256": hashlib.sha256(diff).hexdigest()}
            continue
        try:
            git(checkout, "cat-file", "-e", f"{commit}^{{commit}}")
        except subprocess.CalledProcessError:
            raise SystemExit(f"{checkout} does not contain {name} commit {commit}. Fetch it first.") from None
        target = exported / name
        target.mkdir(parents=True)
        archive = subprocess.run(["git", "-C", str(checkout), "archive", "--format=tar", commit],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)
        directories[name] = target
        provenance[name] = {"commit": commit, "pinned": True}
    return directories, provenance


def link_directory(link: Path, target: Path):
    if link.exists() or link.is_symlink():
        return
    if sys.platform == "win32":
        run(["cmd", "/c", "mklink", "/J", link, target])
    else:
        link.symlink_to(target, target_is_directory=True)


def build_binaries(build: Path, sources: dict, bundle: Path):
    glade = sources["glade"].resolve()
    supplier = build / "supplier"
    shutil.rmtree(supplier, ignore_errors=True)
    shutil.copytree(sources["gyld-gyldan-db"] / "glade-api", supplier,
                    ignore=shutil.ignore_patterns("target", "__pycache__"))
    manifest = supplier / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    if GLADE_PATH_PREFIX not in text:
        raise SystemExit("The supplier no longer depends on Glade by relative path. Update build_wheel.py.")
    manifest.write_text(text.replace(GLADE_PATH_PREFIX, glade.as_posix() + "/"), encoding="utf-8")

    environment = dict(os.environ)
    node_target, supplier_target = build / "target-node", build / "target-supplier"
    run(["cargo", "build", "--release", "--locked", "--manifest-path", glade / "node" / "Cargo.toml",
         "--bin", "glade-node", "--target-dir", node_target], env=environment)
    run(["cargo", "build", "--release", "--locked", "--manifest-path", manifest,
         "--target-dir", supplier_target], env=environment)
    destination = bundle / "bin"
    destination.mkdir(parents=True)
    shutil.copy2(node_target / "release" / f"glade-node{EXE}", destination)
    shutil.copy2(supplier_target / "release" / f"gyldan-glade-api{EXE}", destination)
    shutil.copy2(supplier / "gyldan-api.glade", bundle / "gyldan-api.glade")


def worker_modules(client: Path) -> list[Path]:
    """The Gyld client modules the worker imports, found by following imports."""
    local = {path.stem for path in client.glob("*.py")}
    seen, pending = set(), [WORKER_ENTRY]
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        tree = ast.parse((client / f"{module}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            else:
                continue
            pending.extend(name.split(".")[0] for name in names if name.split(".")[0] in local)
    return sorted(client / f"{module}.py" for module in seen)


def build_worker(sources: dict, bundle: Path):
    destination = bundle / "client"
    destination.mkdir(parents=True)
    for module in worker_modules(sources["gyld-gyldan-db"]):
        shutil.copy2(module, destination)


def build_frontend(sources: dict, checkouts: dict, bundle: Path, node_modules: Path | None):
    ui = sources["gyld-gyldan-ui"]
    checkout = checkouts["gyld-gyldan-ui"]
    dependencies = (node_modules or (checkout / "node_modules")).resolve()
    if not (dependencies / "vite").is_dir():
        raise SystemExit(f"{dependencies} has no Vite. Run the gyld-gyldan-ui dependency setup first.")
    link_directory(ui / "node_modules", dependencies)
    graphviz = checkout / "src" / "graphviz" / "node_modules"
    if graphviz.is_dir():
        link_directory(ui / "src" / "graphviz" / "node_modules", graphviz.resolve())
    run(["node", ui / "node_modules" / "vite" / "bin" / "vite.js", "build", "--configLoader", "native",
         "--outDir", bundle / "web", "--emptyOutDir"], cwd=ui)


def write_wheel(dist: Path, tag: str, bundle: Path, provenance: dict) -> Path:
    name_version = f"gyldan_viewer-{version()}"
    info = f"{name_version}.dist-info"
    metadata = EmailMessage()
    metadata["Metadata-Version"] = "2.4"
    metadata["Name"] = "gyldan-viewer"
    metadata["Version"] = version()
    metadata["Summary"] = "Open a Gyld project stored in a Gyldan catalog in a web browser"
    metadata["Description-Content-Type"] = "text/markdown"
    metadata["Requires-Python"] = ">=3.12"
    metadata["Requires-Dist"] = "gyldan>=0.0.0a6,<0.0.1"
    metadata["License-Expression"] = "GPL-3.0-only"
    metadata["License-File"] = "LICENSE"
    metadata.set_payload((ROOT / "README.md").read_bytes())

    dist.mkdir(parents=True, exist_ok=True)
    result = dist / f"{name_version}-{tag}.whl"
    result.unlink(missing_ok=True)
    with WheelFile(result, "w") as wheel:
        for path in sorted(PACKAGE.rglob("*")):
            relative = path.relative_to(PACKAGE)
            if path.is_dir() or "__pycache__" in relative.parts or relative.parts[0] == "_bundle":
                continue
            wheel.write(path, f"gyldan_viewer/{relative.as_posix()}")
        for path in sorted(bundle.rglob("*")):
            if path.is_dir():
                continue
            entry = zipfile.ZipInfo(f"gyldan_viewer/_bundle/{path.relative_to(bundle).as_posix()}",
                                    date_time=(2026, 1, 1, 0, 0, 0))
            executable = path.parent.name == "bin"
            entry.external_attr = ((0o755 if executable else 0o644) | 0o100000) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            wheel.writestr(entry, path.read_bytes())
        wheel.writestr("gyldan_viewer/_bundle/BUILD.json",
                       json.dumps({"version": version(), "tag": tag, "sources": provenance}, indent=2) + "\n")
        wheel.writestr(f"{info}/licenses/LICENSE", (ROOT / "LICENSE").read_bytes())
        wheel.writestr(f"{info}/METADATA", metadata.as_bytes())
        wheel.writestr(f"{info}/WHEEL", f"Wheel-Version: 1.0\nGenerator: gyldan-viewer\nRoot-Is-Purelib: false\nTag: {tag}\n")
        wheel.writestr(f"{info}/entry_points.txt", "[console_scripts]\ngyldan-viewer=gyldan_viewer.cli:main\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", action="append", default=[], metavar="NAME=PATH",
                        help="a local checkout of glade, gyld-gyldan-db or gyld-gyldan-ui")
    parser.add_argument("--working-tree", action="append", default=[], choices=SOURCES,
                        help="build this source from its checkout as it stands (unpinned)")
    parser.add_argument("--node-modules", type=Path,
                        help="the frontend dependencies (default: the gyld-gyldan-ui checkout's node_modules)")
    parser.add_argument("--build", type=Path, default=ROOT / "build")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag", default=default_tag())
    args = parser.parse_args()
    checkouts = {}
    for item in args.source:
        name, _, path = item.partition("=")
        if name not in SOURCES or not path:
            parser.error(f"--source must be NAME=PATH with NAME one of {', '.join(SOURCES)}")
        checkouts[name] = Path(path).expanduser().resolve()
    missing = [name for name in SOURCES if name not in checkouts]
    if missing:
        parser.error("missing --source for " + ", ".join(missing))
    if not re.fullmatch(r"py3-none-[a-z0-9_]+", args.tag):
        parser.error("--tag must look like py3-none-PLATFORM")

    build = args.build.resolve()
    bundle = build / "bundle"
    shutil.rmtree(bundle, ignore_errors=True)
    bundle.mkdir(parents=True)
    sources, provenance = prepare_sources(build, checkouts, set(args.working_tree))
    build_binaries(build, sources, bundle)
    build_worker(sources, bundle)
    build_frontend(sources, checkouts, bundle, args.node_modules)
    result = write_wheel(args.dist.resolve(), args.tag, bundle, provenance)
    print(f"Built {result}")
    unpinned = [name for name, record in provenance.items() if not record["pinned"]]
    if unpinned:
        print("Warning: built from working trees, not pinned commits: " + ", ".join(unpinned))


if __name__ == "__main__":
    main()
