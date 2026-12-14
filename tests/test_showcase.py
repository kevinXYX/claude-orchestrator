"""Tests for `cco.py showcase` (showcase.py): counts, client masking, per-task rows, the leak guard, the CLI exit codes.

Every test runs on a temp home (temp CLAUDE and temp ORCH patched into cco). Nothing here reads the real home.
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from html import unescape
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import showcase  # noqa: E402


def iso(days_ago=0, hours=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago, hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def plain(fragment):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def cards(page):
    return re.findall(r'<section class="card">.*?</section>', page, re.S)


def task_rows(card):
    return [plain(r) for r in re.findall(r'<li class="task">(.*?)</li>', card, re.S)]


class ShowcaseBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "fakeuser")
        self.claude = os.path.join(self.home, ".claude")
        self.orch = os.path.join(self.claude, "orchestrator")
        os.makedirs(self.orch)
        for name, value in (("CLAUDE", self.claude), ("ORCH", self.orch)):
            patcher = patch.object(cco, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config_path = os.path.join(self.orch, "showcase.json")
        self.default_out = os.path.join(self.orch, "showcase", "index.html")
        self.seq = 0

    # -- fixtures
    def write_config(self, projects, never_show=(), title="Dev team showcase", **extra):
        data = {"title": title, "projects": projects, "never_show": list(never_show), **extra}
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def plan(self, folder, name, title="Plan title", statuses=("done",), goal="A goal", step_title="Step title", log=None):
        d = os.path.join(self.orch, "plans", folder)
        os.makedirs(d, exist_ok=True)
        lines = [f"# {title}", f"Goal: {goal}", ""]
        for i, status in enumerate(statuses, 1):
            lines += [f"### S{i} {step_title} {i} [risk: low]", "Files: a.py", f"Status: {status}", ""]
        if log:
            lines += ["## Log", f"- {log}"]
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def raw_file(self, folder, name, text):
        d = os.path.join(self.orch, "plans", folder)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(text)

    @staticmethod
    def ref(folder, name="", style="back"):
        sep = "\\" if style == "back" else "/"
        tail = f"{sep}{name}" if name else sep
        return f"C:{sep}Users{sep}fakeuser{sep}.claude{sep}orchestrator{sep}plans{sep}{folder}{tail}"

    def hb(self, text):
        self.seq += 1
        return {"type": "tool_use", "id": f"toolu_{self.seq}", "name": "SubagentHandback", "input": {"message": text}}

    @staticmethod
    def tx(text):
        return {"type": "text", "text": text}

    def run_agent(self, agent, brief, final=None, days_ago=1, hours=0, contents=None, meta=True, sub=True, raw_tail=""):
        """One transcript: a user brief, then assistant messages. `final` becomes a SubagentHandback."""
        self.seq += 1
        parts = [self.claude, "projects", "proj-main", f"sess{self.seq}"] + (["subagents"] if sub else [])
        d = os.path.join(*parts)
        os.makedirs(d, exist_ok=True)
        base = os.path.join(d, f"agent-{self.seq:03d}")
        ts = iso(days_ago, hours)
        records = [{"type": "user", "timestamp": ts, "message": {"role": "user", "content": brief}}]
        if contents is None and final is not None:
            contents = [[self.hb(final)]]
        for i, content in enumerate(contents or []):
            msg = {"role": "assistant", "model": "claude-sonnet-5-5", "id": f"m{self.seq}-{i}", "content": content}
            records.append({"type": "assistant", "timestamp": ts, "message": msg})
        with open(base + ".jsonl", "w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")
            f.write(raw_tail)
        if meta:
            with open(base + ".meta.json", "w", encoding="utf-8") as f:
                json.dump({"agentType": agent}, f)

    # -- running
    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(sys, "argv", ["cco.py", "showcase", *argv]), redirect_stdout(out), redirect_stderr(err):
            try:
                cco.main()
            except SystemExit as exc:
                code = 0 if exc.code is None else exc.code
        return code, out.getvalue(), err.getvalue()

    def build(self, *argv):
        code, out, err = self.cli(*argv)
        self.assertEqual(code, 0, out + err)
        with open(self.default_out, encoding="utf-8") as f:
            return f.read()

    def own(self, folder="ownproj", alias="Own app"):
        return {"alias": alias, "show_titles": True, "plans": [folder]}

    def client(self, folder="acmeclient", alias="Client A"):
        return {"alias": alias, "show_titles": False, "plans": [folder]}

    def collect(self, days=None):
        cfg = showcase.load_config(self.config_path)
        return showcase.collect(cfg, self.orch, self.claude, days)


class PlanCountTest(ShowcaseBase):
    def test_tasks_are_plans_with_step_headers(self):
        self.plan("ownproj", "2020-11-02-first.md", "First feature", ("done", "Done (reviewed)", "todo"))
        self.plan("ownproj", "2020-11-09-second.md", "Second feature", ("coding",))
        self.raw_file("ownproj", "2020-11-10-handoff.md", "# Handoff\nNo steps here.\n## Notes\nText.\n")
        self.raw_file("ownproj", "2020-11-11-old.md.bak", "# Old\n### S1 x\nStatus: done\n")
        self.raw_file("ownproj", "2020-11-12-copy.bak.md", "# Copy\n### S1 x\nStatus: done\n")
        self.raw_file("ownproj", "notes.txt", "# Notes\n### S1 x\nStatus: done\n")
        self.write_config([self.own()])
        proj = self.collect()["projects"][0]
        self.assertEqual((proj["tasks"], proj["steps"], proj["done"]), (2, 4, 2))
        page = self.build()
        self.assertIn("own product", page)
        self.assertLess(page.index("Second feature"), page.index("First feature"))
        self.assertNotIn("Handoff", page)

    def test_status_must_follow_a_step_header_and_not_sit_in_the_log(self):
        self.raw_file("ownproj", "2020-11-02-a.md",
                      "# A\n### S1 One [risk: low]\nStatus: coding\n\n## Log\nStatus: done\n### Not a step\nStatus: done\n")
        self.write_config([self.own()])
        proj = self.collect()["projects"][0]
        self.assertEqual((proj["tasks"], proj["steps"], proj["done"]), (1, 1, 0))

    def test_plan_date_range_comes_from_the_file_name_prefix(self):
        self.plan("ownproj", "2020-11-02-a.md")
        self.plan("ownproj", "2020-11-20-b.md")
        self.plan("ownproj", "undated.md")
        self.write_config([self.own()])
        proj = self.collect()["projects"][0]
        self.assertEqual((proj["tasks"], proj["first_task"], proj["last_task"]), (3, "2020-11-02", "2020-11-20"))
        self.assertIn("2020-11-02 to 2020-11-20", self.build())

    def test_recent_defaults_to_the_five_newest_tasks(self):
        for day in range(1, 8):
            self.plan("ownproj", f"2020-11-0{day}-t.md", f"Own task {day}")
        self.write_config([self.own()])
        page = self.build()
        self.assertEqual(len(task_rows(cards(page)[0])), 5)
        for day in (3, 4, 5, 6, 7):
            self.assertIn(f"Own task {day}", page)
        for day in (1, 2):
            self.assertNotIn(f"Own task {day}", page)
        self.assertLess(page.index("Own task 7"), page.index("Own task 3"))

    def test_recent_option_sets_the_row_count(self):
        for day in range(1, 5):
            self.plan("ownproj", f"2020-11-0{day}-t.md", f"Own task {day}")
        self.write_config([self.own()], recent=2)
        rows = task_rows(cards(self.build())[0])
        self.assertEqual(len(rows), 2)
        self.assertIn("Own task 4", rows[0])
        self.assertIn("Own task 3", rows[1])

    def test_all_folders_of_a_project_count_together(self):
        self.plan("proj-a", "2020-11-02-a.md", statuses=("done", "done"))
        self.plan("proj-b", "2020-11-05-b.md", statuses=("done",))
        self.write_config([{"alias": "Own app", "show_titles": True, "plans": ["proj-a", "proj-b"]}])
        proj = self.collect()["projects"][0]
        self.assertEqual((proj["tasks"], proj["steps"], proj["done"]), (2, 3, 3))

    def test_a_missing_plan_folder_is_zero_tasks(self):
        self.write_config([self.own("nosuchfolder")])
        code, out, err = self.cli()
        self.assertEqual(code, 0, out + err)
        self.assertIn("0 tasks", out)


class MaskedProjectTest(ShowcaseBase):
    def test_client_card_has_counts_and_no_names(self):
        for i, day in enumerate(("2020-11-02", "2020-11-05", "2020-11-09"), 1):
            self.plan("acmeclient", f"{day}-fix.md", "Acme checkout fix", ("done", "todo"), goal="Acme goal")
        self.write_config([self.client()])
        code, out, err = self.cli()
        self.assertEqual(code, 0, out + err)
        with open(self.default_out, encoding="utf-8") as f:
            page = f.read()
        self.assertIn("Client A", page)
        self.assertIn("client, masked", page)
        proj = self.collect()["projects"][0]
        self.assertEqual((proj["tasks"], proj["steps"], proj["done"]), (3, 6, 3))
        self.assertIn("Client A (client, masked): 3 tasks, 6 steps (3 done)", out)
        low = page.lower()
        for word in ("acmeclient", "acme", "checkout fix"):
            self.assertNotIn(word, low)
        self.assertNotIn("acmeclient", (out + err).lower())

    def test_masked_rows_are_numbered_oldest_first_and_limited_by_recent(self):
        for day in ("2020-11-01", "2020-11-05", "2020-11-09"):
            self.plan("acmeclient", f"{day}-job.md", f"Secret title for {day}")
        self.write_config([self.client()], recent=2)
        page = self.build()
        rows = task_rows(cards(page)[0])
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0].startswith("2020-11-09 Task 3"), rows[0])
        self.assertTrue(rows[1].startswith("2020-11-05 Task 2"), rows[1])
        self.assertNotIn("Task 1", page)
        self.assertNotIn("Secret title", page)

    def test_masked_task_never_shows_title_goal_steps_log_or_file_name(self):
        self.plan("acmeclient", "2020-11-09-hidden-name.md", "Hidden heading", goal="Hidden goal words",
                  step_title="Hidden step words", log="hidden log line")
        self.write_config([self.client()])
        page = self.build().lower()
        for text in ("hidden heading", "hidden goal", "hidden step", "hidden log", "hidden-name", "2020-11-09-"):
            self.assertNotIn(text, page)
        self.assertIn("2020-11-09", page)

    def test_masked_numbers_count_all_folders_and_undated_tasks_come_first(self):
        self.plan("acme-a", "2020-11-05-a.md")
        self.plan("acme-b", "2020-11-03-b.md")
        self.plan("acme-b", "undated.md")
        self.write_config([{"alias": "Client A", "show_titles": False, "plans": ["acme-a", "acme-b"]}])
        rows = task_rows(cards(self.build())[0])
        labels = [re.search(r"Task \d+", r).group(0) for r in rows]
        self.assertEqual(labels, ["Task 3", "Task 2", "Task 1"])
        self.assertTrue(rows[0].startswith("2020-11-05"))
        self.assertTrue(rows[2].startswith("undated"))


class AttributionTest(ShowcaseBase):
    def test_reviewer_and_coder_outcomes_count_under_the_client(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        ref = self.ref("acmeclient", "x.md")
        self.run_agent("reviewer", f"Review step S1 of {ref}", "VERDICT: FIX\nneeds work")
        self.run_agent("reviewer", f"Review step S2 of {ref}", "VERDICT: PASS")
        self.run_agent("coder", f"Do step S1 of {ref}", "STATUS: DONE")
        self.run_agent("scout", f"Find code for {ref}", "Found it.")
        proj = self.collect()["projects"][0]
        self.assertEqual(proj["runs"]["reviewer"], 2)
        self.assertEqual((proj["outcomes"]["reviewer"]["FIX"], proj["outcomes"]["reviewer"]["PASS"]), (1, 1))
        self.assertEqual(proj["outcomes"]["coder"]["DONE"], 1)
        self.assertEqual(proj["runs"]["scout"], 1)
        self.assertEqual(proj["agent_runs"], 4)

    def test_brief_path_styles_and_case(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        self.run_agent("coder", "see ~/.claude/orchestrator/plans/acmeclient/x.md", "STATUS: DONE")
        self.run_agent("coder", r"see D:\home\u\.claude\ORCHESTRATOR\Plans\AcmeClient\x.md", "STATUS: PARTIAL")
        self.run_agent("coder", r"see D:\\home\\u\\.claude\\orchestrator\\plans\\acmeclient\\x.md", "STATUS: BLOCKED")
        self.run_agent("coder", "see my-orchestrator/plans/acmeclient/x.md", "STATUS: DONE")  # not our folder
        proj = self.collect()["projects"][0]
        self.assertEqual(proj["runs"]["coder"], 3)
        self.assertEqual(dict(proj["outcomes"]["coder"]), {"DONE": 1, "PARTIAL": 1, "BLOCKED": 1})

    def test_a_folder_name_must_match_whole(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        self.run_agent("coder", "see orchestrator/plans/acmeclient-v2/x.md", "STATUS: DONE")
        self.run_agent("coder", "see orchestrator/plans/acmeclient/x.md", "STATUS: DONE")
        self.assertEqual(self.collect()["projects"][0]["runs"]["coder"], 1)

    def test_unattributed_runs_are_not_counted_or_rendered(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        self.run_agent("reviewer", "Review orchestrator/plans/otherproj/y.md", "VERDICT: FIX", raw_tail="{not json\n")
        self.run_agent("coder", "No plan path at all", "STATUS: DONE")
        data = self.collect()
        self.assertEqual(data["projects"][0]["agent_runs"], 0)
        self.assertEqual(data["totals"]["agent_runs"], 0)
        self.assertNotIn("otherproj", self.build())

    def test_only_subagent_transcripts_count(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        self.run_agent("coder", self.ref("acmeclient", "x.md"), "STATUS: DONE", sub=False)
        self.assertEqual(self.collect()["projects"][0]["agent_runs"], 0)

    def test_other_agent_types_and_missing_meta_count_as_other(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        ref = self.ref("acmeclient", "x.md")
        self.run_agent("general-purpose", ref, "done")
        self.run_agent("coder", ref, "done", meta=False)
        proj = self.collect()["projects"][0]
        self.assertEqual(proj["runs"]["other"], 2)

    def test_plain_text_verdict_is_a_fallback_and_the_handback_wins(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        ref = self.ref("acmeclient", "x.md")
        self.run_agent("reviewer", ref, contents=[[self.tx("Summary. VERDICT: PASS")]], raw_tail="{broken line\n")
        self.run_agent("coder", ref, contents=[[self.tx("STATUS: PARTIAL")], [self.hb("STATUS: DONE")]])
        self.run_agent("reviewer", ref, contents=[[self.tx("no verdict")]])
        proj = self.collect()["projects"][0]
        self.assertEqual(proj["runs"]["reviewer"], 2)
        self.assertEqual(dict(proj["outcomes"]["reviewer"]), {"PASS": 1})
        self.assertEqual(dict(proj["outcomes"]["coder"]), {"DONE": 1})

    def test_a_run_naming_two_projects_goes_to_the_one_named_first(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.plan("ownproj", "2020-11-02-y.md")
        self.write_config([self.own(), self.client()])
        self.run_agent("coder", f"first {self.ref('acmeclient', 'x.md')} then {self.ref('ownproj', 'y.md')}", "STATUS: DONE")
        own, client = self.collect()["projects"]
        self.assertEqual((own["agent_runs"], client["agent_runs"]), (0, 1))

    def test_days_limits_runs_by_transcript_date(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        ref = self.ref("acmeclient", "x.md")
        self.run_agent("coder", ref, "STATUS: DONE", days_ago=2)
        self.run_agent("coder", ref, "STATUS: DONE", days_ago=10)
        self.assertEqual(self.collect()["projects"][0]["agent_runs"], 2)
        self.assertEqual(self.collect(7)["projects"][0]["agent_runs"], 1)
        page_all = self.build()
        self.assertIn(iso(10)[:10], page_all)
        page_week = self.build("--days", "7")
        self.assertNotIn(iso(10)[:10], page_week)
        self.assertIn(iso(2)[:10], page_week)

    def test_run_date_range_and_footer(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client()])
        ref = self.ref("acmeclient", "x.md")
        self.run_agent("coder", ref, "STATUS: DONE", days_ago=9)
        self.run_agent("coder", ref, "STATUS: DONE", days_ago=3)
        page = self.build()
        self.assertIn(f"{iso(9)[:10]} to {iso(3)[:10]}", page)
        self.assertIn("retention", page)


class TaskRowTest(ShowcaseBase):
    def masked_three(self):
        for day in ("2020-11-01", "2020-11-05", "2020-11-09"):
            self.plan("acmeclient", f"{day}-x.md", f"Secret {day}", ("done",))
        self.write_config([self.client()])

    def test_reviewer_counts_land_on_the_task_named_by_file(self):
        self.masked_three()
        ref = self.ref("acmeclient", "2020-11-09-x.md")
        self.run_agent("reviewer", f"Review S1 of {ref}", "VERDICT: FIX")
        self.run_agent("reviewer", f"Review S1 again of {ref}", "VERDICT: PASS")
        page = self.build()
        rows = task_rows(cards(page)[0])
        self.assertIn("Task 3", rows[0])
        self.assertIn("reviewer 2", rows[0])
        self.assertIn("PASS 1", rows[0])
        self.assertIn("FIX 1", rows[0])
        self.assertNotIn("final gate", rows[0])
        self.assertNotIn("reviewer", rows[1])
        self.assertNotIn("2020-11-09-x", page)

    def test_last_final_reviewer_verdict_shows_as_the_final_gate(self):
        self.masked_three()
        ref = self.ref("acmeclient", "2020-11-09-x.md")
        self.run_agent("final-reviewer", f"Gate {ref}", "VERDICT: PASS", days_ago=1)
        rows = task_rows(cards(self.build())[0])
        self.assertIn("final-reviewer 1", rows[0])
        self.assertIn("final gate PASS", rows[0])
        self.run_agent("final-reviewer", f"Gate {ref}", "VERDICT: FIX", days_ago=3)  # older: PASS stays the last
        self.assertIn("final gate PASS", task_rows(cards(self.build())[0])[0])
        self.run_agent("final-reviewer", f"Gate {ref}", "VERDICT: ESCALATE", hours=1, days_ago=0)  # newest
        self.assertIn("final gate ESCALATE", task_rows(cards(self.build())[0])[0])

    def test_runs_that_name_only_the_folder_count_for_the_project_not_a_task(self):
        self.masked_three()
        self.run_agent("coder", f"Work in {self.ref('acmeclient')}", "STATUS: DONE")
        self.run_agent("reviewer", f"Check {self.ref('acmeclient', 'not-a-task.md')}", "VERDICT: PASS")
        data = self.collect()
        proj = data["projects"][0]
        self.assertEqual(proj["agent_runs"], 2)
        for row in proj["recent"]:
            self.assertEqual(sum(row["runs"].values()), 0)
        for row in task_rows(cards(self.build())[0]):
            self.assertNotIn("agent runs", row)

    def test_a_brief_naming_two_task_files_goes_to_the_one_named_first(self):
        self.masked_three()
        first, second = self.ref("acmeclient", "2020-11-05-x.md", "fwd"), self.ref("acmeclient", "2020-11-09-x.md", "fwd")
        self.run_agent("coder", f"Compare {first} with {second}", "STATUS: DONE")
        rows = task_rows(cards(self.build())[0])
        self.assertIn("coder 1", rows[1])
        self.assertNotIn("coder", rows[0])

    def test_own_project_row_shows_the_title_and_the_same_counts(self):
        self.plan("ownproj", "2020-11-09-feature.md", "Own feature title", ("done", "todo"))
        self.write_config([self.own()])
        ref = self.ref("ownproj", "2020-11-09-feature.md", "fwd")
        self.run_agent("coder", f"Do S1 of {ref}", "STATUS: DONE")
        self.run_agent("reviewer", f"Review S1 of {ref}", "VERDICT: PASS")
        self.run_agent("final-reviewer", f"Gate {ref}", "VERDICT: FIX")
        row = task_rows(cards(self.build())[0])[0]
        self.assertIn("2020-11-09", row)
        self.assertIn("Own feature title", row)
        self.assertIn("1/2 steps done", row)
        self.assertIn("coder 1, reviewer 1, final-reviewer 1", row)
        self.assertIn("PASS 1", row)
        self.assertIn("final gate FIX", row)

    def test_a_row_with_no_runs_says_so_only_with_the_counts_it_has(self):
        self.plan("ownproj", "2020-11-09-feature.md", "Own feature title")
        self.write_config([self.own()])
        row = task_rows(cards(self.build())[0])[0]
        self.assertIn("Own feature title", row)
        self.assertNotIn("final gate", row)
        self.assertNotIn("reviews", row)

    def test_an_own_plan_without_a_heading_shows_untitled_never_the_file_name(self):
        self.raw_file("ownproj", "2020-11-09-secretname.md", "Goal: no heading here\n### S1 One\nStatus: done\n")
        self.write_config([self.own()])
        page = self.build()
        self.assertEqual(self.collect()["projects"][0]["recent"][0]["title"], "(untitled)")
        self.assertIn("(untitled)", task_rows(cards(page)[0])[0])
        self.assertNotIn("secretname", page)

    def test_a_longer_file_name_does_not_count_for_the_task(self):
        self.masked_three()
        base = self.ref("acmeclient", "2020-11-09-x.md")
        self.run_agent("coder", f"Old copy {base}.bak", "STATUS: DONE")
        self.run_agent("coder", f"Old copy {base}-old", "STATUS: DONE")
        self.run_agent("coder", f"Review the plan at {base}.", "STATUS: DONE")  # a sentence-ending period is not part of the name
        self.run_agent("coder", f"Plan ({base}), step 2", "STATUS: DONE")
        self.run_agent("coder", f"Plan `{base}` step 3", "STATUS: DONE")
        proj = self.collect()["projects"][0]
        self.assertEqual(proj["agent_runs"], 5)  # all five name the folder
        self.assertEqual(proj["recent"][0]["runs"]["coder"], 3)
        self.assertEqual(sum(proj["recent"][1]["runs"].values()), 0)

    def test_the_run_days_filter_applies_to_task_rows(self):
        self.masked_three()
        ref = self.ref("acmeclient", "2020-11-09-x.md")
        self.run_agent("coder", ref, "STATUS: DONE", days_ago=10)
        self.assertIn("coder 1", task_rows(cards(self.build())[0])[0])
        self.assertNotIn("coder", task_rows(cards(self.build("--days", "7"))[0])[0])


class LeakGuardTest(ShowcaseBase):
    CFG = {"title": "t", "recent": 5, "never_show": ["acme", "Acme Holdings Pty"],
           "projects": [{"alias": "Own app", "show_titles": True, "plans": ["ownproj"]},
                        {"alias": "Client A", "show_titles": False, "plans": ["acmeclient"]}]}

    def deny(self, home=None, cfg=None):
        return showcase.build_deny_list(cfg or self.CFG, home or os.path.join(self.tmp.name, "fakeuser"))

    def test_short_entries_match_whole_words_only(self):
        deny = self.deny()
        self.assertIsNotNone(showcase.leak_check("About Acme today", deny))
        self.assertIsNotNone(showcase.leak_check("ACME.", deny))
        self.assertIsNone(showcase.leak_check("Acmeville and cacme", deny))

    def test_longer_entries_match_anywhere_case_insensitive(self):
        deny = self.deny()
        self.assertIsNotNone(showcase.leak_check("xxACME holdings PTYxx", deny))
        self.assertIsNotNone(showcase.leak_check("see ACMECLIENT here", deny))  # a client folder name
        self.assertIsNone(showcase.leak_check("ownproj is an own folder", deny))

    def test_home_path_both_slash_styles_and_the_user_name(self):
        home = os.path.join(self.tmp.name, "fakeuser")
        deny = self.deny(home)
        self.assertIsNotNone(showcase.leak_check("at " + home.replace("/", "\\") + " now", deny))
        self.assertIsNotNone(showcase.leak_check("at " + home.replace("\\", "/") + " now", deny))
        self.assertIsNotNone(showcase.leak_check("by FakeUser", deny))
        short = self.deny("/home/bob")
        self.assertIsNotNone(showcase.leak_check("by bob", short))
        self.assertIsNone(showcase.leak_check("bobby", short))

    def test_drive_paths_and_emails(self):
        deny = self.deny()
        for text in (r"D:\work", "c:/x", "a.b@example.org"):
            self.assertIsNotNone(showcase.leak_check(text, deny), text)
        for text in ("Mon 08:30 Brisbane", "12:30", "an @ sign", "25% of 40"):
            self.assertIsNone(showcase.leak_check(text, deny), text)

    def test_the_reason_never_echoes_the_match(self):
        deny = self.deny()
        for text, secret in (("see Acme Holdings Pty", "Acme Holdings"), ("x acmeclient", "acmeclient"),
                             ("mail bob.smith@example.org", "bob.smith"), (r"in D:\secret\dir", "secret"),
                             ("by fakeuser", "fakeuser")):
            reason = showcase.leak_check(text, deny)
            self.assertIsNotNone(reason, text)
            self.assertNotIn(secret.lower(), reason.lower())

    def test_multi_word_entries_match_any_whitespace_between_the_words(self):
        deny = self.deny(cfg={**self.CFG, "never_show": ["Acme Holdings"]})
        for sep in (" ", "  ", " ", "\n", "\r\n", "\t", "  \n "):
            self.assertIsNotNone(showcase.leak_check(f"for ACME{sep}holdings today", deny), repr(sep))
        self.assertIsNotNone(showcase.leak_check("for Acme&nbsp;Holdings today", deny))  # escaped HTML
        self.assertIsNone(showcase.leak_check("AcmeHoldings", deny))
        self.assertNotIn("holdings", showcase.leak_check("Acme  Holdings", deny).lower())

    def test_short_multi_word_entries_keep_the_whole_word_rule(self):
        deny = self.deny(cfg={**self.CFG, "never_show": ["a b"]})
        for text in ("x a  b y", "a b", "a\nb"):
            self.assertIsNotNone(showcase.leak_check(text, deny), repr(text))
        for text in ("ca b", "a bc", "ab"):
            self.assertIsNone(showcase.leak_check(text, deny), repr(text))

    def test_an_own_title_with_odd_spacing_in_a_never_show_name_is_hidden(self):
        self.plan("ownproj", "2020-11-09-a.md", "Work for Acme Holdings")
        self.plan("ownproj", "2020-11-08-b.md", "Add dark mode")
        self.write_config([self.own()], never_show=["Acme Holdings"])
        page = self.build()
        self.assertIn("(title hidden)", page)
        self.assertNotIn("Holdings", page)

    def test_escaped_html_is_checked_too(self):
        deny = showcase.build_deny_list({**self.CFG, "never_show": ["O'Brien Co"]}, os.path.join(self.tmp.name, "fakeuser"))
        self.assertIsNotNone(showcase.leak_check("who: O&#x27;Brien Co", deny))

    def test_visible_title(self):
        deny = self.deny()
        self.assertEqual(showcase.visible_title("Fix for Acme", deny), "(title hidden)")
        self.assertEqual(showcase.visible_title("Add dark mode", deny), "Add dark mode")
        self.assertEqual(showcase.visible_title("Look at D:\\x", deny), "(title hidden)")

    def test_own_title_matching_never_show_is_hidden_in_the_page(self):
        self.plan("ownproj", "2020-11-09-a.md", "Fix for Acme")
        self.plan("ownproj", "2020-11-08-b.md", "Add dark mode")
        self.write_config([self.own()], never_show=["acme"])
        page = self.build()
        self.assertIn("(title hidden)", page)
        self.assertIn("Add dark mode", page)
        self.assertNotIn("acme", page.lower())

    def test_alias_with_a_never_show_word_refuses_and_keeps_the_old_file(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client(alias="Acme Client A")], never_show=["acme"])
        out_dir = os.path.join(self.tmp.name, "public")
        os.makedirs(out_dir)
        out = os.path.join(out_dir, "index.html")
        with open(out, "w", encoding="utf-8") as f:
            f.write("OLD PAGE")
        code, so, se = self.cli("--out", out)
        self.assertEqual(code, 2)
        self.assertIn("showcase not written", so + se)
        self.assertNotIn("acme", (so + se).lower())
        with open(out, encoding="utf-8") as f:
            self.assertEqual(f.read(), "OLD PAGE")
        self.assertEqual(os.listdir(out_dir), ["index.html"])

    def test_a_client_alias_equal_to_its_folder_refuses(self):
        self.plan("acmeclient", "2020-11-02-x.md")
        self.write_config([self.client(alias="acmeclient")])
        code, so, se = self.cli()
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.default_out))

    def test_the_page_title_is_checked_as_well(self):
        self.write_config([self.own()], title="Work for acme", never_show=["acme"])
        code, so, se = self.cli()
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.default_out))

    def test_script_in_a_title_is_escaped(self):
        self.plan("ownproj", "2020-11-09-a.md", "<script>alert(1)</script>")
        self.write_config([self.own(alias="<b>Own</b>")])
        page = self.build()
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertIn("&lt;b&gt;Own&lt;/b&gt;", page)
        self.assertNotIn("<script", page)


class CliTest(ShowcaseBase):
    def test_default_output_path_and_summary_lines(self):
        self.plan("ownproj", "2020-11-09-a.md", statuses=("done", "done"))
        self.plan("acmeclient", "2020-11-09-b.md", statuses=("done",))
        self.write_config([self.own(), self.client()])
        code, out, err = self.cli()
        self.assertEqual(code, 0, out + err)
        lines = out.splitlines()
        self.assertIn(self.default_out, lines[0])
        self.assertTrue(any(l.strip().startswith("Own app (own product):") and "1 tasks" in l for l in lines))
        self.assertTrue(any(l.strip().startswith("Client A (client, masked):") for l in lines))
        self.assertEqual(os.listdir(os.path.dirname(self.default_out)), ["index.html"])

    def test_the_page_is_self_contained_and_responsive(self):
        self.plan("ownproj", "2020-11-09-a.md")
        self.write_config([self.own()])
        page = self.build()
        for bad in ("http:", "https:", "<script", "<link", "@import", "url(", "<img", "<iframe"):
            self.assertNotIn(bad, page)
        self.assertIn("prefers-color-scheme", page)
        self.assertIn('name="viewport"', page)
        self.assertIn("Planner, coders and reviewers from my Claude orchestrator", page)
        for role in ("planner", "scout", "senior-coder", "design-reviewer", "final-reviewer"):
            self.assertIn(role, page)

    def test_out_option_writes_there_and_creates_the_folder(self):
        self.write_config([self.own()])
        out = os.path.join(self.tmp.name, "elsewhere", "deeper", "page.html")
        code, so, se = self.cli("--out", out)
        self.assertEqual(code, 0, so + se)
        self.assertTrue(os.path.isfile(out))
        self.assertFalse(os.path.exists(self.default_out))

    def test_out_inside_the_repo_is_refused(self):
        self.write_config([self.own()])
        folder = os.path.join(REPO, "zz-showcase-test-out")
        self.addCleanup(shutil.rmtree, folder, True)
        for out in (os.path.join(folder, "index.html"), os.path.join(REPO, "docs", "..", "zz-showcase-test-out", "i.html")):
            code, so, se = self.cli("--out", out)
            self.assertEqual(code, 2)
            self.assertFalse(os.path.exists(folder))
        self.assertFalse(os.path.exists(self.default_out))

    def refused_out(self, out, cwd=None):
        """--out must be refused (exit 2) and nothing written, neither the page nor the folder."""
        folder = os.path.join(REPO, "zz-showcase-test-out")
        self.addCleanup(shutil.rmtree, folder, True)
        if cwd:
            old = os.getcwd()
            self.addCleanup(os.chdir, old)
            os.chdir(cwd)
        code, so, se = self.cli("--out", out)
        self.assertEqual(code, 2, f"{out}: {so}{se}")
        self.assertIn("inside the repo", se)
        self.assertFalse(os.path.exists(folder), out)
        self.assertFalse(os.path.exists(self.default_out), out)

    @unittest.skipUnless(os.name == "nt", "path letter case only matters on Windows")
    def test_out_inside_the_repo_is_refused_in_any_letter_case(self):
        self.write_config([self.own()])
        tail = os.path.join("zz-showcase-test-out", "i.html")
        for path in (REPO.upper(), REPO.lower(), REPO.swapcase()):
            self.refused_out(os.path.join(path, tail))

    def test_out_inside_the_repo_is_refused_as_a_relative_path(self):
        self.write_config([self.own()])
        tail = os.path.join("zz-showcase-test-out", "i.html")
        self.refused_out(tail, cwd=REPO)
        self.refused_out(os.path.join(".", tail), cwd=REPO)
        self.refused_out(os.path.join("..", tail), cwd=os.path.join(REPO, "docs"))
        self.refused_out(os.path.join("..", "..", os.path.basename(REPO), tail), cwd=os.path.join(REPO, "docs"))

    def test_out_inside_the_repo_is_refused_with_dotdot_that_leaves_and_re_enters(self):
        self.write_config([self.own()])
        tail = os.path.join("zz-showcase-test-out", "i.html")
        self.refused_out(os.path.join(REPO, "..", os.path.basename(REPO), tail))
        self.refused_out(os.path.join(REPO, "docs", "..", "tests", "..", tail))

    def test_a_sibling_folder_with_the_same_prefix_is_not_inside_the_repo(self):
        self.assertFalse(showcase.inside(REPO + "-elsewhere" + os.sep + "i.html", REPO))
        self.assertTrue(showcase.inside(os.path.join(REPO, "x", "i.html"), REPO))

    def test_missing_config_names_the_example(self):
        code, so, se = self.cli()
        self.assertEqual(code, 2)
        text = so + se
        self.assertIn("showcase.json", text)
        self.assertIn(os.path.join(REPO, "docs", "showcase.example.json"), text)
        self.assertFalse(os.path.exists(self.default_out))

    def test_invalid_configs_exit_2_and_write_nothing(self):
        good = {"title": "T", "projects": [{"alias": "A", "show_titles": True, "plans": ["f1"]}], "never_show": []}
        cases = {
            "not an object": [1, 2],
            "no title": {**good, "title": ""},
            "no projects": {**good, "projects": []},
            "projects not a list": {**good, "projects": {"a": 1}},
            "empty alias": {**good, "projects": [{"alias": " ", "show_titles": True, "plans": ["f1"]}]},
            "show_titles not bool": {**good, "projects": [{"alias": "A", "show_titles": "yes", "plans": ["f1"]}]},
            "no plans": {**good, "projects": [{"alias": "A", "show_titles": True, "plans": []}]},
            "path in folder": {**good, "projects": [{"alias": "A", "show_titles": True, "plans": ["a/b"]}]},
            "dotdot folder": {**good, "projects": [{"alias": "A", "show_titles": True, "plans": [".."]}]},
            "duplicate alias": {**good, "projects": [{"alias": "A", "show_titles": True, "plans": ["f1"]},
                                                     {"alias": "a", "show_titles": False, "plans": ["f2"]}]},
            "duplicate folder": {**good, "projects": [{"alias": "A", "show_titles": True, "plans": ["f1"]},
                                                      {"alias": "B", "show_titles": False, "plans": ["F1"]}]},
            "never_show not list": {**good, "never_show": "acme"},
            "never_show item": {**good, "never_show": ["ok", 3]},
            "recent text": {**good, "recent": "5"},
            "recent zero": {**good, "recent": 0},
            "recent bool": {**good, "recent": True},
        }
        for name, data in cases.items():
            with self.subTest(name):
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                code, so, se = self.cli()
                self.assertEqual(code, 2, so + se)
                self.assertIn("showcase.example.json", so + se)
                self.assertFalse(os.path.exists(self.default_out))
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{not json")
        code, so, se = self.cli()
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.default_out))

    def test_days_must_be_positive(self):
        self.write_config([self.own()])
        code, so, se = self.cli("--days", "0")
        self.assertEqual(code, 2)
        self.assertFalse(os.path.exists(self.default_out))

    def test_the_example_config_is_valid_and_uses_placeholders(self):
        path = os.path.join(REPO, "docs", "showcase.example.json")
        cfg = showcase.load_config(path)
        self.assertGreaterEqual(len(cfg["projects"]), 2)
        self.assertEqual(cfg["recent"], 5)
        self.assertEqual({p["alias"] for p in cfg["projects"]}, {"My app", "Client A"})
        self.assertEqual({f for p in cfg["projects"] for f in p["plans"]},
                         {"my-app", "client-folder", "client-folder-2"})
        self.assertEqual(set(cfg["never_show"]), {"Client Company Name", "client-domain.example"})


class ScanOutcomesTest(ShowcaseBase):
    """cco.scan keeps its behaviour now that the outcome extraction is a shared helper."""

    def test_scan_outcomes_unchanged(self):
        def agent(name, kind, contents):
            self.run_agent(kind, "brief", contents=contents, days_ago=0, hours=1)

        agent("a1", "reviewer", [[self.tx("looking")], [self.hb("VERDICT: FIX\nsee notes")]])
        agent("a2", "coder", [[self.tx("STATUS: PARTIAL")], [self.tx("all done. STATUS: **DONE**")]])
        agent("a3", "coder", [[self.tx("STATUS: PARTIAL")], [self.hb("STATUS: DONE")]])
        agent("a4", "scout", [[self.tx("VERDICT: PASS")]])
        agent("a5", "final-reviewer", [[self.hb("no verdict here")], [self.tx("nothing")]])
        rows, limits, outcomes = cco.scan(datetime.now() - timedelta(days=2))
        got = sorted((o["agent"], o["outcome"], o["project"]) for o in outcomes)
        self.assertEqual(got, [("coder", "DONE", "proj-main"), ("coder", "DONE", "proj-main"), ("reviewer", "FIX", "proj-main")])
        self.assertEqual((rows, limits), ([], []))

    def test_block_outcome_reads_handbacks_and_text(self):
        self.assertEqual(cco.block_outcome(self.hb("VERDICT: PASS")), (True, "PASS"))
        self.assertEqual(cco.block_outcome(self.tx("x STATUS: **BLOCKED**")), (False, "BLOCKED"))
        self.assertEqual(cco.block_outcome(self.hb("nothing")), (True, None))
        self.assertEqual(cco.block_outcome({"type": "tool_use", "name": "Bash", "input": {"command": "STATUS: DONE"}}), (False, None))


if __name__ == "__main__":
    unittest.main()
