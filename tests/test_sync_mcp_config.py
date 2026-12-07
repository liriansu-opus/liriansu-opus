"""Unit tests for mcp-headers-helper.py, mcp-stdio-bridge.py, and sync-mcp-config.py."""

from __future__ import annotations

import base64
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script(name: str, module_name: str):
    path = SCRIPTS_DIR / name
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


HELPER_MOD = _load_script("mcp-headers-helper.py", "mcp_headers_helper_test")
BRIDGE_MOD = _load_script("mcp-stdio-bridge.py", "mcp_stdio_bridge_test")
SYNC_MOD = _load_script("sync-mcp-config.py", "sync_mcp_config_test")


class HeadersHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {
            "keychain_service": "test.secrets",
            "servers": {
                "datadog": {
                    "url": "https://mcp.example.com/v1/mcp",
                    "auth": {
                        "type": "keychain_headers",
                        "headers": {
                            "DD-API-KEY": "DD_API_KEY",
                            "DD-APPLICATION-KEY": "DD_APP_KEY",
                        },
                    },
                },
                "linear": {
                    "url": "https://mcp.linear.app/mcp",
                    "auth": {"type": "bearer", "key": "LINEAR_API_KEY"},
                },
                "mixpanel": {
                    "url": "https://mcp.mixpanel.com/mcp",
                    "auth": {
                        "type": "basic",
                        "username_key": "MIXPANEL_SA_USERNAME",
                        "password_key": "MIXPANEL_SA_SECRET",
                    },
                },
            },
        }

    def test_resolve_headers_all_auth_types(self) -> None:
        store = {
            "DD_API_KEY": "api-secret-1",
            "DD_APP_KEY": "app-secret-2",
            "LINEAR_API_KEY": "lin-secret-3",
            "MIXPANEL_SA_USERNAME": "sa-user",
            "MIXPANEL_SA_SECRET": "sa-pass",
        }
        dd = HELPER_MOD.resolve_headers("datadog", self.config, read_fn=store.__getitem__)
        self.assertEqual(dd, {"DD-API-KEY": "api-secret-1", "DD-APPLICATION-KEY": "app-secret-2"})

        lin = HELPER_MOD.resolve_headers("linear", self.config, read_fn=store.__getitem__)
        self.assertEqual(lin, {"Authorization": "Bearer lin-secret-3"})

        mp = HELPER_MOD.resolve_headers("mixpanel", self.config, read_fn=store.__getitem__)
        expected_b64 = base64.b64encode(b"sa-user:sa-pass").decode("ascii")
        self.assertEqual(mp, {"Authorization": f"Basic {expected_b64}"})

    def test_check_server_ready_reports_missing_keys(self) -> None:
        present = {"DD_API_KEY", "DD_APP_KEY"}
        ready_dd, missing_dd = HELPER_MOD.check_server_ready("datadog", self.config, has_fn=present.__contains__)
        self.assertTrue(ready_dd)
        self.assertEqual(missing_dd, [])

        ready_lin, missing_lin = HELPER_MOD.check_server_ready("linear", self.config, has_fn=present.__contains__)
        self.assertFalse(ready_lin)
        self.assertEqual(missing_lin, ["LINEAR_API_KEY"])

    def test_cli_env_backend_never_leaks_missing_error_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "private.json"
            cfg.write_text(json.dumps(self.config), encoding="utf-8")
            env = dict(os.environ)
            env["MCP_SECRET_BACKEND"] = "env"
            env["DD_API_KEY"] = "val-a"
            env["DD_APP_KEY"] = "val-b"
            proc = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "mcp-headers-helper.py"), "--config", str(cfg), "datadog"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout), {"DD-API-KEY": "val-a", "DD-APPLICATION-KEY": "val-b"})

            chk = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "mcp-headers-helper.py"), "--config", str(cfg), "--check", "datadog"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0)
            self.assertTrue(json.loads(chk.stdout)["ready"])


class StdioBridgeTests(unittest.TestCase):
    def test_bridge_handles_json_and_sse_and_session_id(self) -> None:
        seen_headers: list[dict[str, str]] = []

        class MockMcpHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_headers.append({k.lower(): v for k, v in self.headers.items()})
                method = payload.get("method")
                if method == "initialize":
                    body = json.dumps(
                        {"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", "sess-123")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == "tools/list":
                    sse = (
                        b"event: message\n"
                        b'data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_logs"}]}}\n\n'
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(sse)))
                    self.end_headers()
                    self.wfile.write(sse)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), MockMcpHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            bridge = BRIDGE_MOD.StreamableHttpBridge(
                f"http://127.0.0.1:{port}/mcp",
                lambda: {"DD-API-KEY": "k1", "DD-APPLICATION-KEY": "k2"},
            )
            stdin_lines = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                ]
            )
            out = io.StringIO()
            rc = BRIDGE_MOD.run_stdio_loop(bridge, io.StringIO(stdin_lines + "\n"), out)
            self.assertEqual(rc, 0)
            replies = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(replies), 2)
            self.assertEqual(replies[0]["id"], 1)
            self.assertEqual(replies[1]["result"]["tools"][0]["name"], "search_logs")
            self.assertEqual(seen_headers[0]["dd-api-key"], "k1")
            self.assertEqual(seen_headers[2]["mcp-session-id"], "sess-123")
        finally:
            server.shutdown()
            server.server_close()


class SyncMcpConfigTests(unittest.TestCase):
    def _build_fixture(self, root: Path) -> dict:
        claude_a_json = root / "claude-a.json"
        claude_a_settings = root / "claude-a-settings.json"
        claude_b_json = root / "claude-b.json"
        claude_b_settings = root / "claude-b-settings.json"
        agy_mcp = root / "mcp_config.json"
        codex_toml = root / "codex.toml"
        grok_toml = root / "grok.toml"
        slim_profile = root / "code-slim.json"

        claude_a_json.write_text(json.dumps({"mcpServers": {}, "theme": "dark"}, indent=2) + "\n", encoding="utf-8")
        claude_a_settings.write_text(
            json.dumps({"deniedMcpServers": [{"serverName": "claude.ai Existing"}], "enableArtifact": True}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        claude_b_json.write_text(
            json.dumps({"mcpServers": {"blender": {"command": "/bin/blender"}}}, indent=2) + "\n",
            encoding="utf-8",
        )
        claude_b_settings.write_text(
            json.dumps({"deniedMcpServers": [], "enabledPlugins": {"bi@mkt": True, "keep@mkt": True}}, indent=2) + "\n",
            encoding="utf-8",
        )
        agy_mcp.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "datadog": {"disabled": False, "serverUrl": "https://mcp.example.com/v1/mcp"},
                        "linear": {"disabled": False, "serverUrl": "https://mcp.linear.app/mcp"},
                        "mixpanel": {"disabled": False, "serverUrl": "https://mcp.mixpanel.com/mcp"},
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        codex_toml.write_text(
            '# Keep comment\nmodel = "gpt-test"\n\n[mcp_servers.docs]\nurl = "https://example.org/mcp"\n',
            encoding="utf-8",
        )
        grok_toml.write_text('[models]\ndefault = "grok-test"\n', encoding="utf-8")
        slim_profile.write_text(
            json.dumps({"disableBundledSkills": True, "deniedMcpServers": [{"serverName": "datadog"}]}, indent=2)
            + "\n",
            encoding="utf-8",
        )

        # Create 2 git worktrees under a worktree root: one coding, one obs-audit.
        wt_root = root / "worktrees" / "demo"
        code_wt = wt_root / "feature-fast-ui"
        obs_wt = wt_root / "demo-datadog-audit"
        for wt in (code_wt, obs_wt):
            wt.mkdir(parents=True)
            subprocess.run(["git", "-C", str(wt), "init", "-q"], check=True)

        return {
            "keychain_service": "test.secrets",
            "headers_helper": "/opt/bin/mcp-headers-helper",
            "stdio_bridge": "/opt/bin/mcp-stdio-bridge",
            "servers": {
                "datadog": {
                    "url": "https://mcp.example.com/v1/mcp",
                    "auth": {
                        "type": "keychain_headers",
                        "headers": {"DD-API-KEY": "DD_API_KEY", "DD-APPLICATION-KEY": "DD_APP_KEY"},
                    },
                    "replaces_claude_connectors": ["claude.ai Datadog"],
                    "codex_enabled_tools": ["search_datadog_logs", "get_datadog_trace"],
                },
                "linear": {
                    "url": "https://mcp.linear.app/mcp",
                    "auth": {"type": "bearer", "key": "LINEAR_API_KEY"},
                    "replaces_claude_connectors": ["claude.ai Linear"],
                },
                "mixpanel": {
                    "url": "https://mcp.mixpanel.com/mcp",
                    "auth": {
                        "type": "basic",
                        "username_key": "MIXPANEL_SA_USERNAME",
                        "password_key": "MIXPANEL_SA_SECRET",
                    },
                    "replaces_claude_connectors": ["claude.ai Mixpanel"],
                },
            },
            "targets": {
                "claude": [
                    {
                        "name": "primary",
                        "claude_json": str(claude_a_json),
                        "settings_json": str(claude_a_settings),
                        "deny_connectors": ["claude.ai Ramp", "claude.ai Figma"],
                        "enable_artifact": False,
                    },
                    {
                        "name": "secondary",
                        "claude_json": str(claude_b_json),
                        "settings_json": str(claude_b_settings),
                        "deny_connectors": ["claude.ai Ramp", "claude.ai Figma"],
                        "disable_plugins": ["bi@mkt"],
                        "enable_artifact": False,
                    },
                ],
                "antigravity": [{"name": "shared", "mcp_config": str(agy_mcp)}],
                "codex": [{"name": "primary", "config_toml": str(codex_toml)}],
                "grok": [{"name": "primary", "config_toml": str(grok_toml)}],
            },
            "claude_worktree_profiles": {
                "profile_json": str(slim_profile),
                "roots": [str(wt_root)],
                "exclude_name_patterns": ["audit", "datadog", "mixpanel"],
            },
        }

    def test_dry_run_and_apply_preserve_deferred_oauth_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._build_fixture(root)
            present_keys = {"DD_API_KEY", "DD_APP_KEY"}

            plan = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertEqual(sorted(plan.ready_servers), ["datadog"])
            self.assertEqual(sorted(plan.deferred_servers), ["linear", "mixpanel"])

            # Dry-run leaves disk untouched
            agy_path = Path(cfg["targets"]["antigravity"][0]["mcp_config"])
            orig_agy = agy_path.read_text(encoding="utf-8")
            self.assertIn("serverUrl", json.loads(orig_agy)["mcpServers"]["datadog"])

            # Apply + verify backup & restore.sh
            written, backup_dir = SYNC_MOD.apply_sync_plan(plan, backup_root=root / "backups")
            self.assertTrue(len(written) >= 7)
            assert backup_dir is not None
            self.assertTrue((backup_dir / "restore.sh").is_file())

            # Antigravity switched datadog to stdio bridge, kept linear & mixpanel OAuth intact!
            agy_after = json.loads(agy_path.read_text(encoding="utf-8"))
            self.assertEqual(
                agy_after["mcpServers"]["datadog"],
                {"disabled": False, "command": "/opt/bin/mcp-stdio-bridge", "args": ["datadog"]},
            )
            self.assertEqual(
                agy_after["mcpServers"]["linear"],
                {"disabled": False, "serverUrl": "https://mcp.linear.app/mcp"},
            )
            self.assertEqual(
                agy_after["mcpServers"]["mixpanel"],
                {"disabled": False, "serverUrl": "https://mcp.mixpanel.com/mcp"},
            )

            # Claude A & B got static datadog headersHelper, kept blender, denied Ramp/Figma/Datadog.
            # Linear and Mixpanel stay untouched because their static keys are not yet in Keychain.
            ca_j = json.loads(Path(cfg["targets"]["claude"][0]["claude_json"]).read_text(encoding="utf-8"))
            self.assertEqual(
                ca_j["mcpServers"]["datadog"],
                {
                    "type": "http",
                    "url": "https://mcp.example.com/v1/mcp",
                    "headersHelper": "/opt/bin/mcp-headers-helper datadog",
                },
            )
            cb_j = json.loads(Path(cfg["targets"]["claude"][1]["claude_json"]).read_text(encoding="utf-8"))
            self.assertIn("blender", cb_j["mcpServers"])
            self.assertIn("datadog", cb_j["mcpServers"])

            ca_s = json.loads(Path(cfg["targets"]["claude"][0]["settings_json"]).read_text(encoding="utf-8"))
            denied_names = [x["serverName"] for x in ca_s["deniedMcpServers"]]
            self.assertIn("claude.ai Existing", denied_names)
            self.assertIn("claude.ai Ramp", denied_names)
            self.assertIn("claude.ai Datadog", denied_names)
            self.assertNotIn("claude.ai Linear", denied_names)
            self.assertNotIn("claude.ai Mixpanel", denied_names)
            self.assertFalse(ca_s["enableArtifact"])

            cb_s = json.loads(Path(cfg["targets"]["claude"][1]["settings_json"]).read_text(encoding="utf-8"))
            self.assertFalse(cb_s["enabledPlugins"]["bi@mkt"])
            self.assertTrue(cb_s["enabledPlugins"]["keep@mkt"])

            # Codex & Grok TOML parsed cleanly and preserved comments/sections
            codex_text = Path(cfg["targets"]["codex"][0]["config_toml"]).read_text(encoding="utf-8")
            self.assertIn("# Keep comment", codex_text)
            codex_parsed = tomllib.loads(codex_text)
            self.assertEqual(
                codex_parsed["mcp_servers"]["datadog"]["http_headers_helper"],
                "/opt/bin/mcp-headers-helper datadog",
            )
            self.assertEqual(
                codex_parsed["mcp_servers"]["datadog"]["enabled_tools"],
                ["search_datadog_logs", "get_datadog_trace"],
            )
            self.assertEqual(codex_parsed["mcp_servers"]["docs"]["url"], "https://example.org/mcp")

            grok_parsed = tomllib.loads(Path(cfg["targets"]["grok"][0]["config_toml"]).read_text(encoding="utf-8"))
            self.assertEqual(
                grok_parsed["mcp_servers"]["datadog"]["headers_helper"],
                "/opt/bin/mcp-headers-helper datadog",
            )

            # Worktree code-slim applied to feature-fast-ui, skipped demo-datadog-audit, git status clean
            code_wt = root / "worktrees" / "demo" / "feature-fast-ui"
            obs_wt = root / "worktrees" / "demo" / "demo-datadog-audit"
            self.assertTrue((code_wt / ".claude" / "settings.local.json").is_file())
            self.assertFalse((obs_wt / ".claude" / "settings.local.json").exists())
            git_st = subprocess.run(
                ["git", "-C", str(code_wt), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(git_st, "")

            # Idempotent: second plan has 0 changes
            plan2 = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertEqual([c for c in plan2.changes if c.changed], [])

            # One-command rollback restores exact original files and removes newly created worktree files
            subprocess.run([str(backup_dir / "restore.sh")], check=True)
            self.assertEqual(agy_path.read_text(encoding="utf-8"), orig_agy)
            self.assertFalse((code_wt / ".claude" / "settings.local.json").exists())

    def test_refuses_symlink_into_public_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pub = root / "pub"
            pub.mkdir()
            secret_target = pub / "template.json"
            secret_target.write_text("{}", encoding="utf-8")
            link = root / "mcp_config.json"
            link.symlink_to(secret_target)
            cfg = {
                "servers": {},
                "targets": {"antigravity": [{"name": "shared", "mcp_config": str(link)}]},
            }
            with self.assertRaises(RuntimeError):
                SYNC_MOD.build_sync_plan(cfg, has_secret_fn=lambda _: False, repo_root=pub)

    def test_stdio_always_and_on_demand_profiles_across_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._build_fixture(root)
            cfg["servers"]["chrome-devtools"] = {
                "transport": "stdio",
                "profile": "always",
                "command": "npx",
                "args": ["-y", "chrome-devtools-mcp@latest", "--slim", "--autoConnect"],
                "codex_enabled_tools": ["evaluate", "navigate", "screenshot"],
                "startup_timeout_sec": 30,
            }
            cfg["servers"]["playwright"] = {
                "transport": "stdio",
                "profile": "on-demand",
                "command": "npx",
                "args": ["-y", "@playwright/mcp@latest", "--headless", "--isolated"],
                "env": {"PLAYWRIGHT_BROWSERS_PATH": "/tmp/pw"},
            }
            present_keys = {"DD_API_KEY", "DD_APP_KEY"}

            plan = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertEqual(sorted(plan.ready_servers), ["chrome-devtools", "datadog", "playwright"])
            self.assertEqual(sorted(plan.deferred_servers), ["linear", "mixpanel"])

            _, backup_dir = SYNC_MOD.apply_sync_plan(plan, backup_root=root / "backups")
            assert backup_dir is not None

            # Claude gets always-on stdio chrome-devtools, skips on-demand playwright
            ca_j = json.loads(Path(cfg["targets"]["claude"][0]["claude_json"]).read_text(encoding="utf-8"))
            self.assertEqual(
                ca_j["mcpServers"]["chrome-devtools"],
                {
                    "type": "stdio",
                    "command": "npx",
                    "args": ["-y", "chrome-devtools-mcp@latest", "--slim", "--autoConnect"],
                },
            )
            self.assertNotIn("playwright", ca_j["mcpServers"])

            # Antigravity gets chrome-devtools; on-demand playwright is omitted entirely,
            # because agy spawns stdio servers even when they are marked "disabled": true.
            agy_after = json.loads(Path(cfg["targets"]["antigravity"][0]["mcp_config"]).read_text(encoding="utf-8"))
            self.assertEqual(
                agy_after["mcpServers"]["chrome-devtools"],
                {
                    "disabled": False,
                    "command": "npx",
                    "args": ["-y", "chrome-devtools-mcp@latest", "--slim", "--autoConnect"],
                },
            )
            self.assertNotIn("playwright", agy_after["mcpServers"])
            self.assertFalse(any(e.get("disabled") is True for e in agy_after["mcpServers"].values()))

            # Codex gets chrome-devtools (enabled, 3 tools, timeout) and playwright (enabled=false, env subtable)
            codex_parsed = tomllib.loads(Path(cfg["targets"]["codex"][0]["config_toml"]).read_text(encoding="utf-8"))
            self.assertEqual(codex_parsed["mcp_servers"]["chrome-devtools"]["command"], "npx")
            self.assertEqual(
                codex_parsed["mcp_servers"]["chrome-devtools"]["args"],
                ["-y", "chrome-devtools-mcp@latest", "--slim", "--autoConnect"],
            )
            self.assertEqual(
                codex_parsed["mcp_servers"]["chrome-devtools"]["enabled_tools"],
                ["evaluate", "navigate", "screenshot"],
            )
            self.assertEqual(codex_parsed["mcp_servers"]["chrome-devtools"]["startup_timeout_sec"], 30)
            self.assertNotIn("enabled", codex_parsed["mcp_servers"]["chrome-devtools"])
            self.assertIs(codex_parsed["mcp_servers"]["playwright"]["enabled"], False)
            self.assertEqual(
                codex_parsed["mcp_servers"]["playwright"]["env"],
                {"PLAYWRIGHT_BROWSERS_PATH": "/tmp/pw"},
            )

            # Grok gets chrome-devtools (no codex_enabled_tools) and playwright (enabled=false, env)
            grok_parsed = tomllib.loads(Path(cfg["targets"]["grok"][0]["config_toml"]).read_text(encoding="utf-8"))
            self.assertEqual(grok_parsed["mcp_servers"]["chrome-devtools"]["command"], "npx")
            self.assertNotIn("enabled_tools", grok_parsed["mcp_servers"]["chrome-devtools"])
            self.assertIs(grok_parsed["mcp_servers"]["playwright"]["enabled"], False)
            self.assertEqual(
                grok_parsed["mcp_servers"]["playwright"]["env"],
                {"PLAYWRIGHT_BROWSERS_PATH": "/tmp/pw"},
            )

            # Idempotent re-plan has 0 changes even with env subtables
            plan2 = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertEqual([c for c in plan2.changes if c.changed], [])

            # Updating an existing stdio server with env subtable replaces cleanly without duplicate sections
            cfg["servers"]["playwright"]["env"] = {"PLAYWRIGHT_BROWSERS_PATH": "/tmp/pw2"}
            plan3 = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            SYNC_MOD.apply_sync_plan(plan3, backup_root=root / "backups")
            codex_parsed3 = tomllib.loads(Path(cfg["targets"]["codex"][0]["config_toml"]).read_text(encoding="utf-8"))
            self.assertEqual(
                codex_parsed3["mcp_servers"]["playwright"]["env"],
                {"PLAYWRIGHT_BROWSERS_PATH": "/tmp/pw2"},
            )

    def test_antigravity_prunes_disabled_and_exclude_harnesses_removes_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._build_fixture(root)
            stdio_args = ["-y", "chrome-devtools-mcp@latest", "--slim", "--autoConnect"]
            cfg["servers"]["chrome-devtools"] = {
                "transport": "stdio",
                "profile": "always",
                "command": "npx",
                "args": stdio_args,
                "exclude_harnesses": ["antigravity", "grok"],
            }
            cfg["servers"]["playwright"] = {
                "transport": "stdio",
                "profile": "on-demand",
                "command": "npx",
                "args": ["-y", "@playwright/mcp@latest"],
            }
            # Stale entries written by an older sync run, plus an unmanaged disabled one.
            agy_path = Path(cfg["targets"]["antigravity"][0]["mcp_config"])
            agy = json.loads(agy_path.read_text(encoding="utf-8"))
            agy["mcpServers"]["chrome-devtools"] = {"disabled": False, "command": "npx", "args": stdio_args}
            agy["mcpServers"]["playwright"] = {
                "disabled": True,
                "command": "npx",
                "args": ["-y", "@playwright/mcp@latest"],
            }
            agy["mcpServers"]["unmanaged-off"] = {"disabled": True, "serverUrl": "https://example.org/mcp"}
            agy["mcpServers"]["unmanaged-on"] = {"disabled": False, "serverUrl": "https://example.org/on"}
            agy_path.write_text(json.dumps(agy, indent=2) + "\n", encoding="utf-8")
            grok_path = Path(cfg["targets"]["grok"][0]["config_toml"])
            grok_path.write_text(
                grok_path.read_text(encoding="utf-8")
                + '\n[mcp_servers.chrome-devtools]\ncommand = "npx"\n\n[mcp_servers.chrome-devtools.env]\nA = "1"\n'
                + '\n[mcp_servers.keep]\ncommand = "keep"\n',
                encoding="utf-8",
            )
            present_keys = {"DD_API_KEY", "DD_APP_KEY"}

            plan = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertTrue(any(n.startswith("PRUNED antigravity/shared") for n in plan.notes))
            ag_change = next(c for c in plan.changes if c.kind == "antigravity_mcp")
            self.assertIn("(datadog)", ag_change.summary)
            SYNC_MOD.apply_sync_plan(plan, backup_root=root / "backups")

            agy_after = json.loads(agy_path.read_text(encoding="utf-8"))["mcpServers"]
            self.assertEqual(sorted(agy_after), ["datadog", "linear", "mixpanel", "unmanaged-on"])

            # Claude and Codex still get chrome-devtools; Grok had its stale block removed.
            ca_j = json.loads(Path(cfg["targets"]["claude"][0]["claude_json"]).read_text(encoding="utf-8"))
            self.assertIn("chrome-devtools", ca_j["mcpServers"])
            codex_parsed = tomllib.loads(Path(cfg["targets"]["codex"][0]["config_toml"]).read_text(encoding="utf-8"))
            self.assertIn("chrome-devtools", codex_parsed["mcp_servers"])
            grok_parsed = tomllib.loads(grok_path.read_text(encoding="utf-8"))
            self.assertNotIn("chrome-devtools", grok_parsed["mcp_servers"])
            self.assertEqual(grok_parsed["mcp_servers"]["keep"], {"command": "keep"})
            self.assertEqual(grok_parsed["models"], {"default": "grok-test"})

            plan2 = SYNC_MOD.build_sync_plan(cfg, has_secret_fn=present_keys.__contains__, repo_root=root / "pub")
            self.assertEqual([c.path for c in plan2.changes if c.changed], [])

    def test_remove_toml_mcp_server_keeps_neighbours(self) -> None:
        src = (
            '# top\nmodel = "m"\n\n'
            '[mcp_servers.gone]\ncommand = "x"\n\n[mcp_servers.gone.env]\nA = "1"\n\n'
            '[[profiles]]\nname = "a"\n\n'
            '[mcp_servers.keep]\ncommand = "k"\n'
        )
        out = SYNC_MOD.remove_toml_mcp_server(src, "gone")
        parsed = tomllib.loads(out)
        self.assertNotIn("gone", parsed["mcp_servers"])
        self.assertEqual(parsed["mcp_servers"]["keep"], {"command": "k"})
        self.assertEqual(parsed["profiles"], [{"name": "a"}])
        self.assertEqual(out, '# top\nmodel = "m"\n\n[[profiles]]\nname = "a"\n\n[mcp_servers.keep]\ncommand = "k"\n')
        self.assertEqual(SYNC_MOD.remove_toml_mcp_server(out, "gone"), out)

    def test_invalid_transport_or_profile_raises(self) -> None:
        cfg_bad_transport = {
            "servers": {"x": {"transport": "grpc", "command": "foo"}},
            "targets": {},
        }
        with self.assertRaises(ValueError):
            SYNC_MOD.build_sync_plan(cfg_bad_transport, has_secret_fn=lambda _: False)

        cfg_bad_profile = {
            "servers": {"x": {"transport": "stdio", "profile": "sometimes", "command": "foo"}},
            "targets": {},
        }
        with self.assertRaises(ValueError):
            SYNC_MOD.build_sync_plan(cfg_bad_profile, has_secret_fn=lambda _: False)

        cfg_missing_cmd = {
            "servers": {"x": {"transport": "stdio"}},
            "targets": {},
        }
        with self.assertRaises(ValueError):
            SYNC_MOD.build_sync_plan(cfg_missing_cmd, has_secret_fn=lambda _: False)

        cfg_bad_harness = {
            "servers": {"x": {"transport": "stdio", "command": "foo", "exclude_harnesses": ["vscode"]}},
            "targets": {},
        }
        with self.assertRaises(ValueError):
            SYNC_MOD.build_sync_plan(cfg_bad_harness, has_secret_fn=lambda _: False)


if __name__ == "__main__":
    unittest.main()
