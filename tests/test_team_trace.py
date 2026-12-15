"""S9: team/trace.py and `python cco.py team trace`: a readable trace and sanitized events for one bot team run."""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import closing
from datetime import date, datetime
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import ui_server  # noqa: E402
from team import loan_crm, trace  # noqa: E402

RUN = "abcdef123456"
HOME = "Z:\\Profiles\\Tester1"  # a made-up home folder: the tests do not depend on who runs them
HOME_SLASHES, HOME_DOUBLED = HOME.replace("\\", "/"), HOME.replace("\\", "\\\\")
REPO_FAKE = HOME + "\\work\\orch"  # a made-up checkout of this repo, inside the made-up home
LOAN = ["mcp__loan__" + t for t in ui_server.TEAM_TOOLS]
BRIEF = "BRIEF-" + "b" * 494  # 500 chars: longer than the timeline's 300-character excerpt
RETURN = "NEEDS ACTION\n" + "r" * 700
SYNC_RETURN = "DRAFTS\n" + "d" * 450
GLOBAL_NAMES = ["globalagent-alpha", "globalskill-beta", "plugin-gamma", "coder", "scout"]
FINAL = "Morning sweep report\n- Deals checked: 8\n- Queued: 2"
T0 = 1_800_000_000.0


def at(o, ts):
    return {**o, "_ts": T0 + ts}


def assistant(*content, parent=None, **extra):
    o = {"type": "assistant", "message": {"role": "assistant", "model": "claude-x", "id": "msg_1", "content": list(content),
                                          "usage": {"input_tokens": 3}}, "parent_tool_use_id": parent, "session_id": "sess-1",
         "uuid": "uuid-1", **extra}
    return o


def tool_use(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp, "caller": {"type": "direct"}}


def tool_result(tid, text, parent=None):
    return {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                                    "content": [{"type": "text", "text": text}]}]},
            "parent_tool_use_id": parent, "session_id": "sess-1", "tool_use_result": {"outputFile": HOME + "\\x"}}


def events_fixture():
    return [
        at({"type": "system", "subtype": "init", "cwd": HOME + "\\repo\\team\\workspace", "session_id": "sess-1",
            "tools": ["Task", "Skill"] + LOAN, "mcp_servers": [{"name": "loan", "status": "connected", "source": "dynamic"}],
            "model": "claude-sonnet-5-5", "permissionMode": "default", "slash_commands": GLOBAL_NAMES,
            "agents": GLOBAL_NAMES, "skills": GLOBAL_NAMES, "plugins": [{"name": "plugin-gamma", "path": "builtin"}],
            "apiKeySource": "none", "memory_paths": {"auto": HOME + "\\.claude\\projects\\p\\memory"}, "uuid": "u1"}, 0.0),
        at({"type": "rate_limit_event", "rate_limit_info": {"utilization": 0.39}, "session_id": "sess-1"}, 0.1),
        at(assistant({"type": "thinking", "thinking": "secret thoughts", "signature": "sig"},
                     {"type": "text", "text": "Starting in " + HOME + "\\repo and " + HOME_SLASHES + "/repo and " + HOME_DOUBLED + "\\\\x."},
                     tool_use("toolu_s", "Skill", skill="head-of-staff"), wire_tool_inputs={"toolu_s": {}}), 1.0),
        at({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "Base directory for this skill: "
                                                                    + REPO_FAKE + "\\team\\workspace\\.claude\\skills\\head-of-staff"}]},
            "isSynthetic": True}, 1.2),
        at(assistant(tool_use("toolu_a1", "Agent", subagent_type="pipeline-checker", description="Run the sweep | now",
                              prompt=BRIEF)), 2.0),
        at(tool_result("toolu_a1", "Async agent launched successfully. (internal)"), 2.5),
        at(tool_result("toolu_r", "{\"rules\": 1}", parent="toolu_a1"), 3.0),
        at({"type": "system", "subtype": "task_started", "tool_use_id": "toolu_a1", "subagent_type": "pipeline-checker",
            "task_id": "t1", "prompt": BRIEF, "output_file": HOME + "\\AppData\\y"}, 3.1),
        at({"type": "system", "subtype": "task_notification", "tool_use_id": "toolu_a1", "status": "completed",
            "summary": "<tools-used-before-summary>x</tools-used-before-summary>\n" + RETURN, "output_file": HOME + "\\AppData\\z"}, 9.0),
        at(assistant(tool_use("toolu_b1", "Task", subagent_type="followup-writer", description="Draft", prompt="Draft ```code``` now")), 10.0),
        at(tool_result("toolu_b1", SYNC_RETURN + "\n```\nfenced\n```"), 20.0),
        at(assistant(tool_use("toolu_q1", "mcp__loan__queue_message", deal_id="D-101", channel="email",
                              recipient="alex.rivers@example.com", subject="Documents needed", body="Hi Alex")), 21.0),
        at(assistant(tool_use("toolu_q2", "mcp__loan__queue_message", deal_id="D-106", channel="email",
                              recipient="sam.whitfield@example.com", subject="Photo ID", body="Hi Sam")), 22.0),
        at(assistant(tool_use("toolu_w1", "mcp__loan__wait_for_decision", action_ids=[1, 2])), 23.0),
        at(assistant(tool_use("toolu_s1", "mcp__loan__send_message", action_id=1)), 40.0),
        at({"type": "result", "subtype": "success", "total_cost_usd": 0.1, "num_turns": 9, "duration_ms": 12000, "result": "part",
            "session_id": "sess-1", "usage": {"input_tokens": 5}, "modelUsage": {"m": 1}}, 41.0),
        at({"type": "result", "subtype": "success", "total_cost_usd": 0.1718, "num_turns": 10, "duration_ms": 18000,
            "result": FINAL + " mail bob@mail.test and ann@example.com", "session_id": "sess-1"}, 42.0),
    ]


class TraceBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        r = self.root.name
        self.runs, self.db, self.ws = os.path.join(r, "runs"), os.path.join(r, "loan_demo.db"), os.path.join(r, "ws")
        self.out = os.path.join(r, "out")
        os.makedirs(self.runs)
        for name, model in (("pipeline-checker", "sonnet"), ("followup-writer", "opus"), ("compliance-checker", "haiku")):
            os.makedirs(os.path.join(self.ws, ".claude", "agents"), exist_ok=True)
            with open(os.path.join(self.ws, ".claude", "agents", name + ".md"), "w", encoding="utf-8") as f:
                f.write(f"---\nname: {name}\ndescription: demo\nmodel: {model}\ntools: mcp__loan__get_deal\n---\nBody\n")
        for p in (patch.object(ui_server, "RUNS", self.runs), patch.object(cco, "ORCH", os.path.join(r, "orch")),
                  patch.object(cco, "installed_config", lambda: {}), patch.dict(os.environ, {"CCO_TEAM_DB": self.db})):
            p.start()
            self.addCleanup(p.stop)
        self.queue_and_decide()
        self.make_run(RUN, events_fixture())

    def queue_and_decide(self, approver="smoke test"):
        with closing(loan_crm.connect(self.db)) as conn:
            loan_crm.seed(conn, date.today())
            a = loan_crm.queue_message(conn, RUN, "D-101", "email", "alex.rivers@example.com", "Documents needed", "Hi Alex,\nplease send the payslips.\nDemo Broker",
                                       "followup-writer", "compliance-checker", "ok")
            b = loan_crm.queue_message(conn, RUN, "D-106", "email", "sam.whitfield@example.com", "Photo ID", "Hi Sam\nDemo Broker",
                                       "followup-writer", "compliance-checker", "ok")
            loan_crm.decide(conn, a, "approve", approver)
            loan_crm.decide(conn, b, "reject", approver, "Client asked for a call instead")
            loan_crm.send_message(conn, a)
            for aid, secs in ((a, 30.0), (b, 32.0)):
                conn.execute("UPDATE actions SET decided_at = ? WHERE id = ?",
                             (datetime.fromtimestamp(T0 + secs).isoformat(timespec="seconds"), aid))
            conn.commit()

    def make_run(self, run_id, events, runs=None, **extra):
        folder = os.path.join(runs or self.runs, run_id)
        os.makedirs(folder, exist_ok=True)
        meta = {"id": run_id, "project_path": self.ws, "task": "Run the morning pipeline sweep.", "status": "done",
                "created": "2026-12-13T15:08:14Z", "finished": "2026-12-13T15:09:08Z", "kind": "team", "session_id": "sess-1",
                "binary": HOME + "\\bin\\claude.exe", "pid": 4242, "cost_total": 0.1718, "result": {"text": FINAL + "\n- Contact ann@example.com"},
                "team": {"budget_usd": 2.0, "db": self.db, "head_model": "sonnet"}, **extra}
        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        with open(os.path.join(folder, "events.jsonl"), "w", encoding="utf-8") as f:
            for o in events:
                f.write(json.dumps(o) + "\n")
            f.write("this line is not json\n")
        return folder

    def export(self, run=RUN, **kw):
        return trace.export(run, self.out, home=HOME, repo=REPO_FAKE, **kw)

    def text(self, name="trace.md"):
        with open(os.path.join(self.out, name), encoding="utf-8") as f:
            return f.read()

    def sanitized(self):
        with open(os.path.join(self.out, "events.sanitized.jsonl"), encoding="utf-8") as f:
            return [json.loads(line) for line in f]


class TimelineDetailTest(TraceBase):
    def test_default_items_are_unchanged(self):
        for item in ui_server.team_timeline(RUN):
            self.assertEqual(set(item), {"ts", "clock", "elapsed", "kind", "who", "to", "text"})

    def test_detail_adds_the_whole_brief_return_and_ids(self):
        items = ui_server.team_timeline(RUN, detail=True)
        handoffs = [i for i in items if i["kind"] == "handoff"]
        returns = [i for i in items if i["kind"] == "return"]
        self.assertEqual([h["call"] for h in handoffs], ["toolu_a1", "toolu_b1"])
        self.assertEqual(handoffs[0]["full"], BRIEF)
        self.assertEqual(handoffs[0]["desc"], "Run the sweep | now")
        self.assertEqual({r["call"]: r["full"] for r in returns}["toolu_a1"], RETURN)  # the wrapper tag is gone, the text is whole
        self.assertTrue({r["call"]: r["full"] for r in returns}["toolu_b1"].startswith("DRAFTS"))
        self.assertEqual(sorted(i["action"] for i in items if i["kind"] == "decision"), [1, 2])
        self.assertEqual([i["text"] for i in items], [i["text"] for i in ui_server.team_timeline(RUN)])  # same rows either way

    def test_db_argument_overrides_the_run_database(self):
        other = os.path.join(self.root.name, "other.db")
        with closing(loan_crm.connect(other)) as conn:
            loan_crm.seed(conn, date.today())  # a database with no messages
        decisions = lambda **kw: [i for i in ui_server.team_timeline(RUN, **kw) if i["kind"] == "decision"]  # noqa: E731
        self.assertEqual(len(decisions()), 2)  # the run's own database
        self.assertEqual(len(decisions(db=other)), 0)
        self.assertEqual(len(decisions(db=self.db)), 2)


class ExportFilesTest(TraceBase):
    def test_writes_both_files(self):
        got = self.export()
        self.assertEqual(os.path.basename(got["trace"]), "trace.md")
        self.assertEqual(os.path.basename(got["events"]), "events.sanitized.jsonl")
        self.assertTrue(os.path.getsize(got["trace"]) > 0 and os.path.getsize(got["events"]) > 0)

    def test_default_folder_is_trace_and_the_run_id_in_the_working_folder(self):
        with tempfile.TemporaryDirectory() as cwd, contextlib.chdir(cwd):
            got = trace.export(RUN, home=HOME)
            self.assertEqual(os.path.realpath(os.path.dirname(got["trace"])), os.path.realpath(os.path.join(cwd, "trace-" + RUN)))

    def test_header_says_what_this_run_is(self):
        self.export()
        head = self.text().split("## Tools the session had")[0]
        self.assertIn(RUN, head)
        self.assertIn("fictional", head)
        self.assertIn("smoke test", head)
        self.assertIn("automated", head)
        self.assertIn("not a person", head)
        self.assertIn("$2.00", head)  # budget
        self.assertIn("$0.17", head)  # cost
        self.assertIn("19", head)  # turns: 9 + 10 across the two result events
        self.assertIn("54 s", head)  # created to finished
        self.assertIn("30 s", head)  # model time: 12 s + 18 s
        self.assertIn("2026-12-13 15:08:14 UTC", head)
        self.assertIn("claude-sonnet-5-5", head)
        for line in ("pipeline-checker: sonnet", "followup-writer: opus", "compliance-checker: haiku"):
            self.assertIn(line, head)  # each bot's model comes from its agent file

    def test_header_counts_match_the_timeline_result_row(self):
        self.export()
        text = self.text()
        self.assertIn("$0.17 of $2.00 budget, 19 turns, 30 s", text)

    def test_a_person_as_approver_is_not_called_automated(self):
        with closing(loan_crm.connect(self.db)) as conn:
            conn.execute("UPDATE actions SET decided_by = 'Dana'")
            conn.commit()
        self.export()
        head = self.text().split("## Tools the session had")[0]
        self.assertIn("Dana", head)
        self.assertNotIn("smoke test", head)
        self.assertNotIn("automated", head)
        self.assertIn("fictional", head)

    def test_tools_section_lists_names_only(self):
        self.export()
        section = self.text().split("## Tools the session had")[1].split("## Timeline")[0]
        for name in ["Task", "Skill", "loan"] + LOAN:
            self.assertIn(name, section)
        self.assertNotIn("dynamic", section)
        self.assertNotIn("connected", section)

    def test_timeline_comes_from_ui_server_team_timeline(self):
        with patch.object(ui_server, "team_timeline", wraps=ui_server.team_timeline) as spy:
            self.export()
        self.assertTrue(spy.called)
        text = self.text()
        table = text.split("## Timeline")[1].split("## Briefs and returns")[0]
        rows = [line for line in table.splitlines() if line.startswith("| ") and not line.startswith("| Elapsed")]
        items = ui_server.team_timeline(RUN)
        self.assertEqual(len(rows), len(items))
        self.assertEqual({k: sum(1 for i in items if i["kind"] == k) for k in ("handoff", "return", "queued", "decision", "sent", "result")},
                         {"handoff": 2, "return": 2, "queued": 2, "decision": 2, "sent": 1, "result": 1})
        self.assertTrue(rows[0].startswith("| 00:02 |"), rows[0])  # the first item is two seconds after the first event
        self.assertIn("Operations Manager -> pipeline-checker", table)
        self.assertIn("Run the sweep \\| now", table)  # a pipe inside a cell is escaped
        for row in rows:
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 5, row)  # four cells

    def test_briefs_and_returns_are_whole(self):
        self.export()
        section = self.text().split("## Briefs and returns")[1].split("## Approvals")[0]
        self.assertIn(BRIEF, section)  # 500 chars, the timeline only shows 300
        self.assertIn("r" * 700, section)  # async return, from the task notification
        self.assertIn("d" * 450, section)  # sync return
        self.assertNotIn("tools-used-before-summary", section)
        self.assertIn("````", section)  # the brief and one return hold ``` so their fence is longer
        self.assertLess(section.index("Brief"), section.index("Return"))

    def test_approvals_and_outbox(self):
        self.export()
        section = self.text().split("## Approvals")[1].split("## Final report")[0]
        self.assertIn("smoke test", section)
        self.assertIn("Client asked for a call instead", section)
        self.assertIn("1-D-101.txt", section)
        self.assertNotIn("2-D-106.txt", section)  # the rejected one was never sent
        self.assertIn("please send the payslips", section)  # the draft as queued
        self.assertIn("| rejected | smoke test | 00:32 |", section)  # who and when (elapsed from the first event)
        self.assertIn("| approved | smoke test | 00:30 |", section)

    def test_final_report_is_in_the_trace(self):
        self.export()
        section = self.text().split("## Final report")[1]
        self.assertIn("Deals checked: 8", section)
        self.assertIn("Contact <email removed>", section)  # ann@example.com is nobody's contact on file, so it is removed

    def test_counts(self):
        got = self.export()
        self.assertEqual(got["run_id"], RUN)
        self.assertEqual(len(self.sanitized()), got["counts"]["events"])
        self.assertEqual(got["counts"]["handoff"], 2)


class SanitizedEventsTest(TraceBase):
    ALLOWED = {"type", "subtype", "_ts", "message", "parent_tool_use_id", "total_cost_usd", "num_turns", "duration_ms", "result",
               "tool_use_id", "subagent_type", "status", "summary", "model", "tools", "mcp_servers", "permissionMode"}
    GONE = ["cwd", "session_id", "slash_commands", "agents", "skills", "plugins", "memory_paths", "apiKeySource", "uuid",
            "usage", "modelUsage", "wire_tool_inputs", "tool_use_result", "output_file", "rate_limit_info", "task_id", "caller", "signature"]

    def test_only_safe_fields_are_kept(self):
        self.export()
        events = self.sanitized()
        self.assertEqual(len(events), len(events_fixture()))  # the unparseable line is skipped, every real event stays
        for o in events:
            self.assertLessEqual(set(o), self.ALLOWED, o)
            self.assertIn("_ts", o)
        blob = json.dumps(events)
        for key in self.GONE:
            self.assertNotIn(f'"{key}"', blob)
        self.assertNotIn("secret thoughts", blob)  # thinking blocks are dropped

    def test_init_event_is_reduced(self):
        self.export()
        init = self.sanitized()[0]
        self.assertEqual(init, {"type": "system", "subtype": "init", "_ts": T0, "model": "claude-sonnet-5-5", "permissionMode": "default",
                                "tools": ["Task", "Skill"] + LOAN, "mcp_servers": [{"name": "loan", "status": "connected"}]})

    def test_rate_limit_event_keeps_nothing_but_its_type(self):
        self.export()
        self.assertEqual(self.sanitized()[1], {"type": "rate_limit_event", "_ts": T0 + 0.1})

    def test_message_content_is_kept_in_full(self):
        self.export()
        events = self.sanitized()
        uses = [b for o in events if o["type"] == "assistant" for b in o["message"]["content"] if b["type"] == "tool_use"]
        self.assertEqual([u["name"] for u in uses][:2], ["Skill", "Agent"])
        agent = next(u for u in uses if u["name"] == "Agent")
        self.assertEqual(agent["input"]["prompt"], BRIEF)
        self.assertEqual(set(agent), {"type", "id", "name", "input"})
        results = [b for o in events if o["type"] == "user" for b in o["message"]["content"] if b.get("type") == "tool_result"]
        self.assertEqual(results[-1]["content"], [{"type": "text", "text": SYNC_RETURN + "\n```\nfenced\n```"}])
        last = events[-1]
        self.assertEqual((last["total_cost_usd"], last["num_turns"], last["duration_ms"]), (0.1718, 10, 18000))
        note = next(o for o in events if o.get("subtype") == "task_notification")
        self.assertEqual((note["tool_use_id"], note["status"]), ("toolu_a1", "completed"))
        self.assertTrue(note["summary"].endswith("r" * 700))

    def test_the_home_folder_becomes_a_tilde_in_every_spelling(self):
        self.export()
        blob = json.dumps(self.sanitized()) + self.text()
        self.assertNotIn("Tester1", blob)
        self.assertNotIn("Profiles", blob)
        texts = [b["text"] for o in self.sanitized() if o["type"] == "assistant" for b in o["message"]["content"] if b["type"] == "text"]
        self.assertEqual(texts, ["Starting in ~\\repo and ~/repo and ~\\\\x."])
        skill = next(b["text"] for o in self.sanitized() if o["type"] == "user" for b in o["message"]["content"]
                     if isinstance(b, dict) and b.get("type") == "text")
        self.assertEqual(skill, "Base directory for this skill: <repo>\\team\\workspace\\.claude\\skills\\head-of-staff")

    def test_no_global_names_session_paths_or_foreign_emails(self):
        self.export()
        blob = json.dumps(self.sanitized()) + self.text()
        for name in GLOBAL_NAMES:
            self.assertNotIn(name, blob)
        self.assertNotIn("sess-1", blob)
        self.assertNotIn("AppData", blob)
        self.assertNotIn("bob@mail.test", blob)
        self.assertIn("<email removed>", blob)
        self.assertNotIn("alex.rivers@example.com", blob)  # a deal's contact is masked as the deal id
        self.assertIn("<email D-101>", blob)

    def test_the_sanitized_events_replay_to_the_same_timeline(self):
        self.export()
        replay_runs = os.path.join(self.root.name, "replay")
        folder = self.make_run(RUN, [], runs=replay_runs)
        with open(os.path.join(folder, "events.jsonl"), "w", encoding="utf-8") as f:
            for o in self.sanitized():
                f.write(json.dumps(o) + "\n")
        with closing(loan_crm.connect(self.db)) as conn:
            scrub = trace.Scrubber(home=HOME, repo=REPO_FAKE, deals=loan_crm.list_deals(conn))
        # the replay has the masked events, so the original rows are compared as they read once masked
        key = lambda items: [(i["kind"], i["who"], i["to"], scrub.text(i["text"]), i["elapsed"]) for i in items]  # noqa: E731
        original = key(ui_server.team_timeline(RUN))
        self.assertIn("D-101 to <email D-101>: Documents needed", [row[3] for row in original])
        with patch.object(ui_server, "RUNS", replay_runs):
            self.assertEqual(key(ui_server.team_timeline(RUN)), original)


class RefusalTest(TraceBase):
    def assert_refused(self, message, run=RUN):
        with self.assertRaises(trace.TraceError) as cm:
            self.export(run)
        self.assertIn(message, str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.out, "trace.md")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "events.sanitized.jsonl")))

    def test_a_plan_run_is_refused(self):
        self.make_run("abcdef123457", events_fixture(), kind=None)  # no "kind": a plan or full run
        self.assert_refused("not a bot team run", "abcdef123457")

    def test_an_unknown_run_and_a_bad_argument(self):
        self.assert_refused("no run", "0123456789ab")
        self.assert_refused("neither a run id nor a run folder", "nope")
        self.assert_refused("run id or the path", "")

    def test_a_user_name_left_over_after_scrubbing_stops_the_export(self):
        events = events_fixture() + [at(assistant({"type": "text", "text": "Ping Tester1 about it"}), 50.0)]
        self.make_run(RUN, events)
        self.assert_refused("user name")

    def test_a_session_path_left_over_stops_the_export(self):
        events = events_fixture() + [at(assistant({"type": "text", "text": "see ~/.claude/projects/x"}), 50.0)]
        self.make_run(RUN, events)
        self.assert_refused("session")

    def test_another_drive_path_stops_the_export(self):
        events = events_fixture() + [at(assistant({"type": "text", "text": "see D:\\data\\x"}), 50.0)]
        self.make_run(RUN, events)
        self.assert_refused("absolute path")


class RunFolderTest(TraceBase):
    def smoke_layout(self, run_id=RUN, **extra):
        """<tmp>/runs/<id> next to <tmp>/loan_demo.db and <tmp>/outbox, the way team/smoke.py leaves a run. The meta still
        points at a database that is gone, so only the one beside the run folder can supply the decisions."""
        tmp = os.path.join(self.root.name, "smoke-copy")
        folder = self.make_run(run_id, events_fixture(), runs=os.path.join(tmp, "runs"),
                               team={"budget_usd": 2.0, "db": os.path.join(self.root.name, "gone.db"), "head_model": "sonnet"}, **extra)
        if not os.path.exists(os.path.join(tmp, "loan_demo.db")):
            os.replace(self.db, os.path.join(tmp, "loan_demo.db"))
            shutil.move(os.path.join(self.root.name, "outbox"), os.path.join(tmp, "outbox"))
        return folder

    def test_a_run_folder_path_works_and_finds_the_database_beside_it(self):
        folder = self.smoke_layout()
        os.rename(os.path.join(self.runs, RUN), os.path.join(self.root.name, "unused"))  # not in the dashboard's runs folder
        self.export(folder)
        text = self.text()
        self.assertIn("Client asked for a call instead", text)  # the decisions came from the database beside the run folder
        self.assertIn("$0.17 of $2.00 budget, 19 turns, 30 s", text)

    def test_the_dashboard_runs_folder_is_put_back(self):
        folder = self.smoke_layout()
        self.export(folder)
        self.assertEqual(ui_server.RUNS, self.runs)
        plan = self.smoke_layout("abcdef123458", kind=None)  # refused after the runs folder was switched
        with self.assertRaises(trace.TraceError):
            self.export(plan)
        self.assertEqual(ui_server.RUNS, self.runs)
        with self.assertRaises(trace.TraceError):
            self.export(os.path.join(self.root.name, "smoke-copy", "runs", "0123456789ab"))
        self.assertEqual(ui_server.RUNS, self.runs)

    def test_a_run_without_any_database_is_refused(self):
        os.remove(self.db)
        with self.assertRaises(trace.TraceError) as cm:
            self.export()
        self.assertIn("no team database found", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.out, "trace.md")))

    def test_a_run_with_a_database_but_no_approvals_still_exports(self):
        other = "abcdef123459"
        self.make_run(other, events_fixture())
        self.export(other)
        self.assertIn("No approval records were found for this run.", self.text())
        self.assertIn("Run id", self.text())


class ScrubberTest(unittest.TestCase):
    def test_default_home_is_the_real_one(self):
        self.assertEqual(trace.Scrubber().home, os.path.expanduser("~"))

    def test_default_repo_is_this_checkout(self):
        self.assertEqual(trace.Scrubber().repo, cco.REPO)

    def test_the_repo_folder_becomes_a_tag_in_every_spelling(self):
        s = trace.Scrubber(home=HOME, repo=REPO_FAKE)
        text = " and ".join([REPO_FAKE + "\\team\\x", REPO_FAKE.replace("\\", "/") + "/ui", REPO_FAKE.upper() + "\\y",
                             HOME.replace("\\", "-").replace(":", "-") + "-work-orch-z", HOME + "\\other", REPO_FAKE + "2\\near"])
        self.assertEqual(s.text(text), "<repo>\\team\\x and <repo>/ui and <repo>\\y and <repo>-z and ~\\other and ~\\work\\orch2\\near")

    def test_posix_home(self):
        s = trace.Scrubber(home="/home/zed")
        self.assertEqual(s.text("in /home/zed/work and /home/zedd/x"), "in ~/work and /home/zedd/x")

    def test_email_rules(self):
        s = trace.Scrubber(home=HOME)  # no deals: every address is removed, example.com included
        self.assertEqual(s.text("a@example.com, B@EXAMPLE.COM, c@mail.example.org"), "<email removed>, <email removed>, <email removed>")


DEALS = [
    {"id": "D-101", "client": "Alex Rivers", "contact_email": "alex.rivers@example.com", "contact_mobile": "0400 000 101"},
    {"id": "D-103", "client": "Tom and Mia Okafor", "contact_email": "okafor.family@example.com", "contact_mobile": "0400 000 103"},
    {"id": "D-106", "client": "Sam Whitfield", "contact_email": "sam.whitfield@example.com", "contact_mobile": "0400 000 106"},
]


class MaskingTest(unittest.TestCase):
    def setUp(self):
        self.s = trace.Scrubber(home=HOME, repo=REPO_FAKE, deals=DEALS)

    def test_the_example_from_the_plan(self):
        self.assertEqual(self.s.text("Hi Alex, mail alex.rivers@example.com or ring 0400 000 101"),
                         "Hi <name D-101>, mail <email D-101> or ring <mobile D-101>")

    def test_a_full_client_name_becomes_the_client_tag(self):
        self.assertEqual(self.s.text("Tom and Mia Okafor"), "<client D-103>")
        self.assertEqual(self.s.text("Client: ALEX RIVERS, Sam Whitfield."), "Client: <client D-101>, <client D-106>.")

    def test_each_name_token_of_three_letters_or_more_becomes_the_name_tag(self):
        self.assertEqual(self.s.text("Tom and Mia"), "<name D-103> and <name D-103>")
        self.assertEqual(self.s.text("Okafor, Rivers' file, whitfield"), "<name D-103>, <name D-101>' file, <name D-106>")
        self.assertEqual(self.s.text("alex"), "<name D-101>")  # any case

    def test_names_inside_longer_words_are_left_alone(self):
        self.assertEqual(self.s.text("Alexander, Samson, atomic, Tomorrow"), "Alexander, Samson, atomic, Tomorrow")

    def test_short_name_parts_are_not_masked_but_the_whole_name_is(self):
        s = trace.Scrubber(home=HOME, repo=REPO_FAKE, deals=[{"id": "D-109", "client": "Al Bo Smith", "contact_email": "",
                                                              "contact_mobile": ""}])
        self.assertEqual(s.text("Al and Bo met Smith"), "Al and Bo met <name D-109>")
        self.assertEqual(s.text("Al Bo Smith"), "<client D-109>")

    def test_an_email_is_masked_as_a_whole_before_its_name_parts(self):
        self.assertEqual(self.s.text("OKAFOR.FAMILY@example.com and okafor.family@example.com."), "<email D-103> and <email D-103>.")

    def test_a_mobile_with_or_without_spaces(self):
        self.assertEqual(self.s.text("0400 000 101 / 0400000101 / 0400-000-101 / x04 00 00 01 01"),
                         "<mobile D-101> / <mobile D-101> / <mobile D-101> / x<mobile D-101>")
        self.assertEqual(self.s.text("04000001011"), "04000001011")  # a longer number is not that mobile

    def test_a_mobile_written_with_brackets_or_dots(self):
        self.assertEqual(self.s.text("(0400) 000 101 / 0400.000.101 / (0400)000-101 / 0400 . 000 . 101"),
                         "<mobile D-101> / <mobile D-101> / <mobile D-101> / <mobile D-101>")
        self.assertEqual(self.s.text("(0412) 345 678 / 0412.345.678 / (0412)345-678 / +61 (412) 345 678"),
                         "<mobile removed> / <mobile removed> / <mobile removed> / <mobile removed>")
        for text in ("(0400) 000 101", "0400.000.101", "(0412) 345 678", "0412.345.678"):
            with self.subTest(text=text):
                with self.assertRaises(trace.TraceError) as cm:
                    self.s.check(text, "trace.md")
                self.assertIn("mobile number", str(cm.exception))

    def test_dotted_dates_and_versions_are_not_mobiles(self):
        text = "on 04.12.2026, v1.0.4, 2026-04-12 and 0.4.0"
        self.assertEqual(self.s.text(text), text)

    def test_plural_and_possessive_surnames_are_masked(self):
        s = trace.Scrubber(home=HOME, repo=REPO_FAKE, deals=DEALS + [
            {"id": "D-105", "client": "Grace Liu", "contact_email": "grace.liu@example.com", "contact_mobile": "0400 000 105"}])
        cases = {"the Okafors": "the <name D-103>", "Okafors' house": "<name D-103>' house",
                 "the Rivers'": "the <name D-101>'", "Liu's": "<name D-105>'s", "the OKAFORS.": "the <name D-103>.",
                 "the Okafores": "the <name D-103>", "Tom's and Mia's": "<name D-103>'s and <name D-103>'s",
                 "two Toms": "two <name D-103>"}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(s.text(text), want)
                s.check(want, "trace.md")
                with self.assertRaises(trace.TraceError):
                    s.check(text, "trace.md")

    def test_longer_words_that_start_like_a_name_are_still_left_alone(self):
        for text in ("Samsung", "Alexandra", "Okaforish", "Tomsk", "Rivershead", "Liuish"):
            with self.subTest(text=text):
                self.assertEqual(self.s.text(text), text)
                self.s.check(text, "trace.md")

    def test_a_name_after_a_unicode_escape_is_masked(self):
        raw = json.dumps({"t": "He said “Alex rang”, “alex.rivers@example.com”, “x@y.org”, "
                               "‘Okafors’, ’0400 000 101’ and ‘0412 345 678’"})
        self.assertIn("\\u201cAlex", raw)
        got = self.s.text(raw)
        self.assertEqual(json.loads(got)["t"], "He said “<name D-101> rang”, “<email D-101>”, "
                                               "“<email removed>”, ‘<name D-103>’, ’<mobile D-101>’ "
                                               "and ‘<mobile removed>’")  # a mobile right after ’ follows a digit
        self.s.check(got, "events line 1")
        for who in ("Alex", "Okafors", "alex.rivers@example.com", "x@y.org", "0400 000 101", "0412 345 678"):
            for quote in ("“", "’"):  # the second one ends in a digit
                with self.subTest(who=who, quote=quote):
                    with self.assertRaises(trace.TraceError):
                        self.s.check(json.dumps({"t": f"He said {quote}{who}"}), "events line 1")

    def test_leftover_emails_and_mobiles_are_removed(self):
        self.assertEqual(self.s.text("x@y.com, zed@example.com, A.B@Mail.Example.org"),
                         "<email removed>, <email removed>, <email removed>")
        self.assertEqual(self.s.text("0412 345 678, 0412345678, 0412-345-678, +61 412 345 678"),
                         "<mobile removed>, <mobile removed>, <mobile removed>, <mobile removed>")
        self.assertEqual(self.s.text("run 20261214 on 2026-12-14, loan 620000"), "run 20261214 on 2026-12-14, loan 620000")

    def test_a_name_right_after_a_json_escape_is_masked(self):
        # a tool result is JSON inside a string: the newline is the two characters backslash, n
        raw = json.dumps({"t": "Rang.\nAlex ok\tOkafor\rTom and Mia Okafor\nalex.rivers@example.com\n0400 000 101"})
        self.assertIn("\\nAlex", raw)
        got = self.s.text(raw)
        self.assertEqual(json.loads(got), {"t": "Rang.\n<name D-101> ok\t<name D-103>\r<client D-103>\n<email D-101>\n<mobile D-101>"})
        self.s.check(got, "events line 1")

    def test_check_sees_a_name_after_a_json_escape(self):
        for name in ("Alex", "Okafor", "Tom and Mia Okafor", "Alex Rivers", "alex.rivers@example.com"):
            with self.subTest(name=name):
                with self.assertRaises(trace.TraceError):
                    self.s.check(json.dumps({"t": f"Rang.\n{name} ok"}), "events line 1")

    def test_a_word_that_merely_follows_a_backslash_is_still_one_word(self):
        self.assertEqual(self.s.text("folder\\Alexander and C:\\x\\Samson"), "folder\\Alexander and C:\\x\\Samson")
        self.assertEqual(self.s.text("a\\nAlexander"), "a\\nAlexander")  # the newline escape, then a longer word

    def test_other_emails_are_removed_before_names_are_masked(self):
        self.assertEqual(self.s.text("a.alex@mailbox.test, okafor@corp.com, tom.sam@mail.example.org"),
                         "<email removed>, <email removed>, <email removed>")
        self.s.check(self.s.text("write to a.alex@mailbox.test"), "trace.md")

    def test_check_names_an_email_that_holds_a_name(self):
        with self.assertRaises(trace.TraceError) as cm:
            self.s.check("write to a.alex@mailbox.test", "trace.md")
        self.assertIn("e-mail address", str(cm.exception))
        with self.assertRaises(trace.TraceError) as cm:
            self.s.check("ring 0412 345 678", "trace.md")
        self.assertIn("mobile number", str(cm.exception))

    def test_an_email_after_a_json_escape_is_removed_without_eating_the_escape(self):
        got = self.s.text(json.dumps({"t": "a\nx@y.com\tb@c.org"}))
        self.assertEqual(json.loads(got), {"t": "a\n<email removed>\t<email removed>"})

    def test_without_deals_only_the_generic_masks_apply(self):
        s = trace.Scrubber(home=HOME, repo=REPO_FAKE)
        self.assertEqual(s.text("Hi Alex, alex@example.com, 0400 000 101"), "Hi Alex, <email removed>, <mobile removed>")

    def test_masking_twice_changes_nothing(self):
        once = self.s.text("Hi Alex Rivers, Tom, alex.rivers@example.com, 0400 000 101, x@y.com, 0412 345 678")
        self.assertEqual(self.s.text(once), once)

    def test_walk_masks_keys_and_nested_strings(self):
        got = self.s.walk({"to Alex": [{"recipient": "alex.rivers@example.com", "n": 3}], "k": ["Mia"]})
        self.assertEqual(got, {"to <name D-101>": [{"recipient": "<email D-101>", "n": 3}], "k": ["<name D-103>"]})

    def test_check_refuses_what_is_left(self):
        for text in ("Dear Okafor", "from tom", "Alex Rivers", "write to alex.rivers@example.com", "write to a@b.org",
                     "ring 0400 000 101", "ring 0412 345 678", "ring +61412345678"):
            with self.subTest(text=text):
                with self.assertRaises(trace.TraceError) as cm:
                    self.s.check(text, "trace.md")
                self.assertNotIn(text, str(cm.exception))  # the message never echoes the text
                self.assertIn("trace.md", str(cm.exception))

    def test_check_looks_in_keys_and_nested_values(self):
        with self.assertRaises(trace.TraceError):
            self.s.check({"a": [{"Okafor": 1}]}, "events line 3")
        with self.assertRaises(trace.TraceError):
            self.s.check({"a": [{"b": "x@example.com"}]}, "events line 3")

    def test_check_passes_masked_text(self):
        masked = self.s.text("Hi Alex, alex.rivers@example.com, 0400 000 101, Tom and Mia Okafor, q@r.com, 0412 345 678")
        self.s.check(masked, "trace.md")
        self.s.check({"k": [masked]}, "events line 1")
        self.s.check("No personal data here, D-101 and 2026-12-14.", "trace.md")

    def test_the_placeholders_do_not_trip_the_check(self):
        for text in ("<client D-101>", "<name D-103>", "<email D-106>", "<mobile D-101>", "<email removed>", "<mobile removed>"):
            self.s.check(text, "trace.md")

    def test_the_older_checks_still_apply(self):
        with self.assertRaises(trace.TraceError) as cm:
            self.s.check("see D:\\data\\x", "trace.md")
        self.assertIn("absolute path", str(cm.exception))
        with self.assertRaises(trace.TraceError) as cm:
            self.s.check("Ping Tester1", "trace.md")
        self.assertIn("user name", str(cm.exception))


class ExportMaskingTest(TraceBase):
    def deals(self):
        with closing(loan_crm.connect(self.db)) as conn:
            return loan_crm.list_deals(conn)

    def test_no_client_name_email_or_mobile_is_left_anywhere(self):
        self.export()
        blob = self.text() + "\n".join(json.dumps(o, ensure_ascii=False) for o in self.sanitized())
        for d in self.deals():
            self.assertNotIn(d["contact_email"], blob.lower(), d["id"])
            self.assertNotIn(d["contact_mobile"], blob, d["id"])
            self.assertNotIn(d["contact_mobile"].replace(" ", ""), blob, d["id"])
            for token in re.split(r"\s+and\s+|\s+", d["client"]):
                if len(token) >= 3:
                    self.assertIsNone(re.search(r"(?<![A-Za-z0-9])" + re.escape(token) + r"(?![A-Za-z0-9])", blob, re.I), (d["id"], token))
        self.assertNotRegex(blob, r"[A-Za-z0-9._%+-]@example\.com")  # (the header's "@example.com" has no address before it)

    def test_the_masks_name_the_deal(self):
        self.export()
        text = self.text()
        self.assertIn("D-101 to <email D-101>: Documents needed", text)  # the timeline row
        self.assertIn("D-106 to <email D-106>: Photo ID", text)
        drafts = text.split("### Drafts as queued")[1].split("## Final report")[0]
        self.assertIn("<email D-101>", drafts)
        self.assertIn("Hi <name D-106>", drafts)
        events = json.dumps(self.sanitized())
        self.assertIn("Hi <name D-101>", events)
        self.assertIn('"recipient": "<email D-106>"', events)

    def test_the_header_says_what_is_masked(self):
        self.export()
        head = self.text().split("## Tools the session had")[0]
        self.assertIn("Personal data: client names, e-mails and mobiles are masked as the deal id.", head)

    def test_the_trace_stays_readable_with_the_masks_in(self):
        self.export()
        text = self.text()
        self.assertIn("Client asked for a call instead", text)
        self.assertIn("1-D-101.txt", text)
        table = text.split("## Timeline")[1].split("## Briefs and returns")[0]
        for row in [r for r in table.splitlines() if r.startswith("| ") and not r.startswith("| Elapsed")]:
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 5, row)

    def test_the_export_refuses_to_write_when_something_is_left(self):
        with patch.object(trace.Scrubber, "mask_people", lambda self, s: s):  # paths are scrubbed, people are not
            with self.assertRaises(trace.TraceError) as cm:
                self.export()
        self.assertIn("nothing was written", str(cm.exception))
        self.assertRegex(str(cm.exception), r"a client name|an e-mail address|a mobile number")
        self.assertFalse(os.path.exists(os.path.join(self.out, "trace.md")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "events.sanitized.jsonl")))

    def test_a_name_in_the_brief_is_masked_too(self):
        events = events_fixture() + [at(assistant(tool_use("toolu_z", "Agent", subagent_type="pipeline-checker", description="Check Okafor",
                                                          prompt="Check Tom and Mia Okafor, ring 0400 000 103")), 50.0)]
        self.make_run(RUN, events)
        self.export()
        blob = self.text() + json.dumps(self.sanitized())
        self.assertIn("Check <name D-103>", blob)
        self.assertIn("<client D-103>, ring <mobile D-103>", blob)
        self.assertNotIn("Okafor", blob)

    def test_a_run_without_a_database_is_refused_because_names_cannot_be_masked(self):
        os.remove(self.db)
        with self.assertRaises(trace.TraceError) as cm:
            self.export()
        self.assertEqual(str(cm.exception), f"no team database found for run {RUN}; can't mask client names")
        self.assertFalse(os.path.exists(os.path.join(self.out, "trace.md")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "events.sanitized.jsonl")))
        self.assertEqual(ui_server.RUNS, self.runs)  # the dashboard's runs folder is put back

    def test_a_json_tool_result_is_masked_after_its_newlines(self):
        result = json.dumps({"deal": {"client": "Alex Rivers", "notes": "Rang.\nAlex asked\nTom and Mia Okafor\nsam.whitfield@example.com"}})
        events = events_fixture() + [at(assistant(tool_use("toolu_j", "mcp__loan__get_deal", deal_id="D-101")), 50.0),
                                     at(tool_result("toolu_j", result), 51.0)]
        self.make_run(RUN, events)
        self.export()
        blob = self.text() + json.dumps(self.sanitized())
        for word in ("Alex", "Rivers", "Okafor", "Tom and Mia", "sam.whitfield"):
            self.assertNotIn(word, blob, word)
        self.assertIn("<client D-101>", blob)
        self.assertIn("<email D-106>", blob)

    def test_an_email_that_holds_a_name_is_removed_not_half_masked(self):
        events = events_fixture() + [at(assistant({"type": "text", "text": "Cc a.alex@mailbox.test and okafor@corp.com"}), 50.0)]
        self.make_run(RUN, events)
        self.export()
        blob = self.text() + json.dumps(self.sanitized())
        self.assertIn("Cc <email removed> and <email removed>", blob)
        self.assertNotIn("mailbox", blob)

    def test_a_change_proposal_is_in_the_trace_with_its_masks(self):
        with closing(loan_crm.connect(self.db)) as conn:
            cid = loan_crm.propose_change(conn, RUN, "D-105", "stage", "conditional-approval",
                                          "Lender C emailed grace.liu@example.com about Grace Liu", "pipeline-checker")
            loan_crm.decide(conn, cid, "approve", "smoke test")
            loan_crm.apply_change(conn, cid)
        self.export()
        text = self.text()
        approvals = text.split("## Approvals and outbox")[1].split("## Final report")[0]
        self.assertIn("CRM change", approvals)
        self.assertIn("stage: submitted -> conditional-approval", approvals)
        self.assertIn("Lender C emailed <email D-105> about <client D-105>", approvals)
        self.assertNotIn("Grace", text)
        self.assertNotIn("grace.liu", text)
        self.assertIn("3 (2 approved, 1 rejected)", text)  # the applied change counts as approved, like a sent message

    def test_unknown_timeline_kinds_render_without_breaking(self):
        timeline = [{"ts": 1.0, "clock": "10:00:00", "elapsed": "00:01", "kind": "change proposed", "who": "Operations Manager",
                     "to": "approval queue", "text": "D-105 stage -> conditional-approval"},
                    {"kind": "mystery"},  # a row with nothing but a kind
                    {"kind": "escalated", "who": "Operations Manager", "text": "needs a person | now"}]
        md = trace.render_trace({"id": RUN, "team": {}}, [], timeline, [], {}, "")
        table = md.split("## Timeline")[1].split("## Briefs and returns")[0]
        self.assertIn("| 00:01 | Operations Manager -> approval queue | change proposed | D-105 stage -> conditional-approval |", table)
        self.assertIn("| --:-- |  -> - | mystery |  |", table)
        self.assertIn("needs a person \\| now", table)


class CommandLineTest(TraceBase):
    def run_cmd(self, **kw):
        real = trace.export
        out = io.StringIO()
        with patch.object(trace, "export", lambda run, out_dir=None, **k: real(run, out_dir, home=HOME, **k)), \
                contextlib.redirect_stdout(out):
            cco.team_cmd(Namespace(action="trace", **kw))
        return out.getvalue()

    def test_team_trace_writes_the_files_and_says_where(self):
        out = self.run_cmd(run=RUN, out=self.out)
        self.assertIn("trace.md", out)
        self.assertIn("events.sanitized.jsonl", out)
        self.assertTrue(os.path.isfile(os.path.join(self.out, "trace.md")))

    def test_no_run_given(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd(run=None, out=None)
        self.assertIn("run id", str(cm.exception.code))

    def test_a_refusal_is_a_clear_exit_message(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd(run="0123456789ab", out=self.out)
        self.assertIn("no run", str(cm.exception.code))

    def test_argparse_wiring(self):
        real = trace.export
        out = io.StringIO()
        with patch.object(sys, "argv", ["cco.py", "team", "trace", RUN, "--out", self.out]), contextlib.redirect_stdout(out), \
                patch.object(trace, "export", lambda run, out_dir=None, **k: real(run, out_dir, home=HOME, **k)):
            cco.main()
        self.assertTrue(os.path.isfile(os.path.join(self.out, "events.sanitized.jsonl")))
        for action in ("seed", "status"):  # the other actions take no run
            with patch.object(sys, "argv", ["cco.py", "team", action]), contextlib.redirect_stdout(io.StringIO()):
                cco.main()


SAMPLE = os.path.join(REPO, "docs", "sample-run")


@unittest.skipUnless(os.path.isdir(SAMPLE), "docs/sample-run has not been generated yet")
class SampleRunTest(unittest.TestCase):
    """The published sample: a real smoke run on fictional data, nothing personal in it."""
    def read(self, name):
        with open(os.path.join(SAMPLE, name), encoding="utf-8") as f:
            return f.read()

    def strings(self):
        """trace.md and every string of the event lines, as the lines say it once the JSON escaping is undone."""
        strings = [self.read("trace.md")]
        for line in self.read("events.sanitized.jsonl").splitlines():
            stack = [json.loads(line)]
            while stack:
                o = stack.pop()
                strings.extend([o] if isinstance(o, str) else [])
                stack.extend(o if isinstance(o, list) else list(o.values()) if isinstance(o, dict) else [])
        return strings

    def test_the_header_says_what_it_is(self):
        head = self.read("trace.md").split("## Tools the session had")[0]
        self.assertIn("fictional", head)
        self.assertIn("smoke test", head)
        self.assertIn("automated", head)

    def test_the_header_has_the_personal_data_line(self):
        head = self.read("trace.md").split("## Tools the session had")[0]
        self.assertIn("Personal data: client names, e-mails and mobiles are masked as the deal id.", head)

    def test_the_run_has_the_expected_shape(self):
        text = self.read("trace.md")
        table = text.split("## Timeline")[1].split("## Briefs and returns")[0]
        kinds = [line.split("|")[3].strip() for line in table.splitlines() if line.startswith("| ") and not line.startswith("| Elapsed")]
        for kind, n in (("handoff", 4), ("return", 4), ("queued", 4), ("decision", 5), ("sent", 3), ("change proposed", 1),
                        ("change applied", 1), ("call task", 3), ("result", 1)):
            self.assertEqual(kinds.count(kind), n, kind)
        self.assertIn("$0.27 of $2.00 budget, 25 turns, 125 s", text)
        for bot in ("pipeline-checker", "followup-writer", "compliance-checker", "call-list-writer"):
            self.assertIn(f"Head of Staff -> {bot} |", table, bot)  # the recording keeps the name it was made under

    def test_no_deal_personal_data_is_left(self):
        """No client name, name part, e-mail or mobile of the demo deals is in any file of the sample."""
        with tempfile.TemporaryDirectory() as tmp, closing(loan_crm.connect(os.path.join(tmp, "loan_demo.db"))) as conn:
            loan_crm.seed(conn, date(2026, 12, 14))
            deals = loan_crm.list_deals(conn)
        self.assertEqual(len(deals), 8)
        files = sorted(os.listdir(SAMPLE))
        self.assertEqual(files, ["events.sanitized.jsonl", "trace.md"])
        blob = "\n".join(self.read(name) for name in files)
        for text in self.strings() + [blob]:
            for d in deals:
                client = " ".join(d["client"].split())
                self.assertNotIn(client.casefold(), " ".join(text.split()).casefold(), f"{d['id']} client name")
                self.assertNotIn(d["contact_email"].casefold(), text.casefold(), f"{d['id']} e-mail")
                digits = re.sub(r"\D", "", d["contact_mobile"])
                self.assertIsNone(re.search(r"(?<!\d)" + r"[ ().-]*".join(digits) + r"(?!\d)", text), f"{d['id']} mobile")
                for part in re.split(r"\s+and\s+|\s+", client):
                    if len(part) >= 3:  # a name part on its own: "Alex", "Okafor", "the Okafors"
                        self.assertIsNone(re.search(r"(?<![A-Za-z])" + re.escape(part) + r"(?:e?s)?(?![A-Za-z])", text, re.I),
                                          f"{d['id']} name part {part!r}")

    def test_nothing_personal(self):
        blob = self.read("trace.md") + self.read("events.sanitized.jsonl")
        for what in ("Users", "OM" + "EN", "@" + "gm" + "ail", "AppData", "session_id", "slash_commands"):
            self.assertNotIn(what, blob, what)
        strings = self.strings()
        for text in strings:
            self.assertIsNone(re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]", text), "a drive path")
            self.assertIsNone(re.search(r"source[\\/]+repos", text), "the checkout path")
        for name in ("coder", "scout", "reviewer", "senior-coder", "design-reviewer", "final-reviewer"):
            self.assertIsNone(re.search(r"(?<![\w-])" + name + r"(?![\w-])", blob), name)
        for email in re.findall(r"[\w.+-]+@[\w.-]+", blob):
            self.assertTrue(email.lower().endswith("@example.com"), email)

    def test_every_event_line_is_safe_json(self):
        for line in self.read("events.sanitized.jsonl").splitlines():
            o = json.loads(line)
            self.assertNotIn("cwd", o)
            self.assertNotIn("session_id", o)


if __name__ == "__main__":
    unittest.main()
