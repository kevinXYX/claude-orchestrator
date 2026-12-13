import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import task_queue  # noqa: E402
import ui_server  # noqa: E402


def outcome(agent, verdict, project="p"):
    return {"ts": "2026-10-06T00:00:00Z", "agent": agent, "outcome": verdict, "project": project}


class QualityBase(unittest.TestCase):
    def setUp(self):
        self.old_usage = dict(ui_server.USAGE)
        self.orch_dir = tempfile.TemporaryDirectory()
        self.old_orch = cco.ORCH
        cco.ORCH = self.orch_dir.name

    def tearDown(self):
        ui_server.USAGE.clear()
        ui_server.USAGE.update(self.old_usage)
        cco.ORCH = self.old_orch
        self.orch_dir.cleanup()

    def set_outcomes(self, outcomes, project="p"):
        ui_server.USAGE.update(at=time.time(), by_project={}, outcomes_by_project={project: outcomes}, error=None)

    def set_coder_model(self, model):
        with open(os.path.join(self.orch_dir.name, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"roles": {"coder": {"model": model, "effort": "xhigh"}}}, f)


class QualityFunctionTest(QualityBase):
    def test_fix_rate_and_hint_with_sonnet_coder(self):
        outs = [outcome("reviewer", "PASS")] * 6 + [outcome("reviewer", "FIX")] * 4 + [outcome("coder", "DONE")] * 10
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertEqual(q["days"], 7)
        self.assertEqual(q["reviews"], 10)
        self.assertEqual(q["fix_rate"], 0.4)
        self.assertEqual(q["agents"]["reviewer"], {"PASS": 6, "FIX": 4})
        self.assertEqual(q["agents"]["coder"], {"DONE": 10})
        self.assertIn("40%", q["hint"])

    def test_only_step_reviews_count_toward_fix_rate(self):
        outs = ([outcome("reviewer", "PASS")] * 6 + [outcome("reviewer", "FIX")] * 4
                + [outcome("design-reviewer", "FIX")] * 3 + [outcome("final-reviewer", "FIX")])
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertEqual((q["reviews"], q["fix_rate"]), (10, 0.4))
        self.assertEqual(q["agents"]["design-reviewer"], {"FIX": 3})

    def test_no_hint_when_coder_is_opus(self):
        self.set_coder_model("claude-opus-5-5")
        outs = [outcome("reviewer", "PASS")] * 6 + [outcome("reviewer", "FIX")] * 4 + [outcome("coder", "DONE")] * 10
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertEqual(q["fix_rate"], 0.4)
        self.assertIsNone(q["hint"])

    def test_fix_rate_and_hint_null_below_five_reviews(self):
        outs = [outcome("reviewer", "PASS")] * 3 + [outcome("reviewer", "FIX")] * 1
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertEqual(q["reviews"], 4)
        self.assertIsNone(q["fix_rate"])
        self.assertIsNone(q["hint"])

    def test_no_outcomes_for_the_project(self):
        self.set_outcomes([])
        q = ui_server.quality("p")
        self.assertEqual(q["agents"], {})
        self.assertEqual(q["reviews"], 0)
        self.assertIsNone(q["fix_rate"])
        self.assertIsNone(q["hint"])

    def test_outcomes_for_other_projects_are_ignored(self):
        self.set_outcomes([outcome("reviewer", "PASS")] * 6, project="other")
        q = ui_server.quality("p")
        self.assertEqual(q["agents"], {})

    def test_senior_coder_hint_when_at_least_three_outcomes(self):
        outs = [outcome("senior-coder", "DONE")] * 2 + [outcome("senior-coder", "PARTIAL")]
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertIsNone(q["fix_rate"])  # reviews below threshold
        self.assertEqual(q["hint"], "3 steps went to the senior coder this week (high risk or escalated).")

    def test_no_senior_coder_hint_below_three_outcomes(self):
        outs = [outcome("senior-coder", "DONE")] * 2
        self.set_outcomes(outs)
        q = ui_server.quality("p")
        self.assertIsNone(q["hint"])

    def test_ungraded_agent_is_ignored(self):
        self.set_outcomes([outcome("scout", "PASS")] * 6)
        q = ui_server.quality("p")
        self.assertEqual(q["agents"], {})
        self.assertEqual(q["reviews"], 0)


class ProjectDetailQualityTest(QualityBase):
    def setUp(self):
        super().setUp()
        self.qtmp = tempfile.TemporaryDirectory()
        self.old_qfile, self.old_qdir = task_queue.QUEUE_FILE, task_queue.QUEUE_DIR
        task_queue.QUEUE_FILE = os.path.join(self.qtmp.name, "queue.json")
        task_queue.QUEUE_DIR = os.path.join(self.qtmp.name, "queue")
        self.runs_dir = tempfile.TemporaryDirectory()
        self.old_runs = ui_server.RUNS
        ui_server.RUNS = self.runs_dir.name

    def tearDown(self):
        task_queue.QUEUE_FILE, task_queue.QUEUE_DIR = self.old_qfile, self.old_qdir
        ui_server.RUNS = self.old_runs
        self.qtmp.cleanup()
        self.runs_dir.cleanup()
        super().tearDown()

    def test_quality_is_null_before_first_scan(self):
        ui_server.USAGE.update(at=0, by_project={}, outcomes_by_project={}, error=None)
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        with patch("ui_server.repo_folders", return_value=[project.name]), \
             patch("ui_server.plan_limits.over", return_value=None):
            detail = ui_server.project_detail("repo:" + project.name)
        self.assertIsNone(detail["quality"])

    def test_quality_present_after_scan(self):
        ui_server.USAGE.update(at=time.time(), by_project={}, outcomes_by_project={}, error=None)
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        with patch("ui_server.repo_folders", return_value=[project.name]), \
             patch("ui_server.plan_limits.over", return_value=None):
            detail = ui_server.project_detail("repo:" + project.name)
        self.assertEqual(detail["quality"], {"days": 7, "agents": {}, "reviews": 0, "fix_rate": None, "hint": None})


if __name__ == "__main__":
    unittest.main()
