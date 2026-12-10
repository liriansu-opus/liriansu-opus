"""Tests for writing managed MCP names into Claude's disabledMcpjsonServers."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / name)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


SYNC = _load("sync-mcp-config.py", "sync_mcp_config_shadow_test")


def outputs(plan) -> dict[Path, str]:
    return {c.path: c.new_text for c in plan.changes}


class McpjsonShadowTests(unittest.TestCase):
    def _fixture(self, root: Path, **claude_opts) -> dict:
        cj, sj = root / "claude.json", root / "settings.json"
        cj.write_text(json.dumps({"mcpServers": {"obs-signin": {"command": "old"}}}), encoding="utf-8")
        sj.write_text(json.dumps({"disabledMcpjsonServers": ["user-choice", 7], "theme": "dark"}), encoding="utf-8")
        target = {"name": "primary", "claude_json": str(cj), "settings_json": str(sj)}
        target.update(claude_opts)
        return {
            "headers_helper": "/opt/bin/mcp-headers-helper",
            "oauth_bridge": {"wrapper": "/opt/bin/kmcp", "config_dir": str(root / "tokens")},
            "servers": {
                "obs": {"url": "https://obs.example.net/mcp", "auth": {"type": "bearer", "key": "OBS_API_KEY"}},
                # Never signed in: still rendered (kmcp serve refuses without tokens) and shadowed.
                "obs-signin": {
                    "url": "https://mcp.obs.example/v1/mcp",
                    "auth": {"type": "oauth_bridge", "callback_port": 39001},
                },
                "agy-only": {
                    "url": "https://a.example/mcp",
                    "auth": {"type": "bearer", "key": "OBS_API_KEY"},
                    "exclude_harnesses": ["claude"],
                },
            },
            "targets": {"claude": [target]},
        }

    def _plan(self, cfg):
        return SYNC.build_sync_plan(cfg, has_secret_fn=lambda k: True)

    def test_managed_names_are_added_and_existing_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, disable_mcpjson_managed=True, disable_mcpjson_servers=["legacy-dup"])
            plan = self._plan(cfg)
            self.assertNotIn("obs-signin", plan.deferred_servers)
            out = outputs(plan)
            settings = json.loads(out[root / "settings.json"])
            self.assertEqual(settings["disabledMcpjsonServers"], ["user-choice", "obs", "obs-signin", "legacy-dup"])
            self.assertEqual(settings["theme"], "dark")
            claude = json.loads(out[root / "claude.json"])
            self.assertEqual(sorted(claude["mcpServers"]), ["obs", "obs-signin"])

    def test_off_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = json.loads(outputs(self._plan(self._fixture(root)))[root / "settings.json"])
            self.assertEqual(settings["disabledMcpjsonServers"], ["user-choice", 7])

    def test_explicit_names_without_managed_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, disable_mcpjson_servers=["legacy-dup", "user-choice"])
            settings = json.loads(outputs(self._plan(cfg))[root / "settings.json"])
            self.assertEqual(settings["disabledMcpjsonServers"], ["user-choice", "legacy-dup"])

    def test_bad_values_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "disable_mcpjson_managed"):
                self._plan(self._fixture(root, disable_mcpjson_managed="yes"))
            with self.assertRaisesRegex(ValueError, "disable_mcpjson_servers"):
                self._plan(self._fixture(root, disable_mcpjson_servers="obs"))
            with self.assertRaisesRegex(ValueError, "disable_mcpjson_servers"):
                self._plan(self._fixture(root, disable_mcpjson_servers=[""]))

    def test_apply_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, disable_mcpjson_managed=True)
            SYNC.apply_sync_plan(self._plan(cfg), backup_root=root / "backups")
            self.assertEqual([c.path for c in self._plan(cfg).changes if c.changed], [])

    def test_discover_entry_passes_the_options_through(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profiles" / "abcd1234-x" / "home"
            home.mkdir(parents=True)
            (home / ".claude.json").write_text("{}", encoding="utf-8")
            (home / "settings.json").write_text("{}", encoding="utf-8")
            cfg = {
                "servers": {"svc": {"command": "/opt/bin/svc", "transport": "stdio"}},
                "targets": {
                    "claude": [
                        {
                            "name": "auto",
                            "discover": str(root / "profiles" / "*" / "home"),
                            "disable_mcpjson_managed": True,
                            "disable_mcpjson_servers": ["extra"],
                        }
                    ]
                },
            }
            out = outputs(SYNC.build_sync_plan(cfg))
            self.assertEqual(json.loads(out[home / "settings.json"])["disabledMcpjsonServers"], ["svc", "extra"])


if __name__ == "__main__":
    unittest.main()
