"""S8: team/bots.py (the bot list: model, tools, status, summary, decisions, prompt and rule files) and the "bots",
"board_run" and sweep-based "board" of /api/team.

Fixtures are the fictional demo deals D-101..D-108 and a throwaway workspace of made-up agent files; the real agent
files are only read by one sanity test. Nothing here starts claude, opens the real home or the real database."""
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timezone
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402


def _import_ui_server():
    """ui_server reads (or creates) ORCH/ui_token when it is first imported. If this module is the first to import it
    in the process, point ORCH at a throwaway folder for that moment and put every path derived from it back after."""
    if "ui_server" in sys.modules:
        return sys.modules["ui_server"]
    tmp = tempfile.mkdtemp(prefix="cco-bots-import-")
    atexit.register(shutil.rmtree, tmp, True)
    real, had_home = cco.ORCH, os.environ.get("CCO_HOME")
    cco.ORCH = os.path.join(tmp, "orch")
    try:
        import ui_server as mod
    finally:
        cco.ORCH = real
        if had_home is None:
            os.environ["CCO_HOME"] = real  # what a normal import sets
    for obj, attr, name in ((mod, "PLANS", "plans"), (mod, "RUNS", "runs"), (mod, "PAUSE_DIR", "pause"),
                            (mod, "DESIGNS", "designs"), (mod.task_queue, "QUEUE_FILE", "queue.json"),
                            (mod.task_queue, "QUEUE_DIR", "queue"), (mod.plan_limits, "HOME", None),
                            (sys.modules.get("cost_guard"), "HOME", None)):
        if obj is not None:
            setattr(obj, attr, os.path.join(real, name) if name else (had_home or real))
    return mod


ui_server = _import_ui_server()
from team import bots, deal_board, loan_crm, tool_names  # noqa: E402

PREFIX = "mcp__loan__"
AGENTS = {  # bot id -> (description, model, tools, body)
    "pipeline-checker": ("Demo loan pipeline bot. Reads the demo pipeline and lists the deals that need action.", "sonnet",
                         ("list_deals", "get_deal", "get_rules"), 'Call get_rules with name "sweep-rules".\n'),
    "followup-writer": ("Demo loan pipeline bot. Drafts short client messages.", "sonnet", ("get_deal", "get_rules"),
                        'Call get_rules with name "message-rules" and with name "guardrails", and follow both.\n'),
    "call-list-writer": ("Demo loan pipeline bot for the call team. Prepares the day's calls.", "haiku",
                         ("get_deal", "get_rules"), 'Call get_rules with name "call-rules".\n'),
    "compliance-checker": ("Demo loan pipeline bot. Checks drafts and returns PASS or FIX.", "sonnet",
                           ("get_deal", "get_rules"),
                           'Call get_rules with name "message-rules" and with name "guardrails".\n'),
    "briefing-writer": ("Demo loan pipeline bot for the founder. Writes the daily briefing.", "haiku",
                        ("pipeline_summary", "get_rules"), 'Call get_rules with name "briefing-rules".\n'),
}
SKILL = "---\nname: head-of-staff\ndescription: Runs the demo team.\n---\n\nIf guardrails.json is not valid, stop queueing.\n"
ORDER = ["head-of-staff", "pipeline-checker", "followup-writer", "call-list-writer", "compliance-checker",
         "briefing-writer"]
NAMES = ["Operations Manager", "Pipeline checker", "Follow-up writer", "Call-list writer", "Compliance checker",
         "Briefing writer"]
GUARD = "rules/guardrails.json (checked by the server)"
EMAIL = {"D-101": "alex.rivers@example.com", "D-102": "priya.nandakumar@example.com",
         "D-103": "okafor.family@example.com", "D-104": "jordan.blake@example.com",
         "D-106": "sam.whitfield@example.com"}

PIPELINE = (
    "NEEDS ACTION\n"
    "- D-102 | Client 102 | conditional-approval | rule 2: no update for 6 days | urgency high | message: ask for the document\n"
    "- D-103 | Client 103 | settlement-booked | rule 2: settlement is close | urgency normal | call: confirm the date\n"
    "- D-104 | Client 104 | lead | rule 4: last contact 9 days ago | urgency normal | message: friendly check-in\n"
    "\n"
    "NO ACTION\n"
    "- D-108 | Settled last week, so there is no client message.\n"
    "\n"
    "MISSING DATA\n"
    "- none\n"
)
DRAFTS = ("DRAFT D-102\nchannel: email\npurpose: service\nrecipient: priya.nandakumar@example.com\n"
          "subject: The document we need\nbody:\nHi Priya,\n\n"
          "DRAFT D-104\nchannel: email\npurpose: service\nrecipient: jordan.blake@example.com\n"
          "subject: Checking in\nbody:\nHi Jordan,\n")
CALLS = "CALL D-103 | priority high | reason: settlement date unclear | talking points: confirm the date\n"
CHECKS = "D-102 | PASS | friendly, no promises\nD-104 | FIX | rule 3: promises a rate\n"


def assistant(*content):
    return {"type": "assistant", "message": {"content": list(content)}}


def tool_use(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, text):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                                      "content": [{"type": "text", "text": text}]}]}}


def handoff(tid, bot, ts):
    return {**assistant(tool_use(tid, "Agent", subagent_type=bot, description="Brief", prompt="Do the job")), "_ts": ts}


def back(tid, text, ts):
    return {**tool_result(tid, text), "_ts": ts}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sweep_events(t0, count=None):
    """A sweep as the timeline sees it, in order; count = how many of the first events happened so far."""
    events = [handoff("p1", "pipeline-checker", t0), back("p1", PIPELINE, t0 + 10),
              handoff("f1", "followup-writer", t0 + 20), handoff("c1", "call-list-writer", t0 + 21),
              back("f1", DRAFTS, t0 + 30), back("c1", CALLS, t0 + 31),
              handoff("k1", "compliance-checker", t0 + 40), back("k1", CHECKS, t0 + 50)]
    return events if count is None else events[:count]


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def write_workspace(ws, descriptions=None):
    for bot, (desc, model, tools, body) in AGENTS.items():
        desc = (descriptions or {}).get(bot, desc)
        write(os.path.join(ws, ".claude", "agents", bot + ".md"),
              f"---\nname: {bot}\ndescription: {desc}\nmodel: {model}\ntools: "
              + ", ".join(PREFIX + t for t in tools) + f"\n---\n\nYou are a bot.\n{body}")
    write(os.path.join(ws, ".claude", "skills", "head-of-staff", "SKILL.md"), SKILL)


# ------------------------------------------------------------------------------ the pure module

SPECS = {bot: {"description": d, "model": m, "tools": list(t), "text": b} for bot, (d, m, t, b) in AGENTS.items()}
SPECS["head-of-staff"] = {"description": "", "model": "", "tools": [], "text": SKILL}
HEAD_TOOLS = ["list_deals", "queue_message"]


def item(kind, who="Operations Manager", to="", text=""):
    return {"ts": 1.0, "clock": "", "elapsed": "", "kind": kind, "who": who, "to": to, "text": text}


def go(bot):
    return item("handoff", to=bot)


def came_back(bot):
    return item("return", who=bot, to="Operations Manager")


def dec(bot, text="", verdict="", rule="", section=""):
    return {"bot": bot, "text": text, "verdict": verdict, "rule": rule, "section": section}


def board_of(**cards):
    """A board with one card per deal; the decisions are listed in the order given."""
    return {"columns": [{"key": "x", "label": "X", "cards": [
        {"deal": deal, "client": "", "stage": "", "column": "x", "decisions": decisions}
        for deal, decisions in cards.items()]}], "counts": {}}


def make(run, timeline=(), board=None, **kw):
    out = bots.build(SPECS, "sonnet", HEAD_TOOLS, run, list(timeline), board, **kw)
    return {b["id"]: b for b in out}


SWEEP = {"id": "r1", "job": "sweep", "running": False}
BRIEFING = {"id": "r2", "job": "briefing", "running": False}


class FrontmatterTest(unittest.TestCase):
    def test_keys_come_from_between_the_dashes(self):
        text = "---\nname: x\ndescription: Demo loan pipeline bot. Does a thing.\nmodel: haiku\ntools: a, b\n---\nbody: no\n"
        self.assertEqual(bots.parse_frontmatter(text), {"name": "x", "description": "Demo loan pipeline bot. Does a thing.",
                                                        "model": "haiku", "tools": "a, b"})

    def test_no_frontmatter_is_empty(self):
        self.assertEqual(bots.parse_frontmatter("just text\nmodel: haiku\n"), {})
        self.assertEqual(bots.parse_frontmatter(""), {})

    def test_quotes_and_a_byte_order_mark_are_dropped(self):
        self.assertEqual(bots.parse_frontmatter('﻿---\ndescription: "Quoted. Text."\n---\n'),
                         {"description": "Quoted. Text."})


class RuleFilesTest(unittest.TestCase):
    def test_two_get_rules_names_and_a_guardrails_mention(self):
        text = ('You check drafts.\n1. Call get_rules with name "message-rules" and with name "call-rules". Follow them.\n'
                "2. Never break a guardrail.\n")
        self.assertEqual(bots.rule_files(text), ["rules/message-rules.md", "rules/call-rules.md", GUARD])

    def test_the_guardrails_name_is_the_json_file_not_a_markdown_page(self):
        text = 'Call get_rules with name "message-rules" and with name "guardrails", and follow both.\n'
        self.assertEqual(bots.rule_files(text), ["rules/message-rules.md", GUARD])

    def test_no_get_rules_and_no_guardrails_is_empty(self):
        self.assertEqual(bots.rule_files("You write a briefing.\n"), [])
        self.assertEqual(bots.rule_files(""), [])

    def test_a_guardrails_mention_alone_lists_the_json_file(self):
        self.assertEqual(bots.rule_files("If guardrails.json is not valid, stop.\n"), [GUARD])

    def test_names_are_listed_once_in_the_order_written(self):
        text = ('get_rules name "b-rules"\nlater: get_rules(name="a-rules") then get_rules with name "b-rules" again\n')
        self.assertEqual(bots.rule_files(text), ["rules/b-rules.md", "rules/a-rules.md"])

    def test_the_tools_line_in_the_frontmatter_is_not_a_rule(self):
        text = "---\nname: x\ntools: mcp__loan__get_deal, mcp__loan__get_rules\n---\nBody\n"
        self.assertEqual(bots.rule_files(text), [])


class ReadAgentsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.ws = os.path.join(self.root.name, "ws")

    def test_model_and_tools_come_from_the_frontmatter_without_the_loan_prefix(self):
        write_workspace(self.ws)
        specs = bots.read_agents(self.ws)
        self.assertEqual((specs["pipeline-checker"]["model"], specs["call-list-writer"]["model"]), ("sonnet", "haiku"))
        self.assertEqual(specs["pipeline-checker"]["tools"], ["list_deals", "get_deal", "get_rules"])
        self.assertEqual(specs["followup-writer"]["tools"], ["get_deal", "get_rules"])
        self.assertIn("sweep-rules", specs["pipeline-checker"]["text"])
        self.assertIn("guardrails.json", specs["head-of-staff"]["text"])

    def test_a_missing_workspace_or_file_gives_no_spec_and_no_crash(self):
        self.assertEqual(bots.read_agents(os.path.join(self.root.name, "nope")), {})
        write_workspace(self.ws)
        os.remove(os.path.join(self.ws, ".claude", "agents", "call-list-writer.md"))
        specs = bots.read_agents(self.ws)
        self.assertNotIn("call-list-writer", specs)
        self.assertIn("pipeline-checker", specs)

    def test_a_file_without_a_model_inherits_and_a_non_utf8_file_is_skipped(self):
        write(os.path.join(self.ws, ".claude", "agents", "pipeline-checker.md"), "---\ndescription: Hi.\n---\nBody\n")
        os.makedirs(os.path.join(self.ws, ".claude", "agents"), exist_ok=True)
        with open(os.path.join(self.ws, ".claude", "agents", "followup-writer.md"), "wb") as f:
            f.write(b"\xff\xfe\x00bad")
        specs = bots.read_agents(self.ws)
        self.assertEqual((specs["pipeline-checker"]["model"], specs["pipeline-checker"]["tools"]), ("inherit", []))
        self.assertNotIn("followup-writer", specs)

    def test_the_real_agent_files(self):
        specs = bots.read_agents(os.path.join(REPO, "team", "workspace"))
        self.assertEqual({b: specs[b]["model"] for b in ORDER[1:]},
                         {"pipeline-checker": "sonnet", "followup-writer": "sonnet", "call-list-writer": "haiku",
                          "compliance-checker": "sonnet", "briefing-writer": "haiku"})
        for bot in ORDER[1:]:
            self.assertTrue(specs[bot]["tools"], bot)
            self.assertFalse([t for t in specs[bot]["tools"] if t.startswith(PREFIX)], bot)
        self.assertEqual(bots.rule_files(specs["pipeline-checker"]["text"]), ["rules/sweep-rules.md"])
        self.assertEqual(bots.rule_files(specs["compliance-checker"]["text"]), ["rules/message-rules.md", GUARD])
        self.assertEqual(bots.rule_files(specs["briefing-writer"]["text"]), ["rules/briefing-rules.md"])
        self.assertEqual(bots.rule_files(specs["head-of-staff"]["text"]), [GUARD])


class BuildListTest(unittest.TestCase):
    def test_fixed_order_names_jobs_and_files(self):
        out = bots.build(SPECS, "opus", HEAD_TOOLS, None, [], None)
        self.assertEqual([b["id"] for b in out], ORDER)
        self.assertEqual([b["name"] for b in out], NAMES)
        self.assertEqual([b["jobs"] for b in out], [["sweep", "briefing"], ["sweep"], ["sweep"], ["sweep"], ["sweep"],
                                                    ["briefing"]])
        self.assertEqual([b["prompt_file"] for b in out],
                         [".claude/skills/head-of-staff/SKILL.md"] + [f".claude/agents/{b}.md" for b in ORDER[1:]])
        self.assertEqual([b["rule_files"] for b in out],
                         [[GUARD], ["rules/sweep-rules.md"], ["rules/message-rules.md", GUARD], ["rules/call-rules.md"],
                          ["rules/message-rules.md", GUARD], ["rules/briefing-rules.md"]])
        for b in out:
            self.assertEqual(set(b), {"id", "name", "job", "model", "tools", "jobs", "status", "summary", "decisions",
                                      "prompt_file", "rule_files"})

    def test_job_line_drops_the_demo_prefix(self):
        out = make(None)
        self.assertEqual(out["pipeline-checker"]["job"], "Reads the demo pipeline and lists the deals that need action.")
        self.assertEqual(out["call-list-writer"]["job"], "Prepares the day's calls.")  # "... bot for the call team."
        self.assertEqual(out["briefing-writer"]["job"], "Writes the daily briefing.")
        self.assertEqual(out["head-of-staff"]["job"], "Runs the job: briefs each bot, checks their work, queues drafts "
                         "for a person and sends only what a person approved.")

    def test_a_description_is_one_line(self):
        specs = dict(SPECS, **{"pipeline-checker": dict(SPECS["pipeline-checker"],
                                                        description="Demo loan pipeline bot.  Does   a\n thing.")})
        out = {b["id"]: b for b in bots.build(specs, "sonnet", HEAD_TOOLS, None, [], None)}
        self.assertEqual(out["pipeline-checker"]["job"], "Does a thing.")

    def test_the_demo_prefix_is_only_dropped_from_the_start(self):
        text = "Reads the pipeline. Not a Demo loan pipeline bot. Lists the deals."
        specs = dict(SPECS, **{"pipeline-checker": dict(SPECS["pipeline-checker"], description=text)})
        out = {b["id"]: b for b in bots.build(specs, "sonnet", HEAD_TOOLS, None, [], None)}
        self.assertEqual(out["pipeline-checker"]["job"], text)
        specs["pipeline-checker"]["description"] = "  demo loan pipeline bot for x. Reads it. Demo loan pipeline bot. Again."
        out = {b["id"]: b for b in bots.build(specs, "sonnet", HEAD_TOOLS, None, [], None)}
        self.assertEqual(out["pipeline-checker"]["job"], "Reads it. Demo loan pipeline bot. Again.")

    def test_model_and_tools(self):
        out = make(None)
        self.assertEqual((out["head-of-staff"]["model"], out["head-of-staff"]["tools"]), ("sonnet", HEAD_TOOLS))
        self.assertEqual((out["call-list-writer"]["model"], out["call-list-writer"]["tools"]),
                         ("haiku", ["get_deal", "get_rules"]))

    def test_missing_specs_still_list_every_bot(self):
        out = bots.build({}, "sonnet", [], None, [], None)
        self.assertEqual([b["id"] for b in out], ORDER)
        self.assertEqual((out[1]["model"], out[1]["tools"], out[1]["job"], out[1]["rule_files"]), ("", [], "", []))
        self.assertEqual(out[1]["prompt_file"], ".claude/agents/pipeline-checker.md")

    def test_the_lists_are_copies(self):
        a = bots.build(SPECS, "sonnet", HEAD_TOOLS, None, [], None)
        a[0]["tools"].append("x")
        a[1]["jobs"].append("x")
        b = bots.build(SPECS, "sonnet", HEAD_TOOLS, None, [], None)
        self.assertEqual(b[0]["tools"], HEAD_TOOLS)
        self.assertEqual(b[1]["jobs"], ["sweep"])
        self.assertEqual(SPECS["pipeline-checker"]["tools"], ["list_deals", "get_deal", "get_rules"])


class StatusTest(unittest.TestCase):
    def test_no_run_is_no_run_with_empty_summaries(self):
        out = make(None)
        self.assertEqual({b["status"] for b in out.values()}, {"no-run"})
        self.assertEqual({b["summary"] for b in out.values()}, {""})
        self.assertEqual({str(b["decisions"]) for b in out.values()}, {"[]"})

    def test_bots_outside_the_job_are_not_in_job(self):
        out = make(BRIEFING)
        self.assertEqual({k: out[k]["status"] for k in ORDER[1:5]}, {k: "not-in-job" for k in ORDER[1:5]})
        self.assertEqual({out[k]["summary"] for k in ORDER[1:5]}, {""})
        self.assertEqual(out["briefing-writer"]["status"], "idle")
        out = make(SWEEP)
        self.assertEqual(out["briefing-writer"]["status"], "not-in-job")
        self.assertEqual(out["briefing-writer"]["summary"], "")

    def test_a_handoff_without_a_return_is_working_and_a_return_is_done(self):
        out = make(dict(SWEEP, running=True), [go("pipeline-checker"), came_back("pipeline-checker"),
                                               go("followup-writer"), go("compliance-checker")])
        self.assertEqual({k: out[k]["status"] for k in ORDER[1:5]},
                         {"pipeline-checker": "done", "followup-writer": "working", "call-list-writer": "idle",
                          "compliance-checker": "working"})

    def test_a_second_handoff_after_a_return_is_working_again(self):
        out = make(dict(SWEEP, running=True), [go("followup-writer"), came_back("followup-writer"), go("followup-writer")])
        self.assertEqual(out["followup-writer"]["status"], "working")
        out = make(SWEEP, [go("followup-writer"), came_back("followup-writer"), go("followup-writer"),
                           came_back("followup-writer")])
        self.assertEqual(out["followup-writer"]["status"], "done")

    def test_names_match_however_the_timeline_spells_them(self):
        out = make(SWEEP, [go("Follow-up Writer"), came_back("follow_up_writer"), go("general-purpose")])
        self.assertEqual(out["followup-writer"]["status"], "done")

    def test_head_of_staff_working_while_the_run_runs_and_done_after(self):
        self.assertEqual(make(dict(SWEEP, running=True))["head-of-staff"]["status"], "working")
        self.assertEqual(make(SWEEP, [go("pipeline-checker")])["head-of-staff"]["status"], "done")

    def test_head_of_staff_waits_while_an_action_is_pending_even_after_the_run_ended(self):
        pending = [{"id": 1, "status": "pending"}, {"id": 2, "status": "approved"}]
        self.assertEqual(make(SWEEP, actions=pending)["head-of-staff"]["status"], "waiting")
        self.assertEqual(make(dict(SWEEP, running=True), actions=pending)["head-of-staff"]["status"], "waiting")
        self.assertEqual(make(SWEEP, actions=[{"id": 2, "status": "sent"}])["head-of-staff"]["status"], "done")

    def test_a_pending_dev_request_does_not_make_the_head_of_staff_wait(self):
        dev = {"id": 3, "status": "pending", "kind": "dev-request"}  # the Head never waits on a dev request
        self.assertEqual(make(SWEEP, actions=[dev])["head-of-staff"]["status"], "done")
        self.assertEqual(make(dict(SWEEP, running=True), actions=[dev])["head-of-staff"]["status"], "working")
        message = {"id": 1, "status": "pending", "kind": "message"}
        self.assertEqual(make(SWEEP, actions=[dev, message])["head-of-staff"]["status"], "waiting")

    def test_idle_summary_depends_on_whether_the_run_is_still_going(self):
        self.assertEqual(make(dict(SWEEP, running=True))["call-list-writer"]["summary"], "not started")
        self.assertEqual(make(SWEEP)["call-list-writer"]["summary"], "not used in this run")

    def test_odd_timeline_items_are_ignored(self):
        out = make(SWEEP, [None, "x", {"kind": "handoff"}, {"kind": "return", "who": None}, {"kind": "handoff", "to": 5}])
        self.assertEqual(out["pipeline-checker"]["status"], "idle")


class EndedRunTest(unittest.TestCase):
    def test_an_unanswered_handoff_in_a_run_that_ended_is_done_with_no_report(self):
        out = make(SWEEP, [go("pipeline-checker"), came_back("pipeline-checker"), go("followup-writer")], board_of())
        self.assertEqual((out["followup-writer"]["status"], out["followup-writer"]["summary"]),
                         ("done", "no report (run ended)"))
        self.assertEqual(out["pipeline-checker"]["status"], "done")
        self.assertEqual(out["call-list-writer"]["status"], "idle")  # never briefed: still "idle"

    def test_the_same_handoff_in_a_running_run_is_working(self):
        out = make(dict(SWEEP, running=True), [go("followup-writer")], board_of())
        self.assertEqual((out["followup-writer"]["status"], out["followup-writer"]["summary"]),
                         ("working", "working on it"))

    def test_earlier_decisions_still_show_when_a_second_brief_got_no_report(self):
        board = board_of(**{"D-102": [dec("follow-up writer", "drafted: a")]})
        out = make(SWEEP, [go("followup-writer"), came_back("followup-writer"), go("followup-writer")], board)
        self.assertEqual((out["followup-writer"]["status"], out["followup-writer"]["summary"]),
                         ("done", "drafted 1 message"))

    def test_the_briefing_writer_too(self):
        out = make(BRIEFING, [go("briefing-writer")])
        self.assertEqual((out["briefing-writer"]["status"], out["briefing-writer"]["summary"]),
                         ("done", "no report (run ended)"))

    def test_head_of_staff_is_not_affected(self):
        self.assertEqual(make(SWEEP, [go("followup-writer")])["head-of-staff"]["status"], "done")


class SummaryTest(unittest.TestCase):
    def test_head_of_staff_summary_parts(self):
        sweep4 = [go(b) for b in ORDER[1:5]]
        self.assertEqual(make(SWEEP)["head-of-staff"]["summary"], "not started")
        self.assertEqual(make(SWEEP, sweep4)["head-of-staff"]["summary"], "briefed 4 bots")
        rows = [{"id": i, "status": "pending"} for i in (1, 2, 3)]
        self.assertEqual(make(SWEEP, sweep4, actions=rows)["head-of-staff"]["summary"],
                         "briefed 4 bots, queued 3 for approval")
        self.assertEqual(make(SWEEP, sweep4, actions=rows, escalations=[{"id": 1}, {"id": 2}])["head-of-staff"]["summary"],
                         "briefed 4 bots, queued 3 for approval, escalated 2")
        self.assertEqual(make(SWEEP, [go("pipeline-checker")], escalations=[{"id": 1}])["head-of-staff"]["summary"],
                         "briefed 1 bot, escalated 1")

    def test_dev_requests_are_raised_not_queued(self):
        sweep4 = [go(b) for b in ORDER[1:5]]
        rows = [{"id": i, "status": "pending", "kind": "message"} for i in (1, 2, 3)]
        dev = [{"id": 4, "status": "pending", "kind": "dev-request"}]
        self.assertEqual(make(SWEEP, sweep4, actions=rows + dev)["head-of-staff"]["summary"],
                         "briefed 4 bots, queued 3 for approval, raised 1 dev request")
        dev += [{"id": 5, "status": "approved", "kind": "dev-request"}]
        self.assertEqual(make(SWEEP, sweep4, actions=dev, escalations=[{"id": 1}])["head-of-staff"]["summary"],
                         "briefed 4 bots, escalated 1, raised 2 dev requests")

    def test_a_bot_briefed_twice_counts_once(self):
        out = make(SWEEP, [go("followup-writer"), came_back("followup-writer"), go("followup-writer"), go("pipeline-checker")])
        self.assertEqual(out["head-of-staff"]["summary"], "briefed 2 bots")

    def test_queued_and_escalated_fall_back_to_the_timeline_without_rows(self):
        timeline = [go("followup-writer"), item("queued"), item("change proposed"), item("queued"), item("escalated")]
        self.assertEqual(make(SWEEP, timeline)["head-of-staff"]["summary"], "briefed 1 bot, queued 3 for approval, escalated 1")
        rows = [{"id": 1, "status": "pending"}]  # rows win: a queue call that the server refused has no row
        self.assertEqual(make(SWEEP, timeline, actions=rows)["head-of-staff"]["summary"],
                         "briefed 1 bot, queued 1 for approval, escalated 1")

    def test_pipeline_checker_flagged_deals_with_rules(self):
        board = board_of(**{
            "D-102": [dec("pipeline checker", "rule 2: x", rule="2", section="NEEDS ACTION")],
            "D-103": [dec("pipeline checker", "rule 2: y", rule="2", section="NEEDS ACTION")],
            "D-104": [dec("pipeline checker", "rule 4: z", rule="4", section="NEEDS ACTION")],
            "D-108": [dec("pipeline checker", "no action: settled", section="NO ACTION")]})
        out = make(SWEEP, [go("pipeline-checker"), came_back("pipeline-checker")], board)
        self.assertEqual(out["pipeline-checker"]["summary"], "flagged 3 deals (rule 2 x2, rule 4)")
        board = board_of(**{"D-104": [dec("pipeline checker", "rule 4: z", rule="4", section="NEEDS ACTION")]})
        out = make(SWEEP, [go("pipeline-checker"), came_back("pipeline-checker")], board)
        self.assertEqual(out["pipeline-checker"]["summary"], "flagged 1 deal (rule 4)")

    def test_pipeline_checker_with_nothing_flagged(self):
        board = board_of(**{"D-108": [dec("pipeline checker", "no action: settled", section="NO ACTION")]})
        out = make(SWEEP, [go("pipeline-checker"), came_back("pipeline-checker")], board)
        self.assertEqual(out["pipeline-checker"]["summary"], "no deals need action")
        out = make(SWEEP, [go("pipeline-checker"), came_back("pipeline-checker")], board_of())
        self.assertEqual(out["pipeline-checker"]["summary"], "no deals need action")

    def test_a_working_bot_with_no_output_yet(self):
        out = make(dict(SWEEP, running=True), [go("pipeline-checker")], board_of())
        self.assertEqual(out["pipeline-checker"]["summary"], "working on it")

    def test_writer_caller_and_checker_summaries(self):
        board = board_of(**{
            "D-102": [dec("follow-up writer", "drafted: a"), dec("compliance checker", "ok", verdict="PASS")],
            "D-103": [dec("call-list writer", "call, priority high: z")],
            "D-104": [dec("follow-up writer", "drafted: b"), dec("compliance checker", "no", verdict="FIX"),
                      dec("follow-up writer", "drafted: b again"), dec("compliance checker", "ok", verdict="PASS")]})
        timeline = [go(b) for b in ORDER[1:5]] + [came_back(b) for b in ORDER[2:5]]
        out = make(SWEEP, timeline, board)
        self.assertEqual(out["followup-writer"]["summary"], "drafted 3 messages")  # two deals, three drafts
        self.assertEqual(out["call-list-writer"]["summary"], "prepared 1 call")
        self.assertEqual(out["compliance-checker"]["summary"], "checked 3 drafts: 2 PASS, 1 FIX")

    def test_drafted_and_checked_count_the_same_way_after_a_fix_and_a_redraft(self):
        board = board_of(**{"D-104": [dec("follow-up writer", "drafted: first"),
                                      dec("compliance checker", "no", verdict="FIX"),
                                      dec("follow-up writer", "drafted: again"),
                                      dec("compliance checker", "ok", verdict="PASS")]})
        timeline = [go(b) for b in ORDER[2:5]] + [came_back(b) for b in ORDER[2:5]]
        out = make(SWEEP, timeline, board)
        self.assertEqual(out["followup-writer"]["summary"], "drafted 2 messages")
        self.assertEqual(out["compliance-checker"]["summary"], "checked 2 drafts: 1 PASS, 1 FIX")

    def test_a_bot_that_returned_with_nothing_to_show(self):
        timeline = [go(b) for b in ORDER[2:5]] + [came_back(b) for b in ORDER[2:5]]
        out = make(SWEEP, timeline, board_of())
        self.assertEqual((out["followup-writer"]["summary"], out["call-list-writer"]["summary"],
                          out["compliance-checker"]["summary"]),
                         ("drafted no messages", "prepared no calls", "checked no drafts"))

    def test_briefing_writer_summary_and_decision(self):
        saved = item("briefing saved", text="Monday briefing")
        out = make(BRIEFING, [go("briefing-writer"), came_back("briefing-writer"), saved])
        self.assertEqual((out["briefing-writer"]["status"], out["briefing-writer"]["summary"]),
                         ("done", "wrote the founder's briefing"))
        self.assertEqual(out["briefing-writer"]["decisions"],
                         [{"deal": "", "text": "Monday briefing", "verdict": "", "rule": ""}])
        out = make(BRIEFING, [go("briefing-writer"), saved])  # saved by the Operations Manager, the return is not in the log
        self.assertEqual(out["briefing-writer"]["summary"], "wrote the founder's briefing")
        out = make(dict(BRIEFING, running=True), [go("briefing-writer")])
        self.assertEqual((out["briefing-writer"]["status"], out["briefing-writer"]["decisions"]), ("working", []))
        self.assertNotEqual(out["briefing-writer"]["summary"], "wrote the founder's briefing")

    def test_the_latest_briefing_row_counts_when_it_belongs_to_the_run(self):
        row = {"id": 1, "run_id": "r2", "title": "Row briefing"}
        out = make(BRIEFING, [go("briefing-writer"), came_back("briefing-writer")], briefing=row)
        self.assertEqual(out["briefing-writer"]["decisions"], [{"deal": "", "text": "Row briefing", "verdict": "",
                                                                "rule": ""}])
        out = make(BRIEFING, [go("briefing-writer")], briefing=dict(row, run_id="other"))
        self.assertEqual(out["briefing-writer"]["decisions"], [])


class DecisionsTest(unittest.TestCase):
    def test_each_bots_decisions_come_from_the_board_by_deal_in_order(self):
        board = board_of(**{
            "D-104": [dec("pipeline checker", "rule 4: z", rule="4", section="NEEDS ACTION"),
                      dec("follow-up writer", "drafted: b"), dec("compliance checker", "ok", verdict="PASS"),
                      dec("Operations Manager", "queued for approval"), dec("you", "approved"), dec("server", "sent")],
            "D-102": [dec("pipeline checker", "rule 2: x", rule="2", section="NEEDS ACTION")],
            "D-103": [dec("call-list writer", "call, priority high: y")]})
        out = make(SWEEP, [], board)
        self.assertEqual(out["pipeline-checker"]["decisions"], [
            {"deal": "D-102", "text": "rule 2: x", "verdict": "", "rule": "2"},
            {"deal": "D-104", "text": "rule 4: z", "verdict": "", "rule": "4"}])
        self.assertEqual(out["followup-writer"]["decisions"], [{"deal": "D-104", "text": "drafted: b", "verdict": "",
                                                                "rule": ""}])
        self.assertEqual(out["compliance-checker"]["decisions"], [{"deal": "D-104", "text": "ok", "verdict": "PASS",
                                                                   "rule": ""}])
        self.assertEqual(out["call-list-writer"]["decisions"][0]["deal"], "D-103")
        self.assertEqual(out["head-of-staff"]["decisions"], [{"deal": "D-104", "text": "queued for approval",
                                                              "verdict": "", "rule": ""}])  # "you" and "server" are not bots

    def test_a_card_keeps_its_own_chronology_and_deals_sort_by_number(self):
        board = board_of(**{"D-110": [dec("compliance checker", "no", verdict="FIX"),
                                      dec("compliance checker", "ok", verdict="PASS")],
                            "D-9": [dec("compliance checker", "ok", verdict="PASS")]})
        got = [(d["deal"], d["verdict"]) for d in make(SWEEP, [], board)["compliance-checker"]["decisions"]]
        self.assertEqual(got, [("D-9", "PASS"), ("D-110", "FIX"), ("D-110", "PASS")])

    def test_at_most_the_last_20(self):
        board = board_of(**{f"D-{100 + n}": [dec("compliance checker", f"c{n}", verdict="PASS")] for n in range(25)})
        got = make(SWEEP, [], board)["compliance-checker"]["decisions"]
        self.assertEqual(len(got), 20)
        self.assertEqual((got[0]["deal"], got[-1]["deal"]), ("D-105", "D-124"))

    def test_no_board_means_no_decisions(self):
        out = make(BRIEFING, [go("briefing-writer")], None)
        self.assertEqual([b["decisions"] for b in out.values()], [[]] * 6)

    def test_odd_boards_do_not_crash(self):
        for odd in ({}, {"columns": None}, {"columns": [None, {"cards": None}, {"cards": [None, {"decisions": 5},
                                                                                    {"deal": "D-1", "decisions": [None, 1]}]}]}):
            out = make(SWEEP, [], odd)
            self.assertEqual(out["pipeline-checker"]["decisions"], [])


# ------------------------------------------------------------------------------ /api/team

class StateBase(unittest.TestCase):
    RUN, RUN2, RUN3 = "abcdef123456", "abcdef123457", "abcdef123458"

    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = os.path.join(self.root.name, "team", "loan_demo.db")
        self.ws = os.path.join(self.root.name, "ws")
        write_workspace(self.ws)
        self.config = {"team": {"approver_name": "Test Approver", "workspace": self.ws, "scheduler": False}}
        patches = [patch.object(ui_server, "RUNS", os.path.join(self.root.name, "runs")),
                   patch.object(ui_server, "PAUSE_DIR", os.path.join(self.root.name, "pause")),
                   patch.object(cco, "ORCH", os.path.join(self.root.name, "orch")),
                   patch.object(cco, "installed_config", lambda: self.config),
                   patch.dict(os.environ, {"CCO_TEAM_DB": self.db}),
                   patch.dict(ui_server.PROCS, clear=True), patch.dict(ui_server._rendered, clear=True)]
        os.makedirs(os.path.join(self.root.name, "runs"))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def seed(self):
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.seed(conn, date.today())
        finally:
            conn.close()

    def queue(self, run_id, deal):
        conn = loan_crm.connect(self.db)
        try:
            return loan_crm.queue_message(conn, run_id, deal, "email", EMAIL[deal], "Hello", "Hi, a note. Demo Broker",
                                          "followup-writer", "compliance-checker", "ok")
        finally:
            conn.close()

    def make_run(self, run_id, created, events=(), job="sweep", status="done", **team):
        os.makedirs(os.path.join(ui_server.RUNS, run_id), exist_ok=True)
        ui_server.save_meta({"id": run_id, "project_path": self.ws, "task": "x", "status": status, "created": created,
                             "phase": "execute", "messages": [], "kind": "team",
                             "team": {"budget_usd": 2.0, "db": self.db, "job": job, **team}})
        with open(os.path.join(ui_server.RUNS, run_id, "events.jsonl"), "w", encoding="utf-8") as f:
            for o in events:
                f.write(json.dumps(o) + "\n")

    @staticmethod
    def columns(state):
        return {c["deal"]: c["column"] for col in state["board"]["columns"] for c in col["cards"]}

    @staticmethod
    def by_id(state):
        return {b["id"]: b for b in state["bots"]}


class TeamStateTest(StateBase):
    def test_no_runs_every_bot_has_no_run_and_the_board_is_unchecked(self):
        self.seed()
        state = ui_server.team_state()
        self.assertIsNone(state["board_run"])
        self.assertEqual([b["id"] for b in state["bots"]], ORDER)
        self.assertEqual({b["status"] for b in state["bots"]}, {"no-run"})
        self.assertEqual({b["summary"] for b in state["bots"]}, {""})
        self.assertEqual(state["board"]["counts"]["unchecked"], 8)
        self.assertEqual(sum(state["board"]["counts"].values()), 8)

    def test_no_runs_and_no_database(self):
        state = ui_server.team_state()
        self.assertIsNone(state["board_run"])
        self.assertEqual({b["status"] for b in state["bots"]}, {"no-run"})
        self.assertEqual(sum(state["board"]["counts"].values()), 0)
        self.assertFalse(os.path.exists(self.db))

    def test_the_agent_files_give_model_tools_and_rule_files(self):
        state = ui_server.team_state()
        bots_ = self.by_id(state)
        self.assertEqual((bots_["pipeline-checker"]["model"], bots_["call-list-writer"]["model"]), ("sonnet", "haiku"))
        self.assertEqual(bots_["pipeline-checker"]["tools"], ["list_deals", "get_deal", "get_rules"])
        self.assertEqual(bots_["pipeline-checker"]["job"], "Reads the demo pipeline and lists the deals that need action.")
        self.assertEqual(bots_["compliance-checker"]["rule_files"], ["rules/message-rules.md", GUARD])
        self.assertEqual(bots_["head-of-staff"]["rule_files"], [GUARD])
        self.assertEqual(bots_["head-of-staff"]["prompt_file"], ".claude/skills/head-of-staff/SKILL.md")

    def test_head_of_staff_tools_are_the_loan_tools_its_run_is_allowed(self):
        head = self.by_id(ui_server.team_state())["head-of-staff"]
        self.assertEqual(head["tools"], list(tool_names.TOOLS))
        self.assertEqual(head["tools"], [t[len(PREFIX):] for t in ui_server.TEAM_ALLOWED if t.startswith(PREFIX)])

    def test_head_of_staff_model_is_the_one_the_run_started_with_else_the_config(self):
        self.assertEqual(self.by_id(ui_server.team_state())["head-of-staff"]["model"], "sonnet")  # the default
        self.config["team"]["head_model"] = "haiku"
        self.assertEqual(self.by_id(ui_server.team_state())["head-of-staff"]["model"], "haiku")
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), head_model="opus")
        self.assertEqual(self.by_id(ui_server.team_state())["head-of-staff"]["model"], "opus")
        self.make_run(self.RUN2, utc(now - 300))  # a run with no recorded model: the config's
        self.assertEqual(self.by_id(ui_server.team_state())["head-of-staff"]["model"], "haiku")
        self.assertEqual(self.by_id(ui_server.team_state(self.RUN))["head-of-staff"]["model"], "opus")

    def test_a_latest_briefing_with_an_earlier_sweep_shows_the_sweeps_board(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 7200), sweep_events(now - 7100))
        self.queue(self.RUN, "D-102")
        self.make_run(self.RUN2, utc(now - 3600), [
            handoff("b1", "briefing-writer", now - 3500), back("b1", "TITLE: Monday briefing\nBODY: x", now - 3490),
            {**assistant(tool_use("s1", "mcp__loan__save_briefing", title="Monday briefing", body="x")), "_ts": now - 3480}],
            job="briefing")
        state = ui_server.team_state()
        self.assertEqual(state["run"]["id"], self.RUN2)
        self.assertEqual(state["job"], "briefing")
        self.assertEqual(state["board_run"]["id"], self.RUN)
        self.assertEqual(state["board_run"]["job"], "sweep")
        self.assertEqual(state["board_run"]["created"], utc(now - 7200))
        self.assertEqual(state["board_run"]["clock"],
                         datetime.fromtimestamp(now - 7200, timezone.utc).astimezone().strftime("%H:%M"))
        cols = self.columns(state)
        self.assertEqual((cols["D-102"], cols["D-103"], cols["D-108"]), ("waiting", "needs", "none"))
        self.assertEqual(cols["D-101"], "unchecked")
        bots_ = self.by_id(state)
        self.assertEqual((bots_["briefing-writer"]["status"], bots_["briefing-writer"]["summary"]),
                         ("done", "wrote the founder's briefing"))
        self.assertEqual(bots_["briefing-writer"]["decisions"][0]["text"], "Monday briefing")
        self.assertEqual(bots_["pipeline-checker"]["status"], "not-in-job")
        self.assertEqual(bots_["pipeline-checker"]["summary"], "")
        self.assertEqual(bots_["pipeline-checker"]["decisions"], [])  # the bots show the run shown, not the sweep
        self.assertEqual(bots_["head-of-staff"]["summary"], "briefed 1 bot")
        self.assertEqual(bots_["head-of-staff"]["status"], "done")

    def test_a_sweep_in_the_middle_of_its_work(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590, 7), status="running")
        with patch.dict(ui_server.PROCS, {self.RUN: object()}):
            state = ui_server.team_state()
        bots_ = self.by_id(state)
        self.assertEqual(bots_["compliance-checker"]["status"], "working")
        self.assertEqual((bots_["pipeline-checker"]["status"], bots_["pipeline-checker"]["summary"]),
                         ("done", "flagged 3 deals (rule 2 x2, rule 4)"))
        self.assertEqual((bots_["followup-writer"]["status"], bots_["followup-writer"]["summary"]),
                         ("done", "drafted 2 messages"))
        self.assertEqual((bots_["call-list-writer"]["status"], bots_["call-list-writer"]["summary"]),
                         ("done", "prepared 1 call"))
        self.assertEqual(bots_["briefing-writer"]["status"], "not-in-job")
        self.assertEqual(bots_["head-of-staff"]["status"], "working")
        self.assertEqual(bots_["head-of-staff"]["summary"], "briefed 4 bots")
        self.assertEqual(state["board_run"]["id"], self.RUN)

    def test_a_finished_sweep_with_three_queued_waits_for_a_person(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590))
        for deal in ("D-101", "D-102", "D-106"):
            self.queue(self.RUN, deal)
        state = ui_server.team_state()
        bots_ = self.by_id(state)
        self.assertEqual((bots_["head-of-staff"]["status"], bots_["head-of-staff"]["summary"]),
                         ("waiting", "briefed 4 bots, queued 3 for approval"))
        # the report's two verdicts, plus the passes the server kept for the queued D-101 and D-106 (no report covers them)
        self.assertEqual((bots_["compliance-checker"]["status"], bots_["compliance-checker"]["summary"]),
                         ("done", "checked 4 drafts: 3 PASS, 1 FIX"))
        self.assertEqual([d["text"] for d in bots_["head-of-staff"]["decisions"]], ["queued for approval"] * 3)
        self.assertEqual([d["deal"] for d in bots_["head-of-staff"]["decisions"]], ["D-101", "D-102", "D-106"])
        pipeline = bots_["pipeline-checker"]["decisions"]
        self.assertEqual([(d["deal"], d["rule"]) for d in pipeline[:3]], [("D-102", "2"), ("D-103", "2"), ("D-104", "4")])
        self.assertEqual([(d["deal"], d["verdict"]) for d in bots_["compliance-checker"]["decisions"]],
                         [("D-101", "PASS"), ("D-102", "PASS"), ("D-104", "FIX"), ("D-106", "PASS")])

    def test_a_run_named_by_run_shows_that_run(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 7200), sweep_events(now - 7100))
        self.make_run(self.RUN2, utc(now - 3600), sweep_events(now - 3500, 2))  # a later sweep that got as far as the checker
        self.make_run(self.RUN3, utc(now - 1800), [handoff("b1", "briefing-writer", now - 1700)], job="briefing",
                      status="running")
        newest = ui_server.team_state()  # the briefing is shown; the board follows the latest sweep
        self.assertEqual((newest["run"]["id"], newest["board_run"]["id"]), (self.RUN3, self.RUN2))
        self.assertEqual(self.columns(newest)["D-102"], "needs")
        self.assertEqual(self.columns(newest)["D-104"], "needs")
        older = ui_server.team_state(self.RUN)  # a named sweep is both the run shown and the board's run
        self.assertEqual((older["run"]["id"], older["board_run"]["id"]), (self.RUN, self.RUN))
        self.assertEqual(self.by_id(older)["compliance-checker"]["status"], "done")
        self.assertEqual(self.by_id(older)["pipeline-checker"]["summary"], "flagged 3 deals (rule 2 x2, rule 4)")
        with patch.dict(ui_server.PROCS, {self.RUN3: object()}):  # still running (all_runs reads a dead one as interrupted)
            brief = ui_server.team_state(self.RUN3)  # a named briefing: the board still follows the latest sweep
        self.assertEqual(brief["board_run"]["id"], self.RUN2)
        self.assertEqual(self.by_id(brief)["briefing-writer"]["status"], "working")

    def test_a_failed_sweep_with_an_unanswered_handoff(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590, 3), status="failed")  # followup never answered
        bots_ = self.by_id(ui_server.team_state())
        self.assertEqual((bots_["followup-writer"]["status"], bots_["followup-writer"]["summary"]),
                         ("done", "no report (run ended)"))
        self.assertEqual((bots_["pipeline-checker"]["status"], bots_["pipeline-checker"]["summary"]),
                         ("done", "flagged 3 deals (rule 2 x2, rule 4)"))
        self.assertEqual(bots_["head-of-staff"]["status"], "done")

    def test_a_run_with_no_created_time_does_not_break_the_page_or_the_order(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590))
        self.make_run(self.RUN2, utc(now - 300))
        self.make_run(self.RUN3, None)
        meta = ui_server.load_meta(self.RUN3)
        meta["created"] = None
        ui_server.save_meta(meta)
        self.assertEqual([m["id"] for m in ui_server.all_runs()], [self.RUN2, self.RUN, self.RUN3])  # newest first, unknown last
        state = ui_server.team_state()
        self.assertEqual(state["run"]["id"], self.RUN2)
        self.assertEqual(state["board_run"]["id"], self.RUN2)

    def test_only_a_briefing_has_run_so_far(self):
        self.seed()
        self.make_run(self.RUN, utc(time.time() - 600), job="briefing")
        state = ui_server.team_state()
        self.assertIsNone(state["board_run"])
        self.assertEqual(state["board"]["counts"]["unchecked"], 8)
        bots_ = self.by_id(state)
        self.assertEqual(bots_["pipeline-checker"]["status"], "not-in-job")
        self.assertEqual(bots_["briefing-writer"]["status"], "idle")

    def test_a_run_from_before_jobs_existed_was_a_sweep(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590))
        meta = ui_server.load_meta(self.RUN)
        del meta["team"]["job"]
        ui_server.save_meta(meta)
        state = ui_server.team_state()
        self.assertEqual(state["board_run"]["id"], self.RUN)
        self.assertEqual(self.by_id(state)["pipeline-checker"]["status"], "done")
        self.assertEqual((self.columns(state)["D-103"], self.columns(state)["D-104"]), ("needs", "drafted"))  # D-104: a FIX

    def test_rows_of_a_later_run_do_not_reach_the_sweeps_board(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 7200), sweep_events(now - 7100))
        self.make_run(self.RUN2, utc(now - 3600), job="briefing")
        self.queue(self.RUN2, "D-101")  # (a stray row of the briefing run)
        state = ui_server.team_state()
        self.assertEqual(self.columns(state)["D-101"], "unchecked")

    def test_the_existing_keys_are_unchanged(self):
        self.seed()
        self.make_run(self.RUN, utc(time.time() - 600))
        state = ui_server.team_state()
        for key in ("demo", "run", "actions", "timeline", "board", "rules", "outbox", "approver", "schedules", "alerts",
                    "spend_today", "daily_budget", "job", "escalations", "call_tasks", "briefing"):
            self.assertIn(key, state)
        self.assertEqual(set(state["board"]), {"columns", "counts"})
        for item_ in state["timeline"]:
            self.assertNotIn("full", item_)

    def test_the_new_keys_are_json(self):
        self.seed()
        now = time.time()
        self.make_run(self.RUN, utc(now - 600), sweep_events(now - 590))
        state = ui_server.team_state()
        self.assertEqual(json.loads(json.dumps(state["bots"])), state["bots"])
        self.assertEqual(json.loads(json.dumps(state["board_run"])), state["board_run"])


class PresentationScrubTest(StateBase):
    """Presentation mode sends /api/team through demo_scrubber; the new keys are part of the payload it walks."""

    def test_bots_and_board_run_are_scrubbed_like_the_rest(self):
        write_workspace(self.ws, {"pipeline-checker": "Demo loan pipeline bot. Watches the Zebra Corp pipeline."})
        self.seed()
        now = time.time()
        report = PIPELINE.replace("Settled last week", "Settled for Zebra Corp last week")
        events = sweep_events(now - 590)
        events[1] = back("p1", report, now - 580)
        self.make_run(self.RUN, utc(now - 600), events)
        state = ui_server.team_state()
        self.assertIn("Zebra Corp", json.dumps(state["bots"]))  # the unmasked page data does carry it
        scrub = ui_server.demo_scrubber({"projects": [], "never_show": ["Zebra Corp"]})
        out = scrub(state)
        self.assertEqual(self.by_id(out)["pipeline-checker"]["job"], "(hidden)")
        self.assertEqual(self.by_id(out)["pipeline-checker"]["name"], "Pipeline checker")
        self.assertEqual(self.by_id(out)["pipeline-checker"]["model"], "sonnet")
        self.assertEqual(self.by_id(out)["pipeline-checker"]["tools"], ["list_deals", "get_deal", "get_rules"])
        texts = [d["text"] for d in self.by_id(out)["pipeline-checker"]["decisions"]]
        self.assertIn("(hidden)", texts)
        self.assertEqual(out["board_run"]["id"], self.RUN)
        seen = []

        def walk(o):
            if isinstance(o, str):
                seen.append(o)
            elif isinstance(o, dict):
                for k, v in o.items():
                    walk(k)
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(out["bots"])
        walk(out["board_run"])
        walk(out["board"])
        self.assertFalse([s for s in seen if "zebra" in s.lower()])


if __name__ == "__main__":
    unittest.main()
