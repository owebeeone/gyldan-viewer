"""Run the generated-view browser check against a disposable catalog."""

from argparse import ArgumentParser
import json
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

WORKSPACE = Path(__file__).resolve().parents[2]
CLIENT = WORKSPACE / "gyld-gyldan-db"
sys.path[:0] = [str(CLIENT), str(WORKSPACE / "gyldan-viewer" / "src")]

from glade_api import Worker
from gyldan import ObjectHandle, concept, instance_id, query
from gyldan_core.validation import value
from gyldan_shared import Catalog
from gyldan_viewer.discovery import choose_mount, find_mounts
from gyldan_viewer.runtime import Runtime
from gyldan_viewer.static_site import StaticViewerServer
from ontology import Feature, install_ontology
from work_context import Project


@concept
class OverlayFinding:
    title: str
    observation: str
    project: Project
    feature: Feature


def seed(path, durability):
    with Catalog(path).create("generated-views", directory_durability=durability) as database:
        main = database.get_handle("main")
        objects = ObjectHandle(main)
        install_ontology(objects)
        with objects.transaction():
            project = objects.create("Project", title="Generated views project")
            task = objects.create("WorkItem", project=project, title="Check the generated view",
                                  objective="Render fields from the effective concept", status="pending")
            role = objects.create("Manager", title="Project manager")
            objects.create("Assignment", task=task, role=role)
            objects.create("WorkItemEvent", task=task, author="Fixture",
                           recorded_at="2026-01-01T00:00:00Z", note="Initial history entry")
            requirement = objects.create(
                "Requirement", project=project, statement="Show saved task notes",
                acceptance_criteria="The task view includes saved notes.",
                priority="must-have", status="pending",
            )
            document = objects.create("RequirementsDocument", project=project, title="Viewer requirements",
                                      description="Requirements for the generated task view.",
                                      body="A disposable test document.")
            document.requirements = [requirement]
            feature = objects.create("Feature", project=project, title="Live Feature",
                                     description="Initial description", outcome="Initial outcome")
            issue = objects.create("Issue", project=project, title="Slow reload", severity="urgent",
                                   status="draft", description="Reloading takes several seconds")
            offline = objects.create("Feature", project=project, title="Offline Feature")
            linked = objects.create("Requirement", project=project, statement="Link me to a feature",
                                    acceptance_criteria="It names its feature.", status="draft")
        task_id = instance_id(task)
        worker = Worker(main, project_id=instance_id(project), actor="fixture", database=database)
        reply = worker.handle_request(json.dumps({
            "v": 1, "op": "handle.create", "request_id": str(uuid4()),
            "args": {"label": "Probe overlay", "mode": "overlay"},
        }))
        assert reply["ok"], reply
        branch_id = reply["result"]["records"]["handle"]
        branch = next(child for child in main.iterator() if child.get_id() == branch_id)
        branch_objects = ObjectHandle(branch)
        with branch_objects.transaction():
            work = branch_objects.get_concept("WorkItem")
            work.properties["probe_only"] = branch_objects.create(
                "property", name="probe_only", property_type="string", required=False,
            )
            branch_objects.define(OverlayFinding)
            # Only the overlay restricts severity, so its editor offers choices.
            branch_objects.get_concept("Issue").properties["severity"].validator = \
                value.in_(("low", "medium", "high")).to_json()
        with branch_objects.transaction():
            branch_objects.get(task_id).probe_only = "Only on the overlay"
            related_feature = branch_objects.get(instance_id(feature))
            branch_objects.create("OverlayFinding", title="Overlay browser record", observation="Generated from the overlay schema",
                                  project=branch_objects.get(instance_id(project)), feature=related_feature)
            other = branch_objects.create("Project", title="Other project")
            foreign = branch_objects.create("OverlayFinding", title="Foreign browser record", observation="Foreign overlay reference",
                                            project=other, feature=related_feature)
        concept_id = instance_id(branch_objects.get_concept("OverlayFinding"))
        result = worker.handle_request(json.dumps({"v": 1, "op": "concept.record", "handle_id": branch_id, "args": {
            "concept_id": concept_id, "record_id": instance_id(foreign),
        }}))
        assert result["error"]["code"] == "unavailable", result
        return task_id, instance_id(feature), instance_id(issue), instance_id(offline), instance_id(linked), branch_id


def main():
    parser = ArgumentParser(description=__doc__)
    for option in ("node", "supplier", "web", "chrome"):
        parser.add_argument(f"--{option}", type=Path, required=True)
    parser.add_argument("--plugin", type=Path, help="exercise the embedded supplier used by the installed viewer")
    parser.add_argument("--directory-durability", choices=("required", "allow_best_effort"), default="required")
    args = parser.parse_args()
    bundle = SimpleNamespace(
        node=args.node.resolve(strict=True), supplier=args.supplier.resolve(strict=True),
        web=args.web.resolve(strict=True), worker=CLIENT / "glade_api.py", app=CLIENT / "glade-api/gyldan-api.glade",
        plugin=args.plugin.resolve(strict=True) if args.plugin else None,
    )
    chrome = args.chrome.resolve(strict=True)
    with TemporaryDirectory(prefix="gyld-generated-views-") as scratch:
        catalog = Path(scratch) / "catalog"
        task_id, feature_id, issue_id, offline_id, linked_id, branch_id = seed(catalog, args.directory_durability)
        project_mount = next(mount for mount in find_mounts(catalog) if mount.title == "Generated views project")
        mount = choose_mount([project_mount], None, None)
        with Runtime(bundle, catalog, mount, actor="generated-views-test", read_only=False, watch=True) as services:
            with StaticViewerServer(bundle.web, services.command_node, 0,
                                    launch_key=services.viewer_launch_key_file.read_bytes()) as site:
                server = Thread(target=site.serve_forever)
                server.start()
                try:
                    host, port = site.server_address
                    command = ["node", WORKSPACE / "gyld-gyldan-ui/scripts/test-generated-views.mjs",
                               f"http://{host}:{port}/", services.command_node, services.supplier,
                               services.key_file, task_id, chrome]
                    run(command, check=True, timeout=120)
                finally:
                    site.shutdown()
                    server.join()
        with Catalog(catalog).open(name="generated-views", read_only=True) as reopened:
            objects = ObjectHandle(reopened.get_handle("main"))
            requirements = query(objects.get_class("Requirement"))
            saved = "Show saved task notes after another session saves"
            rows = list(requirements.where(requirements.statement == saved))
            assert len(rows) == 1 and rows[0].priority == "must-have"
            assert rows[0].feature is not None and instance_id(rows[0].feature) == feature_id, rows[0].feature
            task = objects.get(task_id)
            assert task.title == "Updated generated work item"
            assert task.objective == "Update instructions from the generated work item"
            events = query(objects.get_class("WorkItemEvent"))
            assert any(event.note == "An independently committed history note" for event in events.where(events.task == task))
            overlay = next(child for child in reopened.get_handle("main").iterator() if child.get_id() == branch_id)
            feature = ObjectHandle(overlay).get(feature_id)
            assert feature.title == "Title saved by second browser"
            assert feature.outcome == "Outcome from first browser"
            assert feature.description == "Description saved after convergence"
            assert objects.get(feature_id).outcome == "Initial outcome"
            issue = ObjectHandle(overlay).get(issue_id)
            assert issue.title == "Slow reload on the overlay", issue.title
            assert issue.severity == "high", issue.severity
            assert issue.status == "current", issue.status
            assert issue.description == "Description kept by the first browser", issue.description
            original = objects.get(issue_id)
            assert (original.title, original.severity, original.status) == ("Slow reload", "urgent", "draft")
            linked = ObjectHandle(overlay).get(linked_id)
            assert linked.feature is not None and instance_id(linked.feature) == offline_id, linked.feature
            assert linked.status == "current", linked.status
            assert objects.get(linked_id).feature is None
    print("Verified the generated task, requirements, Feature, Issue, and reference saves after reopening the catalog.")


if __name__ == "__main__":
    main()
