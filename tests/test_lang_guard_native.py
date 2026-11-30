"""Compare the installed native hook with the Python reference, including side effects."""

import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "claude/hooks/lang-guard.py"
NATIVE = Path(os.environ.get("LKI_LANG_GUARD_BIN", Path.home() / ".local/bin/lki-lang-guard"))


@unittest.skipUnless(NATIVE.is_file(), "build the native hook first")
class NativeParity(unittest.TestCase):
    def test_sequence(self):
        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp) / n for n in ("python", "native")]
            for root in roots:
                root.mkdir()

            comparisons = 0

            def check(data, entry="cli"):
                nonlocal comparisons
                comparisons += 1
                results = []
                for root, cmd in zip(roots, ([sys.executable, HOOK], [NATIVE]), strict=True):
                    result = subprocess.run(
                        cmd,
                        input=data,
                        capture_output=True,
                        env=dict(os.environ, LKI_LANG_GUARD_DIR=str(root), CLAUDE_CODE_ENTRYPOINT=entry),
                    )
                    files = {p.name: json.loads(p.read_bytes()) for p in root.iterdir()}
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stderr, b"")
                    results.append((result.stdout, json.loads(result.stdout or "null"), files))
                self.assertEqual(*results, msg=str(data))

            def event(kind, entry="cli", **kwargs):
                check(json.dumps(dict(hook_event_name=kind, **kwargs)).encode(), entry)

            for data in (b"", b"{", b"[]", b"42", b"null", b"\xff"):
                check(data)
            for cjk, words in itertools.product((0, 2, 3, 4), (11, 12, 24, 25)):
                text = "中" * cjk + " word" * words
                event("UserPromptSubmit", prompt=text, session_id=f"{cjk}-{words}")
                event("UserPromptSubmit", prompt="中文")
                event("Stop", last_assistant_message=text)
            for i, noise in enumerate(
                (
                    "<a>中文</a>",
                    "<abc>中文</a>",
                    "<a>中文</b>",
                    "<x-y a>\n中文</x-y>",
                    "```中文\n```",
                    "`中文`",
                    "https://中文",
                    "/中文",
                    "α/中文",
                    "中文/²",
                    "hhttps://中文",
                    "文\u0301/件",
                    "http://x\u3000中文",
                    "~/中文",
                    "//中文",
                    "<开>中文</开>",
                    "a/b/c",
                    "🐋/中文",
                    "`中文",
                )
            ):
                event("UserPromptSubmit", session_id=str(i), prompt=noise)
            for ident in ("a/b 😀", "é_漢-²", None, "", False, 0, [], 1, {}):
                event("UserPromptSubmit", session_id=ident, prompt="你好")
                event("SessionEnd", session_id=ident)
            for value in (True, 42, [], {}, "", None):
                event("UserPromptSubmit", prompt=value)
                event("UserPromptSubmit", prompt="中文", agent_id=value)
            event("UserPromptSubmit", prompt="中文")
            for _ in range(16):
                event("PostToolUse")
            for value in (True, "yes", [], False, None):
                event("Stop", stop_hook_active=value, last_assistant_message="word " * 25)
            event("Stop", entry="sdk-cli", last_assistant_message="word " * 25)
            event("Stop", last_assistant_message=123)
            event("SessionEnd")
            event("PostToolUse")
            event("Unknown")
            for root in roots:
                (root / "unknown.json").write_text("{")
            event("UserPromptSubmit", prompt="中文")
            self.assertGreaterEqual(comparisons, 50)
            print(f"{comparisons} hook comparisons passed")


if __name__ == "__main__":
    unittest.main()
