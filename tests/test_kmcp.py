"""Tests for kmcp and the shared OAuth bridge: token readiness, sync output, discovery, and browser guards."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
WRAPPER = SCRIPTS_DIR / "kmcp.py"
NOOPEN_HOOK = SCRIPTS_DIR / "kmcp.d" / "noopen.mjs"
REFRESH_HOOK = SCRIPTS_DIR / "kmcp.d" / "refresh.mjs"
SHIM_OPEN = SCRIPTS_DIR / "kmcp.d" / "bin" / "open"
PINNED_MCP_REMOTE = Path(
    os.environ.get("MCP_REMOTE_BIN", "~/.local/share/mcp-remote/node_modules/.bin/mcp-remote")
).expanduser()
NODE = shutil.which("node")
# Keep every event these tests cause (and their subprocesses) out of the real log.
os.environ["KMCP_EVENT_LOG"] = str(Path(tempfile.mkdtemp(prefix="kmcp-test-")) / "events.log")


def _node_has_register_hooks() -> bool:
    if not NODE:
        return False
    probe = subprocess.run(
        [NODE, "-e", 'process.exit(typeof require("node:module").registerHooks === "function" ? 0 : 1)'],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


NODE_HOOKS = _node_has_register_hooks()


def _load(name: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS_DIR / name)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


HELPER = _load("mcp-headers-helper.py", "mcp_headers_helper_oauth_test")
SYNC = _load("sync-mcp-config.py", "sync_mcp_config_oauth_test")
WRAP = _load("kmcp.py", "kmcp_test")

URL_A = "https://mcp.example.com/mcp"
URL_B = "https://mcp.example.org/mcp"


def write_tokens(config_dir: Path, url: str, payload: object | str) -> Path:
    path = HELPER.oauth_tokens_path(url, config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def make_canary(root: Path) -> tuple[Path, Path]:
    """A fake `open` on PATH that only records being called."""
    bin_dir = root / "canary-bin"
    bin_dir.mkdir()
    log = root / "canary.log"
    script = bin_dir / "open"
    script.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0\n', encoding="utf-8")
    script.chmod(0o755)
    return bin_dir, log


class TokenStatusTests(unittest.TestCase):
    def test_hash_matches_mcp_remote_rule(self) -> None:
        self.assertEqual(HELPER.mcp_remote_server_hash(URL_A), hashlib.md5(URL_A.encode()).hexdigest())
        path = HELPER.oauth_tokens_path(URL_A, "/tmp/x")
        self.assertEqual(path.parent.name, "mcp-remote-v1")
        self.assertTrue(path.name.endswith("_tokens.json"))

    def test_token_status_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            path = HELPER.oauth_tokens_path(URL_A, d)
            self.assertEqual(HELPER.oauth_tokens_status(path), (False, "no tokens file yet"))

            write_tokens(d, URL_A, "{not json")
            self.assertFalse(HELPER.oauth_tokens_status(path)[0])

            write_tokens(d, URL_A, {"token_type": "Bearer", "access_token": ""})
            self.assertFalse(HELPER.oauth_tokens_status(path)[0])

            now = 10_000_000
            write_tokens(d, URL_A, {"access_token": "a", "expires_at": now - 1})
            usable, reason = HELPER.oauth_tokens_status(path, now_ms=now)
            self.assertFalse(usable)
            self.assertIn("expired", reason)

            write_tokens(d, URL_A, {"access_token": "a", "refresh_token": "r", "expires_at": now - 1})
            self.assertTrue(HELPER.oauth_tokens_status(path, now_ms=now)[0])

            write_tokens(d, URL_A, {"access_token": "a", "expires_at": now + 3_600_000})
            self.assertTrue(HELPER.oauth_tokens_status(path, now_ms=now)[0])

    def test_status_reason_never_contains_token_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            path = write_tokens(d, URL_A, {"access_token": "SECRET-A", "expires_at": 1})
            _, reason = HELPER.oauth_tokens_status(path)
            self.assertNotIn("SECRET", reason)

    def test_check_server_ready_and_required_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "oauth_bridge": {"config_dir": tmp},
                "servers": {"svc": {"url": URL_A, "auth": {"type": "oauth_bridge", "callback_port": 40001}}},
            }
            self.assertEqual(HELPER.required_keys_for_server(cfg["servers"]["svc"]), [])
            ready, missing = HELPER.check_server_ready("svc", cfg, has_fn=lambda k: False)
            self.assertFalse(ready)
            self.assertTrue(missing[0].startswith("oauth:"))
            write_tokens(Path(tmp), URL_A, {"refresh_token": "r"})
            self.assertEqual(HELPER.check_server_ready("svc", cfg), (True, []))

    def test_missing_callback_port_is_rejected(self) -> None:
        cfg = {"servers": {"svc": {"url": URL_A, "auth": {"type": "oauth_bridge"}}}}
        with self.assertRaises(HELPER.HelperError):
            HELPER.oauth_bridge_server("svc", cfg)


class SyncOAuthBridgeTests(unittest.TestCase):
    def _fixture(self, root: Path) -> dict:
        auth_dir = root / "auth"
        cj = root / "claude.json"
        sj = root / "settings.json"
        agy = root / "mcp_config.json"
        codex = root / "codex.toml"
        grok = root / "grok.toml"
        cj.write_text(json.dumps({"mcpServers": {"svc-a": {"type": "http", "url": URL_A}}}), encoding="utf-8")
        sj.write_text(json.dumps({"enabledPlugins": {"keep@mkt": True}}), encoding="utf-8")
        agy.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "svc-a": {"disabled": False, "serverUrl": URL_A},
                        "svc-b": {"disabled": False, "serverUrl": URL_B},
                        "other": {"disabled": False, "serverUrl": "https://other.example.net/mcp"},
                    }
                }
            ),
            encoding="utf-8",
        )
        codex.write_text(
            'model = "m"\n\n[mcp_servers.svc-a]\nurl = "https://stale.example.com/mcp"\n', encoding="utf-8"
        )
        grok.write_text('[mcp_servers.svc-b]\nurl = "https://stale.example.org/mcp"\n', encoding="utf-8")
        return {
            "oauth_bridge": {
                "wrapper": "/opt/bin/kmcp",
                "command": "/opt/mcp-remote/node_modules/.bin/mcp-remote",
                "config_dir": str(auth_dir),
            },
            "servers": {
                "svc-a": {
                    "url": URL_A,
                    "auth": {"type": "oauth_bridge", "callback_port": 40001},
                    "replaces_claude_connectors": ["claude.ai SvcA"],
                    "codex_enabled_tools": ["get_item", "list_items"],
                },
                "svc-b": {
                    "url": URL_B,
                    "auth": {"type": "oauth_bridge", "callback_port": 40002},
                    "replaces_claude_connectors": ["claude.ai SvcB"],
                },
            },
            "targets": {
                "claude": [{"name": "primary", "claude_json": str(cj), "settings_json": str(sj)}],
                "antigravity": [{"name": "shared", "mcp_config": str(agy)}],
                "codex": [{"name": "primary", "config_toml": str(codex)}],
                "grok": [{"name": "primary", "config_toml": str(grok)}],
            },
        }

    def _outputs(self, plan) -> dict[str, str]:
        return {c.kind: c.new_text for c in plan.changes}

    def test_not_signed_in_oauth_stays_rendered_with_a_note(self) -> None:
        # `kmcp serve` refuses without tokens, so the entry stays put and a later
        # sign-in needs no sync.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root)
            write_tokens(root / "auth", URL_B, "{broken")
            plan = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            self.assertEqual(sorted(plan.ready_servers), ["svc-a", "svc-b"])
            self.assertEqual(plan.deferred_servers, {})
            self.assertTrue(any(n.startswith("NOT SIGNED IN svc-a") and "kmcp login svc-a" in n for n in plan.notes))
            out = self._outputs(plan)
            self.assertEqual(sorted(json.loads(out["claude_json"])["mcpServers"]), ["svc-a", "svc-b"])
            self.assertEqual(json.loads(out["claude_settings"])["enabledPlugins"], {"keep@mkt": True})
            self.assertEqual(sorted(json.loads(out["antigravity_mcp"])["mcpServers"]), ["other", "svc-a", "svc-b"])
            self.assertEqual(tomllib.loads(out["codex_toml"])["mcp_servers"]["svc-a"]["command"], "/opt/bin/kmcp")
            self.assertEqual(tomllib.loads(out["codex_toml"])["model"], "m")
            self.assertEqual(tomllib.loads(out["grok_toml"])["mcp_servers"]["svc-b"]["command"], "/opt/bin/kmcp")

    def test_ready_writes_stdio_wrapper_to_all_four_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root)
            auth_dir = str(root / "auth")
            write_tokens(root / "auth", URL_A, {"access_token": "x", "refresh_token": "y"})
            plan = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            self.assertEqual(sorted(plan.ready_servers), ["svc-a", "svc-b"])
            self.assertEqual(plan.deferred_servers, {})
            expected_args = [
                "serve",
                URL_A,
                "40001",
                "--name",
                "svc-a",
                "--config-dir",
                auth_dir,
                "--mcp-remote",
                "/opt/mcp-remote/node_modules/.bin/mcp-remote",
            ]
            out = self._outputs(plan)

            claude = json.loads(out["claude_json"])["mcpServers"]
            self.assertEqual(
                claude["svc-a"],
                {
                    "type": "stdio",
                    "command": "/opt/bin/kmcp",
                    "args": expected_args,
                    "env": {"MCP_REMOTE_CONFIG_DIR": auth_dir},
                },
            )
            self.assertNotIn("headersHelper", json.dumps(claude))
            denied = [d["serverName"] for d in json.loads(out["claude_settings"])["deniedMcpServers"]]
            self.assertIn("claude.ai SvcA", denied)

            agy = json.loads(out["antigravity_mcp"])["mcpServers"]
            self.assertEqual(agy["svc-a"]["command"], "/opt/bin/kmcp")
            self.assertEqual(agy["svc-a"]["args"], expected_args)
            self.assertNotIn("serverUrl", agy["svc-a"])
            self.assertEqual(agy["svc-b"]["command"], "/opt/bin/kmcp")

            codex = tomllib.loads(out["codex_toml"])["mcp_servers"]["svc-a"]
            self.assertEqual(codex["command"], "/opt/bin/kmcp")
            self.assertEqual(codex["args"], expected_args)
            self.assertEqual(codex["enabled_tools"], ["get_item", "list_items"])
            self.assertEqual(codex["startup_timeout_sec"], 30)
            self.assertEqual(codex["env"], {"MCP_REMOTE_CONFIG_DIR": auth_dir})
            self.assertNotIn("url", codex)

            grok = tomllib.loads(out["grok_toml"])["mcp_servers"]
            self.assertEqual(grok["svc-a"]["args"], expected_args)
            self.assertIn("svc-b", grok)

    def test_json_semantic_compare_ignores_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._fixture(root)
            write_tokens(root / "auth", URL_A, {"access_token": "x", "refresh_token": "y"})
            plan = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            SYNC.apply_sync_plan(plan, backup_root=root / "backups")
            cj = Path(cfg["targets"]["claude"][0]["claude_json"])
            # Claude Code rewrites the file compactly and without the trailing newline.
            cj.write_text(json.dumps(json.loads(cj.read_text(encoding="utf-8"))), encoding="utf-8")
            again = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            self.assertEqual([c.path for c in again.changes if c.changed], [])
            # A real content change is still detected.
            data = json.loads(cj.read_text(encoding="utf-8"))
            data["mcpServers"].pop("svc-a")
            cj.write_text(json.dumps(data), encoding="utf-8")
            third = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            self.assertEqual([c.path for c in third.changes if c.changed], [cj])

    def test_toml_targets_still_compare_by_text(self) -> None:
        change = SYNC.PlannedChange(Path("/x"), "codex_toml", "a = 1\n", "a = 1", "s")
        self.assertTrue(change.changed)
        json_change = SYNC.PlannedChange(Path("/x"), "claude_json", '{"a": 1}\n', '{"a":1}', "s")
        self.assertFalse(json_change.changed)


class ClaudeDiscoverTests(unittest.TestCase):
    def test_discover_dedupes_sorts_and_keeps_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            homes = []
            for name in ("zzzz2222-b", "aaaa1111-a"):
                home = root / "profiles" / name / "home"
                home.mkdir(parents=True)
                (home / ".claude.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
                (home / "settings.json").write_text(
                    json.dumps({"enabledPlugins": {"tool@mkt": True, "other@mkt": True}}), encoding="utf-8"
                )
                homes.append(home)
            (root / "profiles" / "stray-file").write_text("x", encoding="utf-8")
            explicit_home = homes[0]
            cfg = {
                "servers": {"local": {"transport": "stdio", "command": "/bin/tool", "args": ["--x"]}},
                "targets": {
                    "claude": [
                        {
                            "name": "named",
                            "claude_json": str(explicit_home / ".claude.json"),
                            "settings_json": str(explicit_home / "settings.json"),
                        },
                        {
                            "name": "auto",
                            "discover": str(root / "profiles" / "*" / "home"),
                            "deny_connectors": ["claude.ai Example"],
                            "enable_artifact": False,
                        },
                    ]
                },
            }
            notes: list[str] = []
            accts = SYNC.expand_claude_targets(cfg["targets"]["claude"], notes)
            self.assertEqual([a["name"] for a in accts], ["named", "auto/aaaa1111"])
            self.assertEqual(accts[1]["deny_connectors"], ["claude.ai Example"])

            plan = SYNC.build_sync_plan(cfg, repo_root=root / "pub")
            settings = [json.loads(c.new_text) for c in plan.changes if c.kind == "claude_settings"]
            self.assertEqual(len(settings), 2)
            for s in settings:
                self.assertEqual(s["enabledPlugins"], {"tool@mkt": True, "other@mkt": True})
            discovered = [json.loads(c.new_text) for c in plan.changes if c.path == homes[1] / "settings.json"]
            self.assertEqual(discovered[0]["enableArtifact"], False)
            for c in plan.changes:
                if c.kind == "claude_json":
                    self.assertIn("local", json.loads(c.new_text)["mcpServers"])

    def test_discover_rejects_unknown_keys(self) -> None:
        with self.assertRaises(ValueError):
            SYNC.expand_claude_targets([{"discover": "/nonexistent/*", "mcpServers": {}}], [])


class WrapperGuardTests(unittest.TestCase):
    def _run(self, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(WRAPPER), *args], env=env, capture_output=True, text=True, timeout=30, check=False
        )

    def test_serve_refuses_without_tokens_and_never_opens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canary_bin, canary_log = make_canary(root)
            env = dict(os.environ, PATH=f"{canary_bin}{os.pathsep}{os.environ.get('PATH', '')}")
            for payload in (None, "{broken", {"token_type": "Bearer"}):
                auth = root / f"auth-{len(str(payload))}"
                if payload is not None:
                    write_tokens(auth, URL_A, payload)
                started = time.monotonic()
                proc = self._run(["serve", URL_A, "40001", "--name", "svc-a", "--config-dir", str(auth)], env)
                self.assertEqual(proc.returncode, WRAP.EXIT_NOT_SIGNED_IN)
                self.assertLess(time.monotonic() - started, 10)
                self.assertIn("kmcp login svc-a", proc.stderr)
                self.assertEqual(proc.stdout, "")
            self.assertFalse(canary_log.exists())

    def test_serve_env_puts_guard_first_and_sets_dir(self) -> None:
        env = WRAP.build_serve_env(
            {"PATH": "/usr/bin", "BROWSER": "x"}, config_dir="/d", hint="h", url=URL_A, name="svc-a"
        )
        self.assertTrue(env["PATH"].startswith(str(SHIM_OPEN.parent)))
        self.assertEqual(env["MCP_REMOTE_CONFIG_DIR"], "/d")
        self.assertNotIn("BROWSER", env)
        broker = json.loads(env["KMCP_BROKER_CMD"])
        self.assertEqual(
            broker[1:], [str(WRAPPER), "_exchange", "--url", URL_A, "--config-dir", "/d", "--name", "svc-a"]
        )
        self.assertEqual(env["KMCP_SERVER_NAME"], "svc-a")
        argv = WRAP.build_serve_command(node="/n", entry=Path("/e.js"), url=URL_A, port=40001)
        hooks = ["--import", NOOPEN_HOOK.as_uri(), "--import", REFRESH_HOOK.as_uri()]
        self.assertEqual(argv, ["/n", *hooks, "/e.js", URL_A, "40001"])

    def test_serve_refuses_unpinned_mcp_remote_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth = root / "auth"
            write_tokens(auth, URL_A, {"access_token": "x", "refresh_token": "y"})
            dist = root / "pkg" / "dist"
            dist.mkdir(parents=True)
            (dist / "proxy.js").write_text("process.exit(0)\n", encoding="utf-8")
            (root / "pkg" / "package.json").write_text(json.dumps({"version": "9.9.9"}), encoding="utf-8")
            canary_bin, canary_log = make_canary(root)
            env = dict(os.environ, PATH=f"{canary_bin}{os.pathsep}{os.environ.get('PATH', '')}")
            args = ["serve", URL_A, "40001", "--name", "svc-a", "--config-dir", str(auth)]
            proc = self._run([*args, "--mcp-remote", str(dist / "proxy.js"), "--expect-version", "0.18.0"], env)
            self.assertEqual(proc.returncode, WRAP.EXIT_SETUP_ERROR)
            self.assertIn("9.9.9", proc.stderr)
            self.assertFalse(canary_log.exists())

    def test_path_shim_refuses(self) -> None:
        proc = subprocess.run(
            [str(SHIM_OPEN), "https://example.com"],
            env={"KMCP_LOGIN_HINT": "do-login"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("do-login", proc.stderr)

    @unittest.skipUnless(NODE_HOOKS, "node without module.registerHooks")
    def test_noopen_hook_blocks_open_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            canary_bin, canary_log = make_canary(root)
            env = dict(os.environ, PATH=f"{canary_bin}{os.pathsep}{os.environ.get('PATH', '')}")
            env["KMCP_LOGIN_HINT"] = "kmcp login svc-a"
            script = root / "probe.mjs"
            script.write_text('import open from "open";\nawait open("https://example.com/authorize");\n', "utf-8")
            proc = subprocess.run(
                [str(NODE), "--import", NOOPEN_HOOK.as_uri(), str(script)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertIn("kmcp login svc-a", proc.stderr)
            self.assertFalse(canary_log.exists())


class RefreshBrokerTests(unittest.TestCase):
    """exchange() is the only redeemer of refresh tokens; these pin its decisions."""

    ENDPOINT = "https://auth.example.com/token"
    NOW = 1_800_000_000.0

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.tokens = HELPER.oauth_tokens_path(URL_A, self.dir)
        self.log = self.dir / "events.log"
        self._old_log = os.environ.get("KMCP_EVENT_LOG")
        os.environ["KMCP_EVENT_LOG"] = str(self.log)
        self.sent: list[tuple[str, dict[str, str], str]] = []

    def tearDown(self) -> None:
        os.environ["KMCP_EVENT_LOG"] = self._old_log or ""
        self.tmp.cleanup()

    def _store(self, refresh: str, *, expires_in_s: float, access: str = "acc-1") -> None:
        expires_at = int((self.NOW + expires_in_s) * 1000)
        payload = {"access_token": access, "token_type": "bearer", "refresh_token": refresh, "expires_at": expires_at}
        write_tokens(self.dir, URL_A, {**payload, "requested_scope": "read", "issuer": "https://auth.example.com"})

    def _send(self, status: int, body: dict) -> object:
        def send(url: str, headers: dict[str, str], form: str) -> tuple[int, str, str]:
            self.sent.append((url, headers, form))
            return status, "application/json", json.dumps(body)

        return send

    def _exchange(self, requested: str, send: object, **extra: str) -> dict:
        form = f"grant_type=refresh_token&refresh_token={requested}&client_id=cid"
        req = {"url": self.ENDPOINT, "headers": {"content-type": "x", "cookie": "drop-me", **extra}, "body": form}
        return WRAP.exchange(req, url=URL_A, config_dir=str(self.dir), name="svc-a", send=send, clock=lambda: self.NOW)

    def test_answers_from_disk_when_a_sibling_already_rotated(self) -> None:
        self._store("ref-2", expires_in_s=3000, access="acc-2")
        answer = self._exchange("ref-1", self._send(500, {}))
        self.assertEqual(self.sent, [])
        body = json.loads(answer["body"])
        self.assertEqual((answer["status"], body["access_token"], body["refresh_token"]), (200, "acc-2", "ref-2"))
        self.assertEqual(body["expires_in"], 3000)
        self.assertIn("refresh-shared", self.log.read_text())

    def test_redeems_newest_on_disk_and_saves_before_answering(self) -> None:
        self._store("ref-2", expires_in_s=-10)
        issued = {"access_token": "acc-3", "token_type": "bearer", "refresh_token": "ref-3", "expires_in": 3600}
        answer = self._exchange("ref-1", self._send(200, issued))
        self.assertEqual(len(self.sent), 1)
        url, headers, form = self.sent[0]
        self.assertEqual(url, self.ENDPOINT)
        self.assertIn("refresh_token=ref-2", form)
        self.assertNotIn("ref-1", form)
        self.assertNotIn("cookie", headers)
        saved = json.loads(self.tokens.read_text())
        self.assertEqual((saved["access_token"], saved["refresh_token"]), ("acc-3", "ref-3"))
        self.assertEqual(saved["expires_at"], int((self.NOW + 3600) * 1000))
        self.assertEqual((saved["requested_scope"], saved["issuer"]), ("read", "https://auth.example.com"))
        self.assertEqual(os.stat(self.tokens).st_mode & 0o777, 0o600)
        self.assertEqual(answer["status"], 200)
        log = self.log.read_text()
        self.assertIn("refreshed expires_in=3600 rotated=yes caller_stale=yes endpoint=auth.example.com/token", log)
        for secret in ("acc-", "ref-"):
            self.assertNotIn(secret, log)

    def test_live_token_with_same_refresh_still_refreshes(self) -> None:
        # The caller holds what is on disk, so the server refused that bearer (401 path): refresh it.
        self._store("ref-1", expires_in_s=3000)
        issued = {"access_token": "acc-2", "token_type": "bearer", "expires_in": 60}
        self._exchange("ref-1", self._send(200, issued))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(json.loads(self.tokens.read_text())["refresh_token"], "ref-1")  # not rotated: kept
        self.assertIn("rotated=no", self.log.read_text())

    def test_refusal_passes_through_and_leaves_the_file(self) -> None:
        self._store("ref-1", expires_in_s=-10)
        before = self.tokens.read_text()
        answer = self._exchange("ref-1", self._send(400, {"error": "invalid_grant"}))
        self.assertEqual(answer["status"], 400)
        self.assertEqual(self.tokens.read_text(), before)
        self.assertIn("refresh-refused status=400 error=invalid_grant", self.log.read_text())

    def test_no_tokens_on_disk_or_bad_endpoint_never_sends(self) -> None:
        with self.assertRaises(WRAP.BrokerError):
            self._exchange("ref-1", self._send(200, {}))
        self._store("ref-1", expires_in_s=-10)
        req = {"url": "http://evil.example.com/token", "headers": {}, "body": "grant_type=refresh_token"}
        with self.assertRaises(WRAP.BrokerError):
            WRAP.exchange(req, url=URL_A, config_dir=str(self.dir), name="svc-a", send=self._send(200, {}))
        not_refresh = {"url": self.ENDPOINT, "headers": {}, "body": '{"q": "grant_type=refresh_token"}'}
        with self.assertRaises(WRAP.BrokerError):
            WRAP.exchange(not_refresh, url=URL_A, config_dir=str(self.dir), name="svc-a", send=self._send(200, {}))
        self.assertEqual(self.sent, [])

    def test_lock_is_exclusive_across_descriptors(self) -> None:
        held = WRAP.refresh_lock(self.dir, URL_A)
        with held, self.assertRaises(WRAP.BrokerError), WRAP.refresh_lock(self.dir, URL_A, wait_s=0.2):
            pass
        with WRAP.refresh_lock(self.dir, URL_A, wait_s=0.2):
            pass  # released with its holder

    def test_exchange_cli_fails_like_a_network_error(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(WRAPPER), "_exchange", "--url", URL_A, "--config-dir", str(self.dir), "--name", "x"],
            input=json.dumps({"url": self.ENDPOINT, "headers": {}, "body": "grant_type=refresh_token&refresh_token=r"}),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, WRAP.EXIT_BROKER_FAILED)
        self.assertEqual(proc.stdout, "")
        self.assertIn("refresh-failed reason=BrokerError", self.log.read_text())


class KmcpCliTests(unittest.TestCase):
    SECRET_VALUE = "kmcp-test-secret-value-9f2c"
    ACCESS_VALUE = "kmcp-test-access-value-71ab"

    def _run(self, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(WRAPPER), *args],
            env=env or dict(os.environ),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def _config(self, root: Path) -> Path:
        auth = root / "auth"
        write_tokens(auth, URL_A, {"access_token": self.ACCESS_VALUE, "refresh_token": "r-" + self.ACCESS_VALUE})
        cfg = {
            "oauth_bridge": {"config_dir": str(auth)},
            "servers": {
                "keyed": {
                    "url": "https://keyed.example.com/mcp",
                    "auth": {
                        "type": "keychain_headers",
                        "headers": {"X-A": "KMCP_TEST_KEY_A", "X-B": "KMCP_TEST_KEY_B"},
                    },
                },
                "svc-a": {"url": URL_A, "auth": {"type": "oauth_bridge", "callback_port": 40001}},
                "svc-b": {"url": URL_B, "auth": {"type": "oauth_bridge", "callback_port": 40002}},
                "local": {"transport": "stdio", "command": "/bin/true", "profile": "on-demand"},
            },
            "targets": {},
        }
        path = root / "private.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def _env(self) -> dict[str, str]:
        env = dict(os.environ, MCP_SECRET_BACKEND="env", KMCP_TEST_KEY_A=self.SECRET_VALUE)
        env.pop("KMCP_TEST_KEY_B", None)
        return env

    def test_sync_defaults_to_apply_and_passes_args_through(self) -> None:
        self.assertEqual(WRAP.build_sync_argv([]), [sys.executable, str(WRAP.SYNC_PATH), "--apply"])
        self.assertEqual(WRAP.build_sync_argv(["--check"])[2:], ["--check"])
        self.assertEqual(WRAP.build_sync_argv(["--dry-run", "--show-diff"])[2:], ["--dry-run", "--show-diff"])
        self.assertTrue(WRAP.SYNC_PATH.is_file())

    def test_sync_dispatch_execs_sync_script(self) -> None:
        calls: list[list[str]] = []
        original = WRAP.os.execv
        WRAP.os.execv = lambda path, argv: calls.append([path, *argv])  # type: ignore[assignment]
        try:
            WRAP.main(["sync"])
            WRAP.main(["sync", "--check"])
        finally:
            WRAP.os.execv = original  # type: ignore[assignment]
        self.assertEqual(calls[0][-2:], [str(WRAP.SYNC_PATH), "--apply"])
        self.assertEqual(calls[1][-2:], [str(WRAP.SYNC_PATH), "--check"])
        self.assertNotIn("--apply", calls[1])

    def test_sync_flags_reach_sync_mcp_config(self) -> None:
        proc = self._run(["sync", "--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--apply", proc.stdout)
        self.assertIn("--check", proc.stdout)

    def test_status_shows_every_auth_mode_and_fix_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            proc = self._run(["status", "--config", str(cfg)], self._env())
            self.assertEqual(proc.returncode, WRAP.EXIT_NOT_READY, proc.stderr)
            out = proc.stdout.splitlines()
            self.assertRegex(out[0], r"^SERVER\s+AUTH\s+STATE\s+SIGNED IN\s+ACCESS TOKEN\s+LAST REFRESH\s+NOTE$")
            rows = [line for line in out[1:] if line.strip() and not line.startswith(("Agent", "Next"))]
            lines = {line.split()[0]: line for line in rows}
            self.assertRegex(lines["keyed"], r"key\s+missing key\s+-\s+-\s+-\s+ksecret set KMCP_TEST_KEY_B$")
            self.assertNotIn("KMCP_TEST_KEY_A", lines["keyed"])
            self.assertRegex(lines["svc-a"], r"oauth\s+ready\s+\?\s+no expiry\s+-$")
            self.assertRegex(lines["svc-b"], r"oauth\s+needs login\s+-\s+-\s+-\s+km login svc-b, no tokens file yet$")
            self.assertRegex(lines["local"], r"none\s+ready\s+-\s+-\s+-\s+stdio, on-demand$")
            # The ACCESS TOKEN column starts at the same offset on every row.
            col = out[0].index("ACCESS TOKEN")
            for name in ("keyed", "svc-a", "svc-b", "local"):
                self.assertEqual(lines[name][col - 2 : col], "  ", name)
                self.assertNotEqual(lines[name][col], " ", name)
            self.assertIn("Agent configs: 0 targets, in sync.", proc.stdout)
            self.assertIn("Next: ksecret set KMCP_TEST_KEY_B && km login svc-b && km sync", proc.stdout)
            for leaked in (self.SECRET_VALUE, self.ACCESS_VALUE):
                self.assertNotIn(leaked, proc.stdout + proc.stderr)

    def test_status_times_signed_in_and_access_renewal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = json.loads(self._config(root).read_text(encoding="utf-8"))
            auth = root / "auth"
            now = 1_800_000_000.0
            write_tokens(auth, URL_A, {"access_token": "a", "refresh_token": "r", "expires_at": (now + 5400) * 1000})
            WRAP.record_login(str(auth), URL_A, now=now - 3 * 86400)
            self.assertEqual(os.stat(WRAP.state_dir(auth) / WRAP.LOGINS_FILE).st_mode & 0o777, 0o600)
            row = WRAP.server_status("svc-a", cfg, HELPER, now=now)
            self.assertEqual((row["state"], row["signed_in"], row["access"]), ("ready", "3d ago", "renews in 1h"))
            write_tokens(auth, URL_A, {"access_token": "a", "refresh_token": "r", "expires_at": (now - 60) * 1000})
            self.assertEqual(WRAP.server_status("svc-a", cfg, HELPER, now=now)["access"], "renews on next use")
            WRAP.record_login(str(auth), URL_B, now=now - 120)
            self.assertEqual(
                json.loads((WRAP.state_dir(auth) / WRAP.LOGINS_FILE).read_text())[URL_A], int(now - 3 * 86400)
            )

    def test_status_shows_last_refresh_outcome_from_the_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = json.loads(self._config(root).read_text(encoding="utf-8"))
            log = root / "events.log"
            log.write_text(
                "2027-01-15T07:00:00Z svc-a pid=1 refreshed expires_in=60 rotated=yes\n"
                "2027-01-15T07:20:00.123Z svc-a pid=2 sdk [mcp-sdk] noise\n"
                "2027-01-15T07:30:00Z svc-a pid=3 refresh-refused status=400 error=invalid_grant\n"
                "garbage line\n",
                encoding="utf-8",
            )
            outcomes = WRAP.last_refresh_outcomes(log)
            self.assertEqual(outcomes["svc-a"][0], "refused")
            row = WRAP.server_status("svc-a", cfg, HELPER, now=outcomes["svc-a"][1] + 7200, refreshes=outcomes)
            self.assertEqual(row["last_refresh"], "refused 2h ago")
            self.assertEqual(WRAP.server_status("svc-b", cfg, HELPER, refreshes=outcomes)["last_refresh"], "-")

    def test_server_name_alone_means_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            env = dict(self._env(), MCP_PRIVATE_CONFIG=str(cfg))
            proc = self._run(["svc-a", "--no-sync-check"], env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual([ln.split()[0] for ln in proc.stdout.splitlines()], ["SERVER", "svc-a"])
            self.assertIn("unknown server", self._run(["nope"], env).stderr)

    def test_human_span_and_table(self) -> None:
        spans = [WRAP.human_span(s) for s in (5, 600, 7200, 47 * 3600, 3 * 86400)]
        self.assertEqual(spans, ["1m", "10m", "2h", "47h", "3d"])
        self.assertEqual(WRAP.format_table(["A", "BB"], [["xyz", "1"], ["q", ""]]), ["A    BB", "xyz  1", "q"])

    def test_status_ready_and_name_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            proc = self._run(["status", "svc-a", "local", "--config", str(cfg), "--no-sync-check"], self._env())
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("svc-b", proc.stdout)
            self.assertNotIn("Next:", proc.stdout)
            bad = self._run(["status", "nope", "--config", str(cfg)], self._env())
            self.assertEqual(bad.returncode, WRAP.EXIT_SETUP_ERROR)
            self.assertIn("unknown server", bad.stderr)

    def test_bare_and_flag_only_invocations_run_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            env = dict(self._env(), MCP_PRIVATE_CONFIG=str(cfg))
            bare = self._run([], env)
            self.assertEqual(bare.returncode, WRAP.EXIT_NOT_READY, bare.stderr)
            self.assertTrue(bare.stdout.startswith("SERVER "), bare.stdout)
            self.assertIn("Agent configs:", bare.stdout)
            flagged = self._run(["--no-sync-check"], env)
            self.assertTrue(flagged.stdout.startswith("SERVER "), flagged.stdout)
            self.assertNotIn("Agent configs:", flagged.stdout)

    def test_login_guides_without_opening_anything(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._config(root)
            canary_bin, canary_log = make_canary(root)
            env = dict(self._env(), PATH=f"{canary_bin}{os.pathsep}{os.environ.get('PATH', '')}")
            bare = self._run(["login", "--config", str(cfg)], env)
            self.assertEqual(bare.returncode, WRAP.EXIT_SETUP_ERROR)
            self.assertIn("svc-a, svc-b", bare.stderr)
            keyed = self._run(["login", "keyed", "--config", str(cfg)], env)
            self.assertEqual(keyed.returncode, WRAP.EXIT_SETUP_ERROR)
            self.assertIn("ksecret set", keyed.stderr)
            self.assertNotIn(self.SECRET_VALUE, keyed.stdout + keyed.stderr)
            self.assertFalse(canary_log.exists())

    def test_top_level_help_lists_commands(self) -> None:
        proc = self._run(["--help"])
        self.assertEqual(proc.returncode, 0)
        for cmd in ("kmcp login <name>", "kmcp status", "kmcp sync", "kmcp serve"):
            self.assertIn(cmd, proc.stdout)
        self.assertIn("bare `km` runs `km status`", proc.stdout)
        for cmd in ("login", "status", "serve"):
            sub_help = self._run([cmd, "-h"])
            self.assertEqual(sub_help.returncode, 0)
            self.assertTrue(sub_help.stdout.startswith(f"usage: kmcp {cmd} "), sub_help.stdout)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(NODE_HOOKS and PINNED_MCP_REMOTE.exists(), "pinned mcp-remote or node hooks unavailable")
class PinnedMcpRemoteIntegrationTests(unittest.TestCase):
    """Runs the real pinned mcp-remote against a localhost mock; no real service or browser."""

    def test_login_serve_and_runtime_guard(self) -> None:
        spec = importlib.util.spec_from_file_location("mcp_oauth_mock", TESTS_DIR / "mcp_oauth_mock.py")
        assert spec is not None and spec.loader is not None
        mock_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mock_mod)
        MockServer = mock_mod.MockServer  # noqa: N806

        with tempfile.TemporaryDirectory() as tmp, MockServer() as mock:
            root = Path(tmp)
            auth = root / "auth"
            port = _free_port()
            # Stand-in browser for login only: follows the authorize redirect to the callback.
            browser_bin = root / "browser-bin"
            browser_bin.mkdir()
            browser_log = root / "browser.log"
            fake = browser_bin / "open"
            fake.write_text(
                f'#!/bin/sh\necho "$@" >> "{browser_log}"\nexec curl -s -o /dev/null -L --max-time 10 "$1"\n', "utf-8"
            )
            fake.chmod(0o755)
            priv = root / "private.json"
            priv.write_text(
                json.dumps(
                    {
                        "oauth_bridge": {"command": str(PINNED_MCP_REMOTE), "config_dir": str(auth)},
                        "servers": {
                            "mock": {"url": mock.mcp_url, "auth": {"type": "oauth_bridge", "callback_port": port}}
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = dict(os.environ, PATH=f"{browser_bin}{os.pathsep}{os.environ.get('PATH', '')}")

            login = subprocess.run(
                [sys.executable, str(WRAPPER), "login", "mock", "--config", str(priv)],
                env=env,
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            self.assertEqual(login.returncode, 0, login.stderr[-2000:])
            tokens = HELPER.oauth_tokens_path(mock.mcp_url, auth)
            self.assertTrue(tokens.is_file())
            self.assertEqual(tokens.name, f"{hashlib.md5(mock.mcp_url.encode()).hexdigest()}_tokens.json")
            self.assertEqual(len(browser_log.read_text(encoding="utf-8").splitlines()), 1)
            browser_log.unlink()

            serve_cmd = [sys.executable, str(WRAPPER), "serve", mock.mcp_url, str(port), "--name", "mock"]
            serve_cmd += ["--config-dir", str(auth), "--mcp-remote", str(PINNED_MCP_REMOTE)]
            init = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            }
            proc = subprocess.Popen(
                serve_cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(json.dumps(init) + "\n")
                proc.stdin.flush()
                reply = json.loads(proc.stdout.readline())
                self.assertEqual(reply["result"]["serverInfo"]["name"], "mock-mcp")
                proc.stdin.close()
                proc.wait(timeout=20)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()

            # Runtime guard: access token revoked and refresh rejected -> exit, never a browser.
            mock.state.valid_access.clear()
            mock.state.refresh_ok = False
            proc = subprocess.Popen(
                serve_cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            try:
                _, err = proc.communicate(json.dumps(init) + "\n", timeout=60)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            self.assertEqual(proc.returncode, 3, err[-2000:])
            self.assertIn("kmcp login mock", err)
            self.assertFalse(browser_log.exists())
            # mcp-remote drops the rejected tokens, so the next start is refused before node runs.
            self.assertFalse(HELPER.oauth_tokens_status(tokens)[0])
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))  # callback port released


if __name__ == "__main__":
    unittest.main()
