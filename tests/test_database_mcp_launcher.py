"""Launcher checks for the opt-in, in-process database MCP service."""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from gyldan_viewer.cli import _parser, _serve_database_mcp
from gyldan_viewer.discovery import Mount
from gyldan_viewer.runtime import Runtime, StartupError


class DatabaseMcpLauncherTest(unittest.TestCase):
    def test_launcher_flag_is_opt_in_and_independent_of_agent_service(self):
        parser = _parser()
        default = parser.parse_args(["--catalog", "fixture"])
        self.assertFalse(default.database_mcp)
        enabled = parser.parse_args(["--catalog", "fixture", "--database-mcp", "--no-agents", "--read-only"])
        self.assertTrue(enabled.database_mcp)
        self.assertTrue(enabled.no_agents)
        self.assertTrue(enabled.read_only)

    def test_standalone_supplier_remains_available_without_database_mcp(self):
        with TemporaryDirectory() as scratch:
            folder = Path(scratch)
            bundle = SimpleNamespace(supplier=folder / "standalone")
            mount = Mount("test", "project", "main", "Fixture", ())
            unsupported = Runtime(bundle, folder, mount, actor="test", read_only=True, watch=False,
                                  database_mcp=True)
            with self.assertRaisesRegex(StartupError, "embedded catalog supplier"):
                with unsupported:
                    self.fail("A standalone supplier cannot host in-process MCP")
            self.assertIsNone(unsupported.directory)

            default = Runtime(bundle, folder, mount, actor="test", read_only=True, watch=False)
            with patch.object(default, "_node", return_value="ws://127.0.0.1:1234"), \
                    patch.object(default, "_supplier") as supplier, default as services:
                self.assertIsNone(services.database_tool)
                supplier.assert_called_once()

    def test_embedded_service_exposes_its_own_tool_to_the_opt_in_launcher(self):
        with TemporaryDirectory() as scratch:
            folder = Path(scratch)
            bundle = SimpleNamespace(supplier=folder / "standalone", worker=folder / "worker.py",
                                     plugin=folder / "embedded")
            mount = Mount("test", "project", "main", "Fixture", ())
            embedded = Mock()
            factory = Mock(return_value=embedded)
            extension = Mock()
            spec = SimpleNamespace(loader=Mock())
            runtime = Runtime(bundle, folder, mount, actor="test", read_only=True, watch=False, database_mcp=True)
            with patch.dict(sys.modules, {"glade_embedded": SimpleNamespace(EmbeddedCatalog=factory)}), \
                    patch("gyldan_viewer.runtime.spec_from_file_location", return_value=spec), \
                    patch("gyldan_viewer.runtime.module_from_spec", return_value=extension), \
                    patch.object(runtime, "_node", return_value="ws://127.0.0.1:1234"), runtime as services:
                self.assertIs(services.database_tool, embedded.database_tool)
                self.assertIs(extension.start.call_args.args[4], embedded)
                self.assertTrue(factory.call_args.kwargs["read_only"])
                self.assertFalse(factory.call_args.kwargs["agents"])
            embedded.close.assert_called_once_with()

    def test_private_discovery_file_connects_only_to_its_own_running_callback(self):
        callback = Mock(return_value={"ok": True, "result": {"handles": []}})
        with TemporaryDirectory() as scratch:
            with _serve_database_mcp(Path(scratch), callback) as (url, endpoint):
                metadata = json.loads(endpoint.read_text(encoding="utf-8"))
                self.assertEqual(metadata["url"], url)
                token = metadata["token"]
                self.assertGreaterEqual(len(token), 32)
                self.assertNotIn(token, url)
                self.assertNotIn(token, str(endpoint))
                if os.name != "nt":
                    self.assertEqual(endpoint.parent.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(endpoint.stat().st_mode & 0o777, 0o600)

                address = urlsplit(url)
                self.assertEqual((address.hostname, address.path), ("127.0.0.1", "/mcp"))
                connection = HTTPConnection(address.hostname, address.port, timeout=3)
                try:
                    connection.request("POST", address.path, body=json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_handles"},
                    }), headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["result"]["structuredContent"], {"handles": []})
                finally:
                    connection.close()
                callback.assert_called_once_with("list_handles", {})
            self.assertFalse(endpoint.exists())
            self.assertFalse(endpoint.parent.exists())


if __name__ == "__main__":
    unittest.main()
