#!/usr/bin/env python3
"""Idempotently sync lki-safety-guard PreToolUse hooks across Claude, Codex, and Antigravity."""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

DEFAULT_BIN = Path.home() / ".local" / "bin" / "lki-safety-guard"
AGY_SECTION = "lki-safety-guard"
HOOK_TIMEOUT = 5


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if path.exists():
        with contextlib.suppress(OSError):
            mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _is_safety_guard_entry(entry: Any, binary_name: str) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if not isinstance(hooks, list) or not hooks:
        return False
    for h in hooks:
        if isinstance(h, dict):
            cmd = str(h.get("command") or "")
            if binary_name in cmd:
                return True
    return False


def _sync_pretool_list(
    pretool: list[Any],
    desired: dict[str, Any],
    binary_name: str,
) -> list[Any]:
    result = [copy.deepcopy(item) for item in pretool if not _is_safety_guard_entry(item, binary_name)]
    result.insert(0, copy.deepcopy(desired))
    return result


def build_claude_entry(binary: Path) -> dict[str, Any]:
    return {
        "matcher": "Bash|Monitor",
        "hooks": [
            {
                "type": "command",
                "command": f"{binary} claude",
                "timeout": HOOK_TIMEOUT,
            }
        ],
    }


def build_codex_entry(binary: Path) -> dict[str, Any]:
    return {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": f"{binary} codex",
                "timeout": HOOK_TIMEOUT,
                "statusMessage": "Safety guard",
            }
        ],
    }


def build_agy_section(binary: Path) -> dict[str, Any]:
    return {
        "PreToolUse": [
            {
                "matcher": "run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{binary} agy",
                        "timeout": HOOK_TIMEOUT,
                    }
                ],
            }
        ]
    }


def render_target(kind: str, current: dict[str, Any], binary: Path) -> dict[str, Any]:
    updated = copy.deepcopy(current)
    binary_name = binary.name
    if kind in ("claude", "codex"):
        hooks = updated.get("hooks")
        if not isinstance(hooks, dict):
            hooks = {}
            updated["hooks"] = hooks
        pretool = hooks.get("PreToolUse")
        if not isinstance(pretool, list):
            pretool = []
        desired = build_claude_entry(binary) if kind == "claude" else build_codex_entry(binary)
        hooks["PreToolUse"] = _sync_pretool_list(pretool, desired, binary_name)
        return updated
    if kind == "agy":
        updated[AGY_SECTION] = build_agy_section(binary)
        return updated
    raise ValueError(f"Unsupported harness kind: {kind}")


def discover_targets(home: Path) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    claude_main = home / ".claude" / "settings.json"
    if claude_main.is_file():
        targets.append(("claude", claude_main))

    orca_profiles_root = home / "Library" / "Application Support" / "orca" / "claude-profiles"
    if orca_profiles_root.is_dir():
        for profile_settings in sorted(orca_profiles_root.glob("*/home/settings.json")):
            if profile_settings.is_file():
                targets.append(("claude", profile_settings))

    codex_hooks = home / ".codex" / "hooks.json"
    if codex_hooks.is_file():
        targets.append(("codex", codex_hooks))

    agy_hooks = home / ".gemini" / "config" / "hooks.json"
    if agy_hooks.is_file():
        targets.append(("agy", agy_hooks))

    return targets


def sync_targets(
    targets: list[tuple[str, Path]],
    binary: Path,
    *,
    check: bool = False,
) -> list[tuple[str, Path]]:
    drifted: list[tuple[str, Path]] = []
    for kind, path in targets:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise RuntimeError(f"Expected JSON object in {path}")
        rendered = render_target(kind, raw, binary)
        if rendered == raw:
            continue
        drifted.append((kind, path))
        if not check:
            _atomic_write_json(path, rendered)
    return drifted


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--binary",
        type=Path,
        default=DEFAULT_BIN,
        help="Path to the compiled lki-safety-guard executable.",
    )
    parser.add_argument(
        "--home",
        type=Path,
        default=Path.home(),
        help="Override home directory when discovering harness config files.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check for drift without modifying files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    targets = discover_targets(args.home)
    if not targets:
        print("No supported harness hook config files found.", file=sys.stderr)
        return 1
    try:
        drifted = sync_targets(targets, args.binary, check=args.check)
    except (OSError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"Error syncing safety guard hooks: {exc}", file=sys.stderr)
        return 2

    if args.check:
        if drifted:
            for kind, path in drifted:
                print(f"DRIFT [{kind}]: {path}")
            return 1
        print(f"OK: {len(targets)}/{len(targets)} harness hook configs in sync.")
        return 0

    if drifted:
        for kind, path in drifted:
            print(f"UPDATED [{kind}]: {path}")
    else:
        print(f"OK: {len(targets)}/{len(targets)} harness hook configs already up to date.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
