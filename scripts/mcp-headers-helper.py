#!/usr/bin/env python3
"""In-memory MCP HTTP header helper backed by macOS Login Keychain (or env).

Reads server definitions from a private local config (default:
~/.config/agents/mcp-private.json), fetches secrets strictly in memory, and
prints a JSON object of HTTP headers to stdout for Claude Code (headersHelper),
Codex (http_headers_helper), and Grok (headers_helper).

Never writes secrets to disk, never places secrets in argv, and refuses to emit
secrets directly to an interactive TTY.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pwd
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_CONFIG = Path.home() / ".config" / "agents" / "mcp-private.json"
DEFAULT_SERVICE = "agent.secrets"
DEFAULT_OAUTH_BRIDGE_DIR = "~/.mcp-auth/shared"
DEFAULT_OAUTH_BRIDGE_WRAPPER = "~/.local/bin/kmcp"
# mcp-remote stores OAuth state under $MCP_REMOTE_CONFIG_DIR/mcp-remote-v<store version>/.
MCP_REMOTE_STORE_SUBDIR = "mcp-remote-v1"
# mcp-remote treats a token as expired this many ms before expires_at.
MCP_REMOTE_EXPIRY_MARGIN_MS = 60_000
SECURITY_BIN = "/usr/bin/security"
KEY_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


class HelperError(RuntimeError):
    """Raised when configuration or secret resolution fails (never embeds secret values)."""


def default_keychain_path() -> str:
    env_kc = os.environ.get("KSECRET_KEYCHAIN")
    if env_kc:
        return env_kc
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    kc = os.path.join(real_home, "Library", "Keychains", "login.keychain-db")
    if os.path.exists(kc):
        return kc
    return kc


def validate_key_name(name: str) -> str:
    if not isinstance(name, str) or not KEY_NAME_RE.match(name):
        raise HelperError(f"Invalid secret key name: {name!r}")
    return name


def load_private_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or Path(os.environ.get("MCP_PRIVATE_CONFIG", str(DEFAULT_CONFIG))).expanduser()
    if not path.is_file():
        raise HelperError(f"Private MCP config not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HelperError(f"Failed to read private MCP config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise HelperError(f"Private MCP config must be a JSON object: {path}")
    return data


def _use_env_backend() -> bool:
    backend = os.environ.get("MCP_SECRET_BACKEND", "").strip().lower()
    if backend == "env":
        return True
    if backend == "keychain":
        return False
    return sys.platform != "darwin" or not os.path.exists(SECURITY_BIN)


def has_secret(key: str, *, service: str, keychain: str | None = None) -> bool:
    """Metadata-only existence check; never reads the secret payload."""
    validate_key_name(key)
    if _use_env_backend():
        return bool(os.environ.get(key))
    kc = keychain or default_keychain_path()
    res = subprocess.run(
        [SECURITY_BIN, "find-generic-password", "-s", service, "-a", key, kc],
        text=True,
        capture_output=True,
        check=False,
    )
    return res.returncode == 0


def read_secret(key: str, *, service: str, keychain: str | None = None) -> str:
    """Read a secret into memory from Login Keychain or env."""
    validate_key_name(key)
    if _use_env_backend():
        val = os.environ.get(key, "")
        if not val:
            raise HelperError(f"Secret '{key}' not found in environment.")
        return val
    kc = keychain or default_keychain_path()
    res = subprocess.run(
        [SECURITY_BIN, "find-generic-password", "-g", "-s", service, "-a", key, kc],
        text=True,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        raise HelperError(f"Secret '{key}' unavailable in Keychain (service={service}, rc={res.returncode}).")
    for line in res.stderr.splitlines():
        if line.startswith("password: "):
            rest = line[len("password: ") :]
            if rest.startswith("0x"):
                hex_part = rest[2:].split()[0]
                try:
                    return bytes.fromhex(hex_part).decode("utf-8")
                except Exception as exc:
                    raise HelperError(f"Failed to decode secret '{key}' from Keychain.") from exc
            if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
                return rest[1:-1]
            raise HelperError(f"Unexpected Keychain password format for '{key}'.")
    raise HelperError(f"Keychain returned no password payload for '{key}'.")


def mcp_remote_server_hash(server_url: str) -> str:
    """Hash mcp-remote uses to name its per-server files.

    Mirrors getServerUrlHash() in mcp-remote 0.18.x for the plain invocation
    `mcp-remote <url> <port>`: with no --resource, --header, authorize params,
    client metadata URL, token endpoint, or authorization server override, the
    hash input is the server URL string exactly as passed on argv.
    """
    return hashlib.md5(server_url.encode("utf-8")).hexdigest()


def oauth_tokens_path(server_url: str, config_dir: str | Path) -> Path:
    base = Path(os.path.expanduser(str(config_dir)))
    return base / MCP_REMOTE_STORE_SUBDIR / f"{mcp_remote_server_hash(server_url)}_tokens.json"


def oauth_tokens_status(tokens_path: Path, *, now_ms: int | None = None) -> tuple[bool, str]:
    """Return (usable, reason) for an mcp-remote tokens.json. Never returns token values.

    Same rule as mcp-remote's hasUsableTokens(): a token past expires_at (minus
    the 60 s margin) is usable only when a refresh_token is present.
    """
    if not tokens_path.is_file():
        return False, "no tokens file yet"
    try:
        data = json.loads(tokens_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, "tokens file is not valid JSON"
    if not isinstance(data, dict):
        return False, "tokens file is not a JSON object"
    access = data.get("access_token")
    refresh = data.get("refresh_token")
    has_access = isinstance(access, str) and bool(access.strip())
    has_refresh = isinstance(refresh, str) and bool(refresh.strip())
    if not has_access and not has_refresh:
        return False, "tokens file has no access_token or refresh_token"
    expires_at = data.get("expires_at")
    if isinstance(expires_at, int | float) and not isinstance(expires_at, bool):
        current = int(time.time() * 1000) if now_ms is None else now_ms
        if current >= expires_at - MCP_REMOTE_EXPIRY_MARGIN_MS and not has_refresh:
            return False, "access token expired and no refresh_token"
    return True, "signed in"


def oauth_bridge_settings(config: dict[str, Any]) -> dict[str, str]:
    """Expanded paths for the shared mcp-remote OAuth bridge (no secrets involved)."""
    raw = config.get("oauth_bridge") or {}
    if not isinstance(raw, dict):
        raise HelperError("oauth_bridge must be a JSON object")
    out = {
        "wrapper": os.path.expanduser(str(raw.get("wrapper", DEFAULT_OAUTH_BRIDGE_WRAPPER))),
        "config_dir": os.path.expanduser(str(raw.get("config_dir", DEFAULT_OAUTH_BRIDGE_DIR))),
    }
    if raw.get("command"):
        out["command"] = os.path.expanduser(str(raw["command"]))
    if raw.get("node"):
        out["node"] = os.path.expanduser(str(raw["node"]))
    if raw.get("version"):
        out["version"] = str(raw["version"])
    return out


def oauth_bridge_server(server_name: str, config: dict[str, Any]) -> tuple[str, int]:
    """Return (url, callback_port) for an oauth_bridge server."""
    servers = config.get("servers") or {}
    if server_name not in servers:
        raise HelperError(f"Unknown MCP server: {server_name}")
    srv = servers[server_name]
    auth = srv.get("auth") or {}
    if auth.get("type") != "oauth_bridge":
        raise HelperError(f"Server '{server_name}' does not use auth.type 'oauth_bridge'")
    url = srv.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HelperError(f"Server '{server_name}' must define a non-empty 'url'")
    port = auth.get("callback_port")
    if not isinstance(port, int) or isinstance(port, bool) or not (1024 <= port <= 65535):
        raise HelperError(f"Server '{server_name}' needs auth.callback_port in 1024-65535")
    return url, port


def oauth_bridge_config_dir(server_name: str, config: dict[str, Any]) -> str:
    """Token directory for one oauth_bridge server: its own auth.config_dir, else the shared one.

    mcp-remote names token files by URL only, so two servers on the same URL
    (for example two projects of one vendor) each need their own directory.
    """
    servers = config.get("servers") or {}
    auth = (servers.get(server_name) or {}).get("auth") or {}
    own = auth.get("config_dir")
    if own is not None:
        if not isinstance(own, str) or not own.strip():
            raise HelperError(f"Server '{server_name}' auth.config_dir must be a non-empty string")
        return os.path.expanduser(own)
    return oauth_bridge_settings(config)["config_dir"]


def oauth_bridge_status(server_name: str, config: dict[str, Any]) -> tuple[bool, str]:
    url, _port = oauth_bridge_server(server_name, config)
    return oauth_tokens_status(oauth_tokens_path(url, oauth_bridge_config_dir(server_name, config)))


def required_keys_for_server(server_cfg: dict[str, Any]) -> list[str]:
    auth = server_cfg.get("auth") or {}
    auth_type = auth.get("type", "none")
    if auth_type in ("none", "oauth_bridge"):
        return []
    if auth_type == "keychain_headers":
        headers_map = auth.get("headers") or {}
        return [validate_key_name(k) for k in headers_map.values()]
    if auth_type == "bearer":
        return [validate_key_name(auth["key"])]
    if auth_type == "basic":
        return [validate_key_name(auth["username_key"]), validate_key_name(auth["password_key"])]
    raise HelperError(f"Unsupported auth type: {auth_type!r}")


def check_server_ready(
    server_name: str,
    config: dict[str, Any],
    *,
    has_fn: Any = None,
) -> tuple[bool, list[str]]:
    servers = config.get("servers") or {}
    if server_name not in servers:
        raise HelperError(f"Unknown MCP server: {server_name}")
    if (servers[server_name].get("auth") or {}).get("type") == "oauth_bridge":
        usable, reason = oauth_bridge_status(server_name, config)
        return (True, []) if usable else (False, [f"oauth: {reason}"])
    service = os.environ.get("KSECRET_SERVICE") or config.get("keychain_service") or DEFAULT_SERVICE
    checker = has_fn or (lambda k: has_secret(k, service=service))
    missing = [key for key in required_keys_for_server(servers[server_name]) if not checker(key)]
    return (len(missing) == 0, missing)


def resolve_headers(
    server_name: str,
    config: dict[str, Any],
    *,
    read_fn: Any = None,
) -> dict[str, str]:
    servers = config.get("servers") or {}
    if server_name not in servers:
        raise HelperError(f"Unknown MCP server: {server_name}")
    server_cfg = servers[server_name]
    service = os.environ.get("KSECRET_SERVICE") or config.get("keychain_service") or DEFAULT_SERVICE
    reader = read_fn or (lambda k: read_secret(k, service=service))

    headers: dict[str, str] = {}
    static_headers = server_cfg.get("static_headers") or {}
    for k, v in static_headers.items():
        headers[str(k)] = str(v)

    auth = server_cfg.get("auth") or {}
    auth_type = auth.get("type", "none")
    if auth_type == "none":
        return headers
    if auth_type == "oauth_bridge":
        raise HelperError(f"Server '{server_name}' authenticates through the OAuth bridge, not HTTP headers.")
    if auth_type == "keychain_headers":
        for hdr_name, key_name in (auth.get("headers") or {}).items():
            headers[str(hdr_name)] = reader(validate_key_name(key_name))
        return headers
    if auth_type == "bearer":
        token = reader(validate_key_name(auth["key"]))
        hdr_name = str(auth.get("header", "Authorization"))
        prefix = str(auth.get("prefix", "Bearer "))
        headers[hdr_name] = f"{prefix}{token}"
        return headers
    if auth_type == "basic":
        user = reader(validate_key_name(auth["username_key"]))
        pwd_val = reader(validate_key_name(auth["password_key"]))
        encoded = base64.b64encode(f"{user}:{pwd_val}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {encoded}"
        return headers
    raise HelperError(f"Unsupported auth type: {auth_type!r}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Emit MCP HTTP headers from Keychain as JSON.")
    parser.add_argument("server", help="Server name defined in the private MCP config.")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to private MCP config JSON (default: ~/.config/agents/mcp-private.json).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Metadata-only check that required secret keys exist (never prints secret values).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_private_config(args.config)
        if args.check:
            ready, missing = check_server_ready(args.server, config)
            print(json.dumps({"server": args.server, "ready": ready, "missing": missing}))
            return 0 if ready else 1
        if sys.stdout.isatty():
            print(
                "Refusing to emit secret headers to an interactive terminal.",
                file=sys.stderr,
            )
            return 2
        headers = resolve_headers(args.server, config)
    except HelperError as exc:
        print(f"mcp-headers-helper error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(headers, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
