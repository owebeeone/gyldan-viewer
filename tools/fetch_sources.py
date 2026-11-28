"""Fetch exactly the source commits recorded in sources.lock.json.

    python tools/fetch_sources.py DEST [--for wheel|frontend] [--local NAME=PATH ...]

Each source lands in DEST/NAME at its recorded commit. Public repositories are
fetched over HTTPS. A private repository is fetched over SSH with the deploy
key in the GYLD_SOURCE_KEY environment variable. When a source records a tag,
the fetch fails unless the remote tag still resolves to the recorded commit.

`--local NAME=PATH` exports the recorded commit from a local checkout with
`git archive` instead of fetching it. Uncommitted edits are never included.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

from _files import remove_tree

ROOT = Path(__file__).resolve().parent.parent
KNOWN_HOSTS = ROOT / "tools" / "github-known-hosts"


def load_lock() -> dict:
    lock = json.loads((ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    for name, source in lock.items():
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise SystemExit(f"Invalid source name {name!r}")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", source["repository"]):
            raise SystemExit(f"{name}: invalid repository {source['repository']!r}")
        if not re.fullmatch(r"[0-9a-f]{40}", source["commit"]):
            raise SystemExit(f"{name}: expected a full commit hash")
        uses = source.get("used_for")
        if not uses or not set(uses) <= {"wheel", "frontend"}:
            raise SystemExit(f"{name}: used_for must list wheel, frontend or both")
    return lock


def git(*arguments, cwd=None, env=None, capture=False) -> str:
    result = subprocess.run(["git", *arguments], cwd=cwd, env=env, check=False,
                            capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip() if capture else ""


def ssh_environment(directory: Path) -> dict:
    key = os.environ.get("GYLD_SOURCE_KEY")
    if not key:
        raise SystemExit("Set GYLD_SOURCE_KEY to the deploy key for the private sources")
    identity = directory / "key"
    identity.write_text(key.strip() + "\n", encoding="ascii", newline="\n")
    identity.chmod(0o600)
    config = directory / "ssh_config"
    config.touch()
    command = shlex.join([
        "ssh", "-F", config.as_posix(), "-i", identity.as_posix(),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=30", "-o", "UserKnownHostsFile=" + KNOWN_HOSTS.as_posix(),
    ])
    return dict(os.environ, GIT_SSH_COMMAND=command, GIT_TERMINAL_PROMPT="0")


def check_tag(name: str, source: dict, url: str, env: dict):
    tag = source.get("tag")
    if not tag:
        return
    listing = git("ls-remote", url, f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}", env=env, capture=True)
    refs = dict(reversed(line.split("\t")) for line in listing.splitlines() if line)
    resolved = refs.get(f"refs/tags/{tag}^{{}}") or refs.get(f"refs/tags/{tag}")
    if resolved != source["commit"]:
        raise SystemExit(f"{name}: tag {tag} resolves to {resolved}, not the recorded {source['commit']}")


def fetch(name: str, source: dict, destination: Path):
    with tempfile.TemporaryDirectory(prefix="gyldan-viewer-key-") as keys:
        if source.get("private"):
            env = ssh_environment(Path(keys))
            url = f"git@github.com:{source['repository']}.git"
        else:
            env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
            url = f"https://github.com/{source['repository']}.git"
        check_tag(name, source, url, env)
        destination.mkdir(parents=True)
        git("init", "--quiet", cwd=destination, env=env)
        for attempt in range(3):
            result = subprocess.run(["git", "fetch", "--quiet", "--depth=1", url, source["commit"]],
                                    cwd=destination, env=env, capture_output=True, text=True)
            if result.returncode == 0:
                break
        else:
            raise SystemExit(f"{name}: git fetch failed: {result.stderr.strip()}")
        git("checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=destination, env=env)
    actual = git("rev-parse", "HEAD", cwd=destination, capture=True)
    if actual != source["commit"]:
        raise SystemExit(f"{name}: fetched {actual}, expected {source['commit']}")


def export_local(name: str, source: dict, checkout: Path, destination: Path):
    commit = source["commit"]
    try:
        git("-C", str(checkout), "cat-file", "-e", f"{commit}^{{commit}}")
    except SystemExit:
        raise SystemExit(f"{checkout} does not contain {name} commit {commit}. Fetch it first.") from None
    destination.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(checkout), "archive", "--format=tar", commit],
                             check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(destination)], input=archive, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--for", dest="purpose", choices=("wheel", "frontend"),
                        help="fetch only the sources one build stage needs")
    parser.add_argument("--local", action="append", default=[], metavar="NAME=PATH",
                        help="export this source from a local checkout instead of fetching it")
    args = parser.parse_args()
    lock = load_lock()
    local = {}
    for item in args.local:
        name, _, path = item.partition("=")
        if name not in lock or not path:
            parser.error(f"--local must be NAME=PATH with NAME one of {', '.join(lock)}")
        local[name] = Path(path).expanduser().resolve()

    destination = args.destination.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    for name, source in lock.items():
        if args.purpose and args.purpose not in source["used_for"]:
            continue
        target = destination / name
        remove_tree(target)
        if name in local:
            export_local(name, source, local[name], target)
        else:
            fetch(name, source, target)
        print(f"{name} {source['commit']}", flush=True)


if __name__ == "__main__":
    main()
