import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks", "cost_guard.py")


def assistant(ctx, minutes_ago, model="claude-opus-5-5", sidechain=False):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    usage = {"input_tokens": 2, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": ctx - 1502, "output_tokens": 500}
    return {"type": "assistant", "timestamp": ts, "isSidechain": sidechain,
            "message": {"id": "m", "model": model, "usage": usage, "content": [{"type": "text", "text": "ok"}]}}


class CostGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "orch")
        os.makedirs(self.home)
        self.transcript = os.path.join(self.tmp.name, "session.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, *records, filler=0):
        with open(self.transcript, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
            for _ in range(filler):  # big user lines after the reply, to exercise the reverse reader
                f.write(json.dumps({"type": "user", "message": {"content": "x" * 300000}}) + "\n")

    def run_hook(self, prompt="please continue", env=None, stdin=None):
        e = dict(os.environ, CCO_HOME=self.home, CLAUDE_CODE_ENTRYPOINT="claude-vscode")
        e.pop("CCO_GUARD", None)
        e.update(env or {})
        data = stdin if stdin is not None else json.dumps(
            {"session_id": "s1", "transcript_path": self.transcript, "prompt": prompt, "hook_event_name": "UserPromptSubmit"})
        p = subprocess.run([sys.executable, HOOK], input=data.encode(), capture_output=True, env=e, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def test_holds_large_cold_session_then_releases(self):
        self.write(assistant(500000, 130))
        out = self.run_hook("fix the login bug")
        self.assertEqual(out["decision"], "block")
        self.assertIn("500k tokens", out["reason"])
        self.assertIn("2h 10m", out["reason"])
        self.assertIn("40x", out["reason"])
        with open(os.path.join(self.home, "held", "s1.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "fix the login bug")
        self.assertIsNone(self.run_hook("fix the login bug"))  # resubmit goes through
        self.assertIsNotNone(self.run_hook("again later"))     # marker consumed: holds again

    def test_finds_reply_behind_large_lines(self):
        self.write(assistant(400000, 90), filler=40)
        self.assertEqual(self.run_hook()["decision"], "block")

    def test_small_context_passes(self):
        self.write(assistant(100000, 300))
        self.assertIsNone(self.run_hook())

    def test_recent_activity_passes(self):
        self.write(assistant(800000, 20))
        self.assertIsNone(self.run_hook())

    def test_slash_commands_pass(self):
        self.write(assistant(800000, 300))
        self.assertIsNone(self.run_hook("/compact"))
        self.assertIsNone(self.run_hook("/clear"))

    def test_compaction_after_reply_passes(self):
        self.write(assistant(900000, 300), {"type": "system", "subtype": "compact_boundary", "compactMetadata": {}})
        self.assertIsNone(self.run_hook())

    def test_ignores_sidechain_and_synthetic(self):
        synthetic = assistant(0, 1)
        synthetic["message"]["model"] = "<synthetic>"
        self.write(assistant(600000, 200), assistant(10000, 1, sidechain=True), synthetic)
        self.assertEqual(self.run_hook()["decision"], "block")

    def test_off_switches(self):
        self.write(assistant(800000, 300))
        self.assertIsNone(self.run_hook(env={"CCO_GUARD": "off"}))
        self.assertIsNone(self.run_hook(env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}))
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"guard_mode": "off"}, f)
        self.assertIsNone(self.run_hook())

    def test_config_thresholds(self):
        self.write(assistant(150000, 300))
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"guard_min_context": 100000}, f)
        self.assertEqual(self.run_hook()["decision"], "block")

    def test_fails_open(self):
        self.assertIsNone(self.run_hook(stdin="not json"))
        self.assertIsNone(self.run_hook(stdin=json.dumps({"prompt": "x", "transcript_path": "C:/nope.jsonl"})))
        with open(self.transcript, "w") as f:
            f.write("{broken\n")
        self.assertIsNone(self.run_hook())


if __name__ == "__main__":
    unittest.main()
