#!/usr/bin/env python3
"""Minimal zero-daemon MCP stdio-to-Streamable-HTTP bridge with in-memory auth.

Used by harnesses that support stdio MCP servers but lack a native dynamic
headers_helper (e.g. Antigravity). Reads newline-delimited JSON-RPC 2.0 frames
from stdin, forwards them to a remote Streamable HTTP MCP endpoint with auth
headers resolved in memory via mcp-headers-helper.py, and writes responses back
to stdout. Exits cleanly on stdin EOF.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

HELPER_PATH = Path(__file__).resolve().with_name("mcp-headers-helper.py")


def _load_helper_module() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_headers_helper", HELPER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load helper module from {HELPER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_sse_messages(raw_text: str) -> list[str]:
    """Extract JSON-RPC payload strings from a text/event-stream response body."""
    messages: list[str] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line == "":
            if data_lines:
                messages.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)
    if data_lines:
        messages.append("\n".join(data_lines))
    return [m for m in messages if m.strip()]


class StreamableHttpBridge:
    """Forwards JSON-RPC 2.0 messages over Streamable HTTP with lazy auth refresh."""

    def __init__(
        self,
        url: str,
        headers_provider: Any,
        *,
        timeout: float = 60.0,
    ) -> None:
        self.url = url
        self._headers_provider = headers_provider
        self._timeout = timeout
        self._auth_headers: dict[str, str] | None = None
        self.session_id: str | None = None

    def _get_auth_headers(self, *, refresh: bool = False) -> dict[str, str]:
        if refresh or self._auth_headers is None:
            self._auth_headers = dict(self._headers_provider())
        return self._auth_headers

    def send_message(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        for attempt in range(2):
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            headers.update(self._get_auth_headers(refresh=attempt > 0))
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                    sid = resp.headers.get("Mcp-Session-Id")
                    if sid:
                        self.session_id = sid
                    if resp.status in (202, 204):
                        return []
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    if not raw:
                        return []
                    ctype = (resp.headers.get("Content-Type") or "").lower()
                    if "text/event-stream" in ctype or (not raw.startswith("{") and "data:" in raw):
                        out: list[dict[str, Any]] = []
                        for item in parse_sse_messages(raw):
                            parsed = json.loads(item)
                            if isinstance(parsed, dict):
                                out.append(parsed)
                        return out
                    parsed = json.loads(raw)
                    return [parsed] if isinstance(parsed, dict) else []
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and attempt == 0:
                    continue
                if "id" not in payload:
                    return []
                return [
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "error": {"code": -32000, "message": f"Remote MCP HTTP error {exc.code}"},
                    }
                ]
            except Exception as exc:
                if "id" not in payload:
                    return []
                return [
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "error": {"code": -32000, "message": f"Remote MCP transport error: {type(exc).__name__}"},
                    }
                ]
        return []


def run_stdio_loop(bridge: StreamableHttpBridge, stdin: Any, stdout: Any) -> int:
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        for reply in bridge.send_message(msg):
            stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stdout.flush()
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MCP stdio-to-Streamable-HTTP bridge.")
    parser.add_argument("server", help="Server name defined in the private MCP config.")
    parser.add_argument("--config", type=Path, default=None, help="Path to private MCP config JSON.")
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP request timeout in seconds.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        servers = config.get("servers") or {}
        if args.server not in servers:
            print(f"mcp-stdio-bridge error: unknown server '{args.server}'", file=sys.stderr)
            return 1
        url = str(servers[args.server]["url"])
    except Exception as exc:
        print(f"mcp-stdio-bridge error: {exc}", file=sys.stderr)
        return 1

    bridge = StreamableHttpBridge(
        url,
        lambda: helper.resolve_headers(args.server, config),
        timeout=args.timeout,
    )
    return run_stdio_loop(bridge, sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
