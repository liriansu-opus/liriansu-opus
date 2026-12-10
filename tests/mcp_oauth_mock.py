"""Localhost-only mock of a remote MCP server protected by MCP OAuth 2.1.

Used by the kmcp integration tests so the pinned mcp-remote can be
exercised end to end (discovery, dynamic registration, authorization code with
PKCE, refresh, MCP initialize) without any real service or browser.
"""

from __future__ import annotations

import itertools
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse


class MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.valid_access: set[str] = set()
        self.valid_refresh: set[str] = set()
        self.refresh_ok = True
        # Like vendors that rotate: a redeemed refresh token is never accepted again.
        self.rotate_refresh = False
        self.counter = itertools.count(1)
        self.hits: dict[str, int] = {}

    def hit(self, name: str) -> None:
        with self.lock:
            self.hits[name] = self.hits.get(name, 0) + 1

    def issue(self) -> dict[str, Any]:
        with self.lock:
            n = next(self.counter)
            access, refresh = f"mock-access-{n}", f"mock-refresh-{n}"
            self.valid_access.add(access)
            self.valid_refresh.add(refresh)
        return {"access_token": access, "token_type": "Bearer", "expires_in": 3600, "refresh_token": refresh}


def _handler(state: MockState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        @property
        def base(self) -> str:
            host, port = self.server.server_address[:2]
            return f"http://{host}:{port}"

        def _send(self, code: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
            raw = b"" if body is None else json.dumps(body).encode()
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            state.hit(f"GET {path}")
            if path.startswith("/.well-known/oauth-protected-resource"):
                self._send(200, {"resource": f"{self.base}/mcp", "authorization_servers": [self.base]})
            elif path == "/.well-known/oauth-authorization-server":
                self._send(
                    200,
                    {
                        "issuer": self.base,
                        "authorization_endpoint": f"{self.base}/authorize",
                        "token_endpoint": f"{self.base}/token",
                        "registration_endpoint": f"{self.base}/register",
                        "response_types_supported": ["code"],
                        "grant_types_supported": ["authorization_code", "refresh_token"],
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["none"],
                    },
                )
            elif path == "/authorize":
                q = parse_qs(urlparse(self.path).query)
                redirect = q["redirect_uri"][0]
                params = {"code": "mock-code", "state": q.get("state", [""])[0]}
                self._send(302, None, {"Location": f"{redirect}?{urlencode(params)}"})
            else:
                self._send(405 if path == "/mcp" else 404, {"error": "not_found"})

        def do_DELETE(self) -> None:  # noqa: N802
            self._send(200, {})

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            state.hit(f"POST {path}")
            body = self._body()
            if path == "/register":
                meta = json.loads(body or b"{}")
                meta.update({"client_id": "mock-client", "token_endpoint_auth_method": "none"})
                self._send(201, meta)
            elif path == "/token":
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                grant = form.get("grant_type")
                code_ok = grant == "authorization_code" and form.get("code") == "mock-code"
                refresh_ok = (
                    grant == "refresh_token" and state.refresh_ok and form.get("refresh_token") in state.valid_refresh
                )
                if refresh_ok and state.rotate_refresh:
                    with state.lock:
                        state.valid_refresh.discard(form.get("refresh_token"))
                if code_ok or refresh_ok:
                    self._send(200, state.issue())
                else:
                    self._send(400, {"error": "invalid_grant"})
            elif path == "/mcp":
                self._mcp(body)
            else:
                self._send(404, {"error": "not_found"})

        def _mcp(self, body: bytes) -> None:
            auth = self.headers.get("Authorization") or ""
            token = auth[len("Bearer ") :] if auth.startswith("Bearer ") else ""
            if token not in state.valid_access:
                meta = f"{self.base}/.well-known/oauth-protected-resource/mcp"
                self._send(401, {"error": "invalid_token"}, {"WWW-Authenticate": f'Bearer resource_metadata="{meta}"'})
                return
            msg = json.loads(body or b"{}")
            if "id" not in msg:
                self._send(202)
                return
            method = msg.get("method")
            if method == "initialize":
                result: Any = {
                    "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mock-mcp", "version": "1.0.0"},
                }
            elif method == "tools/list":
                result = {"tools": [{"name": "ping", "description": "ping", "inputSchema": {"type": "object"}}]}
            else:
                result = {}
            self._send(200, {"jsonrpc": "2.0", "id": msg["id"], "result": result})

    return Handler


class MockServer:
    def __init__(self) -> None:
        self.state = MockState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self.state))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def mcp_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/mcp"

    def __enter__(self) -> MockServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
