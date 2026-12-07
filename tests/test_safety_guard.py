"""Comprehensive tests for lki-safety-guard native hook and sync-safety-guard.py."""

from __future__ import annotations

import importlib.util
import json
import os
import statistics
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_BIN = Path(os.environ.get("LKI_SAFETY_GUARD_BIN", Path.home() / ".local/bin/lki-safety-guard"))
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync-safety-guard.py"


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("sync_safety_guard", SYNC_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _synthetic_secrets() -> dict[str, str]:
    """Construct realistic-looking synthetic tokens dynamically to keep tests self-contained."""
    return {
        "openai_classic": "sk-" + "Ab12Cd34Ef56Gh78Ij90Kl12",
        "openai_proj": "sk-proj-" + "Xy98Zw76Vu54Ts32Rq10Po98",
        "anthropic": "sk-ant-" + "api03-Ab12Cd34Ef56Gh78Ij90Kl12",
        "stripe_live": "sk_live_" + "51Ab12Cd34Ef56Gh78Ij90Kl12",
        "ghp": "ghp_" + "Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56Qr78",
        "gho": "gho_" + "Zx98Cv76Bn54Mk32Lp10Qw98Er76Ty54Ui32",
        "github_pat": "github_pat_" + "11A2B3C4D5E6F7G8H9I0J1K2L3M4N5O6P7",
        "slack_bot": "xoxb-" + "1234567890" + "-" + "123456789012" + "-" + "AbCdEfGhIjKlMnOpQr",
        "aws_key": "AKIA" + "7X9Q2M4P8L3K5N1R",
        "google_api": "AIza" + "SyD1Ab2Cd3Ef4Gh5Ij6Kl7Mn8Op9Qr0St1U",
        "pem": "-----BEGIN " + "RSA PRIVATE KEY-----",
    }


@unittest.skipUnless(NATIVE_BIN.is_file(), "build ~/.local/bin/lki-safety-guard first")
class SafetyGuardNativeTests(unittest.TestCase):
    def _run(self, cmd: str, harness: str = "claude", cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        if harness == "agy":
            args_obj: dict[str, object] = {"CommandLine": cmd}
            if cwd:
                args_obj["Cwd"] = cwd
            payload = {"toolCall": {"name": "run_command", "args": args_obj}}
        else:
            ti: dict[str, object] = {"command": cmd}
            if cwd:
                ti["cwd"] = cwd
            payload = {"tool_name": "Bash", "tool_input": ti}
            if cwd:
                payload["cwd"] = cwd
        return subprocess.run(
            [str(NATIVE_BIN), harness],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=False,
        )

    def _assert_blocked(self, cmd: str, keyword: str, cwd: str | None = None) -> None:
        for harness in ("claude", "codex", "agy"):
            res = self._run(cmd, harness=harness, cwd=cwd)
            if harness == "agy":
                self.assertEqual(res.returncode, 0, msg=f"agy rc for {cmd!r}: stderr={res.stderr!r}")
                body = json.loads(res.stdout)
                self.assertEqual(body.get("decision"), "deny", msg=f"agy allowed {cmd!r}")
                self.assertIn(keyword.lower(), body.get("reason", "").lower(), msg=f"agy reason for {cmd!r}")
            else:
                self.assertEqual(res.returncode, 2, msg=f"{harness} allowed {cmd!r}: out={res.stdout!r}")
                self.assertEqual(res.stdout, "", msg=f"{harness} wrote stdout on deny for {cmd!r}")
                self.assertIn(keyword.lower(), res.stderr.lower(), msg=f"{harness} stderr for {cmd!r}")

    def _assert_allowed(self, cmd: str, cwd: str | None = None) -> None:
        for harness in ("claude", "codex", "agy"):
            res = self._run(cmd, harness=harness, cwd=cwd)
            self.assertEqual(res.returncode, 0, msg=f"{harness} blocked safe {cmd!r}: stderr={res.stderr!r}")
            self.assertEqual(res.stdout, "", msg=f"{harness} denied safe {cmd!r}: stdout={res.stdout!r}")
            self.assertEqual(res.stderr, "", msg=f"{harness} stderr on safe {cmd!r}: stderr={res.stderr!r}")

    def test_blocks_blind_kills(self) -> None:
        cases = [
            "pkill -f node",
            "pkill -9 next-server",
            "/usr/bin/pkill -n python",
            "sudo pkill -f worker",
            "env FOO=1 pkill node",
            "killall Chrome",
            "killall -9 node",
            "echo ok && pkill -f vite",
            "kill $(lsof -ti :3000)",
            'kill -9 "$(lsof -ti:8080)"',
            "kill -TERM $(/usr/sbin/lsof -ti tcp:3000)",
            "kill -9 `lsof -ti :3000`",
            "kill $(pgrep -f next-server)",
            "kill -9 $(pidof node)",
            "pgrep -f next | xargs kill -9",
            "lsof -ti :3000 | xargs -r kill",
            "lsof -ti :3000 | xargs -I{} /bin/kill -TERM {}",
            "ps aux | grep node | awk '{print $2}' | xargs kill",
            "sh -c 'pkill -f node'",
            'bash -lc "killall node"',
            'eval "pkill -f node"',
            "echo $(pkill -f node)",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "kill")

    def test_blocks_force_push_main_master(self) -> None:
        cases = [
            "git push --force origin main",
            "git push -f origin master",
            "git push --force-with-lease origin main",
            "git push --force-with-lease=main:abc123 origin HEAD:main",
            "git push -fu origin main",
            "git push origin +HEAD:main",
            "git push origin +main",
            "git push origin +refs/heads/master:refs/heads/master",
            "git -C /tmp/repo push --force origin refs/heads/main",
            "git push --force --all",
            "git push --mirror --force",
            "sh -c 'git push -f origin main'",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "force push")

    def test_bare_force_push_respects_current_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_main = Path(tmp) / "on-main"
            (repo_main / ".git").mkdir(parents=True)
            (repo_main / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self._assert_blocked("git push --force", "force push", cwd=str(repo_main))
            self._assert_blocked("git push -f origin", "force push", cwd=str(repo_main))
            self._assert_blocked(f"git -C {repo_main} push --force-with-lease", "force push", cwd=tmp)

            repo_feat = Path(tmp) / "on-feat"
            (repo_feat / ".git").mkdir(parents=True)
            (repo_feat / ".git" / "HEAD").write_text("ref: refs/heads/feat/my-pr\n", encoding="utf-8")
            self._assert_allowed("git push --force", cwd=str(repo_feat))
            self._assert_allowed("git push --force-with-lease origin", cwd=str(repo_feat))

    def test_blocks_gh_api_merge_queue(self) -> None:
        cases = [
            "gh api -X POST repos/my-org/my-project/rulesets -f name=mq -f 'rules[][type]=merge_queue'",
            "gh api repos/my-org/my-project/rulesets -F 'rules[][type]=merge_queue'",
            "gh api -X PATCH repos/my-org/my-project -f allow_merge_queue=true",
            "gh api --method PUT repos/my-org/my-project/rulesets/1 -f 'type=merge_queue'",
            (
                "gh api graphql -f query='mutation { createRepositoryRuleset("
                "input: { rules: [{ type: MERGE_QUEUE }] }) { ruleset { id } } }'"
            ),
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                self._assert_blocked(cmd, "merge queue")

        with tempfile.TemporaryDirectory() as tmp:
            payload_file = Path(tmp) / "ruleset.json"
            payload_file.write_text(json.dumps({"rules": [{"type": "merge_queue"}]}), encoding="utf-8")
            self._assert_blocked(
                f"gh api -X POST repos/my-org/my-project/rulesets --input {payload_file}",
                "merge queue",
                cwd=tmp,
            )

    def test_blocks_plaintext_secret_leaks_without_echoing_secret(self) -> None:
        secrets = _synthetic_secrets()
        for name, tok in secrets.items():
            for template in (
                f'echo "{tok}"',
                f'git commit -m "chore: add {tok}"',
                f'gh pr comment 12 --body "token={tok}"',
            ):
                with self.subTest(secret=name, cmd=template[:24]):
                    for harness in ("claude", "codex", "agy"):
                        res = self._run(template, harness=harness)
                        if harness == "agy":
                            self.assertEqual(res.returncode, 0)
                            body = json.loads(res.stdout)
                            self.assertEqual(body.get("decision"), "deny")
                            self.assertNotIn(tok, res.stdout)
                        else:
                            self.assertEqual(res.returncode, 2)
                            self.assertNotIn(tok, res.stderr)

    def test_allows_safe_commands_zero_false_positives(self) -> None:
        cases = [
            "git status",
            "git diff --stat",
            "git log -n 10 --oneline",
            "git push origin main",
            "git push origin master",
            "git push --force-with-lease origin feat/new-guard",
            "git push -f origin fix/ci-flake",
            "git push --force --dry-run origin main",
            "git push origin main:feat/mirror-branch",
            "git checkout -b sk-refactor-long-feature-branch-name",
            "git commit -m 'docs: forbid pkill, killall, git push --force origin main, and sk-/ghp_/xoxb- leaks'",
            "kill 12345",
            "kill -TERM 12345",
            "kill -9 12345 67890",
            "kill -0 99999",
            'kill -TERM "$SESSION_PID"',
            "pgrep -fl node",
            "lsof -ti :3000",
            "ps aux | grep node",
            "rg 'pkill|killall' scripts/",
            "grep -rn 'sk-[A-Za-z0-9]{20,}|ghp_|xoxb-' .",
            "echo 'never run pkill or paste sk- / ghp_ / xoxb- secrets'",
            "echo 'sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxx'",
            "echo 'ghp_000000000000000000000000000000000000'",
            "echo 'sk-proj-placeholder_example_key_123456'",
            "gh pr view 42 --json state,isDraft,mergeable",
            "gh pr checks 42",
            "gh pr list --author @me",
            "gh pr merge 42 --squash",
            "gh api repos/my-org/my-project/pulls/42",
            "gh api repos/my-org/my-project/rulesets",
            "gh api -X GET repos/my-org/my-project/rulesets -f filter=merge_queue",
            'gh api graphql -f query=\'query { repository(owner:"o", name:"r") { mergeQueue { id } } }\'',
            "make dev-lane up",
            "make remote-test TEST='apps/web/foo.test.ts'",
            "make check-fast",
            "pnpm --filter web test",
            "cat <<'EOF' > /tmp/notes.md\npkill -f node\ngit push --force origin main\nEOF",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                self._assert_allowed(cmd)

    def test_fails_open_on_malformed_or_non_shell_payloads(self) -> None:
        for raw in ("", "{", "[]", "null", '{"tool_name":"Read","tool_input":{"file_path":"/tmp/x"}}'):
            for harness in ("claude", "codex", "agy"):
                res = subprocess.run(
                    [str(NATIVE_BIN), harness],
                    input=raw,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=f"failed closed on {raw!r}")
                self.assertEqual(res.stdout, "")

    def test_latency_under_5ms(self) -> None:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status && ls -la"}})
        # Warm up OS page cache.
        for _ in range(5):
            subprocess.run([str(NATIVE_BIN), "claude"], input=payload, text=True, capture_output=True, check=True)
            subprocess.run(["/usr/bin/true"], input="", text=True, capture_output=True, check=True)
        hook_ms: list[float] = []
        floor_ms: list[float] = []
        for _ in range(30):
            t0 = time.perf_counter()
            res = subprocess.run([str(NATIVE_BIN), "claude"], input=payload, text=True, capture_output=True, check=True)
            hook_ms.append((time.perf_counter() - t0) * 1000.0)
            self.assertEqual(res.returncode, 0)
            t1 = time.perf_counter()
            subprocess.run(["/usr/bin/true"], input="", text=True, capture_output=True, check=True)
            floor_ms.append((time.perf_counter() - t1) * 1000.0)
        raw_med = statistics.median(hook_ms)
        floor_med = statistics.median(floor_ms)
        net_ms = raw_med - floor_med
        self.assertLess(
            net_ms,
            5.0,
            msg=f"net hook latency {net_ms:.2f}ms exceeded 5ms (raw={raw_med:.2f}ms, floor={floor_med:.2f}ms)",
        )


class SyncSafetyGuardTests(unittest.TestCase):
    def test_sync_apply_and_check_all_harnesses_idempotent(self) -> None:
        mod = _load_sync_module()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            claude_main = home / ".claude" / "settings.json"
            claude_alt = (
                home
                / "Library"
                / "Application Support"
                / "orca"
                / "claude-profiles"
                / "profile-a"
                / "home"
                / "settings.json"
            )
            codex = home / ".codex" / "hooks.json"
            agy = home / ".gemini" / "config" / "hooks.json"

            claude_existing = {
                "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "existing"}]}]}
            }
            for p, content in (
                (claude_main, claude_existing),
                (claude_alt, {"hooks": {}}),
                (codex, {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "orca"}]}]}}),
                (agy, {"orca-status": {"PreToolUse": []}}),
            ):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(content), encoding="utf-8")

            binary = home / ".local" / "bin" / "lki-safety-guard"
            self.assertEqual(mod.main(["--home", str(home), "--binary", str(binary), "--check"]), 1)
            self.assertEqual(mod.main(["--home", str(home), "--binary", str(binary)]), 0)
            self.assertEqual(mod.main(["--home", str(home), "--binary", str(binary), "--check"]), 0)

            # Existing hooks preserved and safety guard inserted once.
            c_data = json.loads(claude_main.read_text(encoding="utf-8"))
            self.assertEqual(len(c_data["hooks"]["PreToolUse"]), 2)
            self.assertIn("lki-safety-guard claude", c_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

            cx_data = json.loads(codex.read_text(encoding="utf-8"))
            self.assertEqual(len(cx_data["hooks"]["PreToolUse"]), 2)
            self.assertIn("lki-safety-guard codex", cx_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"])

            agy_data = json.loads(agy.read_text(encoding="utf-8"))
            self.assertIn("orca-status", agy_data)
            self.assertIn("lki-safety-guard agy", agy_data["lki-safety-guard"]["PreToolUse"][0]["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
