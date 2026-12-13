import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(REPO, "hooks")
sys.path.insert(0, HOOKS)
import limits  # noqa: E402

SID = "3b175aaa-2ab8-4f8d-bc5a-26d85fb35239"
EVENT = {"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed_warning", "resetsAt": 1791730800, "rateLimitType": "seven_day", "utilization": 0.33,
    "unifiedWindows": {"five_hour": {"utilization": 0.75, "resetsAt": 1791212400}}}}


class LimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def hook(self, name, payload=None):
        p = subprocess.run([sys.executable, os.path.join(HOOKS, name)], input=json.dumps(payload or {"session_id": SID}).encode(),
                           capture_output=True, env=dict(os.environ, CCO_HOME=self.home), timeout=30)
        return p.returncode, p.stdout.decode(), p.stderr.decode()

    def reading(self, pct, age=0, resets_in=3600, name="five_hour"):
        with open(os.path.join(self.home, "limits.json"), "w") as f:
            json.dump({"at": time.time() - age, "source": "test", "windows": {name: {"pct": pct, "resets_at": time.time() + resets_in}}}, f)

    def test_parses_run_events(self):
        r = limits.from_event(EVENT["rate_limit_info"], 123)
        self.assertAlmostEqual(r["windows"]["five_hour"]["pct"], 75)
        self.assertAlmostEqual(r["windows"]["seven_day"]["pct"], 33)
        self.assertEqual(r["windows"]["five_hour"]["resets_at"], 1791212400)

    def test_wraps_up_at_threshold(self):
        self.reading(97)
        out = json.loads(self.hook("wrapup_nudge.py")[1])["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertIn("97% of the 5-hour limit", out["additionalContext"])
        code, _, err = self.hook("pause_gate.py")
        self.assertEqual(code, 2)
        self.assertIn("don't start new agents", err)

    def test_quiet_below_threshold_stale_or_reset(self):
        for pct, age, resets_in in ((60, 0, 3600), (99, 3600, 3600), (99, 0, -60)):
            self.reading(pct, age, resets_in)
            self.assertEqual(self.hook("wrapup_nudge.py")[1], "", (pct, age, resets_in))
            self.assertEqual(self.hook("pause_gate.py")[0], 0, (pct, age, resets_in))

    def test_threshold_is_configurable_and_weekly_counts(self):
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"wrapup_at_percent": 50}, f)
        self.reading(60, name="seven_day")
        self.assertIn("weekly limit", self.hook("wrapup_nudge.py")[1])

    def test_reads_live_run_stream_without_limits_file(self):
        event = json.loads(json.dumps(EVENT))
        event["rate_limit_info"]["unifiedWindows"]["five_hour"] = {"utilization": 0.97, "resetsAt": time.time() + 3600}
        os.makedirs(os.path.join(self.home, "runs", "abcdef123456"))
        with open(os.path.join(self.home, "runs", "abcdef123456", "events.jsonl"), "w") as f:
            f.write(json.dumps({"type": "assistant"}) + "\n" + json.dumps(event) + "\n")
        self.assertIn("97%", self.hook("wrapup_nudge.py")[1])

    def test_status_line_shows_and_records_usage(self):
        payload = {"model": {"display_name": "Opus 5.5"}, "context_window": {"used_percentage": 12},
                   "rate_limits": {"five_hour": {"used_percentage": 76.4, "resets_at": time.time() + 600},
                                   "seven_day": {"used_percentage": 34}}}
        out = self.hook("statusline.py", payload)[1]
        self.assertEqual(out, "Opus 5.5 | 5h 76% | week 34% | context 12%")
        with open(os.path.join(self.home, "limits.json")) as f:
            self.assertAlmostEqual(json.load(f)["windows"]["five_hour"]["pct"], 76.4)

    def test_fails_open(self):
        with open(os.path.join(self.home, "limits.json"), "w") as f:
            f.write("{broken")
        self.assertEqual(self.hook("wrapup_nudge.py")[1], "")
        self.assertEqual(self.hook("pause_gate.py")[0], 0)


if __name__ == "__main__":
    unittest.main()
