"""Build the gyldan-viewer wheel for one platform.

    python tools/fetch_sources.py build/sources --for wheel
    python tools/build_frontend.py build/web
    python tools/build_wheel.py --sources build/sources --web build/web [--tag cp312-abi3-PLATFORM]

The wheel carries the Glade node, the standalone API client, the embedded
supplier extension, the Gyld catalog modules, and the viewer.
The sources come from the commits pinned in sources.lock.json. Package metadata
comes from pyproject.toml, whose version Gearu sets at release.
"""

from __future__ import annotations

import argparse
import ast
from email.message import EmailMessage
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile

from wheel.wheelfile import WheelFile

from _files import remove_tree

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "gyldan_viewer"
EXE = ".exe" if sys.platform == "win32" else ""
WORKER_ENTRY = "glade_embedded"
# The supplier's development manifest reaches Glade through gwz sibling paths.
GLADE_PATH_PREFIX = "../../../glade-wz/glade/"


def run(command, **options):
    print("+", " ".join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], check=True, **options)


def project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def default_tag() -> str:
    machine = platform.machine().lower()
    if sys.platform == "darwin":
        major = int(platform.mac_ver()[0].split(".")[0])
        return f"cp312-abi3-macosx_{major}_0_{'arm64' if machine == 'arm64' else 'x86_64'}"
    if sys.platform == "win32":
        return "cp312-abi3-win_arm64" if machine in ("arm64", "aarch64") else "cp312-abi3-win_amd64"
    return f"cp312-abi3-manylinux_2_34_{'aarch64' if machine in ('arm64', 'aarch64') else 'x86_64'}"


def check_supplier_lock(supplier: Path, glade_commit: str):
    """Require the supplier's Cargo.lock to resolve Glade to the pinned commit."""
    lock = tomllib.loads((supplier / "Cargo.lock").read_text(encoding="utf-8"))
    for package in lock["package"]:
        if package["name"] in ("glade-client", "glade-wire"):
            source = package.get("source", "")
            if not source.startswith("git+") or not source.endswith("#" + glade_commit):
                raise SystemExit(f"The supplier's Cargo.lock resolves {package['name']} to {source or 'a path'}, "
                                 f"not Glade commit {glade_commit}")


def build_binaries(build: Path, sources: Path, catalog_source: Path, bundle: Path, glade_commit: str):
    glade = (sources / "glade").resolve()
    supplier = build / "supplier"
    remove_tree(supplier)
    shutil.copytree(catalog_source / "glade-api", supplier,
                    ignore=shutil.ignore_patterns("target", "__pycache__"))
    manifest = supplier / "Cargo.toml"
    text = manifest.read_text(encoding="utf-8")
    if "python-extension" not in tomllib.loads(text).get("features", {}):
        raise SystemExit("The pinned catalog does not include the embedded supplier. "
                         "Use --catalog-worktree with an embedded-supplier catalog checkout.")
    if GLADE_PATH_PREFIX in text:
        # A development commit of the supplier: point it at the fetched Glade.
        manifest.write_text(text.replace(GLADE_PATH_PREFIX, glade.as_posix() + "/"), encoding="utf-8")
        supplier_locked = []
    else:
        check_supplier_lock(supplier, glade_commit)
        supplier_locked = ["--locked"]

    node_target, supplier_target = build / "target-node", build / "target-supplier"
    run(["cargo", "build", "--release", "--locked", "--manifest-path", glade / "node" / "Cargo.toml",
         "--bin", "glade-node", "--target-dir", node_target])
    supplier_build = ["cargo", "build", "--release", *supplier_locked, "--manifest-path", manifest,
                      "--target-dir", supplier_target]
    run([*supplier_build, "--bin", "gyldan-glade-api"])
    run([*supplier_build, "--lib", "--features", "python-extension"],
        env={**os.environ, "PYO3_PYTHON": sys.executable})
    destination = bundle / "bin"
    destination.mkdir(parents=True)
    shutil.copy2(node_target / "release" / f"glade-node{EXE}", destination)
    shutil.copy2(supplier_target / "release" / f"gyldan-glade-api{EXE}", destination)
    library = {"win32": "gyldan_glade.dll", "darwin": "libgyldan_glade.dylib"}.get(
        sys.platform, "libgyldan_glade.so")
    shutil.copy2(supplier_target / "release" / library,
                 bundle / ("gyldan_glade.pyd" if EXE else "gyldan_glade.abi3.so"))
    shutil.copy2(supplier / "gyldan-api.glade", bundle / "gyldan-api.glade")
    return not supplier_locked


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


def build_worker(catalog_source: Path, bundle: Path):
    destination = bundle / "client"
    destination.mkdir(parents=True)
    for module in worker_modules(catalog_source):
        shutil.copy2(module, destination)


def metadata(info: dict) -> EmailMessage:
    message = EmailMessage()
    message["Metadata-Version"] = "2.4"
    message["Name"] = info["name"]
    message["Version"] = info["version"]
    message["Summary"] = info["description"]
    for label, url in info.get("urls", {}).items():
        message["Project-URL"] = f"{label}, {url}"
    message["Description-Content-Type"] = "text/markdown"
    message["Requires-Python"] = info["requires-python"]
    for requirement in info.get("dependencies", []):
        message["Requires-Dist"] = requirement
    message["License-Expression"] = info["license"]
    for name in info.get("license-files", []):
        message["License-File"] = name
    message.set_payload((ROOT / info["readme"]).read_bytes())
    return message


def write_wheel(dist: Path, tag: str, bundle: Path, provenance: dict) -> Path:
    info = project()
    name, version = info["name"].replace("-", "_"), info["version"]
    dist_info = f"{name}-{version}.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    result = dist / f"{name}-{version}-{tag}.whl"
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
                       json.dumps({"version": version, "tag": tag, "sources": provenance}, indent=2) + "\n")
        for license_file in info.get("license-files", []):
            wheel.writestr(f"{dist_info}/licenses/{license_file}", (ROOT / license_file).read_bytes())
        wheel.writestr(f"{dist_info}/METADATA", metadata(info).as_bytes())
        wheel.writestr(f"{dist_info}/WHEEL",
                       f"Wheel-Version: 1.0\nGenerator: gyldan-viewer\nRoot-Is-Purelib: false\nTag: {tag}\n")
        scripts = "".join(f"{script}={target}\n" for script, target in info.get("scripts", {}).items())
        wheel.writestr(f"{dist_info}/entry_points.txt", f"[console_scripts]\n{scripts}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sources", type=Path, required=True,
                        help="the wheel sources fetched by tools/fetch_sources.py --for wheel")
    parser.add_argument("--web", type=Path, required=True, help="the frontend built by tools/build_frontend.py")
    parser.add_argument("--catalog-worktree", type=Path,
                        help="build the supplier and worker from an explicit local Gyldan catalog checkout")
    parser.add_argument("--build", type=Path, default=ROOT / "build" / "wheel")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--tag", default=default_tag())
    args = parser.parse_args()
    if not re.fullmatch(r"cp312-abi3-[a-z0-9_]+", args.tag):
        parser.error("--tag must look like cp312-abi3-PLATFORM")
    sources, web = args.sources.resolve(), args.web.resolve()
    if not (web / "index.html").is_file():
        parser.error(f"{web} has no index.html. Build the frontend first.")
    marker = web / "direct-viewer.txt"
    if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != "gyldan-direct-viewer-v1":
        parser.error(f"{web} is not a Glade-only viewer build. Build the current viewer frontend first.")
    lock = json.loads((ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    catalog_source = args.catalog_worktree.resolve() if args.catalog_worktree else sources / "gyld-gyldan-db"
    if not (catalog_source / "glade-api" / "Cargo.toml").is_file() or not (catalog_source / "glade_api.py").is_file():
        parser.error(f"{catalog_source} does not contain the Gyldan catalog supplier and worker")

    build = args.build.resolve()
    bundle = build / "bundle"
    remove_tree(bundle)
    bundle.mkdir(parents=True)
    unlocked_supplier = build_binaries(build, sources, catalog_source, bundle, lock["glade"]["commit"])
    help_text = subprocess.check_output([bundle / "bin" / f"gyldan-glade-api{EXE}", "--help"])
    if b"--viewer-launch-key-file" not in help_text or b"--no-viewer-watch" not in help_text:
        parser.error("the frontend requires a supplier with browser channel support; "
                     "pass a compatible catalog checkout with --catalog-worktree")
    build_worker(catalog_source, bundle)
    shutil.copytree(web, bundle / "web")
    provenance = {name: {"commit": source["commit"], **({"tag": source["tag"]} if "tag" in source else {})}
                  for name, source in lock.items()}
    if args.catalog_worktree:
        git = ["git", "-C", str(catalog_source)]
        provenance["gyld-gyldan-db"] = {
            "commit": subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip(),
            "local_worktree": True,
            "modified": bool(subprocess.check_output([*git, "status", "--porcelain=v1"], text=True).strip()),
        }
    if unlocked_supplier:
        provenance["gyld-gyldan-db"]["supplier_glade"] = "path dependency on the fetched Glade"
    result = write_wheel(args.dist.resolve(), args.tag, bundle, provenance)
    print(f"Built {result}")


if __name__ == "__main__":
    main()
