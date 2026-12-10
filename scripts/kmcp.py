#!/usr/bin/env python3
"""kmcp: one browser sign-in per MCP server, shared by every coding agent on this Mac.

Every agent runs the same pinned `mcp-remote` against one shared token
directory, so each OAuth MCP server needs a single sign-in for all harnesses
and accounts. A server may set auth.config_dir to keep its own token directory,
which two servers on the same URL (two projects of one vendor) need, because
mcp-remote names token files by URL only. Companion to `ksecret`, which holds
the static API keys.

Commands:
  login <name> | login <url> <callback_port>
      Interactive browser sign-in for a human at a terminal. Exits by itself
      once connected, then points at `kmcp sync`.
  status [name ...]
      Auth mode and READY/DEFERRED state of every configured MCP server, the
      reason when one is not ready, and the command that fixes it. Never prints
      token or key values.
  sync [args ...]
      Runs `sync-mcp-config --apply`; with args, passes them through instead
      (`kmcp sync --check`, `kmcp sync --dry-run`).
  serve <url> <callback_port> --name NAME [--config-dir DIR] [--mcp-remote BIN] [--node NODE]
      stdio MCP entry for coding agents. Never opens a browser:
        1. Before start: refuses to launch unless the shared directory already
           holds usable tokens for <url>, and prints `kmcp login <name>`.
        2. At runtime: preloads a Node hook that replaces mcp-remote's browser
           opener, and shadows `open` on PATH, so a dead refresh token makes the
           process print the login command and exit rather than open a page.
        3. Refuses any mcp-remote release other than the pinned one.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
HELPER_PATH = SCRIPT_DIR / "mcp-headers-helper.py"
SYNC_PATH = SCRIPT_DIR / "sync-mcp-config.py"
GUARD_DIR = SCRIPT_DIR / "kmcp.d"
NOOPEN_HOOK = GUARD_DIR / "noopen.mjs"
NO_BROWSER_BIN = GUARD_DIR / "bin"
DEFAULT_MCP_REMOTE = "~/.local/share/mcp-remote/node_modules/.bin/mcp-remote"
# The hash rule and the browser guard were verified against this release.
VALIDATED_MCP_REMOTE_VERSION = "0.18.0"
EXIT_NOT_READY = 1
EXIT_SETUP_ERROR = 2
EXIT_NOT_SIGNED_IN = 3
KEYCHAIN_AUTH_TYPES = ("keychain_headers", "bearer", "basic")

USAGE = """\
kmcp - one sign-in per MCP server, shared by every coding agent on this Mac

Usage:
  kmcp login <name>
      Sign in once in a browser, e.g. `kmcp login linear`. Exits by itself.
  kmcp login <url> <callback_port>
      Same, for a server that is not in the private MCP config.

  kmcp status [name ...]
      Auth mode and READY/DEFERRED per server, with the fix for each one that
      is not ready. Never prints token or key values.

  kmcp sync [args ...]
      Push the config to every agent (runs `sync-mcp-config --apply`).
      With args they pass straight through: `kmcp sync --check`, `kmcp sync --dry-run`.

  kmcp serve <url> <callback_port> --name <name> [...]
      stdio MCP entry that agents launch. Never opens a browser.

Typical flow: kmcp login linear && kmcp sync
"""


def _load_module(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(mod)
    return mod


def _load_helper_module() -> Any:
    return _load_module(HELPER_PATH, "mcp_headers_helper")


def _err(msg: str) -> None:
    sys.stderr.write(f"kmcp: {msg}\n")
    sys.stderr.flush()


def login_hint(name: str | None, url: str, port: int) -> str:
    if name:
        return f"kmcp login {name}"
    return f"kmcp login {url} {port}"


# ---------------------------------------------------------------- serve


def resolve_node(explicit: str | None) -> str | None:
    """Configured node if it still exists (e.g. after a version upgrade), else PATH lookup."""
    for candidate in (explicit, os.environ.get("KMCP_NODE")):
        if candidate:
            path = os.path.expanduser(candidate)
            if os.access(path, os.X_OK):
                return path
    return shutil.which("node")


def resolve_entry(bin_path: str, *, client: bool = False) -> Path | None:
    """Return the JS entry behind the pinned mcp-remote bin (proxy or sibling client)."""
    raw = Path(os.path.expanduser(bin_path))
    if client:
        raw = raw.with_name("mcp-remote-client")
    try:
        entry = raw.resolve(strict=True)
    except OSError:
        return None
    return entry if entry.is_file() else None


def installed_version(entry: Path) -> str | None:
    """Version of the mcp-remote package that owns <entry> (dist/<file>.js)."""
    try:
        data = json.loads((entry.parent.parent / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def build_serve_command(
    *,
    node: str,
    entry: Path,
    url: str,
    port: int,
) -> list[str]:
    # Only <url> and <port> are passed: any --header/--resource style flag would
    # change mcp-remote's server hash and orphan the shared tokens.
    return [node, "--import", NOOPEN_HOOK.as_uri(), str(entry), url, str(port)]


def build_serve_env(base: dict[str, str], *, config_dir: str, hint: str) -> dict[str, str]:
    env = dict(base)
    env["MCP_REMOTE_CONFIG_DIR"] = config_dir
    env["KMCP_LOGIN_HINT"] = hint
    env["PATH"] = os.pathsep.join([str(NO_BROWSER_BIN), env.get("PATH", "")])
    env.pop("BROWSER", None)
    return env


def cmd_serve(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    url: str = args.url
    port: int = args.callback_port
    hint = login_hint(args.name, url, port)
    config_dir = os.path.expanduser(
        args.config_dir or os.environ.get("MCP_REMOTE_CONFIG_DIR") or helper.DEFAULT_OAUTH_BRIDGE_DIR
    )

    # Guard 1: never start mcp-remote without usable tokens.
    usable, reason = helper.oauth_tokens_status(helper.oauth_tokens_path(url, config_dir))
    if not usable:
        label = args.name or url
        _err(
            f"{label} is not signed in ({reason}). Not starting, and never opening a browser "
            f"from a background session.\nSign in once in a terminal: {hint}"
        )
        return EXIT_NOT_SIGNED_IN

    if not NOOPEN_HOOK.is_file() or not (NO_BROWSER_BIN / "open").is_file():
        _err(f"browser guard files missing under {GUARD_DIR}; refusing to start.")
        return EXIT_SETUP_ERROR
    entry = resolve_entry(args.mcp_remote or os.environ.get("MCP_REMOTE_BIN") or DEFAULT_MCP_REMOTE)
    if entry is None:
        _err("pinned mcp-remote install not found; reinstall it or pass --mcp-remote.")
        return EXIT_SETUP_ERROR
    expected = args.expect_version or VALIDATED_MCP_REMOTE_VERSION
    found = installed_version(entry)
    if found != expected:
        _err(
            f"mcp-remote {found or 'unknown'} is installed but {expected} is pinned; the token hash rule and "
            "browser guard are only verified for the pinned release. Reinstall the pinned version."
        )
        return EXIT_SETUP_ERROR
    node = resolve_node(args.node)
    if node is None:
        _err("node executable not found; set oauth_bridge.node in the private config or KMCP_NODE.")
        return EXIT_SETUP_ERROR

    # Guard 2 lives in the preloaded hook and the PATH shim; exec hands stdio straight to node.
    argv = build_serve_command(node=node, entry=entry, url=url, port=port)
    env = build_serve_env(dict(os.environ), config_dir=config_dir, hint=hint)
    os.execve(node, argv, env)
    return EXIT_SETUP_ERROR  # unreachable


# ---------------------------------------------------------------- login


def _oauth_server_names(config: dict[str, Any]) -> list[str]:
    servers = config.get("servers") or {}
    return sorted(n for n, s in servers.items() if (s.get("auth") or {}).get("type") == "oauth_bridge")


def _login_target(args: argparse.Namespace, helper: Any, config: dict[str, Any]) -> tuple[str | None, str, int]:
    if len(args.target) == 1:
        name = args.target[0]
        srv = (config.get("servers") or {}).get(name)
        auth_type = ((srv or {}).get("auth") or {}).get("type")
        if srv is not None and auth_type in KEYCHAIN_AUTH_TYPES:
            keys = ", ".join(helper.required_keys_for_server(srv))
            raise helper.HelperError(
                f"{name} uses static Keychain keys, not OAuth. Store them with `ksecret set <KEY>` ({keys}), "
                "then run `kmcp sync`."
            )
        url, port = helper.oauth_bridge_server(name, config)
        return name, url, port
    if len(args.target) == 2:
        url, raw_port = args.target
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise helper.HelperError(f"callback port must be a number, got {raw_port!r}") from exc
        return None, url, port
    raise helper.HelperError("usage: kmcp login <name> | kmcp login <url> <callback_port>")


def cmd_login(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        if not args.target:
            names = _oauth_server_names(config)
            _err(f"which server? OAuth servers in the config: {', '.join(names) or '(none)'}")
            _err("usage: kmcp login <name> | kmcp login <url> <callback_port>")
            return EXIT_SETUP_ERROR
        name, url, port = _login_target(args, helper, config)
        settings = helper.oauth_bridge_settings(config)
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR

    bin_path = settings.get("command") or DEFAULT_MCP_REMOTE
    entry = resolve_entry(bin_path, client=True)
    node = resolve_node(settings.get("node"))
    if entry is None or node is None:
        _err("pinned mcp-remote install or node not found; see oauth_bridge in the private config.")
        return EXIT_SETUP_ERROR

    try:
        config_dir = helper.oauth_bridge_config_dir(name, config) if name else settings["config_dir"]
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR
    Path(config_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    label = name or url
    print(f"Signing in to {label} ({url}).")
    note = ((config.get("servers") or {}).get(name) or {}).get("login_note") if name else None
    if isinstance(note, str) and note.strip():
        print(f"Note: {note.strip()}")
    print("A browser tab opens for the OAuth consent. Approve it; this command exits by itself once connected.")
    print("Press Ctrl-C to cancel.\n", flush=True)
    env = dict(os.environ)
    env["MCP_REMOTE_CONFIG_DIR"] = config_dir
    try:
        rc = subprocess.run([node, str(entry), url, str(port)], env=env, check=False).returncode
    except KeyboardInterrupt:
        rc = 130

    usable, reason = helper.oauth_tokens_status(helper.oauth_tokens_path(url, config_dir))
    if usable:
        print(f"\n{label}: signed in. Shared tokens are in {config_dir}.")
        print("Next: run `kmcp sync` so every agent picks it up.")
        return 0
    _err(f"{label}: sign-in did not finish ({reason}); mcp-remote exited with {rc}.")
    return rc or 1


# ---------------------------------------------------------------- status


def server_status(name: str, config: dict[str, Any], helper: Any, *, has_fn: Any = None) -> dict[str, Any]:
    """Auth mode, readiness, reason and fix for one server. Holds key names only, never values."""
    srv = (config.get("servers") or {})[name]
    auth_type = (srv.get("auth") or {}).get("type", "none")
    profile = srv.get("profile", "always")
    transport = "stdio" if auth_type == "oauth_bridge" else srv.get("transport", "http")
    row: dict[str, Any] = {"name": name, "profile": profile, "fix": None}

    if auth_type == "oauth_bridge":
        url, port = helper.oauth_bridge_server(name, config)
        usable, reason = helper.oauth_bridge_status(name, config)
        if (srv.get("auth") or {}).get("config_dir"):
            reason += ", own token dir"
        row.update(auth="oauth", ready=usable, detail=reason)
        if not usable:
            row["fix"] = login_hint(name, url, port)
        return row
    if auth_type in KEYCHAIN_AUTH_TYPES:
        ready, missing = helper.check_server_ready(name, config, has_fn=has_fn)
        keys = helper.required_keys_for_server(srv)
        row.update(auth="keychain", ready=ready)
        if ready:
            row["detail"] = f"{len(keys)} key{'s' if len(keys) != 1 else ''} in Keychain"
        else:
            row["detail"] = f"missing {', '.join(missing)}"
            row["fix"] = " && ".join(f"ksecret set {k}" for k in missing)
        return row
    row.update(auth="none", ready=True, detail=transport)
    return row


def sync_drift(config: dict[str, Any], *, has_fn: Any = None) -> tuple[int, int]:
    """(drifted, total) harness targets, computed read-only from the sync plan."""
    sync = _load_module(SYNC_PATH, "sync_mcp_config")
    plan = sync.build_sync_plan(config, has_secret_fn=has_fn)
    dirty = sum(1 for c in plan.changes if c.changed)
    return dirty, len(plan.changes)


def format_status(rows: list[dict[str, Any]]) -> list[str]:
    width = max([len("SERVER")] + [len(r["name"]) for r in rows]) + 2
    lines = [f"  {'SERVER':<{width}}{'AUTH':<10}{'STATE':<10}DETAIL"]
    for r in rows:
        state = "READY" if r["ready"] else "DEFERRED"
        detail = r["detail"]
        if r["profile"] != "always":
            detail += f", {r['profile']}"
        if r["fix"]:
            detail += f"  -> {r['fix']}"
        lines.append(f"  {r['name']:<{width}}{r['auth']:<10}{state:<10}{detail}")
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        servers = config.get("servers") or {}
        unknown = [n for n in args.names if n not in servers]
        if unknown:
            raise helper.HelperError(f"unknown server(s): {', '.join(unknown)}; known: {', '.join(sorted(servers))}")
        names = args.names or sorted(servers)
        rows = [server_status(n, config, helper) for n in names]
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR

    for line in format_status(rows):
        print(line)

    drifted = None
    if not args.no_sync_check:
        try:
            drifted, total = sync_drift(config)
        except Exception as exc:  # status must still render when a target file is unreadable
            print(f"\nAgent configs: could not check ({type(exc).__name__}).")
        else:
            state = "in sync" if drifted == 0 else f"{drifted} drifted -> kmcp sync"
            print(f"\nAgent configs: {total} targets, {state}.")

    fixes = [r["fix"] for r in rows if r["fix"]]
    if fixes:
        print("Next: " + " && ".join(fixes) + " && kmcp sync")
    elif drifted:
        print("Next: kmcp sync")
    return 0 if not fixes and not drifted else EXIT_NOT_READY


# ---------------------------------------------------------------- sync


def build_sync_argv(extra: list[str]) -> list[str]:
    """`kmcp sync` means apply; any args pass through to sync-mcp-config unchanged."""
    return [sys.executable, str(SYNC_PATH), *(extra or ["--apply"])]


def cmd_sync(extra: list[str]) -> int:
    argv = build_sync_argv(extra)
    os.execv(argv[0], argv)
    return EXIT_SETUP_ERROR  # unreachable


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kmcp",
        description="One sign-in per MCP server, shared by every coding agent on this Mac.",
        usage="kmcp {login,status,sync,serve} ...",
    )
    sub = parser.add_subparsers(dest="mode", required=True, prog="kmcp")

    login = sub.add_parser("login", help="Sign in once in a browser; exits by itself.")
    login.add_argument("target", nargs="*", help="<name> or <url> <callback_port>")
    login.add_argument("--config", type=Path, default=None, help="Private MCP config JSON.")
    login.set_defaults(func=cmd_login)

    status = sub.add_parser("status", help="Auth mode and READY/DEFERRED per server. Never prints secrets.")
    status.add_argument("names", nargs="*")
    status.add_argument("--config", type=Path, default=None, help="Private MCP config JSON.")
    status.add_argument("--no-sync-check", action="store_true", help="Skip the read-only agent config drift check.")
    status.set_defaults(func=cmd_status)

    # Dispatched before argparse in main() so flags like --check reach sync-mcp-config untouched.
    sub.add_parser("sync", help="sync-mcp-config --apply; with args, passes them through.", add_help=False)

    serve = sub.add_parser("serve", help="stdio MCP entry for agents; never opens a browser.")
    serve.add_argument("url")
    serve.add_argument("callback_port", type=int)
    serve.add_argument("--name", help="Server name, used in the login hint.")
    serve.add_argument("--config-dir", help="Shared token directory (MCP_REMOTE_CONFIG_DIR).")
    serve.add_argument("--mcp-remote", help="Pinned mcp-remote bin path.")
    serve.add_argument("--node", help="node executable (default: PATH lookup).")
    serve.add_argument(
        "--expect-version", help=f"Required mcp-remote version (default {VALIDATED_MCP_REMOTE_VERSION})."
    )
    serve.set_defaults(func=cmd_serve)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(USAGE)
        return 0 if argv else EXIT_SETUP_ERROR
    if argv[0] == "sync":
        return cmd_sync(argv[1:])
    args = parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
