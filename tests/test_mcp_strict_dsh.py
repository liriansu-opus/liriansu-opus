"""Tests for per-server OAuth token directories, the dsh (DeepSeek Harness) target, and strict mode."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import tomllib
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


HELPER = _load("mcp-headers-helper.py", "mcp_headers_helper_strict_test")
SYNC = _load("sync-mcp-config.py", "sync_mcp_config_strict_test")
KMCP = _load("kmcp.py", "kmcp_strict_test")

SAME_URL = "https://api.vendor.example/v1/mcp"
OAUTH_URL = "https://mcp.tracker.example/mcp"
BEARER_URL = "https://obs.example.net/mcp"
TOKENS = {"access_token": "a", "refresh_token": "r"}

USER_PATCH = """# Your patch layer for this profile.
- id: llm-provider
  config:
    model: some-model
    preset: !!js process.env.SOME_PRESET ?? undefined
- id: session-log
  disabled: true
"""
FLOW_EMPTY_PATCH = "# Your patch layer for this profile.\n[]\n"


def write_tokens(config_dir: Path, url: str) -> None:
    path = HELPER.oauth_tokens_path(url, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(TOKENS), encoding="utf-8")


def outputs(plan) -> dict[Path, str]:
    return {c.path: c.new_text for c in plan.changes}


class PerServerConfigDirTests(unittest.TestCase):
    def _config(self, root: Path) -> dict:
        return {
            "oauth_bridge": {"wrapper": "/opt/bin/kmcp", "config_dir": str(root / "shared")},
            "servers": {
                "vendor-prd": {
                    "url": SAME_URL,
                    "auth": {"type": "oauth_bridge", "callback_port": 41001, "config_dir": str(root / "prd")},
                    "login_note": "Pick the production project.",
                },
                "vendor-stg": {
                    "url": SAME_URL,
                    "auth": {"type": "oauth_bridge", "callback_port": 41002, "config_dir": str(root / "stg")},
                },
                "tracker": {"url": OAUTH_URL, "auth": {"type": "oauth_bridge", "callback_port": 41003}},
            },
            "targets": {},
        }

    def test_same_url_servers_use_their_own_token_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            self.assertEqual(HELPER.oauth_bridge_config_dir("vendor-prd", cfg), str(root / "prd"))
            self.assertEqual(HELPER.oauth_bridge_config_dir("tracker", cfg), str(root / "shared"))
            write_tokens(root / "prd", SAME_URL)
            self.assertEqual(HELPER.oauth_bridge_status("vendor-prd", cfg), (True, "signed in"))
            self.assertFalse(HELPER.oauth_bridge_status("vendor-stg", cfg)[0])
            plan = SYNC.build_sync_plan(cfg)
            self.assertEqual(sorted(plan.ready_servers), ["tracker", "vendor-prd", "vendor-stg"])
            self.assertTrue(any(n.startswith("NOT SIGNED IN vendor-stg") for n in plan.notes))
            spec = SYNC._oauth_bridge_stdio(HELPER, "vendor-prd", cfg)
            self.assertIn(str(root / "prd"), spec["args"])
            self.assertEqual(spec["env"], {"MCP_REMOTE_CONFIG_DIR": str(root / "prd")})

    def test_shared_token_file_or_port_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            cfg["servers"]["vendor-stg"]["auth"]["config_dir"] = str(root / "prd")
            with self.assertRaisesRegex(ValueError, "share a URL and token directory"):
                SYNC.build_sync_plan(cfg)
            cfg = self._config(root)
            cfg["servers"]["tracker"]["auth"]["callback_port"] = 41001
            with self.assertRaisesRegex(ValueError, "share callback_port"):
                SYNC.build_sync_plan(cfg)

    def test_status_marks_own_dir_and_gives_login_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            row = KMCP.server_status("vendor-stg", cfg, HELPER)
            self.assertFalse(row["ready"])
            self.assertIn("own token dir", row["detail"])
            self.assertEqual(row["fix"], "kmcp login vendor-stg")


class DshTargetTests(unittest.TestCase):
    def _config(self, root: Path, patch: Path) -> dict:
        return {
            "stdio_bridge": "/opt/bin/mcp-stdio-bridge",
            "oauth_bridge": {"wrapper": "/opt/bin/kmcp", "config_dir": str(root / "shared")},
            "servers": {
                "tracker": {"url": OAUTH_URL, "auth": {"type": "oauth_bridge", "callback_port": 41003}},
                "obs": {"url": BEARER_URL, "auth": {"type": "bearer", "key": "OBS_API_KEY"}},
                "local": {"transport": "stdio", "command": "/bin/tool", "args": ["--x"]},
                "lazy": {"transport": "stdio", "profile": "on-demand", "command": "/bin/lazy"},
                "not-dsh": {"transport": "stdio", "command": "/bin/n", "exclude_harnesses": ["dsh"]},
            },
            "targets": {"dsh": [{"name": "tui", "patch_yml": str(patch)}]},
        }

    def test_block_keeps_user_entries_and_renders_stdio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch = root / "cordis.patch.yml"
            patch.write_text(USER_PATCH, encoding="utf-8")
            cfg = self._config(root, patch)
            write_tokens(root / "shared", OAUTH_URL)
            plan = SYNC.build_sync_plan(cfg, has_secret_fn=lambda _k: True)
            text = outputs(plan)[patch]
            self.assertTrue(text.startswith(USER_PATCH.rstrip("\n")))
            self.assertIn("!!js process.env.SOME_PRESET", text)
            self.assertIn("- insert:", text)
            self.assertIn('serverName: "tracker"', text)
            self.assertIn('command: "/opt/bin/kmcp"', text)
            self.assertIn(f'"MCP_REMOTE_CONFIG_DIR": "{root / "shared"}"', text)
            self.assertIn('serverName: "obs"', text)
            self.assertIn('args: ["obs"]', text)
            self.assertIn('command: "/opt/bin/mcp-stdio-bridge"', text)
            self.assertIn('serverName: "local"', text)
            self.assertNotIn("lazy", text)
            self.assertNotIn("not-dsh", text)
            self.assertNotIn(BEARER_URL, text)

            SYNC.apply_sync_plan(plan, backup_root=root / "backups")
            again = SYNC.build_sync_plan(cfg, has_secret_fn=lambda _k: True)
            self.assertEqual([c.path for c in again.changes if c.changed], [])

    def test_flow_empty_list_is_replaced_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch = root / "cordis.patch.yml"
            patch.write_text(FLOW_EMPTY_PATCH, encoding="utf-8")
            cfg = self._config(root, patch)
            plan = SYNC.build_sync_plan(cfg, has_secret_fn=lambda _k: True)
            text = outputs(plan)[patch]
            self.assertNotIn("[]", [line.strip() for line in text.splitlines()])
            self.assertIn("- insert:", text)
            SYNC.apply_sync_plan(plan, backup_root=root / "backups")

            cfg["servers"] = {}
            emptied = outputs(SYNC.build_sync_plan(cfg))[patch]
            self.assertEqual(emptied, FLOW_EMPTY_PATCH)

    def test_unmanaged_rows_are_reported_not_edited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            patch = root / "cordis.patch.yml"
            stray = "- insert:\n    - id: mine\n      name: '@deepseek-ai/dsh-mcp-client'\n"
            patch.write_text(stray, encoding="utf-8")
            cfg = self._config(root, patch)
            cfg["strict_mcp"] = True
            plan = SYNC.build_sync_plan(cfg, has_secret_fn=lambda _k: True)
            self.assertTrue(outputs(plan)[patch].startswith(stray))
            self.assertTrue(any(n.startswith("STRICT dsh/tui") for n in plan.notes))

    def test_malformed_markers_and_bad_names_raise(self) -> None:
        with self.assertRaisesRegex(ValueError, "malformed"):
            SYNC.upsert_dsh_block(SYNC.DSH_BLOCK_BEGIN + "\n- x: 1\n", [])
        with self.assertRaisesRegex(ValueError, "serverName"):
            SYNC.render_dsh_block([("bad name!", {"command": "c", "args": []})])

    def test_missing_patch_file_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root, root / "absent.yml")
            plan = SYNC.build_sync_plan(cfg, has_secret_fn=lambda _k: True)
            self.assertFalse(any(c.kind == "dsh_yaml" for c in plan.changes))
            self.assertTrue(any(n.startswith("SKIP dsh/tui") for n in plan.notes))


class StrictModeTests(unittest.TestCase):
    def _fixture(self, root: Path, *, strict: bool) -> dict:
        cj, sj, agy = root / "claude.json", root / "settings.json", root / "mcp_config.json"
        codex, grok, patch = root / "codex.toml", root / "grok.toml", root / "cordis.patch.yml"
        cj.write_text(
            json.dumps(
                {
                    "mcpServers": {"stray": {"type": "stdio", "command": "x"}, "kept-local": {"command": "y"}},
                    "projects": {
                        "/work/a": {"mcpServers": {"stray-project": {"command": "z"}}, "allowedTools": []},
                        "/work/b": {"allowedTools": []},
                    },
                }
            ),
            encoding="utf-8",
        )
        sj.write_text(json.dumps({"enabledPlugins": {"mcp-plugin@mkt": True, "plain@mkt": True}}), encoding="utf-8")
        agy.write_text(json.dumps({"mcpServers": {"stray": {"command": "x"}}}), encoding="utf-8")
        codex.write_text(
            'model = "m"\n\n[mcp_servers.stray]\nurl = "https://x.example/mcp"\n\n'
            '[mcp_servers.stray-stdio]\ncommand = "x"\n\n[mcp_servers.stray-stdio.env]\nA = "1"\n\n'
            '[plugins."dup@mkt"]\nenabled = true\n\n[plugins."keep@mkt"]\nenabled = true\n',
            encoding="utf-8",
        )
        grok.write_text('[mcp_servers.stray]\ncommand = "x"\n', encoding="utf-8")
        patch.write_text("[]\n", encoding="utf-8")
        cfg = {
            "headers_helper": "/opt/bin/mcp-headers-helper",
            "stdio_bridge": "/opt/bin/mcp-stdio-bridge",
            "servers": {
                "obs": {"url": BEARER_URL, "auth": {"type": "bearer", "key": "OBS_API_KEY"}},
                "waiting": {"url": "https://w.example/mcp", "auth": {"type": "bearer", "key": "MISSING_KEY"}},
            },
            "targets": {
                "claude": [
                    {
                        "name": "primary",
                        "claude_json": str(cj),
                        "settings_json": str(sj),
                        "disable_plugins": ["mcp-plugin@mkt"],
                        "strict_keep": ["kept-local"],
                    }
                ],
                "antigravity": [{"name": "shared", "mcp_config": str(agy)}],
                "codex": [{"name": "primary", "config_toml": str(codex), "disable_plugins": ["dup@mkt", "new@mkt"]}],
                "grok": [{"name": "primary", "config_toml": str(grok)}],
                "dsh": [{"name": "tui", "patch_yml": str(patch)}],
            },
        }
        if strict:
            cfg["strict_mcp"] = True
        return cfg

    def _plan(self, cfg):
        return SYNC.build_sync_plan(cfg, has_secret_fn=lambda k: k != "MISSING_KEY")

    def test_strict_removes_unmanaged_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, strict=True)
            # A deferred keychain server keeps an existing entry even in strict mode.
            agy = json.loads((root / "mcp_config.json").read_text(encoding="utf-8"))
            agy["mcpServers"]["waiting"] = {"serverUrl": "https://w.example/mcp"}
            (root / "mcp_config.json").write_text(json.dumps(agy), encoding="utf-8")
            out = outputs(self._plan(cfg))

            claude = json.loads(out[root / "claude.json"])
            self.assertEqual(sorted(claude["mcpServers"]), ["kept-local", "obs"])
            self.assertEqual(claude["mcpServers"]["obs"]["headersHelper"], "/opt/bin/mcp-headers-helper obs")
            self.assertEqual(claude["projects"]["/work/a"]["mcpServers"], {})
            self.assertEqual(claude["projects"]["/work/b"], {"allowedTools": []})
            plugins = json.loads(out[root / "settings.json"])["enabledPlugins"]
            self.assertEqual(plugins, {"mcp-plugin@mkt": False, "plain@mkt": True})

            ag = json.loads(out[root / "mcp_config.json"])["mcpServers"]
            self.assertEqual(sorted(ag), ["obs", "waiting"])
            self.assertEqual(ag["obs"], {"disabled": False, "command": "/opt/bin/mcp-stdio-bridge", "args": ["obs"]})

            codex = tomllib.loads(out[root / "codex.toml"])
            self.assertEqual(sorted(codex["mcp_servers"]), ["obs"])
            self.assertEqual(codex["mcp_servers"]["obs"]["http_headers_helper"], "/opt/bin/mcp-headers-helper obs")
            self.assertEqual(codex["model"], "m")
            self.assertEqual(
                {k: v["enabled"] for k, v in codex["plugins"].items()},
                {"dup@mkt": False, "keep@mkt": True, "new@mkt": False},
            )

            grok = tomllib.loads(out[root / "grok.toml"])
            self.assertEqual(
                grok["mcp_servers"], {"obs": {"url": BEARER_URL, "headers_helper": "/opt/bin/mcp-headers-helper obs"}}
            )

            dsh = out[root / "cordis.patch.yml"]
            self.assertIn('serverName: "obs"', dsh)
            self.assertIn('command: "/opt/bin/mcp-stdio-bridge"', dsh)
            self.assertNotIn("waiting", dsh)

    def test_default_mode_keeps_unmanaged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = outputs(self._plan(self._fixture(root, strict=False)))
            self.assertIn("stray", json.loads(out[root / "claude.json"])["mcpServers"])
            self.assertIn("stray-project", json.loads(out[root / "claude.json"])["projects"]["/work/a"]["mcpServers"])
            self.assertIn("stray", json.loads(out[root / "mcp_config.json"])["mcpServers"])
            self.assertIn("stray-stdio", tomllib.loads(out[root / "codex.toml"])["mcp_servers"])
            self.assertIn("stray", tomllib.loads(out[root / "grok.toml"])["mcp_servers"])

    def test_per_target_strict_overrides_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, strict=True)
            cfg["targets"]["grok"][0]["strict"] = False
            out = outputs(self._plan(cfg))
            self.assertIn("stray", tomllib.loads(out[root / "grok.toml"])["mcp_servers"])
            cfg["targets"]["grok"][0]["strict"] = "yes"
            with self.assertRaisesRegex(ValueError, "strict"):
                self._plan(cfg)

    def test_strict_apply_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root, strict=True)
            SYNC.apply_sync_plan(self._plan(cfg), backup_root=root / "backups")
            again = self._plan(cfg)
            self.assertEqual([c.path for c in again.changes if c.changed], [])

    def test_discover_entry_can_disable_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "profiles" / "abcd1234-x" / "home"
            home.mkdir(parents=True)
            (home / ".claude.json").write_text("{}", encoding="utf-8")
            (home / "settings.json").write_text(json.dumps({"enabledPlugins": {"p@m": True}}), encoding="utf-8")
            cfg = {
                "servers": {},
                "targets": {
                    "claude": [
                        {"name": "auto", "discover": str(root / "profiles" / "*" / "home"), "disable_plugins": ["p@m"]}
                    ]
                },
            }
            out = outputs(SYNC.build_sync_plan(cfg))
            self.assertEqual(json.loads(out[home / "settings.json"])["enabledPlugins"], {"p@m": False})


class TomlPluginTests(unittest.TestCase):
    def test_set_plugin_enabled_preserves_comments(self) -> None:
        src = '# top\n[plugins."a@m"] # note\nenabled = true\nextra = 1\n\n[other]\nx = 1\n'
        out = SYNC.set_toml_plugin_enabled(src, "a@m", False)
        self.assertIn("# top", out)
        self.assertIn("# note", out)
        self.assertEqual(tomllib.loads(out)["plugins"]["a@m"], {"enabled": False, "extra": 1})
        self.assertEqual(SYNC.set_toml_plugin_enabled(out, "a@m", False), out)
        added = SYNC.set_toml_plugin_enabled('[plugins."b@m"]\nx = 1\n', "b@m", False)
        self.assertEqual(tomllib.loads(added)["plugins"]["b@m"], {"enabled": False, "x": 1})


class ExampleConfigTests(unittest.TestCase):
    def test_example_config_is_consistent(self) -> None:
        example = json.loads((SCRIPTS_DIR.parent / "agents" / "mcp-config.example.json").read_text(encoding="utf-8"))
        SYNC._validate_oauth_bridge_layout(HELPER, example)
        for name, srv in example["servers"].items():
            SYNC._server_excluded_harnesses(srv, name)
        self.assertTrue(set(example["targets"]) <= set(SYNC.KNOWN_HARNESSES))


if __name__ == "__main__":
    unittest.main()
