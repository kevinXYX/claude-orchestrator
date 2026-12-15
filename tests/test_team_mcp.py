import asyncio
import json
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import loan_crm  # noqa: E402
from team import mcp_server  # noqa: E402
from team import tool_names  # noqa: E402

RUN = "run-mcp"
TOOLS = sorted(tool_names.TOOLS)  # all 15, the same list the dashboard's --allowedTools is built from
SIGN = "Demo Broker"


class McpTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = root / "team" / "loan_demo.db"
        self.rules = root / "rules"
        self.rules.mkdir()
        (self.rules / "sweep-rules.md").write_text("# Sweep rules\nversion one\n", encoding="utf-8")
        (self.rules / "message-rules.md").write_text("# Message rules\n", encoding="utf-8")
        env = patch.dict(os.environ, {"CCO_TEAM_DB": str(self.db), "CCO_TEAM_RUN": RUN,
                                      "CCO_TEAM_RULES": str(self.rules)})
        env.start()
        self.addCleanup(env.stop)
        self.conn = loan_crm.connect(self.db)
        self.addCleanup(self.conn.close)  # runs before the temp dir cleanup (LIFO)
        loan_crm.seed(self.conn, date(2026, 12, 14))

    def queue(self, **kw):
        args = dict(deal_id="D-101", channel="email", recipient="alex.rivers@example.com",
                    subject="Documents needed", body="Hi Alex, please send your payslips.\n" + SIGN,
                    drafted_by="followup-writer", checked_by="compliance-checker", check_note="ok")
        args.update(kw)
        return mcp_server.t_queue_message(**args)

    def events(self):
        return [(e["actor"], e["event"]) for e in loan_crm.get_log(self.conn, RUN)]


class ReadToolTests(McpTestCase):
    def test_list_deals_by_stage(self):
        out = mcp_server.t_list_deals("docs-outstanding")
        self.assertEqual([d["id"] for d in out["deals"]], ["D-101", "D-106"])

    def test_list_deals_all(self):
        self.assertEqual(len(mcp_server.t_list_deals()["deals"]), 8)

    def test_get_deal(self):
        deal = mcp_server.t_get_deal("D-102")
        self.assertEqual(deal["client"], "Priya Nandakumar")
        self.assertEqual(deal["notes_log"], [])

    def test_get_deal_unknown_returns_error_without_quotes(self):
        self.assertEqual(mcp_server.t_get_deal("D-999"), {"error": "unknown deal D-999"})

    def test_add_note(self):
        out = mcp_server.t_add_note("D-101", "Checked the file.", "pipeline-checker")
        self.assertEqual(out["note_id"], 1)
        self.assertEqual(mcp_server.t_get_deal("D-101")["notes_log"][0]["author"], "pipeline-checker")

    def test_add_note_errors_are_returned(self):
        self.assertEqual(mcp_server.t_add_note("D-999", "x", "a"), {"error": "unknown deal D-999"})
        self.assertIn("error", mcp_server.t_add_note("D-101", "  ", "a"))

    def test_list_actions_for_this_run_with_status_filter(self):
        self.queue()
        loan_crm.queue_message(self.conn, "other-run", "D-106", "email", "sam.whitfield@example.com",
                               "ID", "Hi Sam\n" + SIGN, "followup-writer", "compliance-checker")
        out = mcp_server.t_list_actions()
        self.assertEqual([a["id"] for a in out["actions"]], [1])
        self.assertEqual(mcp_server.t_list_actions("approved")["actions"], [])
        self.assertEqual([a["id"] for a in mcp_server.t_list_actions("pending")["actions"]], [1])

    def test_list_actions_kind_filter_and_all_runs(self):
        m = self.queue()["action_id"]
        c = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "Lender C emailed",
                                        "pipeline-checker")["action_id"]
        other = loan_crm.queue_message(self.conn, "other-run", "D-106", "email", "sam.whitfield@example.com",
                                       "ID", "Hi Sam\n" + SIGN, "followup-writer", "compliance-checker")
        ids = lambda out: [a["id"] for a in out["actions"]]  # noqa: E731
        self.assertEqual(ids(mcp_server.t_list_actions()), [c, m])  # this run only, as before
        self.assertEqual(ids(mcp_server.t_list_actions(kind="change")), [c])
        self.assertEqual(ids(mcp_server.t_list_actions(kind="message")), [m])
        self.assertEqual(ids(mcp_server.t_list_actions("pending", "change")), [c])
        self.assertEqual(ids(mcp_server.t_list_actions("approved", "change")), [])
        self.assertEqual(ids(mcp_server.t_list_actions(all_runs=True)), [other, c, m])
        self.assertEqual(ids(mcp_server.t_list_actions(kind="message", all_runs=True)), [other, m])
        loan_crm.decide(self.conn, other, "approve", "Approver")
        self.assertEqual(ids(mcp_server.t_list_actions("approved", all_runs=True)), [other])
        self.assertEqual(ids(mcp_server.t_list_actions("approved")), [])
        out = mcp_server.t_list_actions(kind="change")["actions"][0]
        self.assertEqual((out["kind"], out["field"], out["old_value"], out["new_value"]),
                         ("change", "stage", "submitted", "conditional-approval"))


class QueueSendTests(McpTestCase):
    def test_queue_valid(self):
        self.assertEqual(self.queue(), {"action_id": 1, "status": "pending",
                                        "message": "Queued for a person to approve in the dashboard."})
        a = loan_crm.list_actions(self.conn, run_id=RUN)[0]
        self.assertEqual((a["deal_id"], a["status"], a["run_id"]), ("D-101", "pending", RUN))

    def test_queue_errors_are_returned(self):
        out = self.queue(recipient="someone@else.com")
        self.assertIn("contact on file", out["error"])
        self.assertIn("compliance check", self.queue(checked_by="")["error"])
        self.assertEqual(self.queue(deal_id="D-999"), {"error": "unknown deal D-999"})
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_send_pending_is_refused(self):
        aid = self.queue()["action_id"]
        out = mcp_server.t_send_message(aid)
        self.assertIn("not been approved", out["error"])

    def test_send_rejected_is_refused(self):
        aid = self.queue()["action_id"]
        loan_crm.decide(self.conn, aid, "reject", "Approver")
        self.assertIn("not been approved", mcp_server.t_send_message(aid)["error"])

    def test_send_approved_writes_outbox(self):
        aid = self.queue()["action_id"]
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        out = mcp_server.t_send_message(aid)
        self.assertEqual(out, {"sent": True, "outbox_file": "1-D-101.txt"})
        self.assertTrue((loan_crm.outbox_dir(self.db) / "1-D-101.txt").exists())
        self.assertIn("error", mcp_server.t_send_message(aid))

    def test_send_unknown_action(self):
        self.assertIn("error", mcp_server.t_send_message(99))


class WaitTests(McpTestCase):
    def test_clamp_wait(self):
        self.assertEqual(mcp_server.clamp_wait(999), 45)
        self.assertEqual(mcp_server.clamp_wait(-5), 0)
        self.assertEqual(mcp_server.clamp_wait(0), 0)
        self.assertEqual(mcp_server.clamp_wait(40), 40)
        self.assertEqual(mcp_server.clamp_wait(12.9), 12)
        self.assertEqual(mcp_server.clamp_wait("nonsense"), 40)

    def test_zero_wait_reports_pending_with_hint(self):
        aid = self.queue()["action_id"]
        out = mcp_server.t_wait_for_decision([aid], 0)
        self.assertEqual(out["pending"], [1])
        self.assertEqual(out["decided"], {})
        self.assertEqual(out["hint"], "Call wait_for_decision again for the pending ids.")

    def test_decided_returns_fast_without_hint(self):
        aid = self.queue()["action_id"]
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        t0 = time.monotonic()
        out = mcp_server.t_wait_for_decision([aid], 5)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual(out["decided"], {1: "approved"})
        self.assertEqual(out["pending"], [])
        self.assertNotIn("hint", out)

    def test_wait_picks_up_a_decision_made_while_waiting(self):
        aid = self.queue()["action_id"]

        def approve_later():
            time.sleep(0.3)
            c = loan_crm.connect(self.db)
            try:
                loan_crm.decide(c, aid, "reject", "Approver", "no")
            finally:
                c.close()

        t = threading.Thread(target=approve_later)
        t.start()
        try:
            with patch.object(mcp_server, "POLL_SECONDS", 0.05):
                t0 = time.monotonic()
                out = mcp_server.t_wait_for_decision([aid], 10)
                took = time.monotonic() - t0
        finally:
            t.join()
        self.assertEqual(out["decided"], {1: "rejected"})
        self.assertEqual(out["pending"], [])
        self.assertLess(took, 5)

    def test_wait_times_out_with_pending(self):
        aid = self.queue()["action_id"]
        with patch.object(mcp_server, "POLL_SECONDS", 0.1):
            t0 = time.monotonic()
            out = mcp_server.t_wait_for_decision([aid], 1)
            took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.9)
        self.assertLess(took, 3)
        self.assertEqual(out["pending"], [1])
        self.assertIn("hint", out)

    def test_mixed_ids(self):
        a1 = self.queue()["action_id"]
        a2 = self.queue(deal_id="D-106", recipient="sam.whitfield@example.com")["action_id"]
        loan_crm.decide(self.conn, a1, "approve", "Approver")
        out = mcp_server.t_wait_for_decision([a1, a2, 99], 0)
        self.assertEqual(out["decided"], {1: "approved", 99: "unknown"})
        self.assertEqual(out["pending"], [2])

    def test_empty_and_bad_ids(self):
        self.assertEqual(mcp_server.t_wait_for_decision([], 0), {"decided": {}, "pending": []})
        self.assertIn("error", mcp_server.t_wait_for_decision(["abc"], 0))


class RulesTests(McpTestCase):
    def test_returns_text_and_reads_fresh_each_call(self):
        out = mcp_server.t_get_rules("sweep-rules")
        self.assertEqual(out, {"name": "sweep-rules", "text": "# Sweep rules\nversion one\n"})
        (self.rules / "sweep-rules.md").write_text("# Sweep rules\nversion two\n", encoding="utf-8")
        self.assertIn("version two", mcp_server.t_get_rules("sweep-rules")["text"])

    def test_unknown_name_lists_available(self):
        out = mcp_server.t_get_rules("nope")
        self.assertEqual(out, {"error": "unknown rules 'nope'; available: message-rules, sweep-rules"})

    def test_path_traversal_and_odd_names_refused(self):
        (Path(self._tmp.name) / "x.md").write_text("secret", encoding="utf-8")
        for bad in ("../x", "..\\x", "..", ".", "a/b", "sweep-rules.md", "Sweep-Rules", "", " sweep-rules",
                    "sweep-rules\n", str(Path(self._tmp.name) / "x"), "sweep_rules"):
            out = mcp_server.t_get_rules(bad)
            self.assertIn("error", out, repr(bad))
            self.assertNotIn("text", out, repr(bad))
            self.assertNotIn("secret", json.dumps(out), repr(bad))

    def test_directory_named_like_a_rule_is_not_served(self):
        (self.rules / "sub.md").mkdir()
        self.assertIn("error", mcp_server.t_get_rules("sub"))

    def test_symlink_out_of_the_rules_dir_is_not_served(self):
        outside = Path(self._tmp.name) / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        link = self.rules / "linked.md"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        out = mcp_server.t_get_rules("linked")
        self.assertIn("error", out)
        self.assertNotIn("secret", json.dumps(out))

    def test_missing_rules_dir(self):
        with patch.dict(os.environ, {"CCO_TEAM_RULES": str(Path(self._tmp.name) / "nowhere")}):
            self.assertIn("error", mcp_server.t_get_rules("sweep-rules"))

    def test_default_rules_dir_is_the_repo_workspace(self):
        env = {k: v for k, v in os.environ.items() if k != "CCO_TEAM_RULES"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(mcp_server.rules_dir(), Path(REPO) / "team" / "workspace" / "rules")
            out = mcp_server.t_get_rules("sweep-rules")
        self.assertEqual(out["name"], "sweep-rules")
        self.assertTrue(out["text"].strip())

    def test_guardrails_returns_the_json_text_and_reads_fresh(self):
        (self.rules / "guardrails.json").write_text('{"sms_max_chars": 100}', encoding="utf-8")
        out = mcp_server.t_get_rules("guardrails")
        self.assertEqual(out, {"name": "guardrails", "text": '{"sms_max_chars": 100}'})
        (self.rules / "guardrails.json").write_text('{"sms_max_chars": 200}', encoding="utf-8")
        self.assertEqual(json.loads(mcp_server.t_get_rules("guardrails")["text"]), {"sms_max_chars": 200})

    def test_guardrails_text_is_served_even_when_it_is_not_valid_json(self):
        (self.rules / "guardrails.json").write_text("{ broken", encoding="utf-8")
        self.assertEqual(mcp_server.t_get_rules("guardrails")["text"], "{ broken")

    def test_available_list_is_built_from_the_files_and_includes_guardrails(self):
        (self.rules / "guardrails.json").write_text("{}", encoding="utf-8")
        (self.rules / "call-rules.md").write_text("# Call rules\n", encoding="utf-8")
        (self.rules / "notes.txt").write_text("not a rule", encoding="utf-8")
        out = mcp_server.t_get_rules("nope")
        self.assertEqual(out, {"error": "unknown rules 'nope'; available: call-rules, guardrails, message-rules, "
                                        "sweep-rules"})

    def test_guardrails_is_not_offered_or_served_when_there_is_no_file(self):
        self.assertNotIn("guardrails", mcp_server.t_get_rules("nope")["error"])
        self.assertIn("error", mcp_server.t_get_rules("guardrails"))

    def test_a_directory_named_guardrails_json_is_not_served(self):
        (self.rules / "guardrails.json").mkdir()
        self.assertIn("error", mcp_server.t_get_rules("guardrails"))
        self.assertNotIn("guardrails", mcp_server.t_get_rules("nope")["error"])

    def test_guardrails_symlink_out_of_the_rules_dir_is_not_served(self):
        outside = Path(self._tmp.name) / "outside.json"
        outside.write_text('{"secret": 1}', encoding="utf-8")
        try:
            (self.rules / "guardrails.json").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        out = mcp_server.t_get_rules("guardrails")
        self.assertIn("error", out)
        self.assertNotIn("secret", json.dumps(out))

    def test_the_repo_rules_folder_offers_every_rule_file(self):
        env = {k: v for k, v in os.environ.items() if k != "CCO_TEAM_RULES"}
        with patch.dict(os.environ, env, clear=True):
            listed = mcp_server.t_get_rules("nope")["error"].split("available: ")[1].split(", ")
            out = mcp_server.t_get_rules("guardrails")
        self.assertEqual(listed, sorted(listed))
        for name in ("briefing-rules", "call-rules", "guardrails", "message-rules", "sweep-rules"):
            self.assertIn(name, listed)
        self.assertEqual(json.loads(out["text"])["sign_off"], SIGN)


class LoggingTests(McpTestCase):
    def test_every_tool_call_writes_a_log_event(self):
        aid = self.queue()["action_id"]
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        mcp_server.t_list_deals("lead")
        mcp_server.t_get_deal("D-101")
        mcp_server.t_add_note("D-101", "note", "tester")
        mcp_server.t_wait_for_decision([aid], 0)
        mcp_server.t_send_message(aid)
        mcp_server.t_list_actions()
        mcp_server.t_get_rules("sweep-rules")
        mcp_events = [e["event"] for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual(mcp_events, ["queue_message", "list_deals", "get_deal", "add_note",
                                      "wait_for_decision", "send_message", "list_actions", "get_rules"])

    def test_every_new_tool_call_writes_a_log_event(self):
        mcp_server.t_escalate("D-101", "other", "look at it", "head-of-staff")
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "pipeline-checker")["action_id"]
        loan_crm.decide(self.conn, pid, "approve", "Approver")
        mcp_server.t_apply_change(pid)
        mcp_server.t_pipeline_summary()
        mcp_server.t_save_briefing("Title", "Body")
        mcp_server.t_save_call_task("D-101", "reason", "points")
        mcp_server.t_raise_dev_request("Add a valuation date to deals", "problem", "change", "acceptance")
        mcp_events = [e["event"] for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual(mcp_events, ["escalate", "propose_change", "apply_change", "pipeline_summary",
                                      "save_briefing", "save_call_task", "raise_dev_request"])

    def test_a_refused_new_tool_call_is_logged_with_its_error(self):
        mcp_server.t_apply_change(99)
        events = [e for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual([e["event"] for e in events], ["apply_change"])
        self.assertIn("error", events[0]["detail"])

    def test_failed_calls_are_logged_too(self):
        mcp_server.t_get_deal("D-999")
        mcp_server.t_get_rules("nope")
        events = [e for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual([e["event"] for e in events], ["get_deal", "get_rules"])
        self.assertIn("D-999", events[0]["detail"])

    def test_run_id_defaults_to_manual(self):
        env = {k: v for k, v in os.environ.items() if k != "CCO_TEAM_RUN"}
        with patch.dict(os.environ, env, clear=True):
            mcp_server.t_list_deals()
        self.assertEqual([e["event"] for e in loan_crm.get_log(self.conn, "manual")], ["list_deals"])


class BusyDatabaseTests(McpTestCase):
    BUSY = {"error": "database busy, try again"}

    def mcp_events(self):
        return [e for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]

    def test_locked_database_returns_busy_error_and_is_logged(self):
        with patch.object(loan_crm, "list_deals", side_effect=sqlite3.OperationalError("database is locked")):
            out = mcp_server.t_list_deals()
        self.assertEqual(out, self.BUSY)
        events = self.mcp_events()
        self.assertEqual([e["event"] for e in events], ["list_deals"])
        self.assertIn("database busy", events[0]["detail"])

    def test_busy_while_waiting_is_an_error_not_a_crash(self):
        with patch.object(loan_crm, "decision_status", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(mcp_server.t_wait_for_decision([1], 0), self.BUSY)

    def test_busy_connect_returns_busy_error(self):
        with patch.object(loan_crm, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(mcp_server.t_get_deal("D-101"), self.BUSY)

    def test_a_busy_log_write_does_not_hide_the_result(self):
        with patch.object(loan_crm, "log_event", side_effect=sqlite3.OperationalError("database is locked")):
            out = mcp_server.t_queue_message("D-101", "email", "alex.rivers@example.com", "Hi", "Body\n" + SIGN,
                                             "followup-writer", "compliance-checker")
        self.assertEqual(out["action_id"], 1)  # the message was queued, so the caller must be told so
        self.assertEqual(len(loan_crm.list_actions(self.conn)), 1)


class GuardrailTests(McpTestCase):
    """queue_message reads guardrails.json from the rules folder on every call and fails closed."""

    def set_guardrails(self, data, raw=False):
        (self.rules / "guardrails.json").write_text(data if raw else json.dumps(data), encoding="utf-8")

    def test_a_banned_phrase_is_refused_with_the_rule_named(self):
        out = self.queue(body="Your approval is guaranteed\n" + SIGN)
        self.assertEqual(out, {"error": "guardrail: banned phrase 'guaranteed'"})
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_every_rule_is_enforced_through_the_tool(self):
        cases = (
            (dict(channel="sms", recipient="0400 000 101", body="a" * 289 + " " + SIGN), "SMS is 301 characters"),
            (dict(body=" ".join(["w"] * 119) + " " + SIGN), "email is 121 words"),
            (dict(body="Hi Alex, please send your payslips."), "missing sign-off 'Demo Broker'"),
            (dict(body="Your account 12345678\n" + SIGN), "looks like an account, tax or ID number"),
            (dict(body="Hi Alex\n" + SIGN, purpose="marketing"), "marketing message without the opt-out text"),
        )
        for kw, text in cases:
            with self.subTest(text=text):
                out = self.queue(**kw)
                self.assertTrue(out["error"].startswith("guardrail: "), out)
                self.assertIn(text, out["error"])
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_a_clean_message_with_the_default_service_purpose_is_queued(self):
        self.assertEqual(self.queue()["status"], "pending")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["purpose"], "service")

    def test_marketing_with_the_opt_out_text_is_queued_and_marked(self):
        out = self.queue(body="News for you.\nReply STOP to opt out.\n" + SIGN, channel="sms",
                         recipient="0400 000 101", purpose="marketing")
        self.assertEqual(out["status"], "pending")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["purpose"], "marketing")

    def test_a_bad_purpose_is_an_error(self):
        out = self.queue(purpose="promo")
        self.assertIn("purpose", out["error"])
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_editing_the_file_changes_the_next_call(self):
        self.set_guardrails({"sms_max_chars": 50})
        long_sms = dict(channel="sms", recipient="0400 000 101", body="a" * 60 + "\n" + SIGN)
        self.assertIn("SMS is 72 characters; the limit is 50", self.queue(**long_sms)["error"])
        self.set_guardrails({"sms_max_chars": 400})
        self.assertEqual(self.queue(**long_sms)["status"], "pending")

    def test_the_file_is_read_on_every_call(self):
        with patch.object(loan_crm, "load_guardrails", wraps=loan_crm.load_guardrails) as spy:
            self.queue(deal_id="D-101")
            self.queue(deal_id="D-106", recipient="sam.whitfield@example.com")
            self.queue(recipient="someone@else.com")  # refused, but the file was still read
        self.assertEqual(spy.call_count, 3)
        self.assertEqual(spy.call_args[0][0], self.rules)

    def test_a_changed_sign_off_is_enforced(self):
        self.set_guardrails({"sign_off": "Other Broker"})
        self.assertEqual(self.queue()["error"], "guardrail: missing sign-off 'Other Broker'")
        self.assertEqual(self.queue(body="Hi\nOther Broker")["status"], "pending")

    def test_a_broken_file_fails_closed_and_the_fix_is_picked_up(self):
        self.set_guardrails("{ not json", raw=True)
        out = self.queue()
        self.assertEqual(list(out), ["error"])
        self.assertTrue(out["error"].startswith("guardrails.json is not valid: "), out)
        self.assertTrue(out["error"].endswith("nothing can be queued until it is fixed"), out)
        self.assertEqual(loan_crm.list_actions(self.conn), [])
        self.set_guardrails({"cooldown_days": 3})
        self.assertEqual(self.queue()["status"], "pending")

    def test_a_wrong_type_in_the_file_fails_closed(self):
        self.set_guardrails({"sms_max_chars": "300", "_about": "ignored"})
        out = self.queue()
        self.assertIn("sms_max_chars", out["error"])
        self.assertIn("guardrails.json is not valid", out["error"])
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_an_empty_sign_off_or_banned_phrase_list_fails_closed(self):
        for data in ({"sign_off": ""}, {"banned_phrases": []}):
            with self.subTest(data=data):
                self.set_guardrails(data)
                out = self.queue()
                self.assertTrue(out["error"].startswith("guardrails.json is not valid: "), out)
                self.assertTrue(out["error"].endswith("nothing can be queued until it is fixed"), out)
                self.assertEqual(loan_crm.list_actions(self.conn), [])
        self.set_guardrails({"sign_off": "Demo Broker", "banned_phrases": ["guaranteed"]})
        self.assertEqual(self.queue()["status"], "pending")

    def test_spelling_variants_and_phone_numbers_are_refused_through_the_tool(self):
        self.assertIn("banned phrase 'pre-approved'", self.queue(body="You are pre approved\n" + SIGN)["error"])
        self.assertIn("banned phrase 'ASAP'", self.queue(body="Reply A.S.A.P.\n" + SIGN)["error"])
        self.assertIn("ID number", self.queue(body="Ring 0400 000 101\n" + SIGN)["error"])
        self.assertIn("ID number", self.queue(body="Your TFN 123-456-789\n" + SIGN)["error"])
        self.assertEqual(self.queue(body="Settlement 2026-12-17 or 17/12/2026\n" + SIGN)["status"], "pending")

    def test_the_cooldown_says_what_state_the_earlier_message_is_in(self):
        first = self.queue()["action_id"]
        self.assertIn("already has a message pending since ", self.queue()["error"])
        loan_crm.decide(self.conn, first, "approve", "Approver")
        self.assertIn("already has a message approved on ", self.queue()["error"])
        mcp_server.t_send_message(first)
        self.assertIn("already has a message sent on ", self.queue()["error"])

    def test_the_about_key_is_ignored(self):
        self.set_guardrails({"_about": "notes for people", "cooldown_days": 3})
        self.assertEqual(self.queue()["status"], "pending")

    def test_a_missing_file_means_the_defaults_apply(self):
        self.assertFalse((self.rules / "guardrails.json").exists())
        self.assertIn("missing sign-off", self.queue(body="no sign off here")["error"])

    def test_the_cooldown_refuses_a_second_message_to_the_same_deal(self):
        self.queue()
        out = self.queue()
        self.assertIn("D-101 already has a message", out["error"])
        self.assertIn("one message per deal every 3 days", out["error"])
        self.set_guardrails({"cooldown_days": 0})
        self.assertEqual(self.queue()["status"], "pending")

    def test_a_refused_queue_is_logged_with_its_error(self):
        self.queue(body="guaranteed\n" + SIGN)
        events = [e for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual([e["event"] for e in events], ["queue_message"])
        self.assertIn("banned phrase", events[0]["detail"])


class NewToolTests(McpTestCase):
    def test_escalate_opens_an_item_for_a_person(self):
        out = mcp_server.t_escalate("D-102", "failed-check", "Failed the check twice", "head-of-staff")
        self.assertEqual(out["escalation_id"], 1)
        self.assertEqual(out["status"], "open")
        e = loan_crm.list_escalations(self.conn)[0]
        self.assertEqual((e["run_id"], e["deal_id"], e["raised_by"], e["kind"], e["reason"], e["status"]),
                         (RUN, "D-102", "head-of-staff", "failed-check", "Failed the check twice", "open"))

    def test_escalate_without_a_deal_and_with_errors(self):
        self.assertEqual(mcp_server.t_escalate("", "tool-error", "queue_message failed twice", "head-of-staff")["escalation_id"], 1)
        self.assertEqual(mcp_server.t_escalate("D-999", "other", "x", "h"), {"error": "unknown deal D-999"})
        self.assertIn("kind", mcp_server.t_escalate("D-101", "weird", "x", "h")["error"])
        self.assertIn("reason", mcp_server.t_escalate("D-101", "other", " ", "h")["error"])
        self.assertEqual(len(loan_crm.list_escalations(self.conn)), 1)

    def test_propose_change_queues_a_pending_card(self):
        out = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "Lender C emailed", "pipeline-checker")
        self.assertEqual((out["action_id"], out["status"]), (1, "pending"))
        a = loan_crm.list_actions(self.conn, run_id=RUN)[0]
        self.assertEqual((a["kind"], a["field"], a["old_value"], a["new_value"], a["status"], a["drafted_by"]),
                         ("change", "stage", "submitted", "conditional-approval", "pending", "pipeline-checker"))
        self.assertEqual(loan_crm.get_deal(self.conn, "D-105")["stage"], "submitted")

    def test_propose_change_errors_are_returned(self):
        self.assertIn("field must be one of", mcp_server.t_propose_change("D-105", "client", "x", "r", "p")["error"])
        self.assertIn("stage must be one of", mcp_server.t_propose_change("D-105", "stage", "nope", "r", "p")["error"])
        self.assertEqual(mcp_server.t_propose_change("D-105", "stage", "submitted", "r", "p"),
                         {"error": "D-105 stage is already submitted"})
        self.assertEqual(mcp_server.t_propose_change("D-999", "stage", "lead", "r", "p"), {"error": "unknown deal D-999"})
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_apply_change_needs_a_person_first(self):
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "pipeline-checker")["action_id"]
        out = mcp_server.t_apply_change(pid)
        self.assertEqual(out, {"error": f"action {pid} has not been approved by a person (status: pending)"})
        self.assertEqual(loan_crm.get_deal(self.conn, "D-105")["stage"], "submitted")
        loan_crm.decide(self.conn, pid, "approve", "Approver")
        out = mcp_server.t_apply_change(pid)
        self.assertEqual(out, {"applied": True, "deal_id": "D-105", "field": "stage", "old_value": "submitted",
                               "new_value": "conditional-approval"})
        self.assertEqual(loan_crm.get_deal(self.conn, "D-105")["stage"], "conditional-approval")
        self.assertIn("error", mcp_server.t_apply_change(pid))  # not twice

    def test_apply_change_refuses_a_rejected_unknown_or_message_action(self):
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "pipeline-checker")["action_id"]
        loan_crm.decide(self.conn, pid, "reject", "Approver", "no")
        self.assertIn("(status: rejected)", mcp_server.t_apply_change(pid)["error"])
        self.assertIn("unknown action", mcp_server.t_apply_change(99)["error"])
        mid = self.queue()["action_id"]
        loan_crm.decide(self.conn, mid, "approve", "Approver")
        self.assertEqual(mcp_server.t_apply_change(mid), {"error": f"action {mid} is a message; use send_message"})

    def test_apply_change_refuses_when_the_field_moved_on(self):
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "pipeline-checker")["action_id"]
        loan_crm.decide(self.conn, pid, "approve", "Approver")
        self.conn.execute("UPDATE deals SET stage = 'unconditional-approval' WHERE id = 'D-105'")
        self.conn.commit()
        self.assertIn("changed since the proposal", mcp_server.t_apply_change(pid)["error"])

    def test_send_message_refuses_a_change(self):
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "pipeline-checker")["action_id"]
        loan_crm.decide(self.conn, pid, "approve", "Approver")
        self.assertEqual(mcp_server.t_send_message(pid), {"error": f"action {pid} is a CRM change; use apply_change"})

    def test_pipeline_summary(self):
        out = mcp_server.t_pipeline_summary()
        self.assertEqual(list(out["by_stage"]), list(loan_crm.STAGES))
        self.assertEqual(sum(v["count"] for v in out["by_stage"].values()), 8)
        self.assertTrue({"open_escalations", "open_call_tasks", "activity_last_24h"} <= set(out))
        mcp_server.t_escalate("", "other", "x", "h")
        self.assertEqual(mcp_server.t_pipeline_summary()["open_escalations"], 1)

    def test_save_briefing(self):
        out = mcp_server.t_save_briefing("Daily briefing", "Two deals need a call.")
        self.assertEqual(out["briefing_id"], 1)
        b = loan_crm.latest_briefing(self.conn)
        self.assertEqual((b["run_id"], b["title"], b["body"]), (RUN, "Daily briefing", "Two deals need a call."))
        self.assertTrue((self.db.parent / "briefings" / f"{b['created_at'][:10]}-1.md").is_file())
        self.assertIn("body", mcp_server.t_save_briefing("Title", "  ")["error"])
        self.assertIn("title", mcp_server.t_save_briefing("t" * 121, "Body")["error"])

    def test_save_call_task(self):
        out = mcp_server.t_save_call_task("D-101", "Client asked for a call instead", "Ask about payslips", "high")
        self.assertEqual((out["task_id"], out["status"]), (1, "open"))
        t = loan_crm.list_call_tasks(self.conn)[0]
        self.assertEqual((t["run_id"], t["deal_id"], t["priority"], t["talking_points"]),
                         (RUN, "D-101", "high", "Ask about payslips"))
        self.assertEqual(mcp_server.t_save_call_task("D-101", "again", "x"),
                         {"error": "D-101 already has an open call task #1"})
        self.assertIn("priority", mcp_server.t_save_call_task("D-102", "r", "t", "urgent")["error"])
        self.assertEqual(mcp_server.t_save_call_task("D-102", "r", "t")["task_id"], 2)  # priority defaults to normal
        self.assertEqual(loan_crm.list_call_tasks(self.conn)[0]["priority"], "normal")
        self.assertEqual(mcp_server.t_save_call_task("D-999", "r", "t"), {"error": "unknown deal D-999"})

    def test_there_is_no_tool_that_resolves_an_escalation_or_decides_an_action(self):
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        for forbidden in ("resolve_escalation", "decide", "mark_call_done", "approve_action",
                          "mark_ticket", "mark_ticket_error", "create_ticket"):
            self.assertNotIn(forbidden, names)


class DevRequestToolTests(McpTestCase):
    def raise_(self, **kw):
        args = dict(title="Add a valuation date to deals (rule 9)",
                    problem="Rule 9 needs the date of the lender's valuation and the CRM holds none.",
                    suggested_change="Add a valuation_date column to deals and show it in get_deal.",
                    acceptance="A deal can store a valuation date and list_deals returns it.",
                    rule="rule 9", deal_ids="D-102, D-107")
        args.update(kw)
        return mcp_server.t_raise_dev_request(**args)

    def test_a_valid_request_is_queued_for_a_person(self):
        out = self.raise_()
        self.assertEqual(out, {"action_id": 1, "status": "pending",
                               "message": "Raised. A person approves it in the dashboard, which then creates the Jira "
                                          "ticket for the dev team. You do not send, apply or wait for it."})
        a = loan_crm.list_actions(self.conn, run_id=RUN)[0]
        self.assertEqual((a["kind"], a["status"], a["run_id"], a["drafted_by"]),
                         ("dev-request", "pending", RUN, "head-of-staff"))
        self.assertEqual((a["subject"], a["channel"], a["recipient"], a["deal_id"]),
                         ("Add a valuation date to deals (rule 9)", "dev", "dev team", ""))
        for section in ("Problem:\n", "\n\nSuggested change:\n", "\n\nAcceptance:\n", "\n\nDeals affected: D-102, D-107"):
            self.assertIn(section, a["body"])

    def test_rule_and_deal_ids_are_optional(self):
        out = mcp_server.t_raise_dev_request("Add a valuation date to deals", "Problem text.", "Change text.",
                                             "Acceptance text.")
        self.assertEqual(out["action_id"], 1)
        a = loan_crm.list_actions(self.conn)[0]
        self.assertEqual(a["purpose"], "")
        self.assertNotIn("Deals affected", a["body"])

    def test_bad_input_comes_back_as_an_error_and_queues_nothing(self):
        self.assertIn("title", self.raise_(title="Fix")["error"])
        self.assertEqual(self.raise_(deal_ids="D-999"), {"error": "unknown deal D-999"})
        self.assertIn("problem", self.raise_(problem="")["error"])
        self.assertIn("rule", self.raise_(rule="r" * 41)["error"])
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_client_names_and_contact_details_are_refused(self):
        privacy = ("dev tickets leave this PC: name deals by id (like D-101), never client names or contact details")
        for text in ("Priya Nandakumar needs it", "Write to someone@example.com", "Ring 0412 345 678",
                     "Ring 0400 000 101", "grace liu's file"):
            with self.subTest(text=text):
                self.assertEqual(self.raise_(problem=text), {"error": privacy})
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_a_duplicate_title_and_the_run_cap_are_refused(self):
        self.raise_()
        self.assertEqual(self.raise_(title="ADD A VALUATION DATE  to deals (rule 9)"),
                         {"error": "a dev request with this title is already open (#1, pending)"})
        self.raise_(title="Second gap in the demo CRM")
        self.raise_(title="Third gap in the demo CRM")
        self.assertEqual(self.raise_(title="Fourth gap in the demo CRM"), {"error": "at most 3 dev requests per run"})
        self.assertEqual(len(loan_crm.list_actions(self.conn)), 3)

    def test_the_run_cap_is_per_run(self):
        for n in range(3):
            loan_crm.raise_dev_request(self.conn, "other-run", f"Gap {n} from another run", "p", "s", "a")
        self.assertEqual(self.raise_()["action_id"], 4)

    def test_waiting_ignores_a_pending_dev_request(self):
        did = self.raise_()["action_id"]
        t0 = time.monotonic()
        out = mcp_server.t_wait_for_decision([did], 5)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertEqual((out["decided"], out["pending"]), ({}, []))
        self.assertEqual(out["ignored"], [did])
        self.assertNotIn("error", out)

    def test_waiting_ignores_dev_requests_but_still_waits_for_messages(self):
        did = self.raise_()["action_id"]
        mid = self.queue()["action_id"]
        out = mcp_server.t_wait_for_decision([did, mid], 0)
        self.assertEqual((out["decided"], out["pending"], out["ignored"]), ({}, [mid], [did]))
        loan_crm.decide(self.conn, did, "approve", "Approver")
        loan_crm.decide(self.conn, mid, "approve", "Approver")
        out = mcp_server.t_wait_for_decision([did, mid, 99], 0)
        self.assertEqual((out["decided"], out["pending"], out["ignored"]), ({mid: "approved", 99: "unknown"}, [], [did]))

    def test_waiting_for_messages_only_has_no_ignored_key(self):
        mid = self.queue()["action_id"]
        self.assertNotIn("ignored", mcp_server.t_wait_for_decision([mid], 0))

    def test_the_carry_over_listing_skips_dev_requests(self):
        did = self.raise_()["action_id"]
        loan_crm.decide(self.conn, did, "approve", "Approver")  # approved, ticket not made yet (or failed)
        mid = self.queue()["action_id"]
        loan_crm.decide(self.conn, mid, "approve", "Approver")
        ids = lambda out: [a["id"] for a in out["actions"]]  # noqa: E731
        self.assertEqual(ids(mcp_server.t_list_actions("approved", all_runs=True)), [mid])
        self.assertEqual(ids(mcp_server.t_list_actions("approved")), [mid])
        self.assertEqual(ids(mcp_server.t_list_actions()), [mid])
        self.assertEqual(ids(mcp_server.t_list_actions("pending", all_runs=True)), [])
        loan_crm.raise_dev_request(self.conn, "other-run", "A gap from an earlier run", "p", "s", "a")
        self.assertEqual(ids(mcp_server.t_list_actions("pending", all_runs=True)), [])

    def test_dev_requests_can_still_be_asked_for_by_kind(self):
        did = self.raise_()["action_id"]
        self.queue()
        self.assertEqual([a["id"] for a in mcp_server.t_list_actions(kind="dev-request")["actions"]], [did])
        row = mcp_server.t_list_actions(kind="dev-request")["actions"][0]
        for c in ("ticket_key", "ticket_url", "ticket_error", "ticket_at"):
            self.assertIn(c, row)

    def test_send_and_apply_refuse_a_dev_request(self):
        did = self.raise_()["action_id"]
        loan_crm.decide(self.conn, did, "approve", "Approver")
        self.assertIn("dev request", mcp_server.t_send_message(did)["error"])
        self.assertIn("dev request", mcp_server.t_apply_change(did)["error"])
        self.assertEqual(loan_crm.list_actions(self.conn, status="approved", kind="dev-request")[0]["id"], did)
        ob = loan_crm.outbox_dir(self.db)
        self.assertFalse(ob.exists() and any(ob.iterdir()))

    def test_the_call_is_logged_and_a_refusal_carries_its_error(self):
        self.raise_()
        self.raise_(title="Fix")
        events = [e for e in loan_crm.get_log(self.conn, RUN) if e["actor"] == "mcp"]
        self.assertEqual([e["event"] for e in events], ["raise_dev_request", "raise_dev_request"])
        self.assertNotIn("error", events[0]["detail"])
        self.assertIn("error", events[1]["detail"])

    def test_only_the_head_of_staff_gets_the_tool(self):
        agents = Path(REPO) / "team" / "workspace" / ".claude" / "agents"
        found = sorted(agents.glob("*.md"))
        self.assertTrue(found)
        for f in found:
            self.assertNotIn("raise_dev_request", f.read_text(encoding="utf-8"), f.name)
        self.assertIn("raise_dev_request", tool_names.TOOLS)  # the Head is given every tool in the list


class JsonTests(McpTestCase):
    def test_results_are_json_serialisable(self):
        aid = self.queue()["action_id"]
        pid = mcp_server.t_propose_change("D-105", "stage", "conditional-approval", "why", "p")["action_id"]
        loan_crm.decide(self.conn, pid, "approve", "Approver")
        for out in (mcp_server.t_list_deals(), mcp_server.t_get_deal("D-101"), mcp_server.t_get_deal("D-999"),
                    mcp_server.t_add_note("D-101", "n", "a"), mcp_server.t_list_actions(),
                    mcp_server.t_list_actions(kind="change", all_runs=True),
                    mcp_server.t_wait_for_decision([aid, 99], 0), mcp_server.t_send_message(aid),
                    mcp_server.t_get_rules("sweep-rules"), mcp_server.t_get_rules("nope"),
                    mcp_server.t_escalate("D-101", "other", "x", "h"), mcp_server.t_apply_change(pid),
                    mcp_server.t_pipeline_summary(), mcp_server.t_save_briefing("T", "B"),
                    mcp_server.t_save_call_task("D-101", "r", "t"),
                    mcp_server.t_raise_dev_request("Add a valuation date to deals", "p", "s", "a"),
                    mcp_server.t_raise_dev_request("Fix", "p", "s", "a"),
                    mcp_server.t_list_actions(kind="dev-request"),
                    mcp_server.t_wait_for_decision([aid, 3], 0)):
            json.dumps(out)


class RegistrationTests(McpTestCase):
    def test_server_name_and_tools(self):
        self.assertEqual(mcp_server.mcp.name, "loan")
        tools = asyncio.run(mcp_server.mcp.list_tools())
        self.assertEqual(sorted(t.name for t in tools), TOOLS)
        for t in tools:
            self.assertTrue(t.description and len(t.description) < 400, t.name)

    def test_registered_tools_are_exactly_the_shared_tool_names(self):
        names = [t.name for t in asyncio.run(mcp_server.mcp.list_tools())]
        self.assertEqual(len(names), 15)
        self.assertEqual(len(set(names)), 15)
        self.assertEqual(set(names), set(tool_names.TOOLS))
        self.assertEqual(tool_names.TOOLS[-1], "raise_dev_request")

    def test_raise_dev_request_is_described_for_the_model(self):
        tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
        tool = tools["raise_dev_request"]
        for phrase in ("doesn't have", "person approves", "Jira ticket", "dev team", "by id", "one request per gap"):
            self.assertIn(phrase, tool.description, phrase)
        self.assertEqual(sorted(tool.inputSchema["required"]), ["acceptance", "problem", "suggested_change", "title"])
        self.assertIn("rule", tool.inputSchema["properties"])
        self.assertIn("deal_ids", tool.inputSchema["properties"])

    def test_new_parameters_are_in_the_tool_schemas(self):
        tools = {t.name: t.inputSchema for t in asyncio.run(mcp_server.mcp.list_tools())}
        self.assertIn("purpose", tools["queue_message"]["properties"])
        self.assertNotIn("purpose", tools["queue_message"].get("required", []))
        self.assertIn("kind", tools["list_actions"]["properties"])
        self.assertEqual(tools["list_actions"].get("required", []), [])
        self.assertEqual(sorted(tools["escalate"]["required"]), ["deal_id", "kind", "raised_by", "reason"])
        self.assertEqual(sorted(tools["propose_change"]["required"]),
                         ["deal_id", "field", "new_value", "proposed_by", "reason"])
        self.assertEqual(tools["apply_change"]["required"], ["action_id"])
        self.assertEqual(tools["pipeline_summary"].get("required", []), [])
        self.assertEqual(sorted(tools["save_briefing"]["required"]), ["body", "title"])
        self.assertEqual(sorted(tools["save_call_task"]["required"]), ["deal_id", "reason", "talking_points"])

    def test_new_tools_run_through_fastmcp(self):
        def call(name, args):
            result = asyncio.run(mcp_server.mcp.call_tool(name, args))
            return json.dumps(result, default=lambda o: getattr(o, "text", str(o)))
        self.assertIn("by_stage", call("pipeline_summary", {}))
        self.assertIn("escalation_id", call("escalate", {"deal_id": "D-101", "kind": "other", "reason": "x",
                                                         "raised_by": "h"}))
        self.assertIn("guardrail: banned phrase", call("queue_message", {
            "deal_id": "D-101", "channel": "email", "recipient": "alex.rivers@example.com", "subject": "s",
            "body": "guaranteed\nDemo Broker", "drafted_by": "w", "checked_by": "c"}))
        self.assertIn("task_id", call("save_call_task", {"deal_id": "D-101", "reason": "r", "talking_points": "t"}))
        self.assertIn("action_id", call("raise_dev_request", {
            "title": "Add a valuation date to deals", "problem": "p", "suggested_change": "s", "acceptance": "a"}))
        self.assertIn("dev tickets leave this PC", call("raise_dev_request", {
            "title": "Add a valuation date to deals", "problem": "Alex Rivers", "suggested_change": "s",
            "acceptance": "a"}))

    def test_tool_call_runs_through_fastmcp(self):
        aid = self.queue()["action_id"]
        result = asyncio.run(mcp_server.mcp.call_tool("wait_for_decision",
                                                      {"action_ids": [aid, 99], "max_wait_seconds": 0}))
        text = json.dumps(result, default=lambda o: getattr(o, "text", str(o)))
        self.assertIn("pending", text)
        self.assertIn("unknown", text)
        result = asyncio.run(mcp_server.mcp.call_tool("get_deal", {"deal_id": "D-999"}))
        self.assertIn("unknown deal D-999", json.dumps(result, default=lambda o: getattr(o, "text", str(o))))


class EventLoopTests(McpTestCase):
    def test_waiting_for_a_decision_does_not_block_the_event_loop(self):
        aid = self.queue()["action_id"]

        async def scenario():
            ticks = 0

            async def ticker():
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.05)
                    ticks += 1

            task = asyncio.create_task(ticker())
            try:
                await mcp_server.mcp.call_tool("wait_for_decision", {"action_ids": [aid], "max_wait_seconds": 1})
            finally:
                task.cancel()
            return ticks

        with patch.object(mcp_server, "POLL_SECONDS", 0.1):
            ticks = asyncio.run(scenario())
        self.assertGreaterEqual(ticks, 5)  # a blocked loop would manage 0 or 1 ticks during the 1 s wait


class StdioSmokeTest(unittest.TestCase):
    """Starts the real server over stdio from a different cwd and talks MCP to it."""

    def _read_lines(self, proc, q):
        for line in proc.stdout:
            q.put(line)
        q.put(None)

    def _wait_for(self, q, msg_id, timeout):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return None
            try:
                line = q.get(timeout=left)
            except queue.Empty:
                return None
            if line is None:
                return None
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == msg_id:
                return msg

    def test_initialize_and_tools_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "team" / "loan_demo.db"
            conn = loan_crm.connect(db)
            try:
                loan_crm.seed(conn, date(2026, 12, 14))
            finally:
                conn.close()
            cwd = root / "elsewhere"
            cwd.mkdir()
            env = dict(os.environ, CCO_TEAM_DB=str(db), CCO_TEAM_RUN="smoke", PYTHONIOENCODING="utf-8")
            proc = subprocess.Popen(
                [sys.executable, os.path.join(REPO, "team", "mcp_server.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                cwd=str(cwd), env=env, text=True, encoding="utf-8")
            q = queue.Queue()
            threading.Thread(target=self._read_lines, args=(proc, q), daemon=True).start()

            def send(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()

            try:
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "0"}}})
                init = self._wait_for(q, 1, 15)
                if init is None:
                    self.skipTest("loan MCP server did not answer initialize within 15 s")
                self.assertEqual(init["result"]["serverInfo"]["name"], "loan")
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                listed = self._wait_for(q, 2, 15)
                self.assertIsNotNone(listed, "no tools/list answer within 15 s")
                self.assertEqual(sorted(t["name"] for t in listed["result"]["tools"]), TOOLS)
                send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "get_deal", "arguments": {"deal_id": "D-101"}}})
                called = self._wait_for(q, 3, 15)
                self.assertIsNotNone(called, "no tools/call answer within 15 s")
                self.assertIn("Alex Rivers", json.dumps(called["result"]))
                send({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                    "name": "wait_for_decision", "arguments": {"action_ids": [99], "max_wait_seconds": 0}}})
                waited = self._wait_for(q, 4, 15)
                self.assertIsNotNone(waited, "no wait_for_decision answer within 15 s")
                self.assertFalse(waited["result"].get("isError"), waited)
                self.assertIn("unknown", json.dumps(waited["result"]))
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stdout.close()
            # the server logged its tool calls to the temp db
            conn = loan_crm.connect(db)
            try:
                events = [e["event"] for e in loan_crm.get_log(conn, "smoke")]
            finally:
                conn.close()
            self.assertEqual(events, ["get_deal", "wait_for_decision"])


if __name__ == "__main__":
    unittest.main()
