"""Exercise database MCP and Glade against the same embedded test catalog."""

from argparse import ArgumentParser
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen


WORKSPACE = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WORKSPACE / "gyld-gyldan-db"), str(WORKSPACE / "gyldan-viewer" / "src")]

from gyldan import ObjectHandle, instance_id
from gyldan_shared import Catalog

from gyldan_viewer.agents import _CommandChannel
from gyldan_viewer.database_mcp import DatabaseMcpServer
from gyldan_viewer.discovery import choose_mount, find_mounts
from gyldan_viewer.runtime import Bundle, COMMAND_SHARE, Runtime
from ontology import install_ontology


PROTOCOL_VERSION = "2025-11-25"


def seed(catalog, durability):
    with Catalog(catalog).create("database-mcp", directory_durability=durability) as database:
        main = database.get_handle("main")
        objects = ObjectHandle(main)
        install_ontology(objects)
        with objects.transaction():
            project = objects.create("Project", title="Database MCP proof")
            component = objects.create("Component", project=project, title="Existing component", responsibility="Before")
        return main.get_id(), instance_id(project), instance_id(component), instance_id(objects.get_concept("Component"))


def exercise(services, handle_id, project_id, component_id, concept_id):
    token = secrets.token_urlsafe(32)
    with DatabaseMcpServer(0, token, services.database_tool) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
        sequence = 0

        def call(method, params=None, *, notification=False, auth=True):
            nonlocal sequence
            sequence += 1
            message = {"jsonrpc": "2.0", "method": method}
            if not notification:
                message["id"] = sequence
            if params is not None:
                message["params"] = params
            headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                       "MCP-Protocol-Version": PROTOCOL_VERSION}
            if auth:
                headers["Authorization"] = f"Bearer {token}"
            request = Request(url, data=json.dumps(message).encode("utf-8"), headers=headers)
            with urlopen(request, timeout=15) as response:
                if notification:
                    assert response.status == 202 and response.read() == b""
                    return None
                reply = json.load(response)
            assert reply["id"] == sequence and "error" not in reply, reply
            return reply["result"]

        def tool(name, arguments, *, error=False):
            result = call("tools/call", {"name": name, "arguments": arguments})
            assert result.get("isError", False) is error, result
            return result.get("structuredContent")

        try:
            try:
                call("tools/list", auth=False)
            except HTTPError as error:
                assert error.code == 401, error.code
            else:
                raise AssertionError("Database tools were visible without the endpoint credential")
            initialized = call("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                              "clientInfo": {"name": "database-mcp-smoke", "version": "1"}})
            assert initialized["protocolVersion"] == PROTOCOL_VERSION
            call("notifications/initialized", notification=True)
            assert {item["name"] for item in call("tools/list")["tools"]} == {
                "list_handles", "describe_schema", "query_records", "get_record", "transact",
            }

            handles = tool("list_handles", {})
            assert handles["mounted_handle"] == handle_id
            assert any(item["id"] == handle_id and not item["read_only"] for item in handles["handles"])
            schema = tool("describe_schema", {"handle_id": handle_id, "concept": "Component"})
            component = next(item for item in schema["concepts"] if item["name"] == "Component")
            assert {field["name"] for field in component["fields"]} >= {"title", "responsibility", "project"}
            original = tool("get_record", {"handle_id": handle_id, "record_id": component_id})
            assert original["fields"]["responsibility"] == "Before"

            committed = tool("transact", {"handle_id": handle_id, "operations": [
                {"op": "update", "record_id": component_id, "expected_revision": original["revision"],
                 "fields": {"title": "Renamed through MCP"}},
                {"op": "create", "concept": "Component", "fields": {
                    "title": "Created through MCP", "responsibility": "Live database check", "project": {"$ref": project_id},
                }},
            ]})
            updated, created = committed["operations"]
            assert updated["id"] == component_id and updated["revision"] != original["revision"]
            created_id = created["id"]
            query = {"handle_id": handle_id, "concept": "Component", "fields": ["title"],
                     "where": [{"field": "project", "op": "eq", "value": {"$ref": project_id}}],
                     "order": [{"field": "title", "direction": "asc"}], "limit": 1}
            first = tool("query_records", query)
            assert first["items"][0]["id"] == created_id and first["next_after"] == created_id
            second = tool("query_records", {**query, "after": first["next_after"]})
            assert second["items"][0]["fields"] == {"title": "Renamed through MCP"} and second["next_after"] is None

            tool("transact", {"handle_id": handle_id, "operations": [
                {"op": "update", "record_id": component_id, "expected_revision": updated["revision"],
                 "fields": {"responsibility": "Must roll back"}},
                {"op": "update", "record_id": created_id, "expected_revision": original["revision"],
                 "fields": {"title": "Stale update"}},
            ]}, error=True)
            after = tool("get_record", {"handle_id": handle_id, "record_id": component_id})
            assert after["revision"] == updated["revision"] and after["fields"]["responsibility"] == "Before"

            channel = _CommandChannel(services.supplier, services.key_file, COMMAND_SHARE, services.command_node)
            try:
                seen = channel.call({"v": 1, "op": "concept.record", "args": {
                    "concept_id": concept_id, "record_id": component_id,
                }})
            finally:
                channel.close()
            assert seen["ok"] and seen["result"]["title"] == "Renamed through MCP", seen
            return created_id
        finally:
            server.shutdown()
            thread.join()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path, help="the wheel build's extracted bundle directory")
    parser.add_argument("--directory-durability", choices=("required", "allow_best_effort"), default="required")
    args = parser.parse_args()
    bundle = Bundle(args.bundle.resolve(strict=True))
    with TemporaryDirectory(prefix="gyldan-database-mcp-") as scratch:
        catalog = Path(scratch) / "catalog"
        handle_id, project_id, component_id, concept_id = seed(catalog, args.directory_durability)
        mount = choose_mount(find_mounts(catalog), None, None)
        with Runtime(bundle, catalog, mount, actor="database-mcp-smoke", read_only=False, watch=True,
                     database_mcp=True) as services:
            created_id = exercise(services, handle_id, project_id, component_id, concept_id)
        with Catalog(catalog).open(name="database-mcp", read_only=True) as database:
            records = ObjectHandle(database.get_handle("main"))
            assert records.get(component_id).title == "Renamed through MCP"
            assert records.get(component_id).responsibility == "Before"
            assert records.get(created_id).title == "Created through MCP"
    print("Verified MCP discovery, native query and transaction, rollback, Glade visibility, and persistence.")


if __name__ == "__main__":
    main()
