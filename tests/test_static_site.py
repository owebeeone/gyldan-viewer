from http.client import HTTPConnection
from base64 import urlsafe_b64decode
import hmac
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from gyldan_viewer.static_site import StaticViewerServer


class StaticViewerTest(unittest.TestCase):
    launch_key = None

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.web = root / "web"
        (self.web / "assets").mkdir(parents=True)
        (self.web / "direct-viewer.txt").write_text("gyldan-direct-viewer-v1\n", encoding="ascii")
        (self.web / "index.html").write_text('<meta name="gyldan-glade-node" content="">'
                                            '<meta name="gyldan-viewer-launch" content="">', encoding="ascii")
        (self.web / "assets" / "viewer.js").write_text("export {};", encoding="ascii")
        self.key = root / "viewer.key"
        self.key.write_bytes(bytes(range(32)))
        self.server = self.enterContext(StaticViewerServer(self.web, "ws://127.0.0.1:5179/", 0,
                                                           launch_key=self.launch_key))
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join)
        self.addCleanup(self.server.shutdown)

    def request(self, path, method="GET", **headers):
        connection = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            connection.request(method, path, headers=headers)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def test_serves_assets_and_scopes_browser_connections(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b'content="ws://127.0.0.1:5179/"', body)
        self.assertIn("connect-src ws://127.0.0.1:5179;", headers["Content-Security-Policy"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, headers, body = self.request("/assets/viewer.js")
        self.assertEqual((status, headers["Content-Type"], body), (200, "text/javascript", b"export {};"))
        status, _, body = self.request("/", "HEAD")
        self.assertEqual((status, body), (200, b""))

    def test_rejects_browser_api_and_key_paths(self):
        for path in ("/api/gyld/info", "/viewer.key", "/assets/%2e%2e/%2e%2e/viewer.key", "/direct-viewer.txt"):
            with self.subTest(path=path):
                status, _, body = self.request(path)
                self.assertEqual(status, 404)
                self.assertNotIn(self.key.read_bytes(), body)
        self.assertEqual(self.request("/", Host="example.org")[0], 403)
        self.assertEqual(self.request("/api/gyld/command", "POST")[0], 501)

    def test_refuses_a_non_loopback_node(self):
        with self.assertRaises(ValueError):
            StaticViewerServer(self.web, "ws://example.org:5179/", 0)


class ManagedViewerTest(StaticViewerTest):
    launch_key = bytes(range(32))

    def test_only_top_level_browser_navigation_receives_a_fresh_grant(self):
        def launch_value(body):
            return re.search(rb'<meta name="gyldan-viewer-launch" content="([^"]*)">', body)[1]

        navigation = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        for headers in ({}, {**navigation, "Sec-Fetch-Dest": "iframe"},
                        {**navigation, "Origin": "http://example.org"}):
            self.assertEqual(launch_value(self.request("/", **headers)[2]), b"required")
        first, second = (self.request("/", **navigation) for _ in range(2))
        self.assertEqual(first[1]["Cross-Origin-Resource-Policy"], "same-origin")
        self.assertEqual(first[1]["Cache-Control"], "no-store")
        grants = [urlsafe_b64decode(launch_value(response[2]) + b"=") for response in (first, second)]
        self.assertNotEqual(grants[0], grants[1])
        for grant in grants:
            metadata, secret = grant[:24], grant[24:]
            self.assertTrue(hmac.compare_digest(secret, hmac.digest(self.launch_key,
                                                                   b"gyldan.viewer/launch/v1\0" + metadata, "sha256")))
            self.assertNotIn(self.launch_key, grant)

    def test_localhost_redirects_only_the_entry_to_the_numeric_origin(self):
        port = self.server.server_port
        alias = f"localhost:{port}"
        navigation = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        for method in ("GET", "HEAD"):
            status, headers, body = self.request("/", method, Host=alias, **navigation)
            self.assertEqual((status, body), (307, b""))
            self.assertEqual(headers["Location"], f"http://127.0.0.1:{port}/")
            self.assertEqual(headers["Cache-Control"], "no-store")
        for path, host in (("/assets/viewer.js", alias), ("/?next=https://example.org/", alias),
                           ("/", "example.org"), ("/", f"localhost.example.org:{port}"),
                           ("/", "localhost"), ("/", f"127.0.0.1:{port + 1}")):
            with self.subTest(path=path, host=host):
                status, headers, _ = self.request(path, Host=host, **navigation)
                self.assertEqual(status, 403)
                self.assertIsNone(headers["Location"])
