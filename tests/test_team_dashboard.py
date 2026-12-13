"""S4: the team run kind in ui_server (build_cmd, start_run, pump timestamps, timeline, /api/team*). Nothing here starts claude."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import date
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import ui_server  # noqa: E402
from team import loan_crm  # noqa: E402

SID = "8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"
RUN = "abcdef123456"
RUN2 = "abcdef123457"
RUN3 = "abcdef123458"
ALLOWED = ["mcp__loan__list_deals", "mcp__loan__get_deal", "mcp__loan__add_note", "mcp__loan__queue_message",
           "mcp__loan__wait_for_decision", "mcp__loan__send_message", "mcp__loan__list_actions", "mcp__loan__get_rules",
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
            return loan_crm.queue_message(conn, run_id, deal, "email", email, "Documents needed", "Hi, please send the payslips.",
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
                         "You are the Head of Staff for a demo loan pipeline. Use the head-of-staff skill in this workspace "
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
        self.assertEqual(meta["team"], {"budget_usd": 2.0, "db": self.db, "head_model": "sonnet"})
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
        self.assertEqual((handoff["who"], handoff["to"]), ("Head of Staff", "pipeline-checker"))
        self.assertEqual(handoff["text"], "Check the pipeline: " + "P" * 300)
        self.assertEqual((back["who"], back["to"], back["text"]), ("pipeline-checker", "Head of Staff", "R" * 300))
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
                         [("handoff", "Head of Staff", "followup-writer", "Write it"),
                          ("return", "followup-writer", "Head of Staff", "Drafted")])

    def test_elapsed_counts_from_the_first_event_even_if_it_is_not_an_item(self):
        events = [at({"type": "system", "subtype": "init", "model": "sonnet"}, 2000.0),
                  at(assistant(tool_use("t1", "mcp__loan__send_message", action_id=3)), 2005.0)]
        self.make_run(RUN, events=events)
        (item,) = ui_server.team_timeline(RUN)
        self.assertEqual((item["kind"], item["elapsed"], item["who"]), ("sent", "00:05", "Head of Staff"))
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
        self.assertEqual(len(state["rules"]), 6)
        for p in state["rules"]:
            self.assertTrue(os.path.isabs(p) and os.path.isfile(p), p)
        self.assertEqual([os.path.basename(p) for p in state["rules"]],
                         ["SKILL.md", "pipeline-checker.md", "followup-writer.md", "compliance-checker.md", "sweep-rules.md",
                          "message-rules.md"])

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
        self.assertEqual(len(state["rules"]), 6)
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


if __name__ == "__main__":
    unittest.main()
