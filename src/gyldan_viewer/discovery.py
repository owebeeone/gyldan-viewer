"""Find the Gyld projects stored in a Gyldan catalog."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Role:
    id: str
    label: str


@dataclass(frozen=True)
class Mount:
    """A project together with the handle the viewer serves it from."""

    database: str
    project_id: str
    handle_id: str
    title: str
    roles: tuple[Role, ...]

    def describe(self) -> str:
        return f"{self.database}  project {self.project_id}  handle {self.handle_id}  {self.title!r}"


class DiscoveryError(Exception):
    pass


def _open(catalog, name):
    try:
        return catalog.open(name=name, read_only=True)
    except Exception as read_only_error:
        # A catalog written by an earlier alpha must be rebuilt by a writable
        # open before it can be read. Try that once before giving up.
        try:
            return catalog.open(name=name, read_only=False)
        except Exception as error:
            raise DiscoveryError(
                f"Could not open database {name!r}: {error or read_only_error}. "
                "Close any other program using this catalog and try again."
            ) from error


def _projects(handle):
    from gyldan import ObjectHandle, instance_id, query

    objects = ObjectHandle(handle)
    try:
        project_class = objects.get_class("Project")
    except Exception:
        return {}
    return {instance_id(project): project.title or instance_id(project) for project in query(project_class)}


def _roles(handle):
    from gyldan import ObjectHandle, instance_id, query

    objects = ObjectHandle(handle)
    try:
        role_class = objects.get_class("AgentRole")
    except Exception:
        return ()
    roles = [Role(instance_id(role), role.title or type(role).__name__) for role in query(role_class)]
    return tuple(sorted(roles, key=lambda role: (role.label.lower(), role.id)))


def find_mounts(catalog_path: Path, database: str | None = None) -> list[Mount]:
    """List each project at the topmost handle that holds it.

    Child handles inherit their parent's records, so a project is offered from
    the first handle where it appears, never again from that handle's children.
    """
    from gyldan_shared import Catalog

    if not catalog_path.is_dir():
        raise DiscoveryError(f"{catalog_path} is not a directory")
    catalog = Catalog(str(catalog_path))
    entries = list(catalog.databases())
    if not entries:
        raise DiscoveryError(f"{catalog_path} contains no Gyldan databases")
    names = [entry.name for entry in entries]
    if database is not None:
        if database not in names:
            raise DiscoveryError(f"Database {database!r} is not in this catalog. Found: {', '.join(names)}")
        names = [database]

    mounts = []
    for name in names:
        with _open(catalog, name) as session:
            main = session.get_handle("main")
            found = {}
            handles = list(main.iterator())
            for handle in handles:
                found[handle.get_id()] = _projects(handle)
            for handle in handles:
                inherited = set()
                for parent in handle.get_parent_ids():
                    inherited.update(found.get(parent, {}))
                for project_id, title in found[handle.get_id()].items():
                    if project_id not in inherited:
                        mounts.append(Mount(name, project_id, handle.get_id(), title, _roles(handle)))
    return mounts


def choose_mount(mounts: list[Mount], project: str | None, handle: str | None) -> Mount:
    selected = [
        mount for mount in mounts
        if (project is None or mount.project_id == project.lower())
        and (handle is None or mount.handle_id == handle.lower())
    ]
    if len(selected) == 1:
        return selected[0]
    if not mounts:
        raise DiscoveryError("The catalog has no Gyld projects")
    listing = "\n".join("  " + mount.describe() for mount in mounts)
    if not selected:
        raise DiscoveryError(f"No project matches the selection. The catalog contains:\n{listing}")
    raise DiscoveryError(f"Choose a project with --database, --project or --handle:\n{listing}")
