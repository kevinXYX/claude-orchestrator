"""S4: the team run kind in ui_server (build_cmd, start_run, pump timestamps, timeline, /api/team*). Nothing here starts claude."""
import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date
from unittest.mock import MagicMock, patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import ui_server  # noqa: E402
import jira_client  # noqa: E402
import ticket_watch  # noqa: E402
from team import loan_crm, tool_names  # noqa: E402

SID ="8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"
RUN = "abcdef123456"
RUN2 = "abcdef123457"
RUN3 = "abcdef123458"
ALLOWED = ["mcp__loan__list_deals", "mcp__loan__get_deal", "mcp__loan__add_note", "mcp__loan__queue_message",
           "mcp__loan__wait_for_decision", "mcp__loan__send_message", "mcp__loan__list_actions", "mcp__loan__get_rules",
           "mcp__loan__escalate", "mcp__loan__propose_change", "mcp__loan__apply_change", "mcp__loan__pipeline_summary",
           "mcp__loan__save_briefing", "mcp__loan__save_call_task", "mcp__loan__raise_dev_request",
           "Agent", "Task", "Skill"]
DISALLOWED = ["Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Read", "Glob", "Grep", "PowerShell",
              "mcp__claude-in-chrome"]


class Sink(io.BytesIO):
    """A BytesIO whose bytes survive close(), which pump() calls."""
    def close(self):
        self.data = self.getvalue()
        super().close()


class FakeProc:
    def __init__(self, lines=(), returncode=0):
        self.stdout = list(lines)
        self.returncode = returncode

    def wait(self):
        pass


class TeamBase(unittest.TestCase):
    config = None

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = os.path.join(self.root.name, "team", "loan_demo.db")
        self.config = {"team": {"approver_name": "Test Approver"}}
        for target, value in (("RUNS", os.path.join(self.root.name, "runs")), ("PAUSE_DIR", os.path.join(self.root.name, "pause"))):
            p = patch.object(ui_server, target, value)
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(ui_server.RUNS)
        for p in (patch.object(cco, "ORCH", os.path.join(self.root.name, "orch")),
                  patch.object(cco, "installed_config", lambda: self.config),
                  patch.object(ui_server, "claude_binary", lambda: "claude"),
                  patch.dict(os.environ, {"CCO_TEAM_DB": self.db}),
                  patch.dict(ui_server.PROCS, clear=True),
                  patch.dict(ui_server._rendered, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def seed(self):
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.seed(conn, date.today())
        finally:
            conn.close()

    def queue(self, run_id, deal="D-101", email="alex.rivers@example.com"):
        conn = loan_crm.connect(self.db)
        try:
            return loan_crm.queue_message(conn, run_id, deal, "email", email, "Documents needed", "Hi, please send the payslips. Demo Broker",
                                          "followup-writer", "compliance-checker", "ok")
        finally:
            conn.close()

    def make_run(self, run_id, status="done", kind="team", created="2026-12-13T01:00:00Z", events=None, **extra):
        os.makedirs(os.path.join(ui_server.RUNS, run_id), exist_ok=True)
        meta = {"id": run_id, "project_path": os.path.join(self.root.name, "ws"), "task": "x", "status": status,
                "created": created, "phase": "execute", "messages": []}
        if kind:
            meta.update(kind=kind, team={"budget_usd": 2.0, "db": self.db})
        meta.update(extra)
        ui_server.save_meta(meta)
        if events is not None:
            with open(os.path.join(ui_server.RUNS, run_id, "events.jsonl"), "w", encoding="utf-8") as f:
                for o in events:
                    f.write((o if isinstance(o, str) else json.dumps(o)) + "\n")
        return meta


class TeamConfigTest(TeamBase):
    def test_defaults_when_keys_are_missing(self):
        self.config = {}
        cfg = ui_server.team_config()
        self.assertEqual(cfg["workspace"], os.path.join(cco.REPO, "team", "workspace"))
        self.assertEqual((cfg["db"], cfg["head_model"], cfg["budget_usd"], cfg["approver_name"]),
                         ("", "sonnet", 2.0, "Dashboard user"))

    def test_block_overrides_only_the_keys_it_has(self):
        self.config = {"team": {"head_model": "opus", "budget_usd": 1.5}}
        cfg = ui_server.team_config()
        self.assertEqual((cfg["head_model"], cfg["budget_usd"], cfg["approver_name"]), ("opus", 1.5, "Dashboard user"))

    def test_bad_budget_falls_back_to_the_default(self):
        for bad in ("lots", 0, -1, None, True):
            self.config = {"team": {"budget_usd": bad}}
            self.assertEqual(ui_server.team_config()["budget_usd"], 2.0, bad)

    def test_repo_config_json_names_the_approver(self):
        with open(os.path.join(REPO, "config.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["team"]["approver_name"], "Dashboard user")


class BuildCmdTest(TeamBase):
    def team_meta(self):
        return {"id": RUN, "kind": "team", "permission_mode": "default", "project_path": self.root.name,
                "team": {"budget_usd": 2.0, "db": self.db}}

    def test_team_command_line(self):
        cmd = ui_server.build_cmd(self.team_meta(), "Run the morning pipeline sweep.")
        self.assertEqual(cmd[:8], ["claude", "-p", "Run the morning pipeline sweep.", "--output-format", "stream-json",
                                   "--verbose", "--permission-mode", "default"])
        for flag in ("--mcp-config", "--strict-mcp-config", "--max-budget-usd", "--append-system-prompt", "--allowedTools",
                     "--disallowedTools", "--model"):
            self.assertIn(flag, cmd)
        val = lambda flag: cmd[cmd.index(flag) + 1]
        self.assertEqual(val("--mcp-config"), os.path.join(ui_server.RUNS, RUN, "mcp.json"))
        self.assertEqual(val("--max-budget-usd"), "2.0")
        self.assertEqual(val("--model"), "sonnet")
        self.assertEqual(val("--append-system-prompt"), ui_server.TEAM_SYSTEM_PROMPT)
        self.assertEqual(val("--allowedTools").split(","), ALLOWED)
        self.assertEqual(val("--disallowedTools").split(","), DISALLOWED)
        allowed = val("--allowedTools").split(",")
        self.assertNotIn("Bash", allowed)
        self.assertNotIn("Read", allowed)
        self.assertNotIn("--effort", cmd)
        self.assertNotIn("--add-dir", cmd)
        self.assertNotIn("--resume", cmd)

    def test_allowed_tools_come_from_the_shared_tool_names(self):
        cmd = ui_server.build_cmd(self.team_meta(), "go")
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1].split(","),
                         [f"mcp__loan__{t}" for t in tool_names.TOOLS] + ["Agent", "Task", "Skill"])

    def test_team_session_has_no_browser_shell_or_file_tools(self):
        cmd = ui_server.build_cmd(self.team_meta(), "go")
        self.assertIn("--no-chrome", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Task,Skill")  # the built-in tools: nothing but dispatching
        denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
        for tool in ("PowerShell", "mcp__claude-in-chrome", "Bash", "Read", "Write", "Edit"):
            self.assertIn(tool, denied)
        self.assertNotIn("--setting-sources", cmd)  # user settings stay loaded, so the pause hook still works

    def test_team_command_uses_the_configured_model_when_meta_has_none(self):
        self.config = {"team": {"head_model": "opus"}}
        meta = self.team_meta()
        meta["team"]["budget_usd"] = 1.5
        cmd = ui_server.build_cmd(meta, "go", resume=SID)
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "1.5")
        self.assertEqual(cmd[-2:], ["--resume", SID])

    def test_a_resumed_run_keeps_the_model_it_started_with(self):
        self.config = {"team": {"head_model": "opus"}}
        meta = self.team_meta()
        meta["team"]["head_model"] = "haiku"
        for resume in (None, SID):
            cmd = ui_server.build_cmd(meta, "go", resume=resume)
            self.assertEqual(cmd[cmd.index("--model") + 1], "haiku")

    def test_a_resumed_run_gets_the_whole_budget(self):
        # the CLI's budget check and total_cost_usd already include the session's earlier spend, so subtracting it
        # again would cap the new spend at budget minus twice what was spent
        meta = self.team_meta()
        meta["cost_total"] = 0.42
        first = ui_server.build_cmd(meta, "go")
        self.assertEqual(first[first.index("--max-budget-usd") + 1], "2.0")
        cmd = ui_server.build_cmd(meta, "go", resume=SID)
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "2.0")
        meta["cost_total"] = 1.994  # a little is still left: allowed, the CLI enforces the cap
        cmd = ui_server.build_cmd(meta, "go", resume=SID)
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "2.0")

    def test_a_resume_with_no_budget_left_is_refused(self):
        for spent in (2.0, 2.5):
            meta = self.team_meta()
            meta["cost_total"] = spent
            with self.assertRaisesRegex(ValueError, "The budget for this run is used up"):
                ui_server.build_cmd(meta, "go", resume=SID)

    def test_team_system_prompt_wording(self):
        self.assertEqual(ui_server.TEAM_SYSTEM_PROMPT,
                         "You are the Operations Manager for a demo loan pipeline. Use the head-of-staff skill in this workspace "
                         "and follow it exactly. All data is fictional demo data.")

    def test_non_team_command_is_unchanged(self):
        meta = {"id": RUN, "permission_mode": "auto", "planner": {"model": "opus", "effort": "high"}}
        self.assertEqual(ui_server.build_cmd(meta, "P"),
                         ["claude", "-p", "P", "--output-format", "stream-json", "--verbose", "--permission-mode", "auto",
                          "--model", "opus", "--effort", "high"])
        self.assertEqual(ui_server.build_cmd(meta, "P", resume=SID)[-2:], ["--resume", SID])
        inherit = {"id": RUN, "permission_mode": "acceptEdits", "planner": {"model": "inherit", "effort": "max"}}
        self.assertEqual(ui_server.build_cmd(inherit, "P"),
                         ["claude", "-p", "P", "--output-format", "stream-json", "--verbose", "--permission-mode",
                          "acceptEdits", "--effort", "max"])
        att = os.path.join(ui_server.RUNS, RUN, "attachments")
        os.makedirs(att)
        self.assertEqual(ui_server.build_cmd(meta, "P", resume=SID),
                         ["claude", "-p", "P", "--output-format", "stream-json", "--verbose", "--permission-mode", "auto",
                          "--model", "opus", "--effort", "high", "--add-dir", att, "--resume", SID])

    def test_non_team_command_has_no_team_flags(self):
        cmd = ui_server.build_cmd({"id": RUN, "permission_mode": "auto", "planner": {}, "kind": None}, "P")
        for flag in ("--mcp-config", "--strict-mcp-config", "--max-budget-usd", "--allowedTools", "--disallowedTools",
                     "--append-system-prompt", "--no-chrome", "--tools"):
            self.assertNotIn(flag, cmd)


class StartTeamRunTest(TeamBase):
    def setUp(self):
        super().setUp()
        p = patch.object(ui_server, "launch")
        self.launch = p.start()
        self.addCleanup(p.stop)

    def stored(self, run_id):
        with open(os.path.join(ui_server.RUNS, run_id, "meta.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_team_run_uses_the_team_workspace_and_defaults(self):
        elsewhere = os.path.join(self.root.name, "elsewhere")
        os.makedirs(elsewhere)
        meta = ui_server.start_run({"kind": "team", "project_path": elsewhere, "mode": "plan", "task": "  "})
        workspace = os.path.join(cco.REPO, "team", "workspace")
        self.assertEqual(os.path.normcase(meta["project_path"]), os.path.normcase(workspace))
        self.assertEqual((meta["mode"], meta["phase"], meta["status"], meta["kind"]), ("full", "execute", "executing", "team"))
        self.assertEqual(meta["task"], "Run the morning pipeline sweep.")
        self.assertEqual(meta["permission_mode"], "default")
        self.assertEqual(meta["team"], {"budget_usd": 2.0, "db": self.db, "head_model": "sonnet", "job": "sweep",
                                        "trigger": "manual"})
        self.assertEqual(self.stored(meta["id"]), meta)
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args[0][1], "Run the morning pipeline sweep.")
        self.assertFalse(meta["git"]["enabled"])

    def test_own_task_and_budget_from_config_are_kept(self):
        self.config = {"team": {"budget_usd": 1.25, "approver_name": "A"}}
        meta = ui_server.start_run({"kind": "team", "task": "Only check D-101."})
        self.assertEqual(meta["task"], "Only check D-101.")
        self.assertEqual(meta["team"]["budget_usd"], 1.25)
        self.assertEqual(self.launch.call_args[0][1], "Only check D-101.")

    def test_writes_mcp_json_for_the_loan_server(self):
        meta = ui_server.start_run({"kind": "team"})
        with open(os.path.join(ui_server.RUNS, meta["id"], "mcp.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg, {"mcpServers": {"loan": {
            "command": sys.executable, "args": [os.path.join(cco.REPO, "team", "mcp_server.py")],
            "env": {"CCO_TEAM_DB": self.db, "CCO_TEAM_RUN": meta["id"],
                    "CCO_TEAM_RULES": os.path.join(cco.REPO, "team", "workspace", "rules")}}}})
        self.assertTrue(os.path.isfile(cfg["mcpServers"]["loan"]["args"][0]))

    def test_a_custom_workspace_moves_the_rules_dir(self):
        ws = os.path.join(self.root.name, "my workspace")
        os.makedirs(ws)
        self.config = {"team": {"workspace": ws}}
        meta = ui_server.start_run({"kind": "team"})
        with open(os.path.join(ui_server.RUNS, meta["id"], "mcp.json"), encoding="utf-8") as f:
            env = json.load(f)["mcpServers"]["loan"]["env"]
        self.assertEqual(env["CCO_TEAM_RULES"], os.path.join(os.path.abspath(ws), "rules"))
        self.assertEqual(os.path.normcase(meta["project_path"]), os.path.normcase(os.path.abspath(ws)))

    def test_refuses_a_second_team_run_while_one_is_running(self):
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        with self.assertRaisesRegex(ValueError, f"A bot team run is already running: {RUN}"):
            ui_server.start_run({"kind": "team"})
        self.assertEqual(os.listdir(ui_server.RUNS), [RUN])  # nothing was created
        self.assertFalse(os.path.exists(self.db))  # and the demo data was not seeded
        self.launch.assert_not_called()

    def test_other_runs_do_not_block_a_team_run(self):
        self.make_run(RUN, status="done")  # finished team run
        self.make_run(RUN2, status="executing")  # marked running, but its process is gone
        self.make_run(RUN3, kind=None, status="executing")  # a plan run that is alive
        ui_server.PROCS[RUN3] = object()
        meta = ui_server.start_run({"kind": "team"})
        self.assertEqual(meta["kind"], "team")
        self.launch.assert_called_once()

    def test_two_starts_at_the_same_moment_make_one_run(self):
        def slow_launch(meta, prompt, resume=None):
            time.sleep(0.3)
            ui_server.PROCS[meta["id"]] = object()  # what the real launch does once the process exists
        self.launch.side_effect = slow_launch
        barrier, results = threading.Barrier(2), []

        def go():
            barrier.wait()
            try:
                results.append(ui_server.start_run({"kind": "team"})["id"])
            except ValueError as exc:
                results.append(str(exc))
        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(self.launch.call_count, 1)
        started = [r for r in results if r in os.listdir(ui_server.RUNS)]
        refused = [r for r in results if r not in started]
        self.assertEqual((len(started), len(refused)), (1, 1), results)
        self.assertEqual(refused[0], f"A bot team run is already running: {started[0]}")
        self.assertEqual(len(os.listdir(ui_server.RUNS)), 1)

    def test_head_model_is_stored_for_resumes(self):
        self.config = {"team": {"head_model": "opus"}}
        meta = ui_server.start_run({"kind": "team"})
        self.assertEqual(meta["team"]["head_model"], "opus")
        self.config = {"team": {"head_model": "haiku"}}  # changed after the run started
        cmd = ui_server.build_cmd(meta, "go", resume=SID)
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")

    def test_seeds_a_database_that_exists_but_has_no_deals(self):
        loan_crm.connect(self.db).close()  # tables, no rows
        ui_server.start_run({"kind": "team"})
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            self.assertEqual(len(loan_crm.list_deals(conn)), 8)

    def test_seeds_a_missing_database_but_keeps_an_existing_one(self):
        self.assertFalse(os.path.exists(self.db))
        ui_server.start_run({"kind": "team"})
        conn = loan_crm.connect(self.db)
        try:
            self.assertEqual(len(loan_crm.list_deals(conn)), 8)
        finally:
            conn.close()
        aid = self.queue("abcdef123499")
        ui_server.start_run({"kind": "team"})
        conn = loan_crm.connect(self.db)
        try:
            self.assertEqual([a["id"] for a in loan_crm.list_actions(conn)], [aid])
        finally:
            conn.close()

    def test_the_command_for_a_started_run_points_at_its_mcp_json(self):
        meta = ui_server.start_run({"kind": "team"})
        cmd = ui_server.build_cmd(meta, meta["task"])
        self.assertEqual(cmd[cmd.index("--mcp-config") + 1], os.path.join(ui_server.RUNS, meta["id"], "mcp.json"))

    def test_the_briefing_job(self):
        meta = ui_server.start_run({"kind": "team", "job": "briefing"})
        self.assertEqual(meta["task"], "Run the daily briefing.")
        self.assertEqual((meta["team"]["job"], meta["team"]["trigger"]), ("briefing", "manual"))
        self.assertNotIn("schedule_id", meta["team"])
        self.assertEqual(self.launch.call_args[0][1], "Run the daily briefing.")
        self.assertEqual(self.stored(meta["id"]), meta)

    def test_an_unknown_job_is_refused_before_anything_is_created(self):
        for bad in ("payroll", 5, ["sweep"]):
            with self.assertRaisesRegex(ValueError, "job", msg=repr(bad)):
                ui_server.start_run({"kind": "team", "job": bad})
        self.assertEqual(os.listdir(ui_server.RUNS), [])
        self.assertFalse(os.path.exists(self.db))
        self.launch.assert_not_called()

    def test_scheduler_starts_are_marked(self):
        meta = ui_server.start_team_run({"job": "sweep"}, trigger="catch-up", schedule_id="morning-sweep")
        self.assertEqual({k: meta["team"][k] for k in ("job", "trigger", "schedule_id")},
                         {"job": "sweep", "trigger": "catch-up", "schedule_id": "morning-sweep"})
        self.assertEqual(meta["task"], "Run the morning pipeline sweep.")
        with self.assertRaisesRegex(ValueError, "trigger"):
            ui_server.start_team_run({}, trigger="whenever")

    def test_a_request_cannot_claim_to_be_scheduled(self):
        meta = ui_server.start_run({"kind": "team", "trigger": "scheduled", "schedule_id": "morning-sweep"})
        self.assertEqual(meta["team"]["trigger"], "manual")
        self.assertNotIn("schedule_id", meta["team"])

    def test_other_runs_have_no_kind(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as project:
            meta = ui_server.start_run({"project_path": project, "task": "Do it", "commit_steps": False})
        self.assertNotIn("kind", meta)
        self.assertNotIn("team", meta)
        self.assertFalse(os.path.exists(os.path.join(ui_server.RUNS, meta["id"], "mcp.json")))
        self.assertFalse(os.path.exists(self.db))


class TeamRelaunchTest(TeamBase):
    """message_run and resume for a team run: one team run at a time, and only while some budget is left."""

    def setUp(self):
        super().setUp()
        p = patch.object(ui_server, "launch")
        self.launch = p.start()
        self.addCleanup(p.stop)

    def finished(self, run_id=RUN, **extra):
        return self.make_run(run_id, status="done", session_id=SID, cost_total=0.5, **extra)

    def stored(self, run_id=RUN):
        return ui_server.load_meta(run_id)

    def test_a_message_to_a_finished_team_run_resumes_it(self):
        self.finished()
        ui_server.message_run({"id": RUN, "text": "Carry on."})
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.kwargs["resume"], SID)

    def test_a_message_is_refused_while_another_team_run_is_running(self):
        self.finished()
        self.make_run(RUN2, status="executing", created="2026-12-13T02:00:00Z")
        ui_server.PROCS[RUN2] = object()
        before = self.stored()
        with self.assertRaisesRegex(ValueError, f"A bot team run is already running: {RUN2}"):
            ui_server.message_run({"id": RUN, "text": "Carry on."})
        self.assertEqual(self.stored(), before)  # nothing was changed or saved
        self.launch.assert_not_called()

    def test_continue_is_refused_while_another_team_run_is_running(self):
        self.finished()
        self.make_run(RUN2, status="executing", created="2026-12-13T02:00:00Z")
        ui_server.PROCS[RUN2] = object()
        before = self.stored()
        with self.assertRaisesRegex(ValueError, f"A bot team run is already running: {RUN2}"):
            ui_server.resume({"run_id": RUN})
        self.assertEqual(self.stored(), before)
        self.launch.assert_not_called()

    def test_continue_works_when_no_other_run_is_running(self):
        self.finished()
        self.make_run(RUN2, status="executing", created="2026-12-13T02:00:00Z")  # no process: not running
        ui_server.resume({"run_id": RUN})
        self.launch.assert_called_once()
        self.assertIn("pipeline sweep", self.launch.call_args.args[1])
        self.assertEqual(self.launch.call_args.kwargs["resume"], SID)

    def test_continue_on_a_briefing_run_continues_the_briefing(self):
        self.finished(team={"budget_usd": 2.0, "db": self.db, "job": "briefing"})
        ui_server.resume({"run_id": RUN})
        prompt = self.launch.call_args.args[1]
        self.assertIn("daily briefing", prompt)
        self.assertNotIn("sweep", prompt)

    def test_unpausing_a_live_team_run_is_not_blocked_by_itself(self):
        self.make_run(RUN, status="pausing", session_id=SID, status_before_pause="executing")
        ui_server.PROCS[RUN] = object()
        self.assertEqual(ui_server.resume({"run_id": RUN})["paused"], False)
        self.assertEqual(self.stored()["status"], "executing")
        self.launch.assert_not_called()

    def test_a_used_up_budget_refuses_a_message_and_a_continue(self):
        self.make_run(RUN, status="done", session_id=SID, cost_total=2.0)
        before = self.stored()
        with self.assertRaisesRegex(ValueError, "The budget for this run is used up"):
            ui_server.message_run({"id": RUN, "text": "More."})
        with self.assertRaisesRegex(ValueError, "The budget for this run is used up"):
            ui_server.resume({"run_id": RUN})
        self.assertEqual(self.stored(), before)
        self.launch.assert_not_called()

    def test_other_runs_are_not_affected(self):
        with tempfile.TemporaryDirectory(dir=os.path.expanduser("~")) as project:
            self.make_run(RUN, status="done", kind=None, session_id=SID, cost_total=99.0, project_path=project)
            self.make_run(RUN2, status="executing", created="2026-12-13T02:00:00Z")
            ui_server.PROCS[RUN2] = object()  # a live team run does not block a plan run
            ui_server.message_run({"id": RUN, "text": "Carry on."})
        self.launch.assert_called_once()


class PumpStampTest(TeamBase):
    def run_pump(self, lines, **extra):
        self.make_run(RUN, status="executing", kind=None, **extra)
        out = Sink()
        with patch.object(ui_server, "notify_run"):
            ui_server.pump(RUN, FakeProc(lines), out, io.BytesIO())
        return out.data

    def test_json_object_lines_get_a_float_timestamp_others_are_untouched(self):
        init = b'{"type":"system","subtype":"init","session_id":"%s"}\n' % SID.encode()
        text = b'{"type":"assistant","message":{"content":[{"type":"text","text":"h\xc3\xa9llo"}]}}\n'
        result = b'{"type":"result","subtype":"success","total_cost_usd":0.42,"num_turns":3,"duration_ms":4000,"result":"ok"}\n'
        junk = [b"not json at all\n", b"[1, 2]\n", b"\n", b'{"broken": \n']
        before = time.time()
        data = self.run_pump([init, text, *junk, result])
        after = time.time()
        lines = data.splitlines(keepends=True)
        self.assertEqual(lines[2:6], junk)
        stamped = [json.loads(lines[i]) for i in (0, 1, 6)]
        for o in stamped:
            self.assertIsInstance(o["_ts"], float)
            self.assertTrue(before - 1 <= o["_ts"] <= after + 1)
        self.assertEqual(stamped[1]["message"]["content"][0]["text"], "héllo")
        self.assertEqual({k: v for k, v in stamped[0].items() if k != "_ts"}, json.loads(init))

    def test_session_id_and_cost_are_still_recorded(self):
        self.run_pump([b'{"type":"system","subtype":"init","session_id":"%s"}\n' % SID.encode(),
                       b'{"type":"result","subtype":"success","total_cost_usd":0.42,"num_turns":3,"duration_ms":4000,"result":"ok"}\n'])
        meta = ui_server.load_meta(RUN)
        self.assertEqual(meta["session_id"], SID)
        self.assertEqual((meta["result"]["cost"], meta["cost_total"], meta["result"]["turns"], meta["result"]["seconds"]),
                         (0.42, 0.42, 3, 4))
        self.assertEqual(meta["status"], "done")

    def test_pump_survives_a_deeply_nested_line_that_mentions_the_session(self):
        deep = b'{"session_id":"x","a":' + b"[" * 200000 + b"]" * 200000 + b"}\n"
        ok = b'{"type":"result","subtype":"success","total_cost_usd":0.1,"num_turns":1,"duration_ms":1000,"result":"ok"}\n'
        data = self.run_pump([deep, ok])
        self.assertEqual(len(data.splitlines()), 2)
        self.assertEqual(ui_server.load_meta(RUN)["status"], "done")
        self.assertEqual(ui_server.load_meta(RUN)["cost_total"], 0.1)

    def test_stamp_never_raises(self):
        deep = b'{"a":' + b"[" * 200000 + b"]" * 200000 + b"}\n"  # json.loads raises RecursionError, not ValueError
        self.assertEqual(ui_server.stamp(deep), deep)
        for line in (b"", b"\n", b"{", b"}\n", b"\xff\xfe{}\n", b"{\xff}\n", b'{"a": 1}  \r\n'):
            ui_server.stamp(line)
        with patch.object(ui_server.json, "loads", side_effect=OSError("boom")):
            self.assertEqual(ui_server.stamp(b'{"a":1}\n'), b'{"a":1}\n')
        data = self.run_pump([deep, b'{"type":"system"}\n'])
        self.assertEqual(data.splitlines(keepends=True)[0], deep)
        self.assertIn("_ts", json.loads(data.splitlines()[1]))

    def test_a_run_leaves_procs_only_after_its_final_status_is_saved(self):
        self.make_run(RUN, status="executing", kind=None)
        proc = FakeProc([b'{"type":"result","subtype":"success","total_cost_usd":0.1,"num_turns":1,"duration_ms":1000}\n'])
        ui_server.PROCS[RUN] = proc
        seen, real = [], ui_server.save_meta

        def spy(meta):
            real(meta)
            seen.append((meta.get("status"), RUN in ui_server.PROCS))
        with patch.object(ui_server, "save_meta", spy), patch.object(ui_server, "notify_run") as told:
            ui_server.pump(RUN, proc, Sink(), io.BytesIO())
        self.assertEqual(seen[-1], ("done", True))  # never "executing" on disk with no process: no false "interrupted"
        self.assertNotIn(RUN, ui_server.PROCS)
        self.assertEqual(ui_server.load_meta(RUN)["status"], "done")
        told.assert_called_once()

    def test_procs_is_cleared_even_if_the_final_save_fails(self):
        self.make_run(RUN, status="executing", kind=None)
        proc = FakeProc([])
        ui_server.PROCS[RUN] = proc
        real = ui_server.save_meta

        def failing(meta):
            if meta.get("status") == "done":
                raise OSError("disk full")
            real(meta)
        with patch.object(ui_server, "save_meta", failing), patch.object(ui_server, "notify_run"):
            with self.assertRaises(OSError):
                ui_server.pump(RUN, proc, Sink(), io.BytesIO())
        self.assertNotIn(RUN, ui_server.PROCS)

    def test_stamp_keeps_a_line_ending(self):
        out = ui_server.stamp(b'{"a": 1}\r\n')
        self.assertTrue(out.endswith(b"}\r\n"))
        self.assertEqual(json.loads(out)["a"], 1)

    def test_an_empty_object_still_parses(self):
        data = self.run_pump([b"{}\n"])
        self.assertEqual(list(json.loads(data)), ["_ts"])

    def test_render_ignores_the_timestamp(self):
        o = {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"},
                                                           {"type": "tool_use", "id": "t1", "name": "Agent",
                                                            "input": {"subagent_type": "pipeline-checker", "description": "d"}}]}}
        a, b = {}, {}
        self.assertEqual(ui_server.render({**o, "_ts": 12.5}, a), ui_server.render(o, b))
        self.assertEqual(a, b)


def assistant(*content, parent=None):
    o = {"type": "assistant", "message": {"content": list(content)}}
    if parent:
        o["parent_tool_use_id"] = parent
    return o


def tool_use(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, text, as_blocks=True):
    content = [{"type": "text", "text": text}] if as_blocks else text
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": content}]}}


def at(o, ts):
    return {**o, "_ts": ts}


class TimelineTest(TeamBase):
    def test_handoff_return_queued_result_in_order(self):
        prompt = "P" * 400
        events = [
            at(assistant(tool_use("toolu_a1", "Agent", subagent_type="pipeline-checker", description="Check the pipeline",
                                  prompt=prompt)), 1000.0),
            at(tool_result("toolu_a1", "R" * 500), 1062.0),
            at(assistant(tool_use("toolu_q1", "mcp__loan__queue_message", deal_id="D-101", channel="email",
                                  recipient="alex.rivers@example.com", subject="Documents needed", body="b")), 1100.5),
            at({"type": "result", "subtype": "success", "total_cost_usd": 0.42, "num_turns": 7, "duration_ms": 190000,
                "result": "done"}, 1190.0),
        ]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([i["kind"] for i in items], ["handoff", "return", "queued", "result"])
        self.assertEqual([i["elapsed"] for i in items], ["00:00", "01:02", "01:40", "03:10"])
        self.assertEqual([i["ts"] for i in items], [1000.0, 1062.0, 1100.5, 1190.0])
        self.assertEqual(items[0]["clock"], time.strftime("%H:%M:%S", time.localtime(1000.0)))
        handoff, back, queued, result = items
        self.assertEqual((handoff["who"], handoff["to"]), ("Operations Manager", "pipeline-checker"))
        self.assertEqual(handoff["text"], "Check the pipeline: " + "P" * 300)
        self.assertEqual((back["who"], back["to"], back["text"]), ("pipeline-checker", "Operations Manager", "R" * 300))
        self.assertIn("D-101", queued["text"])
        self.assertIn("alex.rivers@example.com", queued["text"])
        self.assertIn("Documents needed", queued["text"])
        self.assertIn("$0.42 of $2.00 budget", result["text"])
        self.assertIn("7 turns", result["text"])
        self.assertIn("190 s", result["text"])
        self.assertEqual(set(handoff), {"ts", "clock", "elapsed", "kind", "who", "to", "text"})

    def test_a_deeply_nested_line_is_skipped(self):
        deep = '{"a":' + "[" * 200000 + "]" * 200000 + "}"  # json.loads raises RecursionError, not ValueError
        events = [at(assistant(tool_use("t1", "mcp__loan__send_message", action_id=3)), 5.0), deep]
        self.make_run(RUN, events=events)
        self.assertEqual([i["kind"] for i in ui_server.team_timeline(RUN)], ["sent"])

    def test_task_dispatch_and_plain_string_results(self):
        events = [at(assistant(tool_use("t1", "Task", subagent_type="followup-writer", description="", prompt="Write it")), 5.0),
                  at(tool_result("t1", "Drafted", as_blocks=False), 9.0),
                  at(tool_result("unrelated", "ignored"), 10.0)]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([(i["kind"], i["who"], i["to"], i["text"]) for i in items],
                         [("handoff", "Operations Manager", "followup-writer", "Write it"),
                          ("return", "followup-writer", "Operations Manager", "Drafted")])

    def test_elapsed_counts_from_the_first_event_even_if_it_is_not_an_item(self):
        events = [at({"type": "system", "subtype": "init", "model": "sonnet"}, 2000.0),
                  at(assistant(tool_use("t1", "mcp__loan__send_message", action_id=3)), 2005.0)]
        self.make_run(RUN, events=events)
        (item,) = ui_server.team_timeline(RUN)
        self.assertEqual((item["kind"], item["elapsed"], item["who"]), ("sent", "00:05", "Operations Manager"))
        self.assertIn("3", item["text"])

    def test_who_is_the_subagent_when_the_event_came_from_inside_one(self):
        events = [at(assistant(tool_use("t1", "Agent", subagent_type="followup-writer", description="d", prompt="p")), 1.0),
                  at(assistant(tool_use("t2", "mcp__loan__queue_message", deal_id="D-101", recipient="a@example.com",
                                        subject="s"), parent="t1"), 2.0)]
        self.make_run(RUN, events=events)
        self.assertEqual(ui_server.team_timeline(RUN)[1]["who"], "followup-writer")

    def test_consecutive_waits_collapse_into_one_item(self):
        events = [at(assistant(tool_use("w1", "mcp__loan__wait_for_decision", action_ids=[1])), 100.0),
                  at(tool_result("w1", "{}"), 140.0),
                  at(assistant(tool_use("w2", "mcp__loan__wait_for_decision", action_ids=[1, 2])), 141.0),
                  at(assistant(tool_use("w3", "mcp__loan__wait_for_decision", action_ids=[2])), 182.0),
                  at(assistant(tool_use("s1", "mcp__loan__send_message", action_id=1)), 190.0),
                  at(assistant(tool_use("w4", "mcp__loan__wait_for_decision", action_ids=[2])), 200.0)]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([i["kind"] for i in items], ["waiting", "sent", "waiting"])
        self.assertEqual(items[0]["ts"], 100.0)
        self.assertIn("#1", items[0]["text"])
        self.assertIn("#2", items[0]["text"])

    def test_decisions_come_from_the_database_and_are_sorted_by_time(self):
        self.seed()
        a1, a2 = self.queue(RUN), self.queue(RUN, "D-106", "sam.whitfield@example.com")
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.decide(conn, a1, "approve", "Approver")
            loan_crm.decide(conn, a2, "reject", "Approver", "Too pushy")
        finally:
            conn.close()
        now = time.time()
        events = [at(assistant(tool_use("q1", "mcp__loan__queue_message", deal_id="D-101", recipient="x", subject="s")), now - 120),
                  at({"type": "result", "subtype": "success", "total_cost_usd": 0.1, "num_turns": 1, "duration_ms": 1000,
                      "result": "ok"}, now + 60)]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([i["kind"] for i in items], ["queued", "decision", "decision", "result"])
        self.assertEqual([(i["who"], i["text"]) for i in items[1:3]],
                         [("Approver", f"Approved #{a1} (D-101)"), ("Approver", f"Rejected #{a2} (D-106): Too pushy")])
        mm, ss = items[1]["elapsed"].split(":")
        self.assertTrue(117 <= int(mm) * 60 + int(ss) <= 123)  # about two minutes after the first event

    def test_decisions_of_other_runs_are_not_shown(self):
        self.seed()
        other = self.queue("abcdef123499")
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.decide(conn, other, "approve", "Approver")
        finally:
            conn.close()
        self.make_run(RUN, events=[at(assistant(tool_use("t", "mcp__loan__list_deals")), 1.0)])
        self.assertEqual(ui_server.team_timeline(RUN), [])

    def test_old_events_without_a_timestamp_keep_file_order_and_have_no_elapsed(self):
        events = [assistant(tool_use("t1", "Agent", subagent_type="pipeline-checker", description="d", prompt="p")),
                  tool_result("t1", "back"),
                  {"type": "result", "subtype": "success", "total_cost_usd": 0.5, "num_turns": 2, "duration_ms": 2000}]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([i["kind"] for i in items], ["handoff", "return", "result"])
        self.assertEqual([i["elapsed"] for i in items], ["", "", ""])
        self.assertEqual([i["clock"] for i in items], ["", "", ""])

    def test_odd_model_input_does_not_break_the_timeline(self):
        events = [
            at(assistant(tool_use("w1", "mcp__loan__wait_for_decision", action_ids=5)), 1.0),
            at(assistant(tool_use("w2", "mcp__loan__wait_for_decision", action_ids=None)), 1.5),
            at(assistant(tool_use("w3", "mcp__loan__wait_for_decision", action_ids=[None, "a", 7, True])), 1.8),
            at(assistant(tool_use("t1", "Agent", description=5, prompt=["x", 1], subagent_type=None)), 2.0),
            at(assistant({"type": "tool_use", "id": ["unhashable"], "name": "Agent", "input": {"subagent_type": "x"}}), 3.0),
            at(assistant({"type": "tool_use", "id": "q", "name": "mcp__loan__queue_message", "input": ["not", "a", "dict"]}), 3.5),
            at({"type": "assistant", "message": {"content": ["text", None, 5]}, "parent_tool_use_id": ["bad"]}, 3.6),
            at({"type": "user", "message": "not a dict"}, 3.7),
            at({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ["bad"], "content": 5}]}}, 3.8),
            at({"type": "result", "total_cost_usd": "lots", "num_turns": "x", "duration_ms": "long", "subtype": ["e"]}, 4.0),
        ]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        kinds = [i["kind"] for i in items]
        self.assertEqual(kinds[0], "waiting")
        self.assertIn("#5", items[0]["text"])
        self.assertIn("#7", items[0]["text"])
        self.assertIn("handoff", kinds)
        self.assertIn("queued", kinds)  # a non-dict input is read as empty
        self.assertEqual(kinds[-1], "result")

    def test_junk_lines_and_a_missing_events_file_are_fine(self):
        self.make_run(RUN, events=["not json", "[1]", "", json.dumps(at(assistant(tool_use("t", "mcp__loan__list_deals")), 1.0))])
        self.assertEqual(ui_server.team_timeline(RUN), [])
        self.make_run(RUN2)
        self.assertEqual(ui_server.team_timeline(RUN2), [])

    def test_unknown_run(self):
        with self.assertRaises(KeyError):
            ui_server.team_timeline("0123456789ab")

    def test_crm_changes_escalations_call_tasks_and_briefings(self):
        events = [
            at(assistant(tool_use("p1", "mcp__loan__propose_change", deal_id="D-105", field="stage",
                                  new_value="conditional-approval", reason="Lender C emailed an approval")), 1.0),
            at(assistant(tool_use("a1", "mcp__loan__apply_change", action_id=5)), 2.0),
            at(assistant(tool_use("e1", "mcp__loan__escalate", deal_id="D-104", kind="failed-check",
                                  reason="Failed the check twice")), 3.0),
            at(assistant(tool_use("e2", "mcp__loan__escalate", deal_id="", kind="tool-error", reason="R" * 400)), 3.5),
            at(assistant(tool_use("c1", "mcp__loan__save_call_task", deal_id="D-106", reason="Asked for a call",
                                  talking_points="x", priority="high")), 4.0),
            at(assistant(tool_use("b1", "mcp__loan__save_briefing", title="Monday briefing", body="B" * 900)), 5.0)]
        self.make_run(RUN, events=events)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([(i["kind"], i["who"], i["to"], i["text"]) for i in items], [
            ("change proposed", "Operations Manager", "approval queue",
             "D-105 stage -> conditional-approval: Lender C emailed an approval"),
            ("change applied", "Operations Manager", "CRM", "Applied change #5"),
            ("escalated", "Operations Manager", "a person", "D-104 (failed-check): Failed the check twice"),
            ("escalated", "Operations Manager", "a person", "whole run (tool-error): " + "R" * 300),
            ("call task", "Operations Manager", "call list", "D-106 (high): Asked for a call"),
            ("briefing saved", "Operations Manager", "founder", "Monday briefing")])
        for item in items:
            self.assertEqual(set(item), {"ts", "clock", "elapsed", "kind", "who", "to", "text"})

    def test_a_change_decision_names_the_field_and_value(self):
        self.seed()
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            c1 = loan_crm.propose_change(conn, RUN, "D-105", "stage", "conditional-approval", "Lender C emailed", "hos")
            c2 = loan_crm.propose_change(conn, RUN, "D-103", "settlement_date", "2099-01-30", "Client asked", "hos")
            loan_crm.decide(conn, c1, "approve", "Approver")
            loan_crm.decide(conn, c2, "reject", "Approver", "Wrong date")
        self.make_run(RUN, events=[])
        texts = [i["text"] for i in ui_server.team_timeline(RUN) if i["kind"] == "decision"]
        self.assertEqual(texts, [f"Approved change #{c1} (D-105 stage -> conditional-approval)",
                                 f"Rejected change #{c2} (D-103 settlement_date -> 2099-01-30): Wrong date"])

    def test_task_returns_show_the_tokens_used(self):
        def back(tid, text, **usage):
            return at({**tool_result(tid, text), **usage}, 9.0)
        events = [at(assistant(tool_use(t, "Task", subagent_type="pipeline-checker", description="d", prompt="p")), 1.0)
                  for t in ("t1", "t2", "t3", "t4")]
        events += [back("t1", "Done", toolUseResult={"totalTokens": 12345}),
                   back("t2", "Also done", tool_use_result={"totalTokens": 99, "outputFile": "x"}),
                   back("t3", "No usage", toolUseResult={"outputFile": "x"}),
                   back("t4", "Odd usage", toolUseResult={"totalTokens": "lots"})]
        self.make_run(RUN, events=events)
        returns = [i for i in ui_server.team_timeline(RUN, detail=True) if i["kind"] == "return"]
        self.assertEqual([i["text"] for i in returns], ["Done (12345 tokens)", "Also done (99 tokens)", "No usage", "Odd usage"])
        self.assertEqual(returns[0]["full"], "Done")  # the trace export keeps the report as the bot wrote it


class TeamApiTest(TeamBase):
    def test_state_defaults_to_the_newest_team_run(self):
        self.seed()
        self.make_run(RUN, created="2026-12-13T01:00:00Z")
        self.make_run(RUN2, status="done", created="2026-12-13T02:00:00Z", cost_total=0.42)
        self.make_run(RUN3, kind=None, created="2026-12-13T03:00:00Z")  # a newer plan run is not a team run
        a1 = self.queue(RUN)
        a2 = self.queue(RUN2, "D-106", "sam.whitfield@example.com")
        a3 = self.queue(RUN2, "D-102", "priya.nandakumar@example.com")
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.decide(conn, a2, "approve", "Approver")
        finally:
            conn.close()
        state = ui_server.team_state()
        self.assertTrue(state["demo"])
        self.assertEqual(state["run"], {"id": RUN2, "status": "done", "cost": 0.42, "budget": 2.0})
        self.assertEqual([a["id"] for a in state["actions"]], [a3, a2, a1])  # this run's, plus pending ones of any run
        self.assertEqual(state["timeline"], ui_server.team_timeline(RUN2))
        self.assertEqual(state["job"], "sweep")  # runs from before jobs existed were sweeps
        self.assertEqual(state["rules"], self.expected_rules())
        for p in state["rules"]:
            self.assertTrue(os.path.isabs(p) and os.path.isfile(p), p)
        names = [os.path.basename(p) for p in state["rules"]]
        for name in ("pipeline-checker.md", "followup-writer.md", "compliance-checker.md", "briefing-writer.md",
                     "call-list-writer.md", "sweep-rules.md", "message-rules.md", "briefing-rules.md"):
            self.assertIn(name, names)
        self.assertEqual((names[0], names[-1]), ("SKILL.md", "guardrails.json"))

    def expected_rules(self, ws=None):
        ws = os.path.abspath(ws or os.path.join(cco.REPO, "team", "workspace"))
        listed = lambda *parts: sorted(os.path.join(ws, *parts[:-1], n) for n in os.listdir(os.path.join(ws, *parts[:-1]))
                                       if n.endswith(parts[-1]))
        return ([os.path.join(ws, ".claude", "skills", "head-of-staff", "SKILL.md")] + listed(".claude", "agents", ".md")
                + listed("rules", ".md") + [os.path.join(ws, "rules", "guardrails.json")])

    def test_rules_list_whatever_the_workspace_has_sorted(self):
        ws = os.path.join(self.root.name, "ws")
        for rel in (".claude/skills/head-of-staff/SKILL.md", ".claude/agents/zeta.md", ".claude/agents/alpha.md",
                    ".claude/agents/notes.txt", "rules/b-rules.md", "rules/a-rules.md", "rules/guardrails.json"):
            os.makedirs(os.path.dirname(os.path.join(ws, rel)), exist_ok=True)
            open(os.path.join(ws, rel), "w").close()
        self.config = {"team": {"workspace": ws}}
        rel = [os.path.relpath(p, ws).replace(os.sep, "/") for p in ui_server.team_state()["rules"]]
        self.assertEqual(rel, [".claude/skills/head-of-staff/SKILL.md", ".claude/agents/alpha.md", ".claude/agents/zeta.md",
                               "rules/a-rules.md", "rules/b-rules.md", "rules/guardrails.json"])
        os.remove(os.path.join(ws, "rules", "guardrails.json"))
        self.assertNotIn("rules/guardrails.json", [os.path.relpath(p, ws).replace(os.sep, "/")
                                                   for p in ui_server.team_state()["rules"]])
        self.config = {"team": {"workspace": os.path.join(self.root.name, "missing")}}
        self.assertEqual(ui_server.team_state()["rules"], [])

    def test_actions_carry_their_kind_and_the_change_fields(self):
        self.seed()
        self.make_run(RUN)
        aid = self.queue(RUN)
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            cid = loan_crm.propose_change(conn, RUN, "D-105", "stage", "conditional-approval", "Lender C emailed", "hos")
        actions = {a["id"]: a for a in ui_server.team_state()["actions"]}
        keys = ("kind", "purpose", "field", "old_value", "new_value", "applied_at")
        self.assertEqual({k: actions[aid][k] for k in keys[:2]}, {"kind": "message", "purpose": "service"})
        change = actions[cid]
        self.assertEqual({k: change[k] for k in keys if k != "purpose"},
                         {"kind": "change", "field": "stage", "old_value": "submitted",
                          "new_value": "conditional-approval", "applied_at": None})
        self.assertEqual(change["client"], "Grace Liu")

    def test_state_lists_open_escalations_call_tasks_and_the_latest_briefing(self):
        self.seed()
        self.make_run(RUN, team={"budget_usd": 2.0, "db": self.db, "job": "briefing"})
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            e1 = loan_crm.escalate(conn, RUN, "D-104", "compliance-checker", "failed-check", "Failed the check twice")
            e2 = loan_crm.escalate(conn, RUN, "", "head-of-staff", "tool-error", "The CRM tool failed twice")
            e3 = loan_crm.escalate(conn, RUN, "D-101", "head-of-staff", "other", "Resolved already")
            loan_crm.resolve_escalation(conn, e3, "Someone", "done")
            c1 = loan_crm.save_call_task(conn, RUN, "D-106", "Asked for a call", "Rates", "high")
            c2 = loan_crm.save_call_task(conn, RUN, "D-102", "Done already", "x")
            loan_crm.mark_call_done(conn, c2, "Someone")
            loan_crm.save_briefing(conn, RUN, "Old briefing", "old")
            b2 = loan_crm.save_briefing(conn, RUN, "Monday briefing", "Three settlements this week.")
        state = ui_server.team_state()
        self.assertEqual(state["job"], "briefing")
        self.assertEqual([(e["id"], e["client"]) for e in state["escalations"]], [(e2, ""), (e1, "Jordan Blake")])
        self.assertEqual([(c["id"], c["priority"]) for c in state["call_tasks"]], [(c1, "high")])
        self.assertEqual(state["call_tasks"][0]["client"], "Sam Whitfield")
        self.assertEqual((state["briefing"]["id"], state["briefing"]["title"]), (b2, "Monday briefing"))

    def test_resolve_an_escalation(self):
        self.seed()
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            eid = loan_crm.escalate(conn, RUN, "D-104", "compliance-checker", "failed-check", "Failed twice")
        for bad in ({"id": eid, "note": ""}, {"id": eid, "note": "x" * 501}, {"id": None, "note": "ok"},
                    {"id": True, "note": "ok"}, {"id": "x", "note": "ok"}):
            with self.assertRaises(ValueError, msg=bad):
                ui_server.team_resolve_escalation(bad)
        out = ui_server.team_resolve_escalation({"id": str(eid), "note": "  Called the client  "})
        self.assertEqual((out["status"], out["resolved_by"], out["resolution_note"]), ("resolved", "Test Approver",
                                                                                     "Called the client"))
        with self.assertRaisesRegex(ValueError, "already resolved"):
            ui_server.team_resolve_escalation({"id": eid, "note": "again"})
        with self.assertRaises(KeyError):
            ui_server.team_resolve_escalation({"id": 999, "note": "x"})
        self.assertEqual(ui_server.team_state()["escalations"], [])

    def test_mark_a_call_done(self):
        self.seed()
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            tid = loan_crm.save_call_task(conn, RUN, "D-106", "Asked for a call", "Rates")
        for bad in (None, True, "x", 1.5):
            with self.assertRaises(ValueError, msg=bad):
                ui_server.team_call_done({"id": bad})
        out = ui_server.team_call_done({"id": tid})
        self.assertEqual((out["status"], out["done_by"]), ("done", "Test Approver"))
        with self.assertRaisesRegex(ValueError, "already"):
            ui_server.team_call_done({"id": tid})
        with self.assertRaises(KeyError):
            ui_server.team_call_done({"id": 999})

    def test_resolve_and_done_without_demo_data_do_not_create_a_database(self):
        with self.assertRaises(KeyError):
            ui_server.team_resolve_escalation({"id": 1, "note": "x"})
        with self.assertRaises(KeyError):
            ui_server.team_call_done({"id": 1})
        self.assertFalse(os.path.exists(self.db))

    def test_state_for_a_chosen_run_hides_other_runs_decided_actions(self):
        self.seed()
        self.make_run(RUN, created="2026-12-13T01:00:00Z")
        self.make_run(RUN2, created="2026-12-13T02:00:00Z")
        a1 = self.queue(RUN)
        a2 = self.queue(RUN2, "D-106", "sam.whitfield@example.com")
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.decide(conn, a2, "reject", "Approver")
        finally:
            conn.close()
        state = ui_server.team_state(RUN)
        self.assertEqual(state["run"]["id"], RUN)
        self.assertEqual([a["id"] for a in state["actions"]], [a1])
        with self.assertRaises(KeyError):
            ui_server.team_state("0123456789ab")
        self.make_run(RUN3, kind=None)
        with self.assertRaises(KeyError):  # not a team run
            ui_server.team_state(RUN3)

    def test_actions_carry_the_clients_name(self):
        self.seed()
        self.make_run(RUN, created="2026-12-13T01:00:00Z")
        self.make_run(RUN2, created="2026-12-13T02:00:00Z")
        a1 = self.queue(RUN)  # pending, from another run
        a2 = self.queue(RUN2, "D-106", "sam.whitfield@example.com")
        a3 = self.queue(RUN2, "D-102", "priya.nandakumar@example.com")
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            loan_crm.decide(conn, a2, "approve", "Approver")
            conn.execute("DELETE FROM deals WHERE id = 'D-102'")
            conn.commit()
        clients = {a["id"]: a["client"] for a in ui_server.team_state()["actions"]}
        self.assertEqual(clients, {a1: "Alex Rivers", a2: "Sam Whitfield", a3: ""})

    def test_state_with_no_team_run(self):
        state = ui_server.team_state()
        self.assertEqual((state["demo"], state["run"], state["timeline"], state["actions"]), (True, None, [], []))
        self.assertEqual((state["job"], state["escalations"], state["call_tasks"], state["briefing"]), (None, [], [], None))
        self.assertEqual(len(state["rules"]), len(self.expected_rules()))
        self.assertFalse(os.path.exists(self.db))  # reading never creates the demo database

    def test_state_shows_a_dead_run_as_interrupted(self):
        self.make_run(RUN, status="executing")
        self.assertEqual(ui_server.team_state()["run"]["status"], "interrupted")
        ui_server.PROCS[RUN] = object()
        self.assertEqual(ui_server.team_state()["run"]["status"], "executing")

    def test_decide_approves_once_with_the_configured_name(self):
        self.seed()
        aid = self.queue(RUN)
        out = ui_server.team_decide({"id": aid, "decision": "approve", "note": "fine"})
        self.assertEqual((out["status"], out["decided_by"], out["decision_note"]), ("approved", "Test Approver", "fine"))
        with self.assertRaisesRegex(ValueError, "already"):
            ui_server.team_decide({"id": aid, "decision": "approve"})
        with self.assertRaisesRegex(ValueError, "already"):
            ui_server.team_decide({"id": aid, "decision": "reject"})

    def test_decide_note_is_capped_at_500_characters(self):
        self.seed()
        a1, a2 = self.queue(RUN), self.queue(RUN, "D-106", "sam.whitfield@example.com")
        with self.assertRaisesRegex(ValueError, "500"):
            ui_server.team_decide({"id": a1, "decision": "reject", "note": "x" * 501})
        self.assertEqual(ui_server.team_state()["actions"][-1]["status"], "pending")  # the refusal changed nothing
        out = ui_server.team_decide({"id": a1, "decision": "reject", "note": "x" * 500})
        self.assertEqual(len(out["decision_note"]), 500)
        out = ui_server.team_decide({"id": a2, "decision": "approve", "note": "  " + "y" * 500 + "  "})  # trimmed first
        self.assertEqual(len(out["decision_note"]), 500)

    def test_decide_without_demo_data_does_not_create_a_database(self):
        with self.assertRaisesRegex(KeyError, "no demo data yet"):
            ui_server.team_decide({"id": 1, "decision": "approve"})
        self.assertFalse(os.path.exists(self.db))

    def test_decide_rejects_and_validates(self):
        self.seed()
        aid = self.queue(RUN)
        with self.assertRaises(ValueError):
            ui_server.team_decide({"id": aid, "decision": "maybe"})
        for bad in (None, "x", True, 1.5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ui_server.team_decide({"id": bad, "decision": "approve"})
        with self.assertRaises(KeyError):
            ui_server.team_decide({"id": 999, "decision": "approve"})
        out = ui_server.team_decide({"id": str(aid), "decision": "reject", "note": "no"})
        self.assertEqual((out["status"], out["decided_by"]), ("rejected", "Test Approver"))

    def test_reseed_is_refused_while_a_team_run_is_running(self):
        self.seed()
        aid = self.queue(RUN)
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        with self.assertRaisesRegex(ValueError, "running"):
            ui_server.team_reseed({})
        conn = loan_crm.connect(self.db)
        try:
            self.assertEqual([a["id"] for a in loan_crm.list_actions(conn)], [aid])
        finally:
            conn.close()

    def test_reseed_resets_the_demo_data(self):
        self.seed()
        self.queue(RUN)
        self.make_run(RUN, status="done")
        self.make_run(RUN2, kind=None, status="executing")  # a plan run does not block it
        ui_server.PROCS[RUN2] = object()
        out = ui_server.team_reseed({})
        self.assertEqual(out["deals"], 8)
        conn = loan_crm.connect(self.db)
        try:
            self.assertEqual((len(loan_crm.list_deals(conn)), loan_crm.list_actions(conn)), (8, []))
        finally:
            conn.close()

    def test_reseed_creates_a_missing_database(self):
        self.assertEqual(ui_server.team_reseed({})["deals"], 8)
        self.assertTrue(os.path.exists(self.db))


class TeamHttpTest(TeamBase):
    """The routes through a real Handler on an ephemeral port (never 8765)."""

    def setUp(self):
        super().setUp()
        self.server = ui_server.Server(("127.0.0.1", 0), ui_server.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, token=True):
        # a request refused for its token is answered without reading its body, which can reset the connection on
        # Windows; send no body in that case
        data = json.dumps(body if body is not None else {}).encode() if method == "POST" and token else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if token:
            req.add_header("X-CCO-Token", ui_server.TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_get_team(self):
        self.seed()
        self.make_run(RUN, created="2026-12-13T01:00:00Z")
        aid = self.queue(RUN)
        code, out = self.call("GET", "/api/team")
        self.assertEqual(code, 200)
        self.assertEqual(out["run"]["id"], RUN)
        self.assertEqual([a["id"] for a in out["actions"]], [aid])
        self.assertEqual(self.call("GET", f"/api/team?run={RUN}")[0], 200)
        self.assertEqual(self.call("GET", "/api/team?run=0123456789ab")[0], 404)

    def test_decide_needs_the_token_and_maps_errors(self):
        self.seed()
        aid = self.queue(RUN)
        self.assertEqual(self.call("POST", "/api/team/decide", {"id": aid, "decision": "approve"}, token=False)[0], 403)
        self.assertEqual(self.call("GET", "/api/team")[1]["actions"][0]["status"], "pending")
        code, out = self.call("POST", "/api/team/decide", {"id": aid, "decision": "approve"})
        self.assertEqual((code, out["status"], out["decided_by"]), (200, "approved", "Test Approver"))
        code, out = self.call("POST", "/api/team/decide", {"id": aid, "decision": "approve"})
        self.assertEqual(code, 400)
        self.assertIn("already", out["error"])
        self.assertEqual(self.call("POST", "/api/team/decide", {"id": 999, "decision": "approve"})[0], 404)
        self.assertEqual(self.call("POST", "/api/team/decide", {"id": aid, "decision": "reject", "note": "x" * 501})[0], 400)

    def test_reseed_needs_the_token_and_refuses_a_running_run(self):
        self.seed()
        self.queue(RUN)
        self.assertEqual(self.call("POST", "/api/team/reseed", {}, token=False)[0], 403)
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        self.assertEqual(self.call("POST", "/api/team/reseed", {})[0], 400)
        ui_server.PROCS.clear()
        code, out = self.call("POST", "/api/team/reseed", {})
        self.assertEqual((code, out["deals"]), (200, 8))
        self.assertEqual(self.call("GET", "/api/team")[1]["actions"], [])

    def test_resolve_and_call_done_routes(self):
        self.seed()
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            eid = loan_crm.escalate(conn, RUN, "D-104", "compliance-checker", "failed-check", "Failed twice")
            tid = loan_crm.save_call_task(conn, RUN, "D-106", "Asked for a call", "Rates")
        for path, body in (("/api/team/escalations/resolve", {"id": eid, "note": "Called"}),
                           ("/api/team/calls/done", {"id": tid})):
            self.assertEqual(self.call("POST", path, body, token=False)[0], 403)
            code, out = self.call("POST", path, body)
            self.assertEqual((code, out["status"]), (200, "resolved" if "escalations" in path else "done"))
            self.assertEqual(self.call("POST", path, body)[0], 400)  # already closed
            self.assertEqual(self.call("POST", path, {**body, "id": 999})[0], 404)
            self.assertEqual(self.call("POST", path, {**body, "id": "x"})[0], 400)
        out = self.call("GET", "/api/team")[1]
        self.assertEqual((out["escalations"], out["call_tasks"]), ([], []))

    def quiet(self):
        """Patch the toasts and the run launch for the schedule routes."""
        for p in (patch.object(ui_server.notify, "toast"), patch.object(ui_server, "launch")):
            p.start()
            self.addCleanup(p.stop)

    def state_path(self):
        return os.path.join(os.path.dirname(self.db), "schedule_state.json")

    def test_get_team_has_schedules_alerts_and_spend(self):
        self.quiet()
        code, out = self.call("GET", "/api/team")
        self.assertEqual(code, 200)
        self.assertEqual([s["id"] for s in out["schedules"]], ["daily-briefing", "morning-sweep"])
        s = out["schedules"][1]
        self.assertEqual(set(s), {"id", "name", "job", "enabled", "days", "time", "tz", "next_due", "next_due_label",
                                  "last", "history"})
        self.assertEqual((s["name"], s["enabled"], s["job"], s["days"], s["time"], s["tz"], s["last"], s["history"]),
                         ("Morning pipeline sweep", False, "sweep", "mon-fri", "08:30", "Australia/Brisbane", None, []))
        self.assertIn(" 08:30 Brisbane", s["next_due_label"])
        self.assertEqual((out["alerts"], out["spend_today"], out["daily_budget"]), ([], 0, 5.0))
        self.assertFalse(os.path.exists(self.db))  # reading creates neither the database nor the state file
        self.assertFalse(os.path.exists(self.state_path()))

    def test_enable_and_disable_a_schedule(self):
        self.quiet()
        body = {"id": "morning-sweep", "enabled": True}
        self.assertEqual(self.call("POST", "/api/team/schedule", body, token=False)[0], 403)
        self.assertFalse(os.path.exists(self.state_path()))
        code, out = self.call("POST", "/api/team/schedule", body)
        self.assertEqual(code, 200)
        self.assertTrue(out["schedules"][1]["enabled"])
        s = self.call("GET", "/api/team")[1]["schedules"][1]
        self.assertTrue(s["enabled"])
        self.assertIn(" 08:30 Brisbane", s["next_due_label"])
        with open(self.state_path(), encoding="utf-8") as f:
            saved = json.load(f)["schedules"]["morning-sweep"]
        self.assertTrue(saved["enabled"])
        self.assertIsNotNone(saved["last_slot"])  # set to the latest past slot, so it is never fired
        for bad in ({"id": "morning-sweep", "enabled": "yes"}, {"enabled": True}):
            self.assertEqual(self.call("POST", "/api/team/schedule", bad)[0], 400)
        self.assertEqual(self.call("POST", "/api/team/schedule", {"id": "nope", "enabled": True})[0], 404)
        self.call("POST", "/api/team/schedule", {"id": "morning-sweep", "enabled": False})
        self.assertFalse(self.call("GET", "/api/team")[1]["schedules"][1]["enabled"])

    def test_fire_a_schedule_now(self):
        self.quiet()
        code, out = self.call("POST", "/api/team/schedule/fire", {"id": "daily-briefing"})
        self.assertEqual(code, 200)
        self.assertEqual({k: out["team"][k] for k in ("job", "trigger", "schedule_id")},
                         {"job": "briefing", "trigger": "manual", "schedule_id": "daily-briefing"})
        s = self.call("GET", "/api/team")[1]["schedules"][0]
        self.assertEqual((s["last"]["run_id"], s["last"]["trigger"], len(s["history"])), (out["id"], "manual", 1))
        ui_server.PROCS[out["id"]] = object()  # still running
        code, err = self.call("POST", "/api/team/schedule/fire", {"id": "morning-sweep"})
        self.assertEqual(code, 400)
        self.assertIn("already running", err["error"])
        self.assertEqual(self.call("POST", "/api/team/schedule/fire", {"id": "nope"})[0], 404)
        self.assertEqual(self.call("POST", "/api/team/schedule/fire", {"id": "nope"}, token=False)[0], 403)

    def test_ack_alerts(self):
        self.quiet()
        os.makedirs(os.path.dirname(self.state_path()), exist_ok=True)
        alerts = [{"id": i, "ts": "2026-12-14T00:00:0%dZ" % i, "level": "error", "text": f"alert {i}", "acked": i == 2}
                  for i in (1, 2, 3)]
        with open(self.state_path(), "w", encoding="utf-8") as f:
            json.dump({"schedules": {}, "alerts": alerts, "alerted_runs": []}, f)
        self.assertEqual([a["id"] for a in self.call("GET", "/api/team")[1]["alerts"]], [3, 1])  # unacked, newest first
        self.assertEqual(self.call("POST", "/api/team/alerts/ack", {"id": 1}, token=False)[0], 403)
        code, out = self.call("POST", "/api/team/alerts/ack", {"id": 1})
        self.assertEqual((code, [a["id"] for a in out["alerts"]]), (200, [3]))
        self.assertEqual(self.call("POST", "/api/team/alerts/ack", {"id": 999})[0], 404)
        for bad in ("x", True, None, 1.5):
            self.assertEqual(self.call("POST", "/api/team/alerts/ack", {"id": bad})[0], 400, bad)
        code, out = self.call("POST", "/api/team/alerts/ack", {"id": "all"})
        self.assertEqual((code, out["alerts"]), (200, []))
        self.assertEqual(self.call("GET", "/api/team")[1]["alerts"], [])


# ---------------------------------------------------------------- dev requests -> Jira tickets

JIRA_SITE = "https://example.atlassian.net"
JIRA_HOST = "example.atlassian.net"
JIRA_EMAIL = "owner@mailbox.test"  # not an example.com address: presentation mode must hide it
JIRA_TOKEN = "tok-SECRET-0123456789"
DEV_TITLE = "Add a valuation date to deals (rule 9)"
SHOWCASE = {"title": "Demo", "projects": [{"alias": "My app", "show_titles": True, "plans": ["my-app"]}],
            "never_show": ["Client Company Name"]}


def strings(obj):
    """Every str value and every dict key of a JSON value."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from strings(v)


class FakeDevJira:
    """Stands in for JiraClient: records calls; search finds the tickets it made by label; `errors` maps a method name to
    the exception it raises; `delay` slows create_issue down (for the concurrency test)."""

    def __init__(self):
        self.site = JIRA_SITE
        self.calls = []
        self.errors = {}
        self.issues = []
        self.delay = 0
        self.lag = False  # True: search doesn't see tickets yet (Jira's search catches up a little later)

    def search(self, jql, fields, max_total=50):
        self.calls.append(("search", jql, tuple(fields), max_total))
        if "search" in self.errors:
            raise self.errors["search"]
        m = re.search(r'labels = "([^"]+)"', jql)
        if self.lag:
            return []
        return [{"key": i["key"]} for i in self.issues if m and m.group(1) in i["labels"]][:max_total]

    def create_issue(self, project_key, summary, paragraphs, labels, issue_type="Task"):
        self.calls.append(("create_issue", project_key, summary, list(paragraphs), list(labels), issue_type))
        if self.delay:
            time.sleep(self.delay)
        if "create_issue" in self.errors:
            raise self.errors["create_issue"]
        key = f"{project_key}-{len(self.issues) + 1}"
        self.issues.append({"key": key, "labels": list(labels)})
        return {"key": key, "url": self.browse_url(key)}

    def browse_url(self, key):
        return JIRA_SITE + "/browse/" + key

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class DevTicketBase(TeamBase):
    def setUp(self):
        super().setUp()
        self.config = {"team": {"approver_name": "Test Approver"},
                       "tickets": {"site": JIRA_SITE, "email": JIRA_EMAIL, "project_key": "DEV", "label": "agent"}}
        self.jira = FakeDevJira()
        self.made = MagicMock(return_value=self.jira)
        for p in (patch.object(ui_server.jira_client, "JiraClient", self.made),
                  patch.dict(os.environ, {"CCO_JIRA_TOKEN": JIRA_TOKEN}),
                  patch.dict(ui_server.DEV_TICKETS_MADE, clear=True)):
            p.start()
            self.addCleanup(p.stop)
        self.seed()

    def raise_dev(self, run_id=RUN, title=DEV_TITLE, deal_ids="D-101 D-104"):
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            return loan_crm.raise_dev_request(conn, run_id, title, "Rule 9 needs a valuation date the CRM does not hold.",
                                              "Add a valuation_date field to deals.",
                                              "A deal shows its valuation date and the tests pass.",
                                              rule="rule 9", deal_ids=deal_ids)["id"]

    def row(self, aid):
        with contextlib.closing(loan_crm.connect(self.db)) as conn:
            return dict(conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone())

    def label(self, aid):
        row = self.row(aid)
        seed = f"{row['run_id']}:{aid}:{row['created_at']}"
        return f"cco-req-{hashlib.sha1(seed.encode()).hexdigest()[:8]}-{aid}"

    def assert_no_secrets(self, obj, url_ok=True):
        for s in strings(obj):
            self.assertNotIn(JIRA_TOKEN, s)
            self.assertNotIn(JIRA_EMAIL, s)
            if not (url_ok and s.startswith(JIRA_SITE + "/browse/")):
                self.assertNotIn(JIRA_HOST, s.lower(), s)


class DevTicketTest(DevTicketBase):
    def test_approving_a_dev_request_creates_the_ticket(self):
        aid = self.raise_dev()
        self.make_run(RUN, events=[])
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((out["id"], out["status"], out["ticket_key"], out["ticket_url"], out["ticket_error"]),
                         (aid, "sent", "DEV-1", JIRA_SITE + "/browse/DEV-1", ""))
        self.assertEqual(self.made.call_args.args, (JIRA_SITE, JIRA_EMAIL, JIRA_TOKEN))
        self.assertEqual(self.made.call_args.kwargs, {"api_base": None})
        (search,), (create,) = self.jira.named("search"), self.jira.named("create_issue")
        self.assertEqual(self.jira.calls.index(search), 0)  # looked up by its own label first
        self.assertTrue(search[1].startswith("project = DEV AND "), search[1])
        self.assertIn(f'labels = "{self.label(aid)}"', search[1])
        _, project, summary, paragraphs, labels, issue_type = create
        self.assertEqual((project, summary, issue_type), ("DEV", DEV_TITLE, "Task"))
        self.assertEqual(labels, ["agent", "bot-team", self.label(aid)])
        self.assertEqual(paragraphs, [
            f"Raised by the Bot team's Operations Manager (run {RUN[:8]}), approved by Test Approver on "
            f"{date.today().isoformat()}.",
            "Problem:\nRule 9 needs a valuation date the CRM does not hold.",
            "Suggested change:\nAdd a valuation_date field to deals.",
            "Acceptance:\nA deal shows its valuation date and the tests pass.",
            "Deals affected: D-101, D-104",
            "Demo data: fictional deals only."])
        self.assert_no_secrets(out)
        items = ui_server.team_timeline(RUN)
        self.assertEqual([i["kind"] for i in items], ["dev-request", "decision", "ticket-created"])
        raised, decided, created = items
        self.assertEqual((raised["who"], raised["to"]), ("Operations Manager", "approval queue"))
        self.assertIn(f"#{aid}", raised["text"])
        self.assertIn(DEV_TITLE, raised["text"])
        self.assertEqual(decided["text"], f"Approved dev request #{aid} ({DEV_TITLE})")
        self.assertIn("DEV-1", created["text"])
        self.assertIn(f"#{aid}", created["text"])
        for item in items:
            self.assertEqual(set(item), set(ui_server.TIMELINE_KEYS))
        self.assertEqual(ui_server.team_timeline(RUN, detail=True)[2]["action"], aid)

    def test_a_jira_error_keeps_the_approval_and_a_retry_creates_it(self):
        aid = self.raise_dev()
        self.make_run(RUN, events=[])
        self.jira.errors["create_issue"] = jira_client.JiraError(400, "issuetype is invalid")
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((out["status"], out["ticket_key"]), ("approved", None))
        self.assertIn("issuetype is invalid", out["ticket_error"])
        self.assertEqual(self.row(aid)["ticket_error"], out["ticket_error"])
        self.assertIn("ticket-failed", [i["kind"] for i in ui_server.team_timeline(RUN)])
        del self.jira.errors["create_issue"]
        out = ui_server.team_dev_ticket({"id": str(aid)})
        self.assertEqual((out["status"], out["ticket_key"], out["ticket_error"]), ("sent", "DEV-1", ""))
        self.assertEqual(len(self.jira.named("create_issue")), 2)  # the failed one and the retry
        self.assertEqual([i["kind"] for i in ui_server.team_timeline(RUN)][-2:], ["ticket-failed", "ticket-created"])

    def test_a_retry_on_a_sent_row_makes_no_jira_call(self):
        aid = self.raise_dev()
        ui_server.team_decide({"id": aid, "decision": "approve"})
        self.jira.calls.clear()
        self.made.reset_mock()
        out = ui_server.team_dev_ticket({"id": aid})
        self.assertEqual((out["status"], out["ticket_key"]), ("sent", "DEV-1"))
        self.assertEqual(self.jira.calls, [])
        self.made.assert_not_called()

    def test_two_concurrent_retries_make_one_ticket(self):
        aid = self.raise_dev()
        self.jira.errors["create_issue"] = jira_client.JiraError(None, "network: timed out")
        self.assertEqual(ui_server.team_decide({"id": aid, "decision": "approve"})["status"], "approved")
        del self.jira.errors["create_issue"]
        self.jira.calls.clear()
        self.jira.delay = 0.3
        results = []
        threads = [threading.Thread(target=lambda: results.append(ui_server.team_dev_ticket({"id": aid})))
                   for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(self.jira.named("create_issue")), 1)
        self.assertEqual([(r["status"], r["ticket_key"]) for r in results], [("sent", "DEV-1")] * 2)

    def test_a_ticket_found_by_its_label_is_recorded_instead_of_made_again(self):
        aid = self.raise_dev()
        self.jira.issues.append({"key": "DEV-7", "labels": ["agent", "bot-team", self.label(aid)]})
        self.jira.issues.append({"key": "DEV-8", "labels": ["agent", "bot-team", f"cco-req-00000000-{aid}"]})
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((out["status"], out["ticket_key"], out["ticket_url"]), ("sent", "DEV-7", JIRA_SITE + "/browse/DEV-7"))
        self.assertEqual(self.jira.named("create_issue"), [])

    def test_a_ticket_made_but_not_recorded_names_its_key_and_a_retry_records_it(self):
        aid = self.raise_dev()
        busy = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
        with patch.object(ui_server.loan_crm, "mark_ticket", busy), self.assertLogs("cco.ui", "ERROR") as logged:
            out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual(busy.call_count, 3)
        self.assertEqual(out["status"], "approved")
        self.assertIn("DEV-1", out["ticket_error"])
        self.assertTrue(any("DEV-1" in line for line in logged.output), logged.output)
        self.assertEqual(len(self.jira.named("create_issue")), 1)
        out = ui_server.team_dev_ticket({"id": aid})
        self.assertEqual((out["status"], out["ticket_key"]), ("sent", "DEV-1"))
        self.assertEqual(len(self.jira.named("create_issue")), 1)  # found by its label, not made twice

    def test_a_ticket_made_but_not_recorded_is_recorded_on_retry_even_before_search_sees_it(self):
        aid = self.raise_dev()
        self.jira.lag = True
        busy = MagicMock(side_effect=sqlite3.OperationalError("database is locked"))
        with patch.object(ui_server.loan_crm, "mark_ticket", busy), self.assertLogs("cco.ui", "ERROR"):
            out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((busy.call_count, out["status"]), (3, "approved"))
        self.assertIn("DEV-1", out["ticket_error"])
        self.assertEqual(ui_server.DEV_TICKETS_MADE, {self.label(aid): ("DEV-1", JIRA_SITE + "/browse/DEV-1")})
        searches = len(self.jira.named("search"))
        out = ui_server.team_dev_ticket({"id": aid})
        self.assertEqual((out["status"], out["ticket_key"], out["ticket_url"]),
                         ("sent", "DEV-1", JIRA_SITE + "/browse/DEV-1"))
        self.assertEqual(len(self.jira.named("create_issue")), 1)
        self.assertEqual(len(self.jira.named("search")), searches)  # taken from memory, before any Jira search
        self.assertEqual(ui_server.DEV_TICKETS_MADE, {})

    def test_labels_differ_for_the_same_id_and_run_raised_at_different_times(self):
        old = ui_server._dev_ticket_label({"id": 1, "run_id": "manual", "created_at": "2026-12-14T09:00:00"})
        new = ui_server._dev_ticket_label({"id": 1, "run_id": "manual", "created_at": "2026-12-15T09:00:00"})
        self.assertNotEqual(old, new)
        for label in (old, new):
            self.assertRegex(label, r"\Acco-req-[0-9a-f]{8}-1\Z")
        other_run = ui_server._dev_ticket_label({"id": 1, "run_id": "abcdef123456", "created_at": "2026-12-15T09:00:00"})
        self.assertNotEqual(new, other_run)

    def test_an_old_ticket_with_the_same_id_after_a_reset_is_not_taken(self):
        aid = self.raise_dev(run_id="manual")
        old = ui_server._dev_ticket_label({"id": aid, "run_id": "manual", "created_at": "2026-01-01T09:00:00"})
        self.jira.issues.append({"key": "DEV-1", "labels": ["agent", "bot-team", old]})
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((out["status"], out["ticket_key"]), ("sent", "DEV-2"))
        self.assertEqual(len(self.jira.named("create_issue")), 1)

    def test_a_busy_database_once_is_retried(self):
        aid = self.raise_dev()
        real = loan_crm.mark_ticket
        tries = []

        def flaky(*args):
            tries.append(args)
            if len(tries) == 1:
                raise sqlite3.OperationalError("database is locked")
            return real(*args)
        with patch.object(ui_server.loan_crm, "mark_ticket", flaky):
            out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((len(tries), out["status"], out["ticket_key"]), (2, "sent", "DEV-1"))

    def test_missing_jira_settings_are_named_and_nothing_is_called(self):
        aid = self.raise_dev()
        del self.config["tickets"]["email"]
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual((out["status"], out["ticket_error"]),
                         ("approved", "Jira isn't set up: add email in Tickets settings"))
        self.made.assert_not_called()
        self.assertEqual(self.jira.calls, [])
        self.config["tickets"].update(email=JIRA_EMAIL, project_key="")
        os.environ.pop("CCO_JIRA_TOKEN")
        out = ui_server.team_dev_ticket({"id": aid})
        self.assertEqual(out["ticket_error"], "Jira isn't set up: add token, project_key in Tickets settings")
        self.made.assert_not_called()
        self.assertEqual(self.jira.calls, [])

    def test_target_path_is_not_needed(self):
        aid = self.raise_dev()
        self.assertEqual(ui_server.tickets_config()["target_path"], "")
        self.assertEqual(ui_server.team_decide({"id": aid, "decision": "approve"})["status"], "sent")

    def test_reject_and_other_kinds_never_call_jira(self):
        aid = self.raise_dev()
        msg = self.queue(RUN)
        out = ui_server.team_decide({"id": aid, "decision": "reject", "note": "not now"})
        self.assertEqual((out["status"], out["ticket_key"]), ("rejected", None))
        out = ui_server.team_decide({"id": msg, "decision": "approve"})
        self.assertEqual(out["status"], "approved")
        self.made.assert_not_called()
        self.assertEqual(self.jira.calls, [])
        with self.assertRaisesRegex(ValueError, "not a dev request"):
            ui_server.team_dev_ticket({"id": msg})
        with self.assertRaisesRegex(ValueError, "rejected"):
            ui_server.team_dev_ticket({"id": aid})
        pending = self.raise_dev(title="Add a lender reference to deals")
        with self.assertRaisesRegex(ValueError, "approve"):
            ui_server.team_dev_ticket({"id": pending})
        with self.assertRaises(KeyError):
            ui_server.team_dev_ticket({"id": 999})
        for bad in (None, "x", True, 1.5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ui_server.team_dev_ticket({"id": bad})
        self.assertEqual(self.jira.calls, [])

    def test_a_rate_limit_is_a_readable_error(self):
        aid = self.raise_dev()
        self.jira.errors["create_issue"] = jira_client.RateLimited(30)
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual(out["status"], "approved")
        self.assertIn("rate limit", out["ticket_error"])
        self.assertIn("30", out["ticket_error"])

    def test_a_failed_lookup_creates_nothing(self):
        aid = self.raise_dev()
        self.jira.errors["search"] = jira_client.JiraError(401, "Unauthorized")
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual(out["status"], "approved")
        self.assertIn("Unauthorized", out["ticket_error"])
        self.assertEqual(self.jira.named("create_issue"), [])

    def test_an_unexpected_failure_still_keeps_the_approval(self):
        aid = self.raise_dev()
        self.jira.errors["search"] = RuntimeError("boom")
        with self.assertLogs("cco.ui", "ERROR"):
            out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual(out["status"], "approved")
        self.assertTrue(out["ticket_error"])
        self.assertNotIn("boom", out["ticket_error"])

    def test_errors_never_hold_the_token_email_or_site(self):
        aid = self.raise_dev()
        self.jira.errors["create_issue"] = jira_client.JiraError(
            403, f"{JIRA_EMAIL} on {JIRA_SITE}/x ({JIRA_HOST}) with {JIRA_TOKEN} or Other.Person@Corp.test may not")
        out = ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertIn("may not", out["ticket_error"])
        self.assertNotIn("Other.Person@Corp.test", out["ticket_error"])
        self.assert_no_secrets(out, url_ok=False)
        self.assert_no_secrets(self.row(aid), url_ok=False)
        self.make_run(RUN, events=[])
        self.assert_no_secrets(ui_server.team_timeline(RUN), url_ok=False)
        self.assert_no_secrets(ui_server.team_state(), url_ok=False)

    def test_the_tickets_label_and_bot_team_are_not_repeated(self):
        self.config["tickets"]["label"] = "bot-team"
        aid = self.raise_dev()
        ui_server.team_decide({"id": aid, "decision": "approve"})
        self.assertEqual(self.jira.named("create_issue")[0][4], ["bot-team", self.label(aid)])


class DevTeamStateTest(DevTicketBase):
    FIELDS = {"id", "status", "subject", "body", "purpose", "created_at", "decided_at", "ticket_key", "ticket_url",
              "ticket_error", "runner"}

    def write_tickets_state(self, **tickets):
        st = ticket_watch.default_state()
        for key, t in tickets.items():
            st["tickets"][key] = dict(ticket_watch._blank_ticket(key), **t)
        os.makedirs(cco.ORCH, exist_ok=True)
        ticket_watch.save_state(ui_server.tickets_state_path(), st)

    def test_dev_requests_and_the_runner_state(self):
        self.make_run(RUN, created="2026-12-13T01:00:00Z")
        first = self.raise_dev()
        second = self.raise_dev(title="Add a lender reference to deals", deal_ids="")
        ui_server.team_decide({"id": first, "decision": "approve"})
        self.make_run(RUN2, kind=None, status="done", cost_total=0.75)  # the ticket's run
        self.write_tickets_state(**{"DEV-1": {"state": "review", "branch": "cco/ticket-dev1", "cost": 0.5,
                                              "note": "", "run_ids": [RUN2]}})
        state = ui_server.team_state()
        rows = state["dev_requests"]
        self.assertEqual([r["id"] for r in rows], [second, first])  # newest first
        for r in rows:
            self.assertEqual(set(r), self.FIELDS)
        self.assertEqual((rows[0]["status"], rows[0]["runner"], rows[0]["purpose"]), ("pending", None, "rule 9"))
        sent = rows[1]
        self.assertEqual((sent["status"], sent["ticket_key"], sent["ticket_url"]),
                         ("sent", "DEV-1", JIRA_SITE + "/browse/DEV-1"))
        self.assertEqual(sent["runner"], {"state": "review", "branch": "cco/ticket-dev1", "cost": 0.75, "note": "",
                                          "run_status": "done"})
        self.assertEqual(state["dev_team"], {"jira_ready": True, "watcher_on": False, "project_key": "DEV",
                                             "label": "agent", "target": ""})
        self.assertIn(first, [a["id"] for a in state["actions"]])  # still listed with the run's actions

    def test_a_ticket_the_watcher_has_not_picked_has_no_runner(self):
        aid = self.raise_dev()
        ui_server.team_decide({"id": aid, "decision": "approve"})
        self.write_tickets_state(**{"DEV-9": {"state": "working", "run_ids": []}})
        (row,) = ui_server.team_state()["dev_requests"]
        self.assertEqual((row["ticket_key"], row["runner"]), ("DEV-1", None))

    def test_at_most_five_are_shown(self):
        ids = [self.raise_dev(run_id=run, title=f"Add a new field number {n} to deals")
               for n, run in enumerate([RUN] * 3 + [RUN2] * 3)]
        self.assertEqual([r["id"] for r in ui_server.team_state()["dev_requests"]], ids[::-1][:5])

    def test_dev_team_settings(self):
        target = os.path.join(self.root.name, "loan-crm-demo")
        os.makedirs(target)
        self.config["tickets"].update(enabled=True, target_path=target)
        self.assertEqual(ui_server.team_state()["dev_team"], {"jira_ready": True, "watcher_on": True,
                                                              "project_key": "DEV", "label": "agent",
                                                              "target": "loan-crm-demo"})
        del self.config["tickets"]["email"]
        self.assertFalse(ui_server.team_state()["dev_team"]["jira_ready"])
        self.config["tickets"]["email"] = JIRA_EMAIL
        os.environ.pop("CCO_JIRA_TOKEN")
        self.assertFalse(ui_server.team_state()["dev_team"]["jira_ready"])

    def test_no_dev_requests_and_no_database(self):
        os.remove(self.db)
        state = ui_server.team_state()
        self.assertEqual(state["dev_requests"], [])
        self.assertEqual(state["dev_team"]["project_key"], "DEV")
        self.assertFalse(os.path.exists(self.db))

    def test_presentation_mode_blanks_the_url_and_the_target(self):
        target = os.path.join(self.root.name, "loan-crm-demo")
        os.makedirs(target)
        self.config["tickets"]["target_path"] = target
        self.make_run(RUN)
        aid = self.raise_dev()
        ui_server.team_decide({"id": aid, "decision": "approve"})
        self.write_tickets_state(**{"DEV-1": {"state": "blocked", "note": f"see {JIRA_SITE}/browse/DEV-1",
                                              "run_ids": []}})
        self.config["presentation"] = True
        state = ui_server.team_state()
        (row,) = state["dev_requests"]
        self.assertEqual((row["ticket_key"], row["ticket_url"], state["dev_team"]["target"]), ("DEV-1", "", ""))
        self.assertEqual(row["runner"]["state"], "blocked")
        self.assertEqual([a["ticket_url"] for a in state["actions"] if a["id"] == aid], [""])
        self.assert_no_secrets(state, url_ok=False)
        self.assertEqual(ui_server.team_dev_ticket({"id": aid})["ticket_url"], "")


class DevTicketHttpTest(DevTicketBase):
    def setUp(self):
        super().setUp()
        self.server = ui_server.Server(("127.0.0.1", 0), ui_server.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    call = TeamHttpTest.call

    def test_the_retry_route(self):
        aid = self.raise_dev()
        self.assertEqual(self.call("POST", "/api/team/dev-ticket", {"id": aid}, token=False)[0], 403)
        code, out = self.call("POST", "/api/team/dev-ticket", {"id": aid})
        self.assertEqual(code, 400)
        self.assertIn("approve", out["error"])
        self.jira.errors["create_issue"] = jira_client.JiraError(400, "issuetype is invalid")
        code, out = self.call("POST", "/api/team/decide", {"id": aid, "decision": "approve"})
        self.assertEqual((code, out["status"]), (200, "approved"))
        self.assertIn("issuetype is invalid", out["ticket_error"])
        del self.jira.errors["create_issue"]
        code, out = self.call("POST", "/api/team/dev-ticket", {"id": aid})
        self.assertEqual((code, out["status"], out["ticket_key"]), (200, "sent", "DEV-1"))
        self.assertEqual(self.call("POST", "/api/team/dev-ticket", {"id": 999})[0], 404)
        self.assertEqual(self.call("POST", "/api/team/dev-ticket", {"id": "x"})[0], 400)
        code, out = self.call("GET", "/api/team")
        self.assertEqual((code, out["dev_requests"][0]["ticket_key"]), (200, "DEV-1"))

    def test_presentation_mode_allows_the_route_and_hides_the_site(self):
        os.makedirs(cco.ORCH, exist_ok=True)
        with open(os.path.join(cco.ORCH, "showcase.json"), "w", encoding="utf-8") as f:
            json.dump(SHOWCASE, f)
        self.make_run(RUN)
        aid = self.raise_dev()
        self.jira.errors["create_issue"] = jira_client.JiraError(400, "issuetype is invalid")
        ui_server.team_decide({"id": aid, "decision": "approve"})
        del self.jira.errors["create_issue"]
        self.config["presentation"] = True
        code, out = self.call("POST", "/api/team/dev-ticket", {"id": aid})
        self.assertEqual((code, out["status"], out["ticket_key"], out["ticket_url"]), (200, "sent", "DEV-1", ""))
        code, out = self.call("GET", "/api/team")
        self.assertEqual(code, 200, out)
        self.assertEqual((out["dev_requests"][0]["ticket_url"], out["dev_team"]["target"]), ("", ""))
        self.assert_no_secrets(out, url_ok=False)


if __name__ == "__main__":
    unittest.main()
