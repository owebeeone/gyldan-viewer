"""Loopback static delivery for the direct Glade viewer."""

from __future__ import annotations

import argparse
from base64 import urlsafe_b64encode
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from mimetypes import guess_type
from pathlib import Path
import re
import secrets
import time
from urllib.parse import unquote, urlsplit


NODE_ADDRESS = re.compile(r"ws://127\.0\.0\.1:([1-9][0-9]{0,4})/?")
NODE_META = re.compile(rb'(<meta name="gyldan-glade-node" content=")[^"]*(")')
LAUNCH_META = re.compile(rb'(<meta name="gyldan-viewer-launch" content=")[^"]*(")')


def _browser_grant(key: bytes) -> bytes:
    metadata = secrets.token_bytes(16) + (int(time.time()) + 90).to_bytes(8, "big")
    proof = hmac.digest(key, b"gyldan.viewer/launch/v1\0" + metadata, "sha256")
    return urlsafe_b64encode(metadata + proof).rstrip(b"=")


class StaticViewerServer(ThreadingHTTPServer):
    def __init__(self, web: Path, node: str, port: int, *, launch_key: bytes | None = None):
        self.web = web.resolve(strict=True)
        if (self.web / "direct-viewer.txt").read_text(encoding="ascii").strip() != "gyldan-direct-viewer-v1":
            raise ValueError("A Glade-only viewer build is required")
        if not (match := NODE_ADDRESS.fullmatch(node)) or int(match[1]) > 65535:
            raise ValueError("The Glade address must be ws://127.0.0.1:PORT")
        authority = f"ws://127.0.0.1:{match[1]}"
        self.index, occurrences = NODE_META.subn(
            lambda found: found[1] + authority.encode("ascii") + b"/" + found[2],
            (self.web / "index.html").read_bytes(),
        )
        if occurrences != 1:
            raise ValueError("The direct viewer's Glade address metadata is missing or ambiguous")
        if launch_key is not None and (len(launch_key) != 32 or len(LAUNCH_META.findall(self.index)) != 1):
            raise ValueError("The viewer launch requires a 32-byte key and a direct build with launch metadata")
        self.launch_key = launch_key
        self.policy = ("default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
                       "img-src 'self' data: blob:; font-src 'self'; worker-src 'self' blob:; "
                       f"connect-src {authority}; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        super().__init__(("127.0.0.1", port), StaticViewerHandler)


class StaticViewerHandler(BaseHTTPRequestHandler):
    server: StaticViewerServer

    def do_HEAD(self):
        self.serve_asset(send_body=False)

    def do_GET(self):
        self.serve_asset(send_body=True)

    def serve_asset(self, *, send_body: bool):
        port = self.server.server_address[1]
        host = f"127.0.0.1:{port}"
        alias = f"localhost:{port}"
        allowed = {host, alias} if self.server.launch_key is None else {host}
        authorities = self.headers.get_all("Host", [])
        if self.server.launch_key is not None and authorities == [alias] and self.path == "/":
            self.send_response(307)
            self.send_header("Location", f"http://{host}/")
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            return
        if len(authorities) != 1 or authorities[0] not in allowed:
            self.send_error(403)
            return
        try:
            target = urlsplit(self.path)
        except ValueError:
            self.send_error(404)
            return
        if target.scheme or target.netloc:
            self.send_error(404)
            return
        path = unquote(target.path)
        if path in {"/", "/index.html"}:
            body = self.server.index
            key = self.server.launch_key
            if key is not None:
                navigation = (self.headers.get("Sec-Fetch-Mode") == "navigate"
                              and self.headers.get("Sec-Fetch-Dest") == "document"
                              and self.headers.get("Origin") in {None, f"http://{host}"})
                grant = _browser_grant(key) if send_body and navigation else b"required"
                body = LAUNCH_META.sub(lambda found: found[1] + grant + found[2], body)
            mime = "text/html; charset=utf-8"
        else:
            parts = path.lstrip("/").split("/")
            if any(part in {"", ".", ".."} or any(char in part for char in "\\:\x00") for part in parts):
                self.send_error(404)
                return
            if parts[0] not in {"assets", "wallpapers"} and parts != ["favicon.png"]:
                self.send_error(404)
                return
            try:
                asset = self.server.web.joinpath(*parts).resolve()
                if not asset.is_relative_to(self.server.web) or not asset.is_file():
                    self.send_error(404)
                    return
                body = asset.read_bytes()
            except OSError:
                self.send_error(404)
                return
            mime = "text/javascript" if asset.suffix in {".js", ".mjs"} else guess_type(asset.name)[0]
        self.send_response(200)
        self.send_header("Content-Type", mime or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self.server.policy)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web", required=True, type=Path)
    parser.add_argument("--glade-node", required=True)
    parser.add_argument("--port", default=0, type=int)
    args = parser.parse_args()
    with StaticViewerServer(args.web, args.glade_node, args.port) as server:
        print(f"Direct viewer listening at http://127.0.0.1:{server.server_address[1]}/", flush=True)
        server.serve_forever()
