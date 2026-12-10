#!/usr/bin/env python3
"""Sync multi-harness / multi-account MCP configs from a local private overlay.

Public repository (~/.lki) holds only this generic script and sanitized example
templates. Real endpoints, account paths, and slimming lists live in a local
0600 JSON overlay (default: ~/.config/agents/mcp-private.json), while secret
values stay exclusively in macOS Login Keychain (or env) and are injected in
memory at runtime.

Safety guarantees:
  - Dry-run by default; requires explicit --apply to write files.
  - Creates a timestamped backup directory with a one-command restore.sh before
    modifying any file in --apply mode.
  - Metadata-only secret check: when a server's static keys are NOT yet stored
    in Keychain, existing OAuth entries for that server are preserved untouched.
  - Refuses to overwrite symlinks pointing into the public ~/.lki repository.
  - Validates every modified TOML file with stdlib tomllib before writing.

Per-harness scoping:
  - profile "on-demand": Claude skips it, Codex/Grok write enabled = false, and
    Antigravity omits it entirely (agy spawns stdio servers even when they are
    marked "disabled": true). Any leftover disabled Antigravity entry is pruned.
  - exclude_harnesses: ["antigravity", ...] removes a server from the listed
    harnesses (claude, antigravity, codex, grok) and keeps it for the rest.

OAuth bridge servers (auth.type "oauth_bridge"):
  - All harnesses run one pinned mcp-remote through `kmcp serve` against a
    shared token directory, so one browser sign-in (`kmcp login <name>`)
    serves every harness and account.
  - READY only when the shared directory holds usable tokens for the server;
    until then the server is DEFERRED and any stale entry for it is removed
    from every harness, so nothing tries to sign in from a background session.

  - auth.config_dir on one server gives it its own token directory. Two servers
    on the same URL (for example a vendor's production and staging projects)
    need this, because mcp-remote names token files by URL only.

Claude account discovery:
  - A targets.claude entry with "discover" (glob or list of globs of account
    home directories) expands to one account per match. Explicit entries win
    on duplicates. A discover entry may list disable_plugins, which then
    applies to every discovered account.

Project .mcp.json shadowing (Claude):
  - "disable_mcpjson_managed": true on a targets.claude entry writes every
    managed server name (except those excluding claude) into the account's
    user settings disabledMcpjsonServers; "disable_mcpjson_servers" adds more
    names. Once approved, a project .mcp.json entry with the same name wins over
    the user-scope server, and while the server is deferred it would connect
    to whatever endpoint the project pins. Existing entries are kept.
  - Claude still prints a [Conflicting scopes] diagnostic when a project
    .mcp.json defines a managed name with a different endpoint; only removing
    that entry from the project file silences it.

DeepSeek Harness (dsh) targets:
  - targets.dsh entries point at a profile's cordis.patch.yml. The managed
    servers live in one marked "- insert:" block of @deepseek-ai/dsh-mcp-client
    rows that is rewritten as text, so every other patch entry (and any !!js
    tag) is kept byte for byte. No YAML library is needed.
  - Every server runs over stdio: oauth_bridge servers through `kmcp serve`,
    keychain/bearer HTTP servers through mcp-stdio-bridge (no secret on disk).

Strict mode (top-level "strict_mcp": true, or "strict" per target):
  - Removes every MCP server that is not in "servers" from each target:
    Claude user and project mcpServers, Antigravity mcpServers, Codex and Grok
    [mcp_servers.*]. Deferred servers stay managed and keep their entries.
  - "strict_keep" per target lists names to leave alone.
  - dsh rows outside the managed block are reported, never edited.
  - targets.codex entries may list disable_plugins to turn Codex plugins off.

Drift detection compares JSON targets by parsed content, so formatting-only
differences (such as a missing trailing newline) are not reported or rewritten.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import glob
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = Path(__file__).resolve().with_name("mcp-headers-helper.py")
DEFAULT_PRIVATE_CONFIG = Path.home() / ".config" / "agents" / "mcp-private.json"
DEFAULT_BACKUP_ROOT = Path.home() / ".cache" / "mcp-sync-backup"
OAUTH_BRIDGE_STARTUP_TIMEOUT_SEC = 30
JSON_KINDS = frozenset({"claude_json", "claude_settings", "antigravity_mcp", "claude_worktree_slim"})


def _load_helper_module() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_headers_helper", HELPER_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load helper module: {HELPER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _expand(raw_path: str) -> Path:
    return Path(os.path.expanduser(raw_path))


def _points_into_repo(target: Path, repo_root: Path = REPO_ROOT) -> bool:
    if not target.is_symlink():
        return False
    try:
        resolved = target.resolve()
        repo = repo_root.resolve()
        return resolved == repo or repo in resolved.parents
    except OSError:
        return False


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_key(name: str) -> str:
    return name if re.match(r"^[A-Za-z0-9_-]+$", name) else _toml_quote(name)


def _format_toml_server_block(
    server_name: str,
    *,
    url: str,
    helper_key: str,
    helper_cmd: str,
    enabled: bool | None = None,
    enabled_tools: list[str] | None = None,
) -> str:
    header_key = _toml_key(server_name)
    lines = [
        f"[mcp_servers.{header_key}]",
        f"url = {_toml_quote(url)}",
        f"{helper_key} = {_toml_quote(helper_cmd)}",
    ]
    if enabled is False:
        lines.append("enabled = false")
    if enabled_tools:
        items = ", ".join(_toml_quote(t) for t in enabled_tools)
        lines.append(f"enabled_tools = [{items}]")
    return "\n".join(lines) + "\n"


def _format_toml_stdio_block(
    server_name: str,
    *,
    command: str,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    enabled: bool | None = None,
    enabled_tools: list[str] | None = None,
    startup_timeout_sec: int | None = None,
) -> str:
    header_key = _toml_key(server_name)
    lines = [
        f"[mcp_servers.{header_key}]",
        f"command = {_toml_quote(command)}",
    ]
    if args is not None:
        items = ", ".join(_toml_quote(a) for a in args)
        lines.append(f"args = [{items}]")
    if enabled is False:
        lines.append("enabled = false")
    if enabled_tools:
        items = ", ".join(_toml_quote(t) for t in enabled_tools)
        lines.append(f"enabled_tools = [{items}]")
    if startup_timeout_sec is not None:
        lines.append(f"startup_timeout_sec = {int(startup_timeout_sec)}")
    if env:
        lines.append("")
        lines.append(f"[mcp_servers.{header_key}.env]")
        for k, v in env.items():
            lines.append(f"{_toml_key(str(k))} = {_toml_quote(str(v))}")
    return "\n".join(lines) + "\n"


def _server_transport(srv: dict[str, Any], srv_name: str) -> str:
    transport = str(srv.get("transport", "http")).strip().lower()
    if transport not in ("http", "stdio"):
        raise ValueError(f"Server '{srv_name}' has unsupported transport: {transport!r}")
    if transport == "stdio":
        cmd = srv.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError(f"Stdio server '{srv_name}' must define a non-empty 'command'")
    elif not isinstance(srv.get("url"), str) or not srv["url"].strip():
        raise ValueError(f"HTTP server '{srv_name}' must define a non-empty 'url'")
    return transport


def _server_profile(srv: dict[str, Any], srv_name: str) -> str:
    profile = str(srv.get("profile", "always")).strip().lower()
    if profile not in ("always", "on-demand"):
        raise ValueError(f"Server '{srv_name}' has unsupported profile: {profile!r}")
    return profile


KNOWN_HARNESSES = ("claude", "antigravity", "codex", "grok", "dsh")


def _server_excluded_harnesses(srv: dict[str, Any], srv_name: str) -> set[str]:
    raw = srv.get("exclude_harnesses") or []
    if not isinstance(raw, list) or not all(isinstance(h, str) for h in raw):
        raise ValueError(f"Server '{srv_name}' exclude_harnesses must be a list of strings")
    unknown = sorted(set(raw) - set(KNOWN_HARNESSES))
    if unknown:
        raise ValueError(f"Server '{srv_name}' has unknown exclude_harnesses: {unknown}")
    return set(raw)


def remove_toml_mcp_server(content: str, server_name: str) -> str:
    """Drop [mcp_servers.<name>] and its subtables, preserving everything else."""
    lines = content.splitlines(keepends=True)
    # Match both [table] and [[array-of-tables]] headers so either ends a skipped section.
    header_re = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
    target_exact = f"mcp_servers.{server_name}"
    target_quoted = f'mcp_servers."{server_name}"'
    target_prefixes = (f"{target_exact}.", f"{target_quoted}.")

    def _matches(section: str) -> bool:
        sec = section.strip()
        return sec in (target_exact, target_quoted) or sec.startswith(target_prefixes)

    out_lines: list[str] = []
    skipping = False
    removed = False
    for line in lines:
        m = header_re.match(line)
        if m:
            matched = _matches(m.group(1))
            if matched and not skipping:
                while out_lines and out_lines[-1].strip() == "":
                    out_lines.pop()
                removed = True
            elif not matched and skipping and out_lines:
                out_lines.append("\n")
            skipping = matched
        if not skipping:
            out_lines.append(line)
    if not removed:
        return content
    new_content = "".join(out_lines)
    if new_content and not new_content.endswith("\n"):
        new_content += "\n"
    tomllib.loads(new_content)
    return new_content


def upsert_toml_mcp_server(content: str, server_name: str, block: str) -> str:
    """Surgically insert or replace [mcp_servers.<name>] preserving comments and other tables."""
    lines = content.splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    target_exact = f"mcp_servers.{server_name}"
    target_quoted = f'mcp_servers."{server_name}"'
    target_prefixes = (f"{target_exact}.", f"{target_quoted}.")

    def _matches(section: str) -> bool:
        sec = section.strip()
        return sec in (target_exact, target_quoted) or sec.startswith(target_prefixes)

    out_lines: list[str] = []
    i = 0
    replaced = False
    while i < len(lines):
        m = header_re.match(lines[i])
        if m and _matches(m.group(1)):
            if not replaced:
                out_lines.append(block if block.endswith("\n") else block + "\n")
                replaced = True
            i += 1
            while i < len(lines):
                m_next = header_re.match(lines[i])
                if m_next and not _matches(m_next.group(1)):
                    break
                i += 1
            if i < len(lines):
                out_lines.append("\n")
            continue
        out_lines.append(lines[i])
        i += 1

    if not replaced:
        if out_lines and not out_lines[-1].endswith("\n"):
            out_lines[-1] += "\n"
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("\n")
        out_lines.append(block if block.endswith("\n") else block + "\n")

    new_content = "".join(out_lines)
    # Validate syntax strictly before accepting.
    tomllib.loads(new_content)
    return new_content


def toml_mcp_server_names(content: str) -> list[str]:
    """Names of every [mcp_servers.<name>] table in a TOML document."""
    servers = tomllib.loads(content).get("mcp_servers")
    return sorted(servers) if isinstance(servers, dict) else []


def set_toml_plugin_enabled(content: str, plugin: str, enabled: bool) -> str:
    """Set [plugins."<plugin>"] enabled = <bool>, preserving comments and every other table."""
    lines = content.splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(?:#.*)?$")
    wanted = {f"plugins.{_toml_key(plugin)}", f"plugins.{_toml_quote(plugin)}"}
    value = "true" if enabled else "false"
    start = next(
        (i for i, line in enumerate(lines) if (m := header_re.match(line)) and m.group(1).strip() in wanted),
        None,
    )
    if start is None:
        new_content = content
        if new_content and not new_content.endswith("\n"):
            new_content += "\n"
        if new_content.strip():
            new_content += "\n"
        new_content += f"[plugins.{_toml_quote(plugin)}]\nenabled = {value}\n"
    else:
        end = next((j for j in range(start + 1, len(lines)) if header_re.match(lines[j])), len(lines))
        enabled_re = re.compile(r"^\s*enabled\s*=")
        for j in range(start + 1, end):
            if enabled_re.match(lines[j]):
                lines[j] = f"enabled = {value}\n"
                break
        else:
            lines.insert(start + 1, f"enabled = {value}\n")
        new_content = "".join(lines)
    parsed = tomllib.loads(new_content)
    if ((parsed.get("plugins") or {}).get(plugin) or {}).get("enabled") is not enabled:
        raise ValueError(f"Could not set plugins.{plugin}.enabled in TOML")
    return new_content


def _strict_settings(config: dict[str, Any], target: dict[str, Any], label: str) -> tuple[bool, set[str]]:
    """(strict, names to keep) for one target; per-target "strict" overrides top-level "strict_mcp"."""
    strict = target.get("strict", config.get("strict_mcp", False))
    if not isinstance(strict, bool):
        raise ValueError(f"{label}: strict / strict_mcp must be true or false")
    keep = target.get("strict_keep") or []
    if not isinstance(keep, list) or not all(isinstance(k, str) for k in keep):
        raise ValueError(f"{label}: strict_keep must be a list of server names")
    return strict, set(keep)


def _drop_unmanaged(entries: dict[str, Any], allowed: set[str]) -> list[str]:
    removed = sorted(name for name in entries if name not in allowed)
    for name in removed:
        del entries[name]
    return removed


DSH_BLOCK_BEGIN = "# >>> kmcp managed MCP servers (written by sync-mcp-config; edit the private config) >>>"
DSH_BLOCK_END = "# <<< kmcp managed MCP servers <<<"
DSH_BEGIN_PREFIX = "# >>> kmcp managed MCP servers"
DSH_END_PREFIX = "# <<< kmcp managed MCP servers"
DSH_MCP_PLUGIN = "@deepseek-ai/dsh-mcp-client"
DSH_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_YAML_FLOW_EMPTY_RE = re.compile(r"^\[\]\s*(?:#.*)?$")


def _yaml_str(value: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar.
    return json.dumps(value, ensure_ascii=False)


def render_dsh_block(entries: list[tuple[str, dict[str, Any]]]) -> str:
    """One `- insert:` patch row holding a dsh-mcp-client entry per server."""
    lines = [DSH_BLOCK_BEGIN, "- insert:"]
    for name, spec in entries:
        if not DSH_SERVER_NAME_RE.match(name):
            raise ValueError(f"dsh serverName must match [A-Za-z0-9_-]{{1,32}}: {name!r}")
        lines += [
            f"    - id: {_yaml_str('kmcp-' + name)}",
            f"      name: {_yaml_str(DSH_MCP_PLUGIN)}",
            "      config:",
            f"        serverName: {_yaml_str(name)}",
            "        transport: stdio",
            f"        command: {_yaml_str(spec['command'])}",
            f"        args: [{', '.join(_yaml_str(str(a)) for a in spec['args'])}]",
        ]
        if spec.get("env"):
            lines.append("        env:")
            lines += [f"          {_yaml_str(str(k))}: {_yaml_str(str(v))}" for k, v in spec["env"].items()]
    lines.append(DSH_BLOCK_END)
    return "\n".join(lines) + "\n"


def strip_dsh_block(content: str) -> str:
    """Remove the managed block (markers included); everything else is kept as is."""
    lines = content.splitlines(keepends=True)
    begins = [i for i, line in enumerate(lines) if line.startswith(DSH_BEGIN_PREFIX)]
    ends = [i for i, line in enumerate(lines) if line.startswith(DSH_END_PREFIX)]
    if not begins and not ends:
        return content
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise ValueError("dsh patch file has a malformed kmcp managed block; fix its markers by hand")
    return "".join(lines[: begins[0]] + lines[ends[0] + 1 :])


def _yaml_content_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def upsert_dsh_block(content: str, entries: list[tuple[str, dict[str, Any]]]) -> str:
    """Rewrite the managed block of a dsh cordis.patch.yml (a top-level YAML patch list)."""
    rest_lines = strip_dsh_block(content).splitlines()
    content_lines = _yaml_content_lines("\n".join(rest_lines))
    only_flow_empty = bool(content_lines) and all(_YAML_FLOW_EMPTY_RE.match(x.strip()) for x in content_lines)
    if entries:
        if only_flow_empty:
            # `[]` plus block rows would not be valid YAML; the block alone is a list.
            rest_lines = [x for x in rest_lines if not _YAML_FLOW_EMPTY_RE.match(x.strip())]
        head = "\n".join(rest_lines).rstrip()
        return (head + "\n\n" if head else "") + render_dsh_block(entries)
    head = "\n".join(rest_lines).rstrip()
    if not content_lines:
        head = (head + "\n" if head else "") + "[]"
    return head + "\n"


def unmanaged_dsh_mcp_rows(content: str) -> bool:
    """True when a dsh-mcp-client row exists outside the managed block."""
    return any("dsh-mcp-client" in line for line in _yaml_content_lines(strip_dsh_block(content)))


def _validate_oauth_bridge_layout(helper: Any, config: dict[str, Any]) -> None:
    """Two oauth_bridge servers may not share a token file or a callback port."""
    token_owner: dict[tuple[str, str], str] = {}
    port_owner: dict[int, str] = {}
    for name, srv in (config.get("servers") or {}).items():
        if not _is_oauth_bridge(srv):
            continue
        url, port = helper.oauth_bridge_server(name, config)
        key = (url, os.path.realpath(helper.oauth_bridge_config_dir(name, config)))
        if key in token_owner:
            raise ValueError(
                f"oauth_bridge servers '{token_owner[key]}' and '{name}' share a URL and token directory; "
                "give one of them its own auth.config_dir"
            )
        if port in port_owner:
            raise ValueError(f"oauth_bridge servers '{port_owner[port]}' and '{name}' share callback_port {port}")
        token_owner[key] = name
        port_owner[port] = name


def _deep_merge_profile(current: Any, overlay: Any) -> Any:
    if isinstance(current, dict) and isinstance(overlay, dict):
        merged = dict(current)
        for k, v in overlay.items():
            merged[k] = _deep_merge_profile(current[k], v) if k in current else v
        return merged
    if isinstance(current, list) and isinstance(overlay, list):
        return current + [item for item in overlay if item not in current]
    return overlay


def _merge_denied_mcp_servers(existing: list[Any], to_add: list[str]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in existing:
        if isinstance(item, dict) and isinstance(item.get("serverName"), str):
            name = item["serverName"]
            if name not in seen:
                seen.add(name)
                result.append(dict(item))
        else:
            result.append(item)
    for name in to_add:
        if name not in seen:
            seen.add(name)
            result.append({"serverName": name})
    return result


def _merge_name_list(existing: Any, to_add: list[str]) -> list[str]:
    """Keep existing string entries in order and append new names once."""
    result: list[str] = []
    for item in existing if isinstance(existing, list) else []:
        if isinstance(item, str) and item not in result:
            result.append(item)
    for name in to_add:
        if name not in result:
            result.append(name)
    return result


def _mcpjson_names_to_disable(acct: dict[str, Any], servers_cfg: dict[str, Any], label: str) -> list[str]:
    """Names to put in Claude's disabledMcpjsonServers for one account.

    A project .mcp.json entry with a managed name would otherwise override the
    user-scope server (project scope wins once approved) or, while the managed
    server is deferred, connect to whatever endpoint the project pins.
    """
    names: list[str] = []
    flag = acct.get("disable_mcpjson_managed", False)
    if not isinstance(flag, bool):
        raise ValueError(f"{label}: disable_mcpjson_managed must be true or false")
    if flag:
        for srv_name in sorted(servers_cfg):
            if "claude" not in _server_excluded_harnesses(servers_cfg[srv_name], srv_name):
                names.append(srv_name)
    extra = acct.get("disable_mcpjson_servers") or []
    if not isinstance(extra, list) or not all(isinstance(n, str) and n for n in extra):
        raise ValueError(f"{label}: disable_mcpjson_servers must be a list of server names")
    for name in extra:
        if name not in names:
            names.append(name)
    return names


@dataclass
class PlannedChange:
    path: Path
    kind: str
    old_text: str | None
    new_text: str
    summary: str
    worktree_root: Path | None = None

    @property
    def changed(self) -> bool:
        if self.old_text == self.new_text:
            return False
        if self.old_text is None or self.kind not in JSON_KINDS:
            return True
        return not _json_equivalent(self.old_text, self.new_text)


def _json_equivalent(a: str, b: str) -> bool:
    """True when both texts parse to the same JSON value (formatting ignored)."""
    try:
        ca = json.dumps(json.loads(a), sort_keys=True, ensure_ascii=False)
        cb = json.dumps(json.loads(b), sort_keys=True, ensure_ascii=False)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    return ca == cb


@dataclass
class SyncPlan:
    ready_servers: dict[str, list[str]]
    deferred_servers: dict[str, list[str]]
    changes: list[PlannedChange]
    notes: list[str]


def _read_text_or_none(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def _discover_worktrees(profile_cfg: dict[str, Any]) -> tuple[list[Path], list[Path]]:
    roots = [_expand(r) for r in profile_cfg.get("roots", [])]
    patterns = [re.compile(p, re.IGNORECASE) for p in profile_cfg.get("exclude_name_patterns", [])]
    included: list[Path] = []
    excluded: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or not (child / ".git").exists():
                continue
            if any(pat.search(child.name) for pat in patterns):
                excluded.append(child)
            else:
                included.append(child)
    return included, excluded


def _is_oauth_bridge(srv: dict[str, Any]) -> bool:
    return (srv.get("auth") or {}).get("type") == "oauth_bridge"


def _oauth_bridge_stdio(helper: Any, srv_name: str, config: dict[str, Any]) -> dict[str, Any]:
    """Stdio launch spec that runs an oauth_bridge server through the wrapper."""
    url, port = helper.oauth_bridge_server(srv_name, config)
    settings = helper.oauth_bridge_settings(config)
    config_dir = helper.oauth_bridge_config_dir(srv_name, config)
    args = ["serve", url, str(port), "--name", srv_name, "--config-dir", config_dir]
    if settings.get("command"):
        args += ["--mcp-remote", settings["command"]]
    if settings.get("node"):
        args += ["--node", settings["node"]]
    if settings.get("version"):
        args += ["--expect-version", settings["version"]]
    srv = (config.get("servers") or {})[srv_name]
    return {
        "transport": "stdio",
        "command": settings["wrapper"],
        "args": args,
        "env": {"MCP_REMOTE_CONFIG_DIR": config_dir},
        "startup_timeout_sec": srv.get("startup_timeout_sec", OAUTH_BRIDGE_STARTUP_TIMEOUT_SEC),
    }


def _effective_server(helper: Any, srv_name: str, srv: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Normalize a server into the transport/command/args/env each harness writes."""
    if _is_oauth_bridge(srv):
        return _oauth_bridge_stdio(helper, srv_name, config)
    transport = _server_transport(srv, srv_name)
    if transport == "stdio":
        return {
            "transport": "stdio",
            "command": srv["command"],
            "args": list(srv.get("args") or []),
            "env": {str(k): str(v) for k, v in (srv.get("env") or {}).items()},
            "startup_timeout_sec": srv.get("startup_timeout_sec"),
        }
    return {"transport": "http", "url": srv["url"]}


_DISCOVER_KEYS = frozenset(
    {"discover", "name", "claude_json", "settings_json", "deny_connectors", "enable_artifact", "disable_plugins"}
    | {"strict", "strict_keep", "disable_mcpjson_managed", "disable_mcpjson_servers"}
)


def expand_claude_targets(entries: list[dict[str, Any]], notes: list[str]) -> list[dict[str, Any]]:
    """Expand discover entries into concrete accounts; explicit entries win, order is stable."""
    explicit: list[dict[str, Any]] = []
    templates: list[dict[str, Any]] = []
    for entry in entries:
        (templates if "discover" in entry else explicit).append(entry)

    seen: set[str] = set()
    for acct in explicit:
        seen.add(os.path.realpath(_expand(acct["claude_json"])))

    discovered: list[tuple[str, dict[str, Any]]] = []
    for tpl in templates:
        unknown = sorted(set(tpl) - _DISCOVER_KEYS)
        if unknown:
            raise ValueError(f"targets.claude discover entry has unsupported keys {unknown}")
        patterns = tpl["discover"] if isinstance(tpl["discover"], list) else [tpl["discover"]]
        prefix = str(tpl.get("name", "discovered"))
        for pattern in patterns:
            for home in sorted(glob.glob(os.path.expanduser(str(pattern)))):
                if not os.path.isdir(home):
                    continue
                cj = os.path.join(home, str(tpl.get("claude_json", ".claude.json")))
                key = os.path.realpath(cj)
                if key in seen:
                    continue
                seen.add(key)
                acct: dict[str, Any] = {
                    "name": f"{prefix}/{Path(home).parent.name[:8] or Path(home).name}",
                    "claude_json": cj,
                    "settings_json": os.path.join(home, str(tpl.get("settings_json", "settings.json"))),
                    "deny_connectors": list(tpl.get("deny_connectors") or []),
                }
                for opt in (
                    "enable_artifact",
                    "disable_plugins",
                    "strict",
                    "strict_keep",
                    "disable_mcpjson_managed",
                    "disable_mcpjson_servers",
                ):
                    if opt in tpl:
                        acct[opt] = tpl[opt]
                discovered.append((key, acct))
    discovered.sort(key=lambda item: item[0])
    if templates:
        notes.append(f"CLAUDE DISCOVER: {len(discovered)} account(s) found beyond explicit targets")
    return explicit + [acct for _, acct in discovered]


def build_sync_plan(
    config: dict[str, Any],
    *,
    has_secret_fn: Any = None,
    repo_root: Path = REPO_ROOT,
) -> SyncPlan:
    """Compute all target configuration updates without touching the filesystem."""
    helper = _load_helper_module()
    servers_cfg = config.get("servers") or {}
    headers_helper_bin = str(_expand(config.get("headers_helper", "~/.local/bin/mcp-headers-helper")))
    stdio_bridge_bin = str(_expand(config.get("stdio_bridge", "~/.local/bin/mcp-stdio-bridge")))

    ready_servers: dict[str, list[str]] = {}
    deferred_servers: dict[str, list[str]] = {}
    # Deferred oauth_bridge servers are removed everywhere instead of preserved.
    prune_servers: set[str] = set()
    notes: list[str] = []
    managed = set(servers_cfg)
    _validate_oauth_bridge_layout(helper, config)

    for srv_name, srv in servers_cfg.items():
        transport = _server_transport(srv, srv_name)
        profile = _server_profile(srv, srv_name)
        _server_excluded_harnesses(srv, srv_name)
        if transport == "stdio" and not srv.get("auth"):
            ready_servers[srv_name] = []
        else:
            ready, missing = helper.check_server_ready(srv_name, config, has_fn=has_secret_fn)
            if ready:
                ready_servers[srv_name] = []
            else:
                deferred_servers[srv_name] = missing
                if _is_oauth_bridge(srv):
                    prune_servers.add(srv_name)
                    wrapper = Path(helper.oauth_bridge_settings(config)["wrapper"]).name
                    notes.append(
                        f"DEFERRED {srv_name}: {'; '.join(missing)} -> removed from all harnesses until "
                        f"signed in; run: {wrapper} login {srv_name}"
                    )
                else:
                    notes.append(f"DEFERRED {srv_name}: missing keys {missing} -> preserving existing OAuth/config")
                continue
        if profile == "on-demand":
            notes.append(
                f"ON-DEMAND {srv_name}: disabled by default (omitted for antigravity; enable per-session when needed)"
            )

    effective = {name: _effective_server(helper, name, servers_cfg[name], config) for name in ready_servers}

    changes: list[PlannedChange] = []
    targets = config.get("targets") or {}

    # 1. Claude Code accounts (.claude.json + settings.json)
    for acct in expand_claude_targets(list(targets.get("claude", [])), notes):
        acct_name = acct.get("name", "unnamed")
        claude_json = _expand(acct["claude_json"])
        settings_json = _expand(acct["settings_json"])

        for p in (claude_json, settings_json):
            if _points_into_repo(p, repo_root):
                raise RuntimeError(f"Refusing to overwrite symlink pointing into public repo: {p}")

        # 1a. .claude.json -> user-level mcpServers for ready always-on servers only
        old_cj = _read_text_or_none(claude_json)
        if old_cj is None:
            notes.append(f"SKIP claude/{acct_name} .claude.json: file does not exist ({claude_json})")
        else:
            data = json.loads(old_cj)
            mcp_servers = dict(data.get("mcpServers") or {})
            for name in prune_servers:
                mcp_servers.pop(name, None)
            claude_active: list[str] = []
            for srv_name in ready_servers:
                srv = servers_cfg[srv_name]
                if "claude" in _server_excluded_harnesses(srv, srv_name):
                    mcp_servers.pop(srv_name, None)
                    continue
                if _server_profile(srv, srv_name) == "on-demand":
                    continue
                eff = effective[srv_name]
                if eff["transport"] == "stdio":
                    entry: dict[str, Any] = {
                        "type": "stdio",
                        "command": eff["command"],
                        "args": list(eff["args"]),
                    }
                    if eff["env"]:
                        entry["env"] = dict(eff["env"])
                    mcp_servers[srv_name] = entry
                else:
                    mcp_servers[srv_name] = {
                        "type": "http",
                        "url": srv["url"],
                        "headersHelper": f"{headers_helper_bin} {srv_name}",
                    }
                claude_active.append(srv_name)
            strict, keep = _strict_settings(config, acct, f"claude/{acct_name}")
            if strict:
                allowed = managed | keep
                removed = _drop_unmanaged(mcp_servers, allowed)
                for proj_path, proj in (data.get("projects") or {}).items():
                    proj_servers = proj.get("mcpServers") if isinstance(proj, dict) else None
                    if isinstance(proj_servers, dict) and proj_servers:
                        removed += [f"{n} (project {proj_path})" for n in _drop_unmanaged(proj_servers, allowed)]
                if removed:
                    notes.append(f"STRICT claude/{acct_name}: removing unmanaged MCP {removed}")
            data["mcpServers"] = mcp_servers
            new_cj = _dump_json(data)
            changes.append(
                PlannedChange(
                    path=claude_json,
                    kind="claude_json",
                    old_text=old_cj,
                    new_text=new_cj,
                    summary=f"claude/{acct_name} mcpServers ({', '.join(claude_active) or 'none'})",
                )
            )

        # 1b. settings.json -> deniedMcpServers + optional disable_plugins
        old_sj = _read_text_or_none(settings_json)
        if old_sj is None:
            notes.append(f"SKIP claude/{acct_name} settings.json: file does not exist ({settings_json})")
        else:
            sdata = json.loads(old_sj)
            deny_list = list(acct.get("deny_connectors") or [])
            for srv_name in ready_servers:
                srv = servers_cfg[srv_name]
                if _server_profile(srv, srv_name) == "on-demand":
                    continue
                if "claude" in _server_excluded_harnesses(srv, srv_name):
                    continue
                for replaced_conn in srv.get("replaces_claude_connectors", []):
                    if replaced_conn not in deny_list:
                        deny_list.append(replaced_conn)
            sdata["deniedMcpServers"] = _merge_denied_mcp_servers(sdata.get("deniedMcpServers") or [], deny_list)
            if acct.get("disable_plugins"):
                enabled_plugins = dict(sdata.get("enabledPlugins") or {})
                for plug in acct["disable_plugins"]:
                    enabled_plugins[plug] = False
                sdata["enabledPlugins"] = enabled_plugins
            if acct.get("enable_artifact") is False:
                sdata["enableArtifact"] = False
            mcpjson_off = _mcpjson_names_to_disable(acct, servers_cfg, f"claude/{acct_name}")
            if mcpjson_off:
                sdata["disabledMcpjsonServers"] = _merge_name_list(sdata.get("disabledMcpjsonServers"), mcpjson_off)
            new_sj = _dump_json(sdata)
            changes.append(
                PlannedChange(
                    path=settings_json,
                    kind="claude_settings",
                    old_text=old_sj,
                    new_text=new_sj,
                    summary=f"claude/{acct_name} settings.json (deny {len(deny_list)} connectors)",
                )
            )

    # 2. Antigravity (mcp_config.json)
    for acct in targets.get("antigravity", []):
        acct_name = acct.get("name", "shared")
        mcp_cfg_path = _expand(acct["mcp_config"])
        if _points_into_repo(mcp_cfg_path, repo_root):
            raise RuntimeError(f"Refusing to overwrite symlink pointing into public repo: {mcp_cfg_path}")
        old_ag = _read_text_or_none(mcp_cfg_path)
        ag_data = json.loads(old_ag) if old_ag is not None else {"mcpServers": {}}
        ag_servers = dict(ag_data.get("mcpServers") or {})
        for name in prune_servers:
            ag_servers.pop(name, None)
        # Antigravity still spawns stdio servers marked "disabled": true, so a
        # disabled entry is a process leak. Omit instead of writing disabled.
        ag_active: list[str] = []
        for srv_name in ready_servers:
            srv = servers_cfg[srv_name]
            if _server_profile(srv, srv_name) == "on-demand" or "antigravity" in _server_excluded_harnesses(
                srv, srv_name
            ):
                ag_servers.pop(srv_name, None)
                continue
            ag_active.append(srv_name)
            eff = effective[srv_name]
            if eff["transport"] == "stdio":
                ag_entry: dict[str, Any] = {
                    "disabled": False,
                    "command": eff["command"],
                    "args": list(eff["args"]),
                }
                if eff["env"]:
                    ag_entry["env"] = dict(eff["env"])
                ag_servers[srv_name] = ag_entry
            else:
                ag_servers[srv_name] = {
                    "disabled": False,
                    "command": stdio_bridge_bin,
                    "args": [srv_name],
                }
        # Deferred keychain servers are intentionally untouched so active OAuth keeps working.
        pruned = sorted(n for n, e in ag_servers.items() if isinstance(e, dict) and e.get("disabled") is True)
        for name in pruned:
            del ag_servers[name]
        if pruned:
            notes.append(f"PRUNED antigravity/{acct_name}: disabled entries {pruned} (agy spawns them anyway)")
        strict, keep = _strict_settings(config, acct, f"antigravity/{acct_name}")
        if strict:
            removed = _drop_unmanaged(ag_servers, managed | keep)
            if removed:
                notes.append(f"STRICT antigravity/{acct_name}: removing unmanaged MCP {removed}")
        ag_data["mcpServers"] = ag_servers
        new_ag = _dump_json(ag_data)
        changes.append(
            PlannedChange(
                path=mcp_cfg_path,
                kind="antigravity_mcp",
                old_text=old_ag,
                new_text=new_ag,
                summary=f"antigravity/{acct_name} mcp_config.json ({', '.join(ag_active) or 'none'})",
            )
        )

    # 3. Codex accounts (config.toml)
    for acct in targets.get("codex", []):
        acct_name = acct.get("name", "primary")
        toml_path = _expand(acct["config_toml"])
        if _points_into_repo(toml_path, repo_root):
            raise RuntimeError(f"Refusing to overwrite symlink pointing into public repo: {toml_path}")
        old_cx = _read_text_or_none(toml_path)
        if old_cx is None:
            notes.append(f"SKIP codex/{acct_name}: file does not exist ({toml_path})")
            continue
        new_cx = old_cx
        for name in sorted(prune_servers):
            new_cx = remove_toml_mcp_server(new_cx, name)
        codex_active: list[str] = []
        for srv_name in ready_servers:
            srv = servers_cfg[srv_name]
            if "codex" in _server_excluded_harnesses(srv, srv_name):
                new_cx = remove_toml_mcp_server(new_cx, srv_name)
                continue
            codex_active.append(srv_name)
            enabled_flag = False if _server_profile(srv, srv_name) == "on-demand" else None
            eff = effective[srv_name]
            if eff["transport"] == "stdio":
                block = _format_toml_stdio_block(
                    srv_name,
                    command=eff["command"],
                    args=list(eff["args"]),
                    env=eff["env"] or None,
                    enabled=enabled_flag,
                    enabled_tools=srv.get("codex_enabled_tools"),
                    startup_timeout_sec=eff["startup_timeout_sec"],
                )
            else:
                block = _format_toml_server_block(
                    srv_name,
                    url=srv["url"],
                    helper_key="http_headers_helper",
                    helper_cmd=f"{headers_helper_bin} {srv_name}",
                    enabled=enabled_flag,
                    enabled_tools=srv.get("codex_enabled_tools"),
                )
            new_cx = upsert_toml_mcp_server(new_cx, srv_name, block)
        strict, keep = _strict_settings(config, acct, f"codex/{acct_name}")
        if strict:
            removed = [n for n in toml_mcp_server_names(new_cx) if n not in managed | keep]
            for name in removed:
                new_cx = remove_toml_mcp_server(new_cx, name)
            if removed:
                notes.append(f"STRICT codex/{acct_name}: removing unmanaged MCP {removed}")
        for plug in acct.get("disable_plugins") or []:
            new_cx = set_toml_plugin_enabled(new_cx, str(plug), False)
        changes.append(
            PlannedChange(
                path=toml_path,
                kind="codex_toml",
                old_text=old_cx,
                new_text=new_cx,
                summary=f"codex/{acct_name} config.toml ({', '.join(codex_active) or 'none'})",
            )
        )

    # 4. Grok accounts (config.toml)
    for acct in targets.get("grok", []):
        acct_name = acct.get("name", "primary")
        toml_path = _expand(acct["config_toml"])
        if _points_into_repo(toml_path, repo_root):
            raise RuntimeError(f"Refusing to overwrite symlink pointing into public repo: {toml_path}")
        old_gk = _read_text_or_none(toml_path)
        if old_gk is None:
            notes.append(f"SKIP grok/{acct_name}: file does not exist ({toml_path})")
            continue
        new_gk = old_gk
        for name in sorted(prune_servers):
            new_gk = remove_toml_mcp_server(new_gk, name)
        grok_active: list[str] = []
        for srv_name in ready_servers:
            srv = servers_cfg[srv_name]
            if "grok" in _server_excluded_harnesses(srv, srv_name):
                new_gk = remove_toml_mcp_server(new_gk, srv_name)
                continue
            grok_active.append(srv_name)
            enabled_flag = False if _server_profile(srv, srv_name) == "on-demand" else None
            eff = effective[srv_name]
            if eff["transport"] == "stdio":
                block = _format_toml_stdio_block(
                    srv_name,
                    command=eff["command"],
                    args=list(eff["args"]),
                    env=eff["env"] or None,
                    enabled=enabled_flag,
                    startup_timeout_sec=eff["startup_timeout_sec"],
                )
            else:
                block = _format_toml_server_block(
                    srv_name,
                    url=srv["url"],
                    helper_key="headers_helper",
                    helper_cmd=f"{headers_helper_bin} {srv_name}",
                    enabled=enabled_flag,
                )
            new_gk = upsert_toml_mcp_server(new_gk, srv_name, block)
        strict, keep = _strict_settings(config, acct, f"grok/{acct_name}")
        if strict:
            removed = [n for n in toml_mcp_server_names(new_gk) if n not in managed | keep]
            for name in removed:
                new_gk = remove_toml_mcp_server(new_gk, name)
            if removed:
                notes.append(f"STRICT grok/{acct_name}: removing unmanaged MCP {removed}")
        changes.append(
            PlannedChange(
                path=toml_path,
                kind="grok_toml",
                old_text=old_gk,
                new_text=new_gk,
                summary=f"grok/{acct_name} config.toml ({', '.join(grok_active) or 'none'})",
            )
        )

    # 5. DeepSeek Harness profiles (cordis.patch.yml managed block)
    for acct in targets.get("dsh", []):
        acct_name = acct.get("name", "default")
        patch_path = _expand(acct["patch_yml"])
        if _points_into_repo(patch_path, repo_root):
            raise RuntimeError(f"Refusing to overwrite symlink pointing into public repo: {patch_path}")
        old_ds = _read_text_or_none(patch_path)
        if old_ds is None:
            notes.append(f"SKIP dsh/{acct_name}: file does not exist ({patch_path})")
            continue
        dsh_entries: list[tuple[str, dict[str, Any]]] = []
        for srv_name in ready_servers:
            srv = servers_cfg[srv_name]
            # dsh-mcp-client has no per-session opt-in, so on-demand servers are omitted like Antigravity.
            if _server_profile(srv, srv_name) == "on-demand" or "dsh" in _server_excluded_harnesses(srv, srv_name):
                continue
            eff = effective[srv_name]
            if eff["transport"] == "stdio":
                spec = {"command": eff["command"], "args": list(eff["args"]), "env": dict(eff["env"] or {})}
            else:
                spec = {"command": stdio_bridge_bin, "args": [srv_name], "env": {}}
            dsh_entries.append((srv_name, spec))
        new_ds = upsert_dsh_block(old_ds, dsh_entries)
        strict, _keep = _strict_settings(config, acct, f"dsh/{acct_name}")
        if strict and unmanaged_dsh_mcp_rows(new_ds):
            notes.append(
                f"STRICT dsh/{acct_name}: dsh-mcp-client rows outside the kmcp block are left as is; "
                f"remove them by hand ({patch_path})"
            )
        changes.append(
            PlannedChange(
                path=patch_path,
                kind="dsh_yaml",
                old_text=old_ds,
                new_text=new_ds,
                summary=f"dsh/{acct_name} cordis.patch.yml ({', '.join(n for n, _ in dsh_entries) or 'none'})",
            )
        )

    # 6. Active Claude coding worktrees (code-slim settings.local.json)
    wt_cfg = config.get("claude_worktree_profiles")
    if wt_cfg:
        profile_path = _expand(wt_cfg["profile_json"])
        if not profile_path.is_file():
            notes.append(f"SKIP worktree profiles: profile file missing ({profile_path})")
        else:
            profile_data = json.loads(profile_path.read_text(encoding="utf-8"))
            included, excluded = _discover_worktrees(wt_cfg)
            if excluded:
                notes.append(f"WORKTREE EXCLUDED (obs/audit preserved): {len(excluded)} worktrees")
            for wt in included:
                out_path = wt / ".claude" / "settings.local.json"
                old_wt = _read_text_or_none(out_path)
                cur_data = json.loads(old_wt) if (old_wt and old_wt.strip()) else {}
                merged = _deep_merge_profile(cur_data, profile_data)
                new_wt = _dump_json(merged)
                changes.append(
                    PlannedChange(
                        path=out_path,
                        kind="claude_worktree_slim",
                        old_text=old_wt,
                        new_text=new_wt,
                        summary=f"worktree code-slim: {wt.parent.name}/{wt.name}",
                        worktree_root=wt,
                    )
                )

    return SyncPlan(
        ready_servers=ready_servers,
        deferred_servers=deferred_servers,
        changes=changes,
        notes=notes,
    )


def _ensure_git_excluded(worktree_root: Path, rel_path: str) -> None:
    chk = subprocess.run(
        ["git", "-C", str(worktree_root), "check-ignore", "-q", rel_path],
        check=False,
        capture_output=True,
    )
    if chk.returncode != 0:
        gd = subprocess.run(
            ["git", "-C", str(worktree_root), "rev-parse", "--git-common-dir"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        common_dir = Path(gd)
        if not common_dir.is_absolute():
            common_dir = (worktree_root / common_dir).resolve()
        exclude_file = common_dir / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        if rel_path not in existing.splitlines():
            with exclude_file.open("a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                fh.write(rel_path + "\n")
    st = subprocess.run(
        ["git", "-C", str(worktree_root), "status", "--porcelain", "--", rel_path],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if st:
        raise RuntimeError(f"Refusing to leave tracked/unignored file in git status: {worktree_root}/{rel_path}")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    tmp = path.with_name(f".{path.name}.mcp-sync.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def apply_sync_plan(
    plan: SyncPlan,
    *,
    backup_root: Path = DEFAULT_BACKUP_ROOT,
) -> tuple[list[PlannedChange], Path | None]:
    """Back up all changed files, create restore.sh, and write updates atomically."""
    dirty = [c for c in plan.changes if c.changed]
    if not dirty:
        return [], None

    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = backup_root / ts
    files_dir = backup_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)

    manifest: list[dict[str, Any]] = []
    restore_lines = ["#!/bin/sh", "set -eu"]

    for idx, ch in enumerate(dirty):
        existed = ch.path.exists()
        entry: dict[str, Any] = {
            "index": idx,
            "path": str(ch.path),
            "kind": ch.kind,
            "existed": existed,
        }
        if existed:
            bpath = files_dir / f"{idx:03d}-{ch.path.name}"
            shutil.copy2(ch.path, bpath)
            entry["backup"] = str(bpath)
            restore_lines.append(f"cp -p {shlex.quote(str(bpath))} {shlex.quote(str(ch.path))}")
        else:
            restore_lines.append(f"rm -f {shlex.quote(str(ch.path))}")
        manifest.append(entry)

    (backup_dir / "manifest.json").write_text(_dump_json(manifest), encoding="utf-8")
    restore_sh = backup_dir / "restore.sh"
    restore_sh.write_text("\n".join(restore_lines) + "\n", encoding="utf-8")
    os.chmod(restore_sh, 0o700)

    for ch in dirty:
        _write_atomic(ch.path, ch.new_text)
        if ch.worktree_root is not None:
            _ensure_git_excluded(ch.worktree_root, ".claude/settings.local.json")

    return dirty, backup_dir


def format_diff(change: PlannedChange, *, max_lines: int = 40) -> str:
    old_lines = (change.old_text or "").splitlines(keepends=True)
    new_lines = change.new_text.splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{change.path}",
            tofile=f"b/{change.path}",
            n=2,
        )
    )
    if len(diff) > max_lines:
        extra = len(diff) - max_lines
        diff = diff[:max_lines] + [f"... ({extra} more diff lines omitted)\n"]
    return "".join(diff)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_PRIVATE_CONFIG,
        help="Path to local 0600 private MCP config JSON.",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=DEFAULT_BACKUP_ROOT,
        help="Root directory for timestamped backups created during --apply.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files (default).")
    mode.add_argument("--apply", action="store_true", help="Back up targets and write synchronized configs.")
    mode.add_argument("--check", action="store_true", help="Exit 1 if any target has drifted, 0 if synced.")
    parser.add_argument("--show-diff", action="store_true", help="Print unified diffs for changed targets.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        plan = build_sync_plan(config)
    except Exception as exc:
        print(f"sync-mcp-config error: {exc}", file=sys.stderr)
        return 2

    print(f"READY servers:    {sorted(plan.ready_servers) or '(none)'}")
    print(f"DEFERRED servers: {plan.deferred_servers or '(none)'}")
    for note in plan.notes:
        print(f"  NOTE: {note}")

    dirty = [c for c in plan.changes if c.changed]
    unchanged = len(plan.changes) - len(dirty)
    print(f"Targets inspected: {len(plan.changes)} (changed={len(dirty)}, up-to-date={unchanged})")

    for ch in dirty:
        prefix = "DRIFT" if args.check else ("APPLY" if args.apply else "DRY-RUN")
        print(f"  [{prefix}] {ch.kind}: {ch.path}  ({ch.summary})")
        if args.show_diff and ch.kind != "claude_worktree_slim":
            sys.stdout.write(format_diff(ch))

    if args.check:
        return 1 if dirty else 0

    if not args.apply:
        print("Dry-run complete: 0 files modified. Re-run with --apply to sync.")
        return 0

    try:
        written, backup_dir = apply_sync_plan(plan, backup_root=args.backup_dir)
    except Exception as exc:
        print(f"sync-mcp-config apply failed: {exc}", file=sys.stderr)
        return 2

    if backup_dir is not None:
        print(f"Backup written to: {backup_dir}")
        print(f"Rollback command:  {backup_dir / 'restore.sh'}")
    print(f"Applied updates to {len(written)} file(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
