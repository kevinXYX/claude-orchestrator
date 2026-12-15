import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import loan_crm  # noqa: E402
from team import tool_names  # noqa: E402

TODAY = date(2026, 12, 14)
RUN = "run-1"
SIGN = "Demo Broker"
RULES_DIR = Path(REPO) / "team" / "workspace" / "rules"

# the 13 Dec schema (before guardrails, memory, escalations): migration tests build a DB with exactly this
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    id TEXT PRIMARY KEY,
    client TEXT,
    contact_email TEXT,
    contact_mobile TEXT,
    broker TEXT,
    stage TEXT,
    lender TEXT,
    loan_amount INTEGER,
    docs_outstanding TEXT,
    last_contact TEXT,
    approval_expires TEXT,
    settlement_date TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    deal_id TEXT,
    channel TEXT,
    recipient TEXT,
    subject TEXT,
    body TEXT,
    drafted_by TEXT,
    checked_by TEXT,
    check_note TEXT,
    status TEXT,
    decided_by TEXT,
    decided_at TEXT,
    decision_note TEXT,
    created_at TEXT,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS deal_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id TEXT,
    author TEXT,
    text TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    ts TEXT,
    actor TEXT,
    event TEXT,
    detail TEXT
);
"""


def ago(**kw):
    return (datetime.now() - timedelta(**kw)).isoformat(timespec="seconds")


class CrmTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "team" / "loan_demo.db"
        self.conn = loan_crm.connect(self.db)
        self.addCleanup(self.conn.close)  # runs before the temp dir cleanup (LIFO)
        loan_crm.seed(self.conn, TODAY)

    def queue(self, deal="D-101", recipient="alex.rivers@example.com", **kw):
        args = dict(channel="email", subject="Documents needed",
                    body="Hi Alex, please send your payslips.\n" + SIGN,
                    drafted_by="followup-writer", checked_by="compliance-checker", check_note="ok")
        args.update(kw)
        return loan_crm.queue_message(self.conn, RUN, deal, args.pop("channel"), recipient,
                                      args.pop("subject"), args.pop("body"), args.pop("drafted_by"),
                                      args.pop("checked_by"), args.pop("check_note"))

    def action(self, aid):
        return dict(self.conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone())

    def events(self, run=RUN):
        return [e["event"] for e in loan_crm.get_log(self.conn, run)]


class PathTests(unittest.TestCase):
    def test_db_path_uses_env_when_set(self):
        with patch.dict(os.environ, {"CCO_TEAM_DB": os.path.join("x", "y.db")}):
            self.assertEqual(loan_crm.db_path(), Path("x") / "y.db")

    def test_db_path_default_when_env_unset(self):
        env = {k: v for k, v in os.environ.items() if k != "CCO_TEAM_DB"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(loan_crm.db_path(), loan_crm.DEFAULT_DB)
        self.assertEqual(loan_crm.DEFAULT_DB, Path.home() / ".claude" / "orchestrator" / "team" / "loan_demo.db")

    def test_outbox_dir_is_next_to_db(self):
        self.assertEqual(loan_crm.outbox_dir(Path("a") / "b" / "c.db"), Path("a") / "b" / "outbox")

    def test_connect_creates_parent_dir_tables_and_wal(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "nested" / "deep" / "x.db"
            conn = loan_crm.connect(db)
            try:
                self.assertTrue(db.exists())
                names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({"deals", "actions", "deal_notes", "log", "escalations", "briefings",
                                 "call_tasks"} <= names)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            finally:
                conn.close()

    def test_connect_without_path_uses_env_db(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "env.db"
            with patch.dict(os.environ, {"CCO_TEAM_DB": str(db)}):
                conn = loan_crm.connect()
            try:
                self.assertTrue(db.exists())
            finally:
                conn.close()


class SeedTests(CrmTestCase):
    def test_seed_inserts_eight_deals_with_relative_dates(self):
        deals = {d["id"]: d for d in loan_crm.list_deals(self.conn)}
        self.assertEqual(sorted(deals), [f"D-10{i}" for i in range(1, 9)])
        self.assertEqual(deals["D-101"]["last_contact"], "2026-12-08")
        self.assertEqual(deals["D-102"]["approval_expires"], "2026-12-17")
        self.assertEqual(deals["D-103"]["settlement_date"], "2026-12-19")
        self.assertEqual(deals["D-108"]["settlement_date"], "2026-12-04")
        self.assertIsNone(deals["D-107"]["settlement_date"])

    def test_seed_stages_amounts_and_docs(self):
        deals = {d["id"]: d for d in loan_crm.list_deals(self.conn)}
        self.assertEqual({k: v["stage"] for k, v in deals.items()}, {
            "D-101": "docs-outstanding", "D-102": "conditional-approval", "D-103": "settlement-booked",
            "D-104": "lead", "D-105": "submitted", "D-106": "docs-outstanding",
            "D-107": "unconditional-approval", "D-108": "settled"})
        self.assertEqual(deals["D-101"]["docs_outstanding"], "2 recent payslips, 3 months bank statements")
        self.assertEqual(deals["D-101"]["lender"], "Lender A")
        self.assertEqual(deals["D-101"]["loan_amount"], 620000)
        self.assertEqual(deals["D-104"]["lender"], "")
        self.assertEqual(deals["D-104"]["loan_amount"], 0)
        self.assertEqual(deals["D-103"]["client"], "Tom and Mia Okafor")
        self.assertEqual(deals["D-106"]["last_contact"], "2026-12-13")
        self.assertEqual(deals["D-104"]["last_contact"], "2026-12-05")

    def test_seed_data_is_clearly_fictional(self):
        for d in loan_crm.list_deals(self.conn):
            self.assertTrue(d["contact_email"].endswith("@example.com"), d["id"])
            self.assertEqual(d["contact_mobile"], "0400 000 1" + d["id"][-2:])
            self.assertEqual(d["broker"], "Demo Broker")
            self.assertRegex(d["lender"], r"^(Lender [ABC])?$")
            self.assertTrue(d["notes"])
        self.assertEqual(loan_crm.get_deal(self.conn, "D-103")["contact_email"], "okafor.family@example.com")
        self.assertEqual(loan_crm.get_deal(self.conn, "D-101")["contact_email"], "alex.rivers@example.com")

    def test_seed_twice_leaves_eight_deals_and_no_actions(self):
        self.queue()
        loan_crm.seed(self.conn, TODAY)
        loan_crm.seed(self.conn, TODAY)
        self.assertEqual(len(loan_crm.list_deals(self.conn)), 8)
        self.assertEqual(loan_crm.list_actions(self.conn), [])
        self.assertEqual(loan_crm.get_log(self.conn, RUN), [])

    def test_seed_wipes_notes_and_outbox_txt_files_only(self):
        loan_crm.add_note(self.conn, "D-101", "tester", "a note")
        outbox = loan_crm.outbox_dir(self.db)
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / "1-D-101.txt").write_text("old", encoding="utf-8")
        (outbox / "keep.md").write_text("keep", encoding="utf-8")
        loan_crm.seed(self.conn, TODAY)
        self.assertEqual(loan_crm.get_deal(self.conn, "D-101")["notes_log"], [])
        self.assertFalse((outbox / "1-D-101.txt").exists())
        self.assertTrue((outbox / "keep.md").exists())

    def test_failed_seed_keeps_data_and_outbox_files(self):
        self.queue()
        outbox = loan_crm.outbox_dir(self.db)
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / "1-D-101.txt").write_text("sent earlier", encoding="utf-8")
        duplicate_id = loan_crm._DEALS + loan_crm._DEALS[:1]  # the last insert breaks the primary key
        with patch.object(loan_crm, "_DEALS", duplicate_id):
            with self.assertRaises(sqlite3.IntegrityError):
                loan_crm.seed(self.conn, TODAY)
        self.assertTrue((outbox / "1-D-101.txt").exists())
        self.assertEqual(len(loan_crm.list_deals(self.conn)), 8)
        self.assertEqual(len(loan_crm.list_actions(self.conn)), 1)

    def test_seed_restarts_action_ids(self):
        self.assertEqual(self.queue(), 1)
        loan_crm.seed(self.conn, TODAY)
        self.assertEqual(self.queue(), 1)


class DealTests(CrmTestCase):
    def test_list_deals_by_stage(self):
        ids = [d["id"] for d in loan_crm.list_deals(self.conn, "docs-outstanding")]
        self.assertEqual(ids, ["D-101", "D-106"])
        self.assertEqual(loan_crm.list_deals(self.conn, "no-such-stage"), [])

    def test_get_deal_includes_notes_log(self):
        nid = loan_crm.add_note(self.conn, "D-102", "pipeline-checker", "  Approval expires soon.  ")
        deal = loan_crm.get_deal(self.conn, "D-102")
        self.assertEqual(deal["client"], "Priya Nandakumar")
        self.assertEqual(len(deal["notes_log"]), 1)
        self.assertEqual(deal["notes_log"][0]["id"], nid)
        self.assertEqual(deal["notes_log"][0]["author"], "pipeline-checker")
        self.assertEqual(deal["notes_log"][0]["text"], "Approval expires soon.")

    def test_get_deal_unknown_raises_keyerror(self):
        with self.assertRaises(KeyError) as cm:
            loan_crm.get_deal(self.conn, "D-999")
        self.assertEqual(cm.exception.args[0], "unknown deal D-999")

    def test_add_note_errors(self):
        with self.assertRaises(KeyError):
            loan_crm.add_note(self.conn, "D-999", "x", "text")
        with self.assertRaises(ValueError):
            loan_crm.add_note(self.conn, "D-101", "x", "   ")


class QueueTests(CrmTestCase):
    def test_queue_valid_returns_id_1_pending(self):
        aid = self.queue()
        self.assertEqual(aid, 1)
        a = loan_crm.list_actions(self.conn)[0]
        self.assertEqual(a["status"], "pending")
        self.assertEqual(a["deal_id"], "D-101")
        self.assertEqual(a["recipient"], "alex.rivers@example.com")
        self.assertEqual(a["drafted_by"], "followup-writer")
        self.assertEqual(a["checked_by"], "compliance-checker")
        self.assertEqual(a["run_id"], RUN)
        self.assertRegex(a["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertIsNone(a["decided_by"])
        self.assertIsNone(a["sent_at"])

    def test_queue_recipient_compare_ignores_case_and_spaces(self):
        aid = self.queue(recipient="  Alex.Rivers@Example.com ")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["recipient"], "alex.rivers@example.com")
        self.assertEqual(aid, 1)

    def test_queue_sms_to_mobile_on_file(self):
        aid = self.queue(channel="sms", recipient="0400 000 101", subject="")
        self.assertEqual(aid, 1)
        with self.assertRaises(ValueError) as cm:
            self.queue(channel="sms", recipient="alex.rivers@example.com")
        self.assertIn("contact on file", str(cm.exception))

    def test_queue_to_other_recipient_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(recipient="someone@else.com")
        self.assertIn("contact on file", str(cm.exception))
        self.assertEqual(str(cm.exception), "recipient is not the contact on file for D-101")
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_queue_to_another_deals_contact_refused(self):
        with self.assertRaises(ValueError):
            self.queue(deal="D-101", recipient="grace.liu@example.com")

    def test_queue_empty_recipient_refused(self):
        with self.assertRaises(ValueError):
            self.queue(recipient="   ")

    def test_queue_bad_channel_refused(self):
        with self.assertRaises(ValueError):
            self.queue(channel="fax")

    def test_queue_empty_body_refused(self):
        with self.assertRaises(ValueError):
            self.queue(body="")
        with self.assertRaises(ValueError):
            self.queue(body="   \n ")

    def test_queue_body_length_limit(self):
        with self.assertRaises(ValueError):
            self.queue(body="x" * 2001)
        self.assertEqual(self.queue(body="x" * (2000 - len(SIGN) - 1) + " " + SIGN), 1)

    def test_queue_without_checked_by_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(checked_by="")
        self.assertIn("compliance check", str(cm.exception))
        with self.assertRaises(ValueError):
            self.queue(checked_by="   ")
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_queue_unknown_deal_raises_keyerror(self):
        with self.assertRaises(KeyError):
            self.queue(deal="D-999")


class LifecycleTests(CrmTestCase):
    def test_send_pending_refused(self):
        aid = self.queue()
        with self.assertRaises(ValueError) as cm:
            loan_crm.send_message(self.conn, aid)
        self.assertEqual(str(cm.exception), "action 1 has not been approved by a person (status: pending)")
        self.assertFalse(loan_crm.outbox_dir(self.db).exists() and any(loan_crm.outbox_dir(self.db).iterdir()))
        self.assertEqual(loan_crm.decision_status(self.conn, [aid]), {1: "pending"})

    def test_approve_then_send_writes_outbox_file(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver", "looks fine")
        a = loan_crm.list_actions(self.conn)[0]
        self.assertEqual((a["status"], a["decided_by"], a["decision_note"]), ("approved", "Approver", "looks fine"))
        self.assertRegex(a["decided_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        path = loan_crm.send_message(self.conn, aid)
        self.assertEqual(path, loan_crm.outbox_dir(self.db) / "1-D-101.txt")
        self.assertTrue(path.exists())
        text = path.read_text(encoding="utf-8")
        self.assertIn("To: alex.rivers@example.com", text)
        self.assertIn("Channel: email", text)
        self.assertIn("Subject: Documents needed", text)
        self.assertIn("Approved by: Approver", text)
        self.assertIn("Approved at: " + a["decided_at"], text)
        self.assertIn("Hi Alex, please send your payslips.", text)
        a = loan_crm.list_actions(self.conn)[0]
        self.assertEqual(a["status"], "sent")
        self.assertRegex(a["sent_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")

    def test_send_again_refused(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        loan_crm.send_message(self.conn, aid)
        with self.assertRaises(ValueError):
            loan_crm.send_message(self.conn, aid)

    def test_reject_then_send_refused(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "reject", "Approver", "too pushy")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["status"], "rejected")
        with self.assertRaises(ValueError) as cm:
            loan_crm.send_message(self.conn, aid)
        self.assertIn("not been approved", str(cm.exception))
        self.assertFalse((loan_crm.outbox_dir(self.db) / "1-D-101.txt").exists())

    def test_decide_twice_refused(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        with self.assertRaises(ValueError) as cm:
            loan_crm.decide(self.conn, aid, "reject", "Approver")
        self.assertEqual(str(cm.exception), "action 1 is already approved")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["status"], "approved")

    def test_decide_unknown_id_and_bad_decision(self):
        with self.assertRaises(KeyError):
            loan_crm.decide(self.conn, 99, "approve", "Approver")
        aid = self.queue()
        with self.assertRaises(ValueError):
            loan_crm.decide(self.conn, aid, "maybe", "Approver")
        self.assertEqual(loan_crm.decision_status(self.conn, [aid]), {1: "pending"})

    def _stale_then_real(self, stale):
        """Stand-in for _action_row: the first read is the stale row, later reads are real."""
        real = loan_crm._action_row
        calls = []

        def fake(conn, action_id):
            calls.append(action_id)
            return stale if len(calls) == 1 else real(conn, action_id)

        return patch.object(loan_crm, "_action_row", side_effect=fake)

    def test_decide_race_loses_cleanly(self):
        aid = self.queue()
        stale = self.conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone()  # still pending
        loan_crm.decide(self.conn, aid, "approve", "Approver", "first")
        with self._stale_then_real(stale):
            with self.assertRaises(ValueError) as cm:
                loan_crm.decide(self.conn, aid, "reject", "Someone else", "second")
        self.assertEqual(str(cm.exception), "action 1 is already approved")
        a = loan_crm.list_actions(self.conn)[0]
        self.assertEqual((a["status"], a["decided_by"], a["decision_note"]), ("approved", "Approver", "first"))
        self.assertEqual([e["event"] for e in loan_crm.get_log(self.conn, RUN)], ["queued", "decided"])

    def test_send_race_loses_cleanly(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        stale = self.conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone()  # still approved
        loan_crm.send_message(self.conn, aid)
        with self._stale_then_real(stale):
            with self.assertRaises(ValueError) as cm:
                loan_crm.send_message(self.conn, aid)
        self.assertEqual(str(cm.exception), "action 1 has not been approved by a person (status: sent)")
        self.assertEqual(loan_crm.list_actions(self.conn)[0]["status"], "sent")
        self.assertEqual([p.name for p in loan_crm.outbox_dir(self.db).iterdir()], ["1-D-101.txt"])
        self.assertEqual([e["event"] for e in loan_crm.get_log(self.conn, RUN)], ["queued", "decided", "sent"])

    def test_send_names_the_file_after_the_stored_id(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        path = loan_crm.send_message(self.conn, "01")  # SQLite matches "01" to row 1
        self.assertEqual(path.name, "1-D-101.txt")
        self.assertEqual([p.name for p in loan_crm.outbox_dir(self.db).iterdir()], ["1-D-101.txt"])
        self.assertIn("-> 1-D-101.txt", loan_crm.get_log(self.conn, RUN)[-1]["detail"])

    def test_send_unknown_id_raises_keyerror(self):
        with self.assertRaises(KeyError):
            loan_crm.send_message(self.conn, 99)

    def test_decision_status_unknown_ids(self):
        self.queue()
        self.assertEqual(loan_crm.decision_status(self.conn, [1, 99]), {1: "pending", 99: "unknown"})
        self.assertEqual(loan_crm.decision_status(self.conn, []), {})

    def test_list_actions_newest_first_and_filters(self):
        self.queue()
        loan_crm.queue_message(self.conn, "run-2", "D-106", "email", "sam.whitfield@example.com",
                               "ID needed", "Hi Sam\n" + SIGN, "followup-writer", "compliance-checker")
        self.queue(deal="D-102", recipient="priya.nandakumar@example.com")
        loan_crm.decide(self.conn, 1, "approve", "Approver")
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn)], [3, 2, 1])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, run_id=RUN)], [3, 1])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, status="pending")], [3, 2])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, run_id=RUN, status="approved")], [1])


class LogTests(CrmTestCase):
    def test_log_shows_queued_decided_sent_in_order(self):
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        loan_crm.send_message(self.conn, aid)
        events = loan_crm.get_log(self.conn, RUN)
        self.assertEqual([e["event"] for e in events], ["queued", "decided", "sent"])
        self.assertEqual(events[0]["actor"], "followup-writer")
        self.assertEqual(events[1]["actor"], "Approver")
        self.assertIn("#1", events[0]["detail"])
        self.assertTrue(all(e["run_id"] == RUN and e["ts"] for e in events))

    def test_log_event_and_get_log_filter_by_run(self):
        loan_crm.log_event(self.conn, "a", "mcp", "list_deals", "all")
        loan_crm.log_event(self.conn, "b", "mcp", "get_deal", "D-101")
        loan_crm.log_event(self.conn, "a", "mcp", "add_note")
        self.assertEqual([e["event"] for e in loan_crm.get_log(self.conn, "a")], ["list_deals", "add_note"])
        self.assertEqual(loan_crm.get_log(self.conn, "a")[1]["detail"], "")
        self.assertEqual(loan_crm.get_log(self.conn, "zzz"), [])

    def test_add_note_logs_event(self):
        loan_crm.add_note(self.conn, "D-101", "pipeline-checker", "Checked.")
        events = loan_crm.get_log(self.conn, "")
        self.assertEqual([e["event"] for e in events], ["note"])

    def test_failed_actions_are_not_logged(self):
        with self.assertRaises(ValueError):
            self.queue(recipient="someone@else.com")
        aid = self.queue()
        with self.assertRaises(ValueError):
            loan_crm.send_message(self.conn, aid)
        self.assertEqual([e["event"] for e in loan_crm.get_log(self.conn, RUN)], ["queued"])


# --- v2: guardrails ----------------------------------------------------------------

G = loan_crm.DEFAULT_GUARDRAILS


def good(extra=""):
    return ("Hi Alex, please send your payslips. " + extra).strip() + "\n" + SIGN


class ToolNamesTests(unittest.TestCase):
    def test_tools_tuple_is_exactly_the_shared_names(self):
        self.assertEqual(tool_names.TOOLS, (
            "list_deals", "get_deal", "add_note", "queue_message", "wait_for_decision", "send_message",
            "list_actions", "get_rules", "escalate", "propose_change", "apply_change", "pipeline_summary",
            "save_briefing", "save_call_task", "raise_dev_request"))

    def test_stages_constant(self):
        self.assertEqual(loan_crm.STAGES, (
            "lead", "application", "docs-outstanding", "submitted", "conditional-approval",
            "unconditional-approval", "settlement-booked", "settled"))


class CheckGuardrailsTests(unittest.TestCase):
    def check(self, body, channel="email", purpose="service", g=None):
        return loan_crm.check_guardrails(g or G, channel, purpose, body)

    def test_clean_service_email_has_no_violations(self):
        self.assertEqual(self.check(good()), [])

    def test_banned_phrase_names_the_phrase(self):
        self.assertEqual(self.check("Your approval is guaranteed\n" + SIGN), ["banned phrase 'guaranteed'"])

    def test_banned_phrase_is_case_insensitive_and_whole_word(self):
        self.assertEqual(self.check("Your approval is GUARANTEED.\n" + SIGN), ["banned phrase 'guaranteed'"])
        self.assertEqual(self.check("Please reply asap\n" + SIGN), ["banned phrase 'ASAP'"])
        g = dict(G, banned_phrases=["rate"])
        self.assertEqual(self.check("Our corporate plan, a separate rated product\n" + SIGN, g=g), [])
        self.assertEqual(self.check("The rate is fixed\n" + SIGN, g=g), ["banned phrase 'rate'"])

    def test_banned_phrase_matches_across_spaces_and_hyphens(self):
        self.assertEqual(self.check("You will be\napproved soon\n" + SIGN), ["banned phrase 'will be approved'"])
        self.assertEqual(self.check("You are pre-approved\n" + SIGN), ["banned phrase 'pre-approved'"])

    def test_a_hyphen_or_space_in_a_phrase_is_optional_in_the_text(self):
        for text in ("pre-approved", "pre approved", "preapproved", "Pre-Approved", "PRE  APPROVED", "pre-\napproved"):
            with self.subTest(text=text):
                self.assertEqual(self.check(f"You are {text} today\n" + SIGN), ["banned phrase 'pre-approved'"])
        for text in ("risk-free", "risk free", "riskfree"):
            with self.subTest(text=text):
                self.assertEqual(self.check(f"A {text} loan\n" + SIGN), ["banned phrase 'risk-free'"])
        self.assertEqual(self.check("the lowest-rate and the lowest rate\n" + SIGN), ["banned phrase 'lowest rate'"])
        self.assertEqual(self.check("no-credit-check loans\n" + SIGN), ["banned phrase 'no credit check'"])
        self.assertEqual(self.check("willbeapproved\n" + SIGN), ["banned phrase 'will be approved'"])

    def test_a_banned_phrase_may_end_in_s(self):
        self.assertEqual(self.check("Rates are guarantees\n" + SIGN), ["banned phrase 'guarantee'"])
        self.assertEqual(self.check("We guarantee it\n" + SIGN), ["banned phrase 'guarantee'"])
        self.assertEqual(self.check("It is guaranteed\n" + SIGN), ["banned phrase 'guaranteed'"])  # not also 'guarantee'
        self.assertEqual(self.check("Our lowest rates\n" + SIGN), ["banned phrase 'lowest rate'"])
        self.assertEqual(self.check("Our guaranteeing team\n" + SIGN), [])  # a longer word is not the phrase

    def test_asap_with_dots_and_any_case(self):
        for text in ("ASAP", "asap", "A.S.A.P.", "A.S.A.P", "a.s.a.p", "As.A.P", "ASAP,", "(asap)"):
            with self.subTest(text=text):
                self.assertEqual(self.check(f"Reply {text} please\n" + SIGN), ["banned phrase 'ASAP'"])
        for text in ("asaph", "casap", "asapx", "sasap", "asap_x"):  # a longer word is not the phrase
            with self.subTest(text=text):
                self.assertEqual(self.check(f"Reply {text} please\n" + SIGN), [])

    def test_phrases_with_symbols_and_the_spelling_in_the_message(self):
        g = dict(G, banned_phrases=["100% sure", "best-ever deal"])
        self.assertEqual(self.check("we are 100%  sure\n" + SIGN, g=g), ["banned phrase '100% sure'"])
        self.assertEqual(self.check("the best ever deal\n" + SIGN, g=g), ["banned phrase 'best-ever deal'"])
        self.assertEqual(self.check("the best deal ever\n" + SIGN, g=g), [])

    def test_each_banned_phrase_is_reported(self):
        out = self.check("A guaranteed, risk-free loan\n" + SIGN)
        self.assertEqual(out, ["banned phrase 'guaranteed'", "banned phrase 'risk-free'"])

    def test_sms_length(self):
        body = "a" * (301 - len(SIGN) - 1) + " " + SIGN
        self.assertEqual(len(body), 301)
        self.assertEqual(self.check(body, channel="sms"), ["SMS is 301 characters; the limit is 300"])
        self.assertEqual(self.check(body[1:], channel="sms"), [])
        self.assertEqual(self.check(body), [])  # the same text as an email is only a few words

    def test_email_word_limit(self):
        ok = " ".join(["word"] * 118) + " " + SIGN  # 120 words with the two-word sign-off
        self.assertEqual(self.check(ok), [])
        too_long = " ".join(["word"] * 119) + " " + SIGN
        self.assertEqual(self.check(too_long), ["email is 121 words; the limit is 120"])
        short_words = " ".join(["w"] * 119) + " " + SIGN  # 121 words but only 249 characters
        self.assertEqual(self.check(short_words, channel="sms"), [])  # words only limit emails

    def test_sign_off_required(self):
        self.assertEqual(self.check("Hi Alex, please send your payslips."), ["missing sign-off 'Demo Broker'"])
        g = dict(G, sign_off="Another Broker")
        self.assertEqual(self.check(good(), g=g), ["missing sign-off 'Another Broker'"])

    def test_long_numbers_blocked(self):
        msg = "looks like an account, tax or ID number"
        self.assertEqual(self.check(good("Your account 12345678")), [msg])
        self.assertEqual(self.check(good("Ref 1234567890123")), [msg])
        self.assertEqual(self.check(good("TFN 123 456 789")), [msg])
        self.assertEqual(self.check(good("Ref 1234567")), [])
        self.assertEqual(self.check(good("Loan of $620000 at 6 percent")), [])

    def test_numbers_with_hyphens_or_two_blocks_are_blocked_too(self):
        msg = "looks like an account, tax or ID number"
        for text in ("123-456-789", "123 456 789", "1234 5678", "1234-5678", "Card 4111 1111 1111 1111",
                     "BSB 062-000 acct 1234 5678"):
            with self.subTest(text=text):
                self.assertEqual(self.check(good(f"Your number is {text}.")), [msg])

    def test_a_mobile_number_in_a_body_is_blocked(self):
        msg = "looks like an account, tax or ID number"
        for text in ("0400 000 101", "0400-000-101", "0400000101", "+61 400 000 101", "1300 123 456"):
            with self.subTest(text=text):
                self.assertEqual(self.check(good(f"Call me on {text} today")), [msg])
                self.assertEqual(self.check(good(f"Call me on {text} today"), channel="sms"), [msg])

    def test_dates_do_not_trip_the_number_rule(self):
        self.assertEqual(self.check(good("Settlement is due 2026-12-17")), [])
        self.assertEqual(self.check(good("Please reply by 17/12/2026")), [])
        self.assertEqual(self.check(good("On 17.12.2026 or 2026/12/17")), [])

    def test_date_times_and_small_numbers_do_not_trip_the_number_rule(self):
        for text in ("2026-12-17T09:30:00", "2026-12-17 09:30:00", "2026-12-17T09:30:00+10:00", "17/12/2026 09:30",
                     "17 Dec 2026", "financial year 2026-2027", "FY 2026 2027", "1,250,000 dollars", "$845,000",
                     "3 months of statements", "Call 13 14 50", "room 12 and 345"):
            with self.subTest(text=text):
                self.assertEqual(self.check(good(f"Due {text} please")), [])

    def test_number_rule_can_be_switched_off(self):
        self.assertEqual(self.check(good("account 12345678"), g=dict(G, block_id_numbers=False)), [])

    def test_marketing_needs_the_channel_opt_out(self):
        self.assertEqual(self.check(good(), channel="sms", purpose="marketing"),
                         ["marketing message without the opt-out text 'STOP'"])
        self.assertEqual(self.check(good("Reply STOP to opt out"), channel="sms", purpose="marketing"), [])
        self.assertEqual(self.check(good("reply stop to opt out"), channel="sms", purpose="marketing"), [])
        self.assertEqual(self.check(good(), purpose="marketing"),
                         ["marketing message without the opt-out text 'unsubscribe'"])
        self.assertEqual(self.check(good("Click to Unsubscribe"), purpose="marketing"), [])
        self.assertEqual(self.check(good(), channel="sms", purpose="service"), [])

    def test_violations_are_collected_in_a_fixed_order(self):
        out = self.check("Guaranteed! account 12345678", channel="sms", purpose="marketing")
        self.assertEqual(out, ["banned phrase 'guaranteed'", "missing sign-off 'Demo Broker'",
                               "looks like an account, tax or ID number",
                               "marketing message without the opt-out text 'STOP'"])

    def test_check_does_not_change_its_inputs(self):
        before = json.dumps(G, sort_keys=True)
        self.check("Guaranteed")
        self.assertEqual(json.dumps(G, sort_keys=True), before)


class LoadGuardrailsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.file = self.dir / "guardrails.json"

    def write(self, data, raw=False):
        self.file.write_text(data if raw else json.dumps(data), encoding="utf-8")

    def test_missing_file_gives_the_defaults(self):
        g = loan_crm.load_guardrails(self.dir)
        self.assertEqual(g, loan_crm.DEFAULT_GUARDRAILS)
        g["banned_phrases"].append("x")
        g["marketing_opt_out"]["sms"] = "changed"
        self.assertNotIn("x", loan_crm.DEFAULT_GUARDRAILS["banned_phrases"])
        self.assertEqual(loan_crm.DEFAULT_GUARDRAILS["marketing_opt_out"]["sms"], "STOP")

    def test_planner_file_matches_the_defaults(self):
        shipped = loan_crm.load_guardrails(RULES_DIR)
        self.assertEqual(shipped, loan_crm.DEFAULT_GUARDRAILS)
        raw = json.loads((RULES_DIR / "guardrails.json").read_text(encoding="utf-8"))
        self.assertIn("_about", raw)
        self.assertNotIn("_about", shipped)
        self.assertEqual({k: v for k, v in raw.items() if not k.startswith("_")}, shipped)

    def test_default_values(self):
        d = loan_crm.DEFAULT_GUARDRAILS
        self.assertEqual((d["cooldown_days"], d["sign_off"], d["sms_max_chars"], d["email_max_words"],
                          d["block_id_numbers"], d["marketing_opt_out"]),
                         (3, "Demo Broker", 300, 120, True, {"email": "unsubscribe", "sms": "STOP"}))
        self.assertIn("guaranteed", d["banned_phrases"])

    def test_keys_starting_with_underscore_are_ignored(self):
        self.write({"_about": "x", "_anything": [1, 2], "sms_max_chars": 160})
        g = loan_crm.load_guardrails(self.dir)
        self.assertEqual(g["sms_max_chars"], 160)
        self.assertFalse([k for k in g if k.startswith("_")])

    def test_missing_keys_keep_their_default(self):
        self.write({"cooldown_days": 7})
        g = loan_crm.load_guardrails(self.dir)
        self.assertEqual(g["cooldown_days"], 7)
        self.assertEqual(g["sign_off"], "Demo Broker")
        self.assertEqual(g["banned_phrases"], loan_crm.DEFAULT_GUARDRAILS["banned_phrases"])

    def test_editing_the_file_changes_the_next_load(self):
        self.write({"sms_max_chars": 100})
        self.assertEqual(loan_crm.load_guardrails(self.dir)["sms_max_chars"], 100)
        self.write({"sms_max_chars": 200})
        self.assertEqual(loan_crm.load_guardrails(self.dir)["sms_max_chars"], 200)

    def test_file_saved_with_a_byte_order_mark_loads(self):
        self.file.write_bytes(b"\xef\xbb\xbf" + json.dumps({"cooldown_days": 5}).encode("utf-8"))
        self.assertEqual(loan_crm.load_guardrails(self.dir)["cooldown_days"], 5)

    def assert_invalid(self, data=None, raw=None):
        if raw is not None:
            self.write(raw, raw=True)
        else:
            self.write(data)
        with self.assertRaises(ValueError) as cm:
            loan_crm.load_guardrails(self.dir)
        msg = str(cm.exception)
        self.assertTrue(msg.startswith("guardrails.json is not valid: "), msg)
        self.assertTrue(msg.endswith("; nothing can be queued until it is fixed"), msg)
        return msg

    def test_broken_json_fails_closed(self):
        self.assert_invalid(raw="{ not json")
        self.assert_invalid(raw="")

    def test_top_level_must_be_an_object(self):
        self.assert_invalid(["cooldown_days"])

    def test_wrong_types_are_refused_and_named(self):
        for key, bad in (("cooldown_days", "3"), ("cooldown_days", True), ("cooldown_days", -1),
                         ("cooldown_days", 1.5), ("sign_off", 5), ("sms_max_chars", "300"),
                         ("sms_max_chars", 0), ("email_max_words", None), ("email_max_words", False),
                         ("banned_phrases", "guaranteed"), ("banned_phrases", ["ok", 3]),
                         ("banned_phrases", [""]), ("block_id_numbers", "yes"), ("block_id_numbers", 1),
                         ("marketing_opt_out", ["STOP"]), ("marketing_opt_out", {"sms": 5}),
                         ("marketing_opt_out", {"sms": ""})):
            with self.subTest(key=key, bad=bad):
                self.assertIn(key, self.assert_invalid({key: bad}))

    def test_an_empty_sign_off_or_no_banned_phrases_fails_closed(self):
        # emptying either would silently switch a rule off, so the file is refused instead
        for key, bad in (("sign_off", ""), ("sign_off", "   "), ("banned_phrases", []), ("banned_phrases", ["  "])):
            with self.subTest(key=key, bad=bad):
                self.assertIn(key, self.assert_invalid({key: bad}))

    def test_a_banned_phrase_with_no_letter_or_digit_fails_closed(self):
        # "-" would match nothing, so a list holding it looks like a rule but blocks nothing
        for bad in (["-"], ["guaranteed", "--"], ["!!!"], [" - "], ["_"], ["(), "]):
            with self.subTest(bad=bad):
                self.assertIn("banned_phrases", self.assert_invalid({"banned_phrases": bad}))
        self.write({"banned_phrases": ["100%", "pre-approved", "No. 1"]})
        self.assertEqual(loan_crm.load_guardrails(self.dir)["banned_phrases"], ["100%", "pre-approved", "No. 1"])

    def test_the_planner_file_passes_the_fail_closed_rules(self):
        g = loan_crm.load_guardrails(RULES_DIR)
        self.assertTrue(g["sign_off"].strip())
        self.assertEqual(len(g["banned_phrases"]), 8)

    def test_underscore_keys_are_not_type_checked_but_known_keys_still_are(self):
        self.assert_invalid({"_about": 5, "sms_max_chars": "x"})

    def test_a_directory_in_place_of_the_file_fails_closed(self):
        self.file.mkdir()
        with self.assertRaises(ValueError) as cm:
            loan_crm.load_guardrails(self.dir)
        self.assertTrue(str(cm.exception).startswith("guardrails.json is not valid: "))


class QueueGuardrailTests(CrmTestCase):
    def test_banned_phrase_refused_and_nothing_queued(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(body="Your approval is guaranteed\n" + SIGN)
        self.assertEqual(str(cm.exception), "guardrail: banned phrase 'guaranteed'")
        self.assertEqual(loan_crm.list_actions(self.conn), [])
        self.assertEqual(self.events(), [])

    def test_every_violation_is_named_in_one_error(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(body="Guaranteed, account 12345678")
        self.assertEqual(str(cm.exception), "guardrail: banned phrase 'guaranteed'; missing sign-off 'Demo Broker'; "
                                            "looks like an account, tax or ID number")

    def test_sms_over_limit_and_email_over_limit_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(channel="sms", recipient="0400 000 101", body="a" * 289 + " " + SIGN)
        self.assertIn("SMS is 301 characters; the limit is 300", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            self.queue(body=" ".join(["w"] * 119) + " " + SIGN)
        self.assertIn("email is 121 words; the limit is 120", str(cm.exception))

    def test_existing_checks_run_before_guardrails(self):
        with self.assertRaises(ValueError) as cm:
            self.queue(recipient="someone@else.com", body="guaranteed")
        self.assertEqual(str(cm.exception), "recipient is not the contact on file for D-101")
        with self.assertRaises(ValueError) as cm:
            self.queue(checked_by="", body="guaranteed")
        self.assertIn("compliance check", str(cm.exception))

    def test_purpose_must_be_service_or_marketing(self):
        with self.assertRaises(ValueError):
            loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", "s", good(),
                                   "a", "b", purpose="promo")
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_purpose_defaults_to_service_and_is_stored(self):
        aid = self.queue()
        a = self.action(aid)
        self.assertEqual((a["kind"], a["purpose"]), ("message", "service"))
        self.assertEqual((a["field"], a["old_value"], a["new_value"], a["applied_at"]), (None, None, None, None))

    def test_marketing_needs_opt_out_text(self):
        with self.assertRaises(ValueError) as cm:
            loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", "News",
                                   good("A new product."), "followup-writer", "compliance-checker",
                                   purpose="marketing")
        self.assertEqual(str(cm.exception),
                         "guardrail: marketing message without the opt-out text 'unsubscribe'")
        aid = loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", "News",
                                     good("A new product. Unsubscribe any time."), "followup-writer",
                                     "compliance-checker", purpose="marketing")
        self.assertEqual(self.action(aid)["purpose"], "marketing")

    def test_guardrails_argument_is_used_instead_of_the_defaults(self):
        body = "a" * 290 + " " + SIGN
        mobile = "0400 000 101"
        with self.assertRaises(ValueError):
            self.queue(channel="sms", recipient=mobile, body=body)
        loose = dict(G, sms_max_chars=400)
        aid = loan_crm.queue_message(self.conn, RUN, "D-101", "sms", mobile, "", body, "w", "c", guardrails=loose)
        self.assertEqual(self.action(aid)["status"], "pending")

    def test_second_message_to_the_same_deal_is_refused_by_the_cooldown(self):
        first = self.queue()
        day = self.action(first)["created_at"][:10]
        with self.assertRaises(ValueError) as cm:
            self.queue()
        self.assertEqual(str(cm.exception), f"guardrail: D-101 already has a message pending since {day}; "
                                            "one message per deal every 3 days")
        self.assertEqual(len(loan_crm.list_actions(self.conn)), 1)

    def test_the_cooldown_wording_follows_the_status(self):
        first = self.queue()
        loan_crm.decide(self.conn, first, "approve", "Approver")
        approved_day = self.action(first)["decided_at"][:10]
        with self.assertRaises(ValueError) as cm:
            self.queue()
        self.assertEqual(str(cm.exception), f"guardrail: D-101 already has a message approved on {approved_day}; "
                                            "one message per deal every 3 days")
        loan_crm.send_message(self.conn, first)
        sent_day = self.action(first)["sent_at"][:10]
        with self.assertRaises(ValueError) as cm:
            self.queue()
        self.assertEqual(str(cm.exception), f"guardrail: D-101 already has a message sent on {sent_day}; "
                                            "one message per deal every 3 days")

    def test_the_cooldown_counts_from_the_time_it_was_sent(self):
        first = self.queue()
        loan_crm.decide(self.conn, first, "approve", "Approver")
        loan_crm.send_message(self.conn, first)
        # drafted 5 days ago but only sent just now: the client got it today, so the cooldown runs from today
        self.conn.execute("UPDATE actions SET created_at = ? WHERE id = ?", (ago(days=5), first))
        self.conn.commit()
        with self.assertRaises(ValueError) as cm:
            self.queue()
        self.assertIn("already has a message sent on", str(cm.exception))
        # sent 4 days ago: outside the 3 day window
        self.conn.execute("UPDATE actions SET sent_at = ? WHERE id = ?", (ago(days=4), first))
        self.conn.commit()
        self.assertEqual(self.queue(), first + 1)

    def test_cooldown_is_per_deal_and_counts_pending_approved_and_sent(self):
        first = self.queue()
        self.queue(deal="D-106", recipient="sam.whitfield@example.com")  # another deal is fine
        loan_crm.decide(self.conn, first, "approve", "Approver")
        with self.assertRaises(ValueError):
            self.queue()
        loan_crm.send_message(self.conn, first)
        with self.assertRaises(ValueError):
            self.queue(channel="sms", recipient="0400 000 101")  # the other channel counts too

    def test_rejected_message_does_not_count_for_the_cooldown(self):
        first = self.queue()
        loan_crm.decide(self.conn, first, "reject", "Approver", "no")
        self.assertEqual(self.queue(), first + 1)

    def test_old_message_does_not_count_and_the_window_is_in_days(self):
        first = self.queue()
        self.conn.execute("UPDATE actions SET created_at = ? WHERE id = ?", (ago(days=4), first))
        self.conn.commit()
        second = self.queue()  # 4 days ago is outside 3 days
        self.conn.execute("UPDATE actions SET created_at = ? WHERE id = ?", (ago(days=2), second))
        self.conn.commit()
        with self.assertRaises(ValueError):
            self.queue()
        wide = dict(G, cooldown_days=1)  # 2 days ago is outside a 1 day window
        aid = loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", "s", good(),
                                     "w", "c", guardrails=wide)
        self.assertEqual(self.action(aid)["status"], "pending")

    def test_cooldown_of_zero_days_switches_it_off(self):
        self.queue()
        off = dict(G, cooldown_days=0)
        aid = loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", "s", good(),
                                     "w", "c", guardrails=off)
        self.assertEqual(aid, 2)

    def test_a_change_does_not_count_as_a_message_for_the_cooldown(self):
        pid = loan_crm.propose_change(self.conn, RUN, "D-101", "docs_outstanding", "", "all docs in", "pipeline-checker")
        self.assertEqual(pid, 1)
        self.assertEqual(self.queue(), 2)

    def test_guardrail_violation_is_reported_before_the_cooldown(self):
        self.queue()
        with self.assertRaises(ValueError) as cm:
            self.queue(body="guaranteed\n" + SIGN)
        self.assertEqual(str(cm.exception), "guardrail: banned phrase 'guaranteed'")


# --- v2: schema migration ----------------------------------------------------------

class MigrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "team" / "old.db"
        self.db.parent.mkdir(parents=True)
        raw = sqlite3.connect(str(self.db))
        raw.executescript(OLD_SCHEMA)
        raw.execute("INSERT INTO deals (id, client, contact_email, contact_mobile, broker, stage, lender, "
                    "loan_amount, docs_outstanding, last_contact, approval_expires, settlement_date, notes) "
                    "VALUES ('D-101', 'Alex Rivers', 'alex.rivers@example.com', '0400 000 101', 'Demo Broker', "
                    "'docs-outstanding', 'Lender A', 620000, 'payslips', '2026-12-08', NULL, NULL, 'n')")
        raw.execute("INSERT INTO deals (id, client, contact_email, contact_mobile, broker, stage, lender, "
                    "loan_amount, docs_outstanding, last_contact, approval_expires, settlement_date, notes) "
                    "VALUES ('D-105', 'Grace Liu', 'grace.liu@example.com', '0400 000 105', 'Demo Broker', "
                    "'submitted', 'Lender C', 530000, '', '2026-12-12', NULL, NULL, 'n')")
        raw.execute("INSERT INTO actions (run_id, deal_id, channel, recipient, subject, body, drafted_by, "
                    "checked_by, check_note, status, created_at) VALUES ('old-run', 'D-106', 'email', "
                    "'sam.whitfield@example.com', 'Old', 'Old body', 'w', 'c', '', 'sent', '2026-12-13T09:00:00')")
        raw.commit()
        raw.close()

    def columns(self, conn, table):
        return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]

    def test_connect_adds_the_new_columns_and_tables(self):
        conn = loan_crm.connect(self.db)
        self.addCleanup(conn.close)
        cols = self.columns(conn, "actions")
        for c in ("kind", "purpose", "field", "old_value", "new_value", "applied_at",
                  "ticket_key", "ticket_url", "ticket_error", "ticket_at"):
            self.assertIn(c, cols)
        names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"escalations", "briefings", "call_tasks"} <= names)
        for table, expect in (("escalations", ["id", "run_id", "deal_id", "raised_by", "kind", "reason", "status",
                                                "created_at", "resolved_by", "resolved_at", "resolution_note"]),
                              ("briefings", ["id", "run_id", "title", "body", "created_at"]),
                              ("call_tasks", ["id", "run_id", "deal_id", "reason", "talking_points", "priority",
                                              "status", "created_at", "done_by", "done_at"])):
            self.assertEqual(self.columns(conn, table), expect)

    def test_old_rows_read_as_service_messages(self):
        conn = loan_crm.connect(self.db)
        self.addCleanup(conn.close)
        old = loan_crm.list_actions(conn)[0]
        self.assertEqual((old["kind"], old["purpose"], old["status"]), ("message", "service", "sent"))
        self.assertIsNone(old["field"])

    def test_migration_is_idempotent(self):
        for _ in range(3):
            conn = loan_crm.connect(self.db)
            conn.close()
        conn = loan_crm.connect(self.db)
        self.addCleanup(conn.close)
        loan_crm.init_db(conn)
        cols = self.columns(conn, "actions")
        self.assertEqual(len(cols), len(set(cols)))
        self.assertEqual(len(loan_crm.list_actions(conn)), 1)

    def test_a_fresh_database_has_the_same_action_columns_as_a_migrated_one(self):
        migrated = loan_crm.connect(self.db)
        self.addCleanup(migrated.close)
        fresh = loan_crm.connect(Path(self._tmp.name) / "fresh.db")
        self.addCleanup(fresh.close)
        self.assertEqual(sorted(self.columns(migrated, "actions")), sorted(self.columns(fresh, "actions")))

    def test_queue_and_propose_work_after_migrating(self):
        conn = loan_crm.connect(self.db)
        self.addCleanup(conn.close)
        aid = loan_crm.queue_message(conn, "r", "D-101", "email", "alex.rivers@example.com", "Docs", good(), "w", "c")
        pid = loan_crm.propose_change(conn, "r", "D-105", "stage", "conditional-approval", "Lender emailed", "p")
        self.assertEqual((aid, pid), (2, 3))
        loan_crm.decide(conn, pid, "approve", "Approver")
        self.assertEqual(loan_crm.apply_change(conn, pid)["new_value"], "conditional-approval")
        self.assertEqual(loan_crm.get_deal(conn, "D-105")["stage"], "conditional-approval")
        self.assertEqual(loan_crm.escalate(conn, "r", "D-101", "bot", "other", "check"), 1)

    def test_a_migrated_database_can_be_reseeded(self):
        conn = loan_crm.connect(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(loan_crm.seed(conn, TODAY), 8)
        self.assertEqual(loan_crm.list_actions(conn), [])


# --- v2: seed, deal memory ---------------------------------------------------------

class SeedV2Tests(CrmTestCase):
    def test_d105_notes_say_the_lender_approved_yesterday(self):
        deal = loan_crm.get_deal(self.conn, "D-105")
        self.assertEqual(deal["notes"], "Lender C emailed a conditional approval on 2026-12-13. "
                                        "CRM stage not updated yet.")
        self.assertEqual(deal["stage"], "submitted")
        self.assertEqual(len(loan_crm.list_deals(self.conn)), 8)

    def test_seed_wipes_the_new_tables_and_briefing_files_only(self):
        loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "x")
        loan_crm.save_briefing(self.conn, RUN, "Title", "Body")
        loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        folder = self.db.parent / "briefings"
        (folder / "notes.txt").write_text("keep", encoding="utf-8")
        self.assertEqual(len(list(folder.glob("*.md"))), 1)
        loan_crm.seed(self.conn, TODAY)
        self.assertEqual(loan_crm.list_escalations(self.conn, ""), [])
        self.assertIsNone(loan_crm.latest_briefing(self.conn))
        self.assertEqual(loan_crm.list_call_tasks(self.conn, ""), [])
        self.assertEqual(list(folder.glob("*.md")), [])
        self.assertTrue((folder / "notes.txt").exists())

    def test_seed_restarts_the_new_tables_ids(self):
        self.assertEqual(loan_crm.escalate(self.conn, RUN, "", "bot", "other", "x"), 1)
        self.assertEqual(loan_crm.save_briefing(self.conn, RUN, "T", "B"), 1)
        self.assertEqual(loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t"), 1)
        loan_crm.seed(self.conn, TODAY)
        self.assertEqual(loan_crm.escalate(self.conn, RUN, "", "bot", "other", "x"), 1)
        self.assertEqual(loan_crm.save_briefing(self.conn, RUN, "T", "B"), 1)
        self.assertEqual(loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t"), 1)

    def test_failed_seed_keeps_the_new_tables(self):
        loan_crm.escalate(self.conn, RUN, "", "bot", "other", "keep me")
        loan_crm.save_briefing(self.conn, RUN, "T", "B")
        with patch.object(loan_crm, "_DEALS", loan_crm._DEALS + loan_crm._DEALS[:1]):
            with self.assertRaises(sqlite3.IntegrityError):
                loan_crm.seed(self.conn, TODAY)
        self.assertEqual(len(loan_crm.list_escalations(self.conn)), 1)
        self.assertEqual(len(list((self.db.parent / "briefings").glob("*.md"))), 1)


class DealMemoryTests(CrmTestCase):
    def test_get_deal_recent_actions_empty_then_filled(self):
        self.assertEqual(loan_crm.get_deal(self.conn, "D-101")["recent_actions"], [])
        aid = self.queue()
        loan_crm.decide(self.conn, aid, "approve", "Approver", "fine")
        recent = loan_crm.get_deal(self.conn, "D-101")["recent_actions"]
        self.assertEqual(len(recent), 1)
        self.assertEqual(set(recent[0]), {"id", "kind", "status", "subject", "field", "new_value",
                                          "decision_note", "created_at", "decided_at"})
        self.assertEqual((recent[0]["id"], recent[0]["kind"], recent[0]["status"], recent[0]["subject"],
                          recent[0]["decision_note"]), (aid, "message", "approved", "Documents needed", "fine"))

    def test_recent_actions_keeps_the_last_five_newest_first_for_that_deal_only(self):
        loose = dict(G, cooldown_days=0)
        ids = [loan_crm.queue_message(self.conn, RUN, "D-101", "email", "alex.rivers@example.com", f"S{i}", good(),
                                      "w", "c", guardrails=loose) for i in range(6)]
        self.queue(deal="D-106", recipient="sam.whitfield@example.com")
        recent = loan_crm.get_deal(self.conn, "D-101")["recent_actions"]
        self.assertEqual([r["id"] for r in recent], list(reversed(ids))[:5])

    def test_recent_actions_include_changes_with_field_and_value(self):
        pid = loan_crm.propose_change(self.conn, RUN, "D-105", "stage", "conditional-approval", "why", "pc")
        r = loan_crm.get_deal(self.conn, "D-105")["recent_actions"][0]
        self.assertEqual((r["id"], r["kind"], r["status"], r["field"], r["new_value"], r["subject"]),
                         (pid, "change", "pending", "stage", "conditional-approval", "Change stage"))

    def test_list_actions_kind_filter(self):
        m = self.queue()
        c = loan_crm.propose_change(self.conn, RUN, "D-105", "stage", "conditional-approval", "why", "pc")
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn)], [c, m])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, kind="change")], [c])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, kind="message")], [m])
        self.assertEqual([a["id"] for a in loan_crm.list_actions(self.conn, status="pending", kind="change")], [c])
        self.assertEqual(loan_crm.list_actions(self.conn, run_id="nope", kind="change"), [])


# --- v2: CRM change proposals ------------------------------------------------------

class ChangeTests(CrmTestCase):
    def propose(self, deal="D-105", field="stage", value="conditional-approval", reason="Lender C emailed it",
                by="pipeline-checker"):
        return loan_crm.propose_change(self.conn, RUN, deal, field, value, reason, by)

    def approved(self, **kw):
        aid = self.propose(**kw)
        loan_crm.decide(self.conn, aid, "approve", "Approver", "ok")
        return aid

    def stage(self, deal="D-105"):
        return loan_crm.get_deal(self.conn, deal)["stage"]

    def test_propose_creates_a_pending_change_card(self):
        aid = self.propose()
        a = self.action(aid)
        self.assertEqual((a["kind"], a["channel"], a["recipient"], a["subject"], a["body"], a["status"]),
                         ("change", "crm", "", "Change stage", "Lender C emailed it", "pending"))
        self.assertEqual((a["deal_id"], a["field"], a["old_value"], a["new_value"], a["run_id"], a["drafted_by"]),
                         ("D-105", "stage", "submitted", "conditional-approval", RUN, "pipeline-checker"))
        self.assertEqual(a["purpose"], "service")
        self.assertRegex(a["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(self.stage(), "submitted")  # nothing changes until a person approves and apply runs
        self.assertEqual(self.events(), ["change-proposed"])

    def test_propose_unknown_deal_and_bad_field(self):
        with self.assertRaises(KeyError):
            self.propose(deal="D-999")
        with self.assertRaises(ValueError) as cm:
            self.propose(field="client")
        for f in ("stage", "settlement_date", "docs_outstanding"):
            self.assertIn(f, str(cm.exception))
        with self.assertRaises(ValueError):
            self.propose(field="")
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_stage_must_be_one_of_the_stages(self):
        with self.assertRaises(ValueError) as cm:
            self.propose(value="approved-ish")
        self.assertIn("stage", str(cm.exception))
        with self.assertRaises(ValueError):
            self.propose(value="")
        self.assertEqual(self.propose(value="unconditional-approval"), 1)

    def test_settlement_date_must_be_a_calendar_date_in_iso_form(self):
        for bad in ("2026-13-01", "2026-02-30", "17/12/2026", "20261217", "2026-W51-3", "tomorrow", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.propose(deal="D-107", field="settlement_date", value=bad)
        aid = self.propose(deal="D-107", field="settlement_date", value="2026-12-30")
        a = self.action(aid)
        self.assertEqual((a["old_value"], a["new_value"], a["subject"]), ("", "2026-12-30", "Change settlement_date"))

    def test_docs_outstanding_limit_and_empty_value(self):
        with self.assertRaises(ValueError):
            self.propose(deal="D-101", field="docs_outstanding", value="x" * 201)
        self.assertEqual(self.propose(deal="D-101", field="docs_outstanding", value="x" * 200), 1)
        aid = self.propose(deal="D-106", field="docs_outstanding", value="", reason="ID received")
        self.assertEqual(self.action(aid)["new_value"], "")

    def test_value_equal_to_current_is_refused(self):
        with self.assertRaises(ValueError) as cm:
            self.propose(value="submitted")
        self.assertEqual(str(cm.exception), "D-105 stage is already submitted")
        with self.assertRaises(ValueError):
            self.propose(deal="D-103", field="docs_outstanding", value="")  # already empty
        aid = self.approved()
        loan_crm.apply_change(self.conn, aid)
        with self.assertRaises(ValueError) as cm:
            self.propose(value="conditional-approval")
        self.assertEqual(str(cm.exception), "D-105 stage is already conditional-approval")

    def test_empty_reason_refused(self):
        for reason in ("", "   ", None):
            with self.assertRaises(ValueError):
                self.propose(reason=reason)
        self.assertEqual(loan_crm.list_actions(self.conn), [])

    def test_second_pending_change_for_the_same_deal_and_field_refused(self):
        first = self.propose()
        with self.assertRaises(ValueError) as cm:
            self.propose(value="unconditional-approval")
        self.assertIn("pending", str(cm.exception))
        self.assertIn(f"#{first}", str(cm.exception))
        self.propose(deal="D-105", field="docs_outstanding", value="ID", reason="r")  # other field is fine
        self.propose(deal="D-106", value="submitted")  # other deal is fine
        loan_crm.decide(self.conn, first, "reject", "Approver", "no")
        self.assertEqual(self.propose(value="unconditional-approval"), first + 3)  # rejected no longer blocks

    def test_approve_then_apply_updates_the_deal(self):
        aid = self.approved()
        self.assertEqual(self.stage(), "submitted")  # approving alone does not change the deal
        out = loan_crm.apply_change(self.conn, aid)
        self.assertEqual(out, {"deal_id": "D-105", "field": "stage", "old_value": "submitted",
                               "new_value": "conditional-approval"})
        self.assertEqual(self.stage(), "conditional-approval")
        a = self.action(aid)
        self.assertEqual((a["status"], a["decided_by"]), ("applied", "Approver"))
        self.assertRegex(a["applied_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(self.events(), ["change-proposed", "decided", "change-applied"])
        self.assertEqual(loan_crm.get_deal(self.conn, "D-105")["recent_actions"][0]["status"], "applied")

    def test_apply_sets_a_date_and_clears_docs(self):
        d = self.approved(deal="D-107", field="settlement_date", value="2026-12-30")
        loan_crm.apply_change(self.conn, d)
        self.assertEqual(loan_crm.get_deal(self.conn, "D-107")["settlement_date"], "2026-12-30")
        c = self.approved(deal="D-101", field="docs_outstanding", value="", reason="all received")
        out = loan_crm.apply_change(self.conn, c)
        self.assertEqual((out["old_value"], out["new_value"]), ("2 recent payslips, 3 months bank statements", ""))
        self.assertEqual(loan_crm.get_deal(self.conn, "D-101")["docs_outstanding"], "")

    def test_apply_twice_refused(self):
        aid = self.approved()
        loan_crm.apply_change(self.conn, aid)
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, aid)
        self.assertEqual(str(cm.exception), f"action {aid} has not been approved by a person (status: applied)")

    def test_apply_refused_unless_approved(self):
        aid = self.propose()
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, aid)
        self.assertEqual(str(cm.exception), f"action {aid} has not been approved by a person (status: pending)")
        loan_crm.decide(self.conn, aid, "reject", "Approver", "no")
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, aid)
        self.assertIn("(status: rejected)", str(cm.exception))
        self.assertEqual(self.stage(), "submitted")

    def test_apply_unknown_action_and_message_action(self):
        with self.assertRaises(KeyError):
            loan_crm.apply_change(self.conn, 99)
        m = self.queue()
        loan_crm.decide(self.conn, m, "approve", "Approver")
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, m)
        self.assertEqual(str(cm.exception), f"action {m} is a message; use send_message")
        self.assertEqual(self.action(m)["status"], "approved")

    def test_apply_refused_when_the_field_changed_since_the_proposal(self):
        aid = self.approved()
        self.conn.execute("UPDATE deals SET stage = 'unconditional-approval' WHERE id = 'D-105'")
        self.conn.commit()
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, aid)
        self.assertEqual(str(cm.exception), "D-105 stage changed since the proposal (now unconditional-approval); "
                                            "propose again")
        self.assertEqual(self.stage(), "unconditional-approval")
        a = self.action(aid)
        self.assertEqual(a["status"], "approved")  # stays approved, not applied
        self.assertIsNone(a["applied_at"])
        self.assertNotIn("change-applied", self.events())

    def test_apply_refused_when_a_null_field_was_filled_since(self):
        aid = self.approved(deal="D-107", field="settlement_date", value="2026-12-30")
        self.conn.execute("UPDATE deals SET settlement_date = '2026-12-20' WHERE id = 'D-107'")
        self.conn.commit()
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, aid)
        self.assertIn("settlement_date changed since the proposal (now 2026-12-20)", str(cm.exception))

    def test_apply_claims_the_row_so_a_stale_caller_cannot_apply_twice(self):
        aid = self.approved()
        stale = self.conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone()  # still approved
        loan_crm.apply_change(self.conn, aid)
        self.conn.execute("UPDATE deals SET stage = 'submitted' WHERE id = 'D-105'")  # put the old value back
        self.conn.commit()
        real = loan_crm._action_row
        calls = []

        def fake(conn, action_id):
            calls.append(action_id)
            return stale if len(calls) == 1 else real(conn, action_id)

        with patch.object(loan_crm, "_action_row", side_effect=fake):
            with self.assertRaises(ValueError) as cm:
                loan_crm.apply_change(self.conn, aid)
        self.assertEqual(str(cm.exception), f"action {aid} has not been approved by a person (status: applied)")
        self.assertEqual(self.stage(), "submitted")  # the second apply did nothing
        self.assertEqual(self.events().count("change-applied"), 1)

    def test_apply_ignores_a_tampered_field_name(self):
        aid = self.approved()
        self.conn.execute("UPDATE actions SET field = 'client' WHERE id = ?", (aid,))
        self.conn.commit()
        with self.assertRaises(ValueError):
            loan_crm.apply_change(self.conn, aid)
        self.assertEqual(loan_crm.get_deal(self.conn, "D-105")["client"], "Grace Liu")
        self.assertEqual(self.action(aid)["status"], "approved")

    def test_send_message_refuses_a_change(self):
        aid = self.propose()
        expected = f"action {aid} is a CRM change; use apply_change"
        with self.assertRaises(ValueError) as cm:  # while pending
            loan_crm.send_message(self.conn, aid)
        self.assertEqual(str(cm.exception), expected)
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        with self.assertRaises(ValueError) as cm:  # and once approved
            loan_crm.send_message(self.conn, aid)
        self.assertEqual(str(cm.exception), expected)
        self.assertEqual(self.action(aid)["status"], "approved")
        self.assertFalse(loan_crm.outbox_dir(self.db).exists() and any(loan_crm.outbox_dir(self.db).iterdir()))

    def test_decide_works_for_changes(self):
        aid = self.propose()
        loan_crm.decide(self.conn, aid, "reject", "Approver", "Client asked for a call instead")
        a = self.action(aid)
        self.assertEqual((a["status"], a["decision_note"]), ("rejected", "Client asked for a call instead"))
        with self.assertRaises(ValueError):
            loan_crm.decide(self.conn, aid, "approve", "Approver")

    def test_stage_value_whitespace_is_trimmed(self):
        aid = self.propose(value="  conditional-approval ")
        self.assertEqual(self.action(aid)["new_value"], "conditional-approval")


# --- v2: escalations ---------------------------------------------------------------

class EscalationTests(CrmTestCase):
    def test_escalate_creates_an_open_item(self):
        eid = loan_crm.escalate(self.conn, RUN, "D-102", "compliance-checker", "failed-check", "Failed twice")
        self.assertEqual(eid, 1)
        e = loan_crm.list_escalations(self.conn)[0]
        self.assertEqual((e["id"], e["run_id"], e["deal_id"], e["raised_by"], e["kind"], e["reason"], e["status"]),
                         (1, RUN, "D-102", "compliance-checker", "failed-check", "Failed twice", "open"))
        self.assertRegex(e["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertIsNone(e["resolved_by"])
        self.assertEqual(self.events(), ["escalated"])

    def test_whole_run_escalation_uses_empty_deal_id(self):
        eid = loan_crm.escalate(self.conn, RUN, "", "head-of-staff", "tool-error", "queue failed twice")
        self.assertEqual(loan_crm.list_escalations(self.conn)[0]["deal_id"], "")
        self.assertEqual(eid, 1)

    def test_escalate_validation(self):
        with self.assertRaises(KeyError):
            loan_crm.escalate(self.conn, RUN, "D-999", "bot", "other", "x")
        with self.assertRaises(ValueError):
            loan_crm.escalate(self.conn, RUN, "D-101", "bot", "weird", "x")
        for reason in ("", "   ", None):
            with self.assertRaises(ValueError):
                loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", reason)
        with self.assertRaises(ValueError):
            loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "x" * 501)
        self.assertEqual(loan_crm.list_escalations(self.conn, ""), [])
        for i, kind in enumerate(("failed-check", "guardrail", "tool-error", "needs-judgement", "other")):
            self.assertEqual(loan_crm.escalate(self.conn, RUN, "D-101", "bot", kind, "x" * 500), i + 1)

    def test_resolve_records_who_when_and_the_note(self):
        eid = loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "look at this")
        loan_crm.resolve_escalation(self.conn, eid, "Approver", "phoned the client")
        e = loan_crm.list_escalations(self.conn, "resolved")[0]
        self.assertEqual((e["status"], e["resolved_by"], e["resolution_note"]), ("resolved", "Approver", "phoned the client"))
        self.assertRegex(e["resolved_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(loan_crm.list_escalations(self.conn), [])
        self.assertEqual(self.events(), ["escalated", "escalation-resolved"])

    def test_resolve_unknown_and_twice(self):
        with self.assertRaises(KeyError):
            loan_crm.resolve_escalation(self.conn, 9, "Approver")
        eid = loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "x")
        loan_crm.resolve_escalation(self.conn, eid, "Approver")
        with self.assertRaises(ValueError) as cm:
            loan_crm.resolve_escalation(self.conn, eid, "Someone", "again")
        self.assertIn("already resolved", str(cm.exception))
        e = loan_crm.list_escalations(self.conn, "resolved")[0]
        self.assertEqual((e["resolved_by"], e["resolution_note"]), ("Approver", ""))

    def test_list_escalations_newest_first_with_status_filter(self):
        a = loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "a")
        b = loan_crm.escalate(self.conn, RUN, "D-102", "bot", "other", "b")
        c = loan_crm.escalate(self.conn, RUN, "", "bot", "other", "c")
        loan_crm.resolve_escalation(self.conn, b, "Approver")
        self.assertEqual([e["id"] for e in loan_crm.list_escalations(self.conn)], [c, a])
        self.assertEqual([e["id"] for e in loan_crm.list_escalations(self.conn, "resolved")], [b])
        self.assertEqual([e["id"] for e in loan_crm.list_escalations(self.conn, "")], [c, b, a])

    def test_resolve_claims_the_row_so_a_stale_caller_loses(self):
        eid = loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "x")
        stale = self.conn.execute("SELECT * FROM escalations WHERE id = ?", (eid,)).fetchone()  # still open
        loan_crm.resolve_escalation(self.conn, eid, "First", "one")
        real = loan_crm._escalation_row
        calls = []

        def fake(conn, esc_id):
            calls.append(esc_id)
            return stale if len(calls) == 1 else real(conn, esc_id)

        with patch.object(loan_crm, "_escalation_row", side_effect=fake):
            with self.assertRaises(ValueError) as cm:
                loan_crm.resolve_escalation(self.conn, eid, "Second", "two")
        self.assertIn("already resolved", str(cm.exception))
        e = loan_crm.list_escalations(self.conn, "resolved")[0]
        self.assertEqual((e["resolved_by"], e["resolution_note"]), ("First", "one"))
        self.assertEqual(self.events().count("escalation-resolved"), 1)


# --- v2: briefings -----------------------------------------------------------------

class BriefingTests(CrmTestCase):
    def test_no_briefing_yet(self):
        self.assertIsNone(loan_crm.latest_briefing(self.conn))

    def test_save_writes_the_row_and_a_dated_markdown_file(self):
        bid = loan_crm.save_briefing(self.conn, RUN, "Daily briefing", "Two deals need attention.")
        self.assertEqual(bid, 1)
        b = loan_crm.latest_briefing(self.conn)
        self.assertEqual((b["id"], b["run_id"], b["title"], b["body"]), (1, RUN, "Daily briefing",
                                                                          "Two deals need attention."))
        path = self.db.parent / "briefings" / f"{b['created_at'][:10]}-1.md"
        self.assertTrue(path.is_file(), list((self.db.parent / "briefings").iterdir()))
        text = path.read_text(encoding="utf-8")
        self.assertIn("Daily briefing", text)
        self.assertIn("Two deals need attention.", text)
        self.assertEqual(self.events(), ["briefing-saved"])

    def test_latest_briefing_is_the_newest(self):
        loan_crm.save_briefing(self.conn, RUN, "First", "a")
        loan_crm.save_briefing(self.conn, RUN, "Second", "b")
        self.assertEqual(loan_crm.latest_briefing(self.conn)["title"], "Second")
        self.assertEqual(len(list((self.db.parent / "briefings").glob("*.md"))), 2)

    def test_limits(self):
        with self.assertRaises(ValueError):
            loan_crm.save_briefing(self.conn, RUN, "t" * 121, "body")
        with self.assertRaises(ValueError):
            loan_crm.save_briefing(self.conn, RUN, "title", "")
        with self.assertRaises(ValueError):
            loan_crm.save_briefing(self.conn, RUN, "title", "   ")
        with self.assertRaises(ValueError):
            loan_crm.save_briefing(self.conn, RUN, "title", "b" * 6001)
        with self.assertRaises(ValueError):
            loan_crm.save_briefing(self.conn, RUN, "  ", "body")
        self.assertIsNone(loan_crm.latest_briefing(self.conn))
        self.assertEqual(loan_crm.save_briefing(self.conn, RUN, "t" * 120, "b" * 6000), 1)

    def test_in_memory_database_keeps_the_row_without_a_file(self):
        mem = sqlite3.connect(":memory:")
        mem.row_factory = sqlite3.Row
        self.addCleanup(mem.close)
        loan_crm.init_db(mem)
        self.assertEqual(loan_crm.save_briefing(mem, RUN, "T", "B"), 1)
        self.assertEqual(loan_crm.latest_briefing(mem)["body"], "B")

    def test_a_failed_file_write_leaves_no_row(self):
        (self.db.parent / "briefings").write_text("not a folder", encoding="utf-8")
        with self.assertRaises(OSError):
            loan_crm.save_briefing(self.conn, RUN, "T", "B")
        self.assertIsNone(loan_crm.latest_briefing(self.conn))


# --- v2: call tasks ----------------------------------------------------------------

class CallTaskTests(CrmTestCase):
    def test_save_creates_an_open_task(self):
        tid = loan_crm.save_call_task(self.conn, RUN, "D-101", "Client asked for a call instead",
                                      "Ask about payslips", "high")
        self.assertEqual(tid, 1)
        t = loan_crm.list_call_tasks(self.conn)[0]
        self.assertEqual((t["id"], t["run_id"], t["deal_id"], t["reason"], t["talking_points"], t["priority"],
                          t["status"]), (1, RUN, "D-101", "Client asked for a call instead",
                                         "Ask about payslips", "high", "open"))
        self.assertRegex(t["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertIsNone(t["done_by"])
        self.assertEqual(self.events(), ["call-task"])

    def test_priority_defaults_to_normal_and_is_validated(self):
        loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        self.assertEqual(loan_crm.list_call_tasks(self.conn)[0]["priority"], "normal")
        with self.assertRaises(ValueError):
            loan_crm.save_call_task(self.conn, RUN, "D-102", "r", "t", "urgent")

    def test_validation(self):
        with self.assertRaises(KeyError):
            loan_crm.save_call_task(self.conn, RUN, "D-999", "r", "t")
        for reason in ("", "  ", None):
            with self.assertRaises(ValueError):
                loan_crm.save_call_task(self.conn, RUN, "D-101", reason, "t")
        self.assertEqual(loan_crm.list_call_tasks(self.conn, ""), [])

    def test_second_open_task_for_the_same_deal_refused_until_done(self):
        first = loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        with self.assertRaises(ValueError) as cm:
            loan_crm.save_call_task(self.conn, RUN, "D-101", "again", "t")
        self.assertEqual(str(cm.exception), f"D-101 already has an open call task #{first}")
        self.assertEqual(loan_crm.save_call_task(self.conn, RUN, "D-102", "r", "t"), first + 1)
        loan_crm.mark_call_done(self.conn, first, "Caller")
        self.assertEqual(loan_crm.save_call_task(self.conn, RUN, "D-101", "again", "t"), first + 2)

    def test_mark_done_records_who_and_when(self):
        tid = loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        loan_crm.mark_call_done(self.conn, tid, "Caller")
        t = loan_crm.list_call_tasks(self.conn, "done")[0]
        self.assertEqual((t["status"], t["done_by"]), ("done", "Caller"))
        self.assertRegex(t["done_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(loan_crm.list_call_tasks(self.conn), [])
        self.assertEqual(self.events(), ["call-task", "call-done"])

    def test_mark_done_unknown_and_twice(self):
        with self.assertRaises(KeyError):
            loan_crm.mark_call_done(self.conn, 5, "Caller")
        tid = loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        loan_crm.mark_call_done(self.conn, tid, "Caller")
        with self.assertRaises(ValueError):
            loan_crm.mark_call_done(self.conn, tid, "Other")
        self.assertEqual(loan_crm.list_call_tasks(self.conn, "done")[0]["done_by"], "Caller")

    def test_mark_done_claims_the_row_so_a_stale_caller_loses(self):
        tid = loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        stale = self.conn.execute("SELECT * FROM call_tasks WHERE id = ?", (tid,)).fetchone()  # still open
        loan_crm.mark_call_done(self.conn, tid, "First")
        real = loan_crm._call_task_row
        calls = []

        def fake(conn, task_id):
            calls.append(task_id)
            return stale if len(calls) == 1 else real(conn, task_id)

        with patch.object(loan_crm, "_call_task_row", side_effect=fake):
            with self.assertRaises(ValueError):
                loan_crm.mark_call_done(self.conn, tid, "Second")
        self.assertEqual(loan_crm.list_call_tasks(self.conn, "done")[0]["done_by"], "First")
        self.assertEqual(self.events().count("call-done"), 1)

    def test_list_call_tasks_newest_first_with_status_filter(self):
        a = loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        b = loan_crm.save_call_task(self.conn, RUN, "D-102", "r", "t")
        c = loan_crm.save_call_task(self.conn, RUN, "D-103", "r", "t")
        loan_crm.mark_call_done(self.conn, b, "Caller")
        self.assertEqual([t["id"] for t in loan_crm.list_call_tasks(self.conn)], [c, a])
        self.assertEqual([t["id"] for t in loan_crm.list_call_tasks(self.conn, "done")], [b])
        self.assertEqual([t["id"] for t in loan_crm.list_call_tasks(self.conn, "")], [c, b, a])


# --- v2: pipeline summary ----------------------------------------------------------

class PipelineSummaryTests(CrmTestCase):
    def summary(self):
        return loan_crm.pipeline_summary(self.conn, today=TODAY)

    def test_totals_by_stage_match_the_seed_and_zero_stages_are_present(self):
        s = self.summary()
        self.assertEqual(list(s["by_stage"]), list(loan_crm.STAGES))
        got = {k: (v["count"], v["loan_amount"]) for k, v in s["by_stage"].items()}
        self.assertEqual(got, {
            "lead": (1, 0), "application": (0, 0), "docs-outstanding": (2, 620000 + 455000),
            "submitted": (1, 530000), "conditional-approval": (1, 845000),
            "unconditional-approval": (1, 980000), "settlement-booked": (1, 710000), "settled": (1, 390000)})
        self.assertEqual(sum(v["count"] for v in s["by_stage"].values()), 8)

    def test_settlements_and_approvals_in_the_next_seven_days(self):
        s = self.summary()
        self.assertEqual(s["settlements_next_7_days"],
                         [{"deal_id": "D-103", "client": "Tom and Mia Okafor", "settlement_date": "2026-12-19"}])
        self.assertEqual(s["approvals_expiring_next_7_days"],
                         [{"deal_id": "D-102", "client": "Priya Nandakumar", "approval_expires": "2026-12-17"}])

    def test_the_seven_day_window_edges(self):
        self.conn.execute("UPDATE deals SET settlement_date = ? WHERE id = 'D-101'", ("2026-12-14",))  # today
        self.conn.execute("UPDATE deals SET settlement_date = ? WHERE id = 'D-106'", ("2026-12-21",))  # +7
        self.conn.execute("UPDATE deals SET settlement_date = ? WHERE id = 'D-104'", ("2026-12-22",))  # +8
        self.conn.execute("UPDATE deals SET settlement_date = ? WHERE id = 'D-105'", ("2026-12-13",))  # yesterday
        self.conn.commit()
        ids = [r["deal_id"] for r in self.summary()["settlements_next_7_days"]]
        self.assertEqual(ids, ["D-101", "D-103", "D-106"])  # soonest first

    def test_activity_last_24h_counts_what_happened(self):
        zero = {"queued": 0, "approved": 0, "rejected": 0, "sent": 0, "changes_applied": 0}
        self.assertEqual(self.summary()["activity_last_24h"], zero)
        a = self.queue()
        b = self.queue(deal="D-106", recipient="sam.whitfield@example.com")
        self.queue(deal="D-102", recipient="priya.nandakumar@example.com")
        loan_crm.decide(self.conn, a, "approve", "Approver")
        loan_crm.send_message(self.conn, a)
        loan_crm.decide(self.conn, b, "reject", "Approver", "no")
        c = loan_crm.propose_change(self.conn, RUN, "D-105", "stage", "conditional-approval", "why", "pc")
        loan_crm.decide(self.conn, c, "approve", "Approver")
        loan_crm.apply_change(self.conn, c)
        self.assertEqual(self.summary()["activity_last_24h"],
                         {"queued": 3, "approved": 2, "rejected": 1, "sent": 1, "changes_applied": 1})

    def test_activity_ignores_anything_older_than_24_hours(self):
        a = self.queue()
        loan_crm.decide(self.conn, a, "approve", "Approver")
        loan_crm.send_message(self.conn, a)
        old = ago(hours=25)
        self.conn.execute("UPDATE actions SET created_at = ?, decided_at = ?, sent_at = ?", (old, old, old))
        self.conn.commit()
        self.assertEqual(self.summary()["activity_last_24h"],
                         {"queued": 0, "approved": 0, "rejected": 0, "sent": 0, "changes_applied": 0})

    def test_open_escalation_and_call_task_counts(self):
        s = self.summary()
        self.assertEqual((s["open_escalations"], s["open_call_tasks"]), (0, 0))
        e = loan_crm.escalate(self.conn, RUN, "D-101", "bot", "other", "x")
        loan_crm.escalate(self.conn, RUN, "", "bot", "other", "y")
        loan_crm.save_call_task(self.conn, RUN, "D-101", "r", "t")
        t = loan_crm.save_call_task(self.conn, RUN, "D-102", "r", "t")
        loan_crm.resolve_escalation(self.conn, e, "Approver")
        loan_crm.mark_call_done(self.conn, t, "Caller")
        s = self.summary()
        self.assertEqual((s["open_escalations"], s["open_call_tasks"]), (1, 1))

    def test_today_defaults_to_the_real_date(self):
        loan_crm.seed(self.conn, date.today())
        s = loan_crm.pipeline_summary(self.conn)
        self.assertEqual([r["deal_id"] for r in s["settlements_next_7_days"]], ["D-103"])
        self.assertEqual([r["deal_id"] for r in s["approvals_expiring_next_7_days"]], ["D-102"])
        self.assertEqual(set(s), {"by_stage", "settlements_next_7_days", "approvals_expiring_next_7_days",
                                  "activity_last_24h", "open_escalations", "open_call_tasks"})


# --- dev requests (the bot team hands a gap to the dev team) -----------------------

TICKET_COLUMNS = ("ticket_key", "ticket_url", "ticket_error", "ticket_at")
PRIVACY = "dev tickets leave this PC: name deals by id (like D-101), never client names or contact details"


class DevRequestTests(CrmTestCase):
    def dev(self, run=RUN, **kw):
        args = dict(title="Add a valuation date to deals (rule 9)",
                    problem="Rule 9 needs the date of the lender's valuation and the CRM holds none.",
                    suggested_change="Add a valuation_date column to deals and show it in get_deal.",
                    acceptance="A deal can store a valuation date and list_deals returns it.",
                    rule="rule 9", deal_ids="D-102, D-107")
        args.update(kw)
        return loan_crm.raise_dev_request(self.conn, run, args.pop("title"), args.pop("problem"),
                                          args.pop("suggested_change"), args.pop("acceptance"), **args)

    def refused(self, **kw):
        with self.assertRaises(ValueError) as cm:
            self.dev(**kw)
        return str(cm.exception)

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM actions").fetchone()[0]

    def approved(self, **kw):
        aid = self.dev(**kw)["id"]
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        return aid

    # a valid request

    def test_a_valid_request_is_queued_as_pending(self):
        row = self.dev()
        self.assertEqual((row["id"], row["kind"], row["status"]), (1, "dev-request", "pending"))
        self.assertEqual((row["channel"], row["recipient"], row["deal_id"]), ("dev", "dev team", ""))
        self.assertEqual((row["subject"], row["purpose"], row["run_id"], row["drafted_by"]),
                         ("Add a valuation date to deals (rule 9)", "rule 9", RUN, "head-of-staff"))
        self.assertEqual(row["body"],
                         "Problem:\nRule 9 needs the date of the lender's valuation and the CRM holds none.\n\n"
                         "Suggested change:\nAdd a valuation_date column to deals and show it in get_deal.\n\n"
                         "Acceptance:\nA deal can store a valuation date and list_deals returns it.\n\n"
                         "Deals affected: D-102, D-107")
        self.assertEqual(row["created_at"], self.action(1)["created_at"])
        for c in TICKET_COLUMNS:
            self.assertIsNone(row[c], c)
        self.assertEqual(self.action(1)["status"], "pending")

    def test_the_row_comes_back_with_the_new_columns_from_list_actions(self):
        self.dev()
        row = loan_crm.list_actions(self.conn, kind="dev-request")[0]
        for c in TICKET_COLUMNS:
            self.assertIn(c, row)
        self.assertEqual(loan_crm.list_actions(self.conn, kind="message"), [])

    def test_without_deal_ids_there_is_no_deals_line_and_rule_may_be_empty(self):
        row = self.dev(deal_ids="", rule="")
        self.assertNotIn("Deals affected", row["body"])
        self.assertTrue(row["body"].endswith("Acceptance:\nA deal can store a valuation date and list_deals returns it."))
        self.assertEqual(row["purpose"], "")

    def test_deal_ids_may_be_separated_by_commas_or_spaces_and_are_tidied(self):
        row = self.dev(deal_ids=" d-104,D-101  D-104 ,\nD-102 ")
        self.assertTrue(row["body"].endswith("Deals affected: D-104, D-101, D-102"))

    def test_text_is_stripped_and_the_title_is_one_line(self):
        row = self.dev(title="  Add a valuation\n  date   to deals  ", problem="  p one  ")
        self.assertEqual(row["subject"], "Add a valuation date to deals")
        self.assertTrue(row["body"].startswith("Problem:\np one\n\nSuggested change:"))

    def test_raising_logs_a_dev_request_event(self):
        self.dev()
        events = loan_crm.get_log(self.conn, RUN)
        self.assertEqual([e["event"] for e in events], ["dev-request"])
        self.assertEqual(events[0]["actor"], "head-of-staff")
        self.assertIn("#1", events[0]["detail"])
        self.assertIn("Add a valuation date", events[0]["detail"])

    def test_the_drafter_can_be_named(self):
        self.assertEqual(self.dev(drafted_by="someone-else")["drafted_by"], "someone-else")

    # input limits

    def test_title_length(self):
        self.assertIn("title", self.refused(title="Fix"))
        self.assertIn("8", self.refused(title="Fix"))
        self.assertIn("120", self.refused(title="Fix"))
        self.assertIn("title", self.refused(title="1234567"))
        self.assertIn("title", self.refused(title="   "))
        self.assertIn("title", self.refused(title="x" * 121))
        self.assertEqual(self.dev(title="Add date")["id"], 1)
        self.assertEqual(self.dev(title="x" * 120)["id"], 2)
        self.assertEqual(self.count(), 2)

    def test_problem_suggested_change_and_acceptance_must_be_filled_and_short(self):
        for field in ("problem", "suggested_change", "acceptance"):
            with self.subTest(field=field):
                self.assertIn(field, self.refused(**{field: ""}))
                self.assertIn(field, self.refused(**{field: "  \n "}))
                self.assertIn(field, self.refused(**{field: "x" * 1001}))
        self.assertEqual(self.dev(problem="x" * 1000, suggested_change="y" * 1000, acceptance="z" * 1000)["id"], 1)

    def test_rule_is_at_most_40_characters(self):
        self.assertIn("rule", self.refused(rule="r" * 41))
        self.assertEqual(self.dev(rule="r" * 40)["purpose"], "r" * 40)

    def test_unknown_deal_ids_are_refused(self):
        self.assertEqual(self.refused(deal_ids="D-999"), "unknown deal D-999")
        self.assertEqual(self.refused(deal_ids="D-101, D-999"), "unknown deal D-999")
        self.assertEqual(self.count(), 0)

    def test_at_most_ten_deal_ids(self):
        ids = " ".join(f"D-1{n:02d}" for n in range(1, 12))  # 11 ids, the last ones unknown
        self.assertIn("10", self.refused(deal_ids=ids))
        self.assertNotIn("unknown", self.refused(deal_ids=ids))
        ok = ", ".join(f"D-10{n}" for n in range(1, 9))
        self.assertEqual(self.dev(deal_ids=ok)["id"], 1)

    # privacy

    def test_an_email_address_is_refused_in_any_text_field(self):
        for field in ("title", "problem", "suggested_change", "acceptance", "rule"):
            with self.subTest(field=field):
                value = "someone@example.com" if field == "rule" else f"Ask someone@example.com about the {field}"
                self.assertEqual(self.refused(**{field: value}), PRIVACY)
        self.assertEqual(self.count(), 0)

    def test_a_long_run_of_digits_is_refused_however_it_is_written(self):
        for text in ("0412 345 678", "0412-345-678", "+61 (0)412 345 678", "12345678", "1 2 3 4 5 6 7 8",
                     "(04) 1234-5678", "call 0400000101 now", "0412.345.678", "0412/345/678", "0412-11-22 78",
                     "0412 345.678", "04.12.34.56.78", "2026-12-31 0412 345 678"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(problem=f"Phone {text} for the client"), PRIVACY)
                self.assertEqual(self.refused(acceptance=f"Phone {text}"), PRIVACY)

    def test_real_dates_from_1900_to_2099_are_fine_in_three_forms(self):
        for d in ("2026-12-31", "31-12-2026", "31/12/2026", "1/2/2027", "17.12.2026", "1999-01-02", "01-02-1900"):
            with self.subTest(date=d):
                row = self.dev(run=f"run-{d}", title=f"Settlement date {d} check", problem=f"It settles on {d}.")
                self.assertEqual(row["id"], self.count())  # queued, and each run is under the cap of 3

    def test_a_date_look_alike_is_still_a_number(self):
        # not a real date, or a year outside 1900-2099: eight digits in a row, so refused
        for d in ("2026-13-45", "31/02/2026", "31-12-2126", "2126-12-31", "1899-12-31", "31-12-1899", "20261231",
                  "32/12/2026", "0412-11-22"):
            with self.subTest(date=d):
                self.assertEqual(self.refused(problem=f"It settles on {d}."), PRIVACY)
        self.assertEqual(self.count(), 0)

    def test_short_numbers_dates_and_deal_ids_are_fine(self):
        row = self.dev(problem="Valuations expire after 90 days; D-102 settles on 2026-12-31 (D-101, D-104).",
                       acceptance="Loans over 1234567 dollars are flagged for D-105.")
        self.assertEqual(row["id"], 1)

    def test_a_clients_name_is_refused_whatever_the_case_or_spacing(self):
        for deal in loan_crm.list_deals(self.conn):
            name = deal["client"]
            for text in (name, name.upper(), name.lower(), name.replace(" ", "  "), name.replace(" ", "\n"),
                         name + "'s", name + "s"):
                with self.subTest(text=text):
                    self.assertEqual(self.refused(problem=f"{text} needs the date"), PRIVACY)
        self.assertEqual(self.refused(title="Add a date for Priya Nandakumar"), PRIVACY)
        self.assertEqual(self.refused(rule="Alex Rivers"), PRIVACY)
        self.assertEqual(self.count(), 0)

    def test_a_contact_detail_on_file_is_refused(self):
        self.assertEqual(self.refused(problem="Mail alex.rivers@example.com"), PRIVACY)
        self.assertEqual(self.refused(problem="Ring 0400 000 101"), PRIVACY)
        self.conn.execute("UPDATE deals SET contact_mobile = 'ext 55-A' WHERE id = 'D-101'")
        self.conn.commit()
        self.assertEqual(self.refused(problem="Dial EXT 55-a"), PRIVACY)

    def test_the_privacy_check_is_not_triggered_by_ordinary_words(self):
        # a first name alone is not a hit ("Grace Liu", "Tom"); a surname only counts as a whole word, plural or possessive
        row = self.dev(problem="The lender's grace period, drivers licence checks and tomorrow's run are not an issue.")
        self.assertEqual(row["id"], 1)
        self.conn.execute("UPDATE deals SET client = 'Pat Lang' WHERE id = 'D-104'")  # a surname that starts a word
        self.conn.commit()
        for text in ("Riverside branch", "the Riverside lender", "Okaforian rules", "Language checks", "Martinez file",
                     "a Whitfielder layout", "Liuzzo", "Langston and the Languages"):
            with self.subTest(text=text):
                self.assertEqual(self.dev(run=f"run-{text}", title=f"Ordinary words: {text}", problem=text)["id"],
                                 self.count())

    def test_a_surname_as_a_plural_or_possessive_is_refused_but_not_as_a_prefix(self):
        for text in ("Okafor", "Okafors", "Okafor's", "the Okafors'", "OKAFORS", "Okafores", "the okafor-file", "Okafor!"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(problem=f"Check {text}"), PRIVACY)
        for text in ("Okaforian", "Okaforsx", "Riverside", "Rivers2go", "Blakeley"):
            with self.subTest(text=text):
                self.assertEqual(self.dev(run=f"run-{text}", title=f"Ordinary word {text}", problem=text)["id"],
                                 self.count())

    def test_a_joint_deal_gives_each_person_the_shared_surname(self):
        # D-103 is stored as "Tom and Mia Okafor"
        for text in ("Mia Okafor at D-103", "Tom Okafor at D-103", "mia  OKAFOR", "MIA\nokafor", "Mia-Okafor",
                     "Tom and Mia Okafor", "The Okafors at D-103", "the Okafor's file", "Okafor", "Mrs Okafors"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(problem=text), PRIVACY)

    def test_names_written_without_spaces_are_refused(self):
        for text in ("PriyaNandakumar", "priyanandakumar needs it", "Priya_Nandakumar", "TomAndMiaOkafor",
                     "MiaOkafor", "see AlexRivers", "GRACELIU"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(problem=text), PRIVACY)

    def test_every_clients_surname_is_refused_at_the_start_of_a_word(self):
        for surname in ("Rivers", "Nandakumar", "Okafor", "Blake", "Liu", "Whitfield", "Fernandes", "Martin"):
            for text in (surname, surname.upper(), surname + "s", surname + "'s", surname + "s'",
                         f"the {surname} family"):
                with self.subTest(text=text):
                    self.assertEqual(self.refused(acceptance=text), PRIVACY)
        self.assertEqual(self.count(), 0)

    def test_a_deal_id_or_a_surname_in_the_middle_of_a_word_is_fine(self):
        row = self.dev(title="Add a date to D-103 and D-106 deals", problem="D-103 settles late; drivers, parliament "
                       "and the Brivers file are unrelated.", deal_ids="D-103")
        self.assertEqual(row["id"], 1)
        self.assertTrue(row["body"].endswith("Deals affected: D-103"))

    def test_people_in_a_client_field_are_split_on_and_ampersand_and_comma(self):
        self.conn.execute("UPDATE deals SET client = 'Sam & Lee Parker' WHERE id = 'D-106'")
        self.conn.execute("UPDATE deals SET client = 'Dana Moss, Kim Moss' WHERE id = 'D-104'")
        self.conn.execute("UPDATE deals SET client = 'Chris, Pat AND Kay Lang' WHERE id = 'D-105'")
        self.conn.commit()
        for text in ("Lee Parker", "Sam Parker", "Parkers", "Dana Moss", "Kim Moss", "Moss's", "Chris Lang",
                     "Pat Lang", "Kay Lang", "Chris and Pat Lang"):
            with self.subTest(text=text):
                self.assertEqual(self.refused(problem=f"{text} needs it"), PRIVACY)
        self.assertEqual(self.dev(problem="Dana and Kim and Sam are first names only.")["id"], 1)

    # duplicates and the cap

    def test_a_second_request_with_the_same_title_is_refused_while_the_first_is_open(self):
        self.dev(title="Add a valuation date to deals")
        for title in ("Add a valuation date to deals", "ADD A  VALUATION DATE to deals", "  add a valuation\ndate to deals "):
            with self.subTest(title=title):
                self.assertEqual(self.refused(title=title), "a dev request with this title is already open (#1, pending)")
        self.assertEqual(self.count(), 1)

    def test_an_approved_or_sent_request_still_blocks_a_duplicate(self):
        aid = self.approved(title="Add a valuation date to deals")
        self.assertEqual(self.refused(title="add a valuation date to deals"),
                         f"a dev request with this title is already open (#{aid}, approved)")
        loan_crm.mark_ticket(self.conn, aid, "DEV-7", "https://jira.example.test/browse/DEV-7")
        self.assertEqual(self.refused(title="Add a valuation date to deals"),
                         f"a dev request with this title is already open (#{aid}, sent)")

    def test_a_rejected_request_does_not_block_the_same_title(self):
        first = self.dev(title="Add a valuation date to deals")["id"]
        loan_crm.decide(self.conn, first, "reject", "Approver", "not now")
        self.assertEqual(self.dev(title="add a valuation date to deals")["id"], first + 1)

    def test_a_duplicate_from_another_run_is_refused_too(self):
        self.dev(run="run-a", title="Add a valuation date to deals")
        self.assertIn("already open", self.refused(run="run-b", title="Add a valuation date to deals"))

    def test_at_most_three_requests_per_run(self):
        for n in range(3):
            self.dev(title=f"Gap number {n} in the demo CRM")
        self.assertEqual(self.refused(title="Gap number 4 in the demo CRM"), "at most 3 dev requests per run")
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.dev(run="run-b", title="Gap number 4 in the demo CRM")["id"], 4)  # another run

    def test_a_rejected_request_still_counts_toward_the_cap(self):
        for n in range(3):
            aid = self.dev(title=f"Gap number {n} in the demo CRM")["id"]
            loan_crm.decide(self.conn, aid, "reject", "Approver")
        self.assertEqual(self.refused(title="Gap number 9 in the demo CRM"), "at most 3 dev requests per run")

    def test_a_refused_request_is_not_logged(self):
        self.refused(title="Fix")
        self.assertEqual(loan_crm.get_log(self.conn, RUN), [])

    # the approval lifecycle

    def test_decide_works_unchanged_on_a_dev_request(self):
        aid = self.dev()["id"]
        loan_crm.decide(self.conn, aid, "approve", "Approver", "go")
        a = self.action(aid)
        self.assertEqual((a["status"], a["decided_by"], a["decision_note"]), ("approved", "Approver", "go"))
        with self.assertRaises(ValueError):
            loan_crm.decide(self.conn, aid, "reject", "Approver")
        other = self.dev(title="A different gap in the CRM")["id"]
        loan_crm.decide(self.conn, other, "reject", "Approver")
        self.assertEqual(self.action(other)["status"], "rejected")

    def test_mark_ticket_needs_an_approved_request_and_works_once(self):
        aid = self.dev()["id"]
        with self.assertRaises(ValueError) as cm:
            loan_crm.mark_ticket(self.conn, aid, "DEV-7", "https://jira.example.test/browse/DEV-7")
        self.assertIn("pending", str(cm.exception))
        self.assertEqual(self.action(aid)["status"], "pending")
        loan_crm.decide(self.conn, aid, "approve", "Approver")
        loan_crm.mark_ticket(self.conn, aid, "DEV-7", "https://jira.example.test/browse/DEV-7")
        a = self.action(aid)
        self.assertEqual((a["status"], a["ticket_key"], a["ticket_url"]),
                         ("sent", "DEV-7", "https://jira.example.test/browse/DEV-7"))
        self.assertRegex(a["ticket_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        self.assertEqual(a["sent_at"], a["ticket_at"])
        self.assertFalse(a["ticket_error"])
        with self.assertRaises(ValueError):
            loan_crm.mark_ticket(self.conn, aid, "DEV-8", "https://jira.example.test/browse/DEV-8")
        self.assertEqual(self.action(aid)["ticket_key"], "DEV-7")  # never two tickets for one request

    def test_mark_ticket_refuses_rejected_unknown_and_other_kinds(self):
        rid = self.dev()["id"]
        loan_crm.decide(self.conn, rid, "reject", "Approver")
        with self.assertRaises(ValueError):
            loan_crm.mark_ticket(self.conn, rid, "DEV-7", "u")
        mid = self.queue()
        loan_crm.decide(self.conn, mid, "approve", "Approver")
        with self.assertRaises(ValueError) as cm:
            loan_crm.mark_ticket(self.conn, mid, "DEV-7", "u")
        self.assertIn("not a dev request", str(cm.exception))
        self.assertEqual(self.action(mid)["status"], "approved")
        with self.assertRaises(KeyError):
            loan_crm.mark_ticket(self.conn, 99, "DEV-7", "u")

    def test_mark_ticket_needs_a_key(self):
        aid = self.approved()
        for key in ("", "   ", None):
            with self.assertRaises(ValueError):
                loan_crm.mark_ticket(self.conn, aid, key, "u")
        self.assertEqual(self.action(aid)["status"], "approved")

    def test_mark_ticket_logs_ticket_created(self):
        aid = self.approved()
        loan_crm.mark_ticket(self.conn, aid, "DEV-7", "https://jira.example.test/browse/DEV-7")
        events = loan_crm.get_log(self.conn, RUN)
        self.assertEqual([e["event"] for e in events], ["dev-request", "decided", "ticket-created"])
        self.assertIn("DEV-7", events[-1]["detail"])
        self.assertIn(f"#{aid}", events[-1]["detail"])

    def test_mark_ticket_error_records_the_reason_and_keeps_the_status(self):
        aid = self.approved()
        loan_crm.mark_ticket_error(self.conn, aid, "Jira said: issuetype is invalid")
        a = self.action(aid)
        self.assertEqual((a["status"], a["ticket_error"], a["ticket_key"]), ("approved", "Jira said: issuetype is invalid", None))
        loan_crm.mark_ticket_error(self.conn, aid, "x" * 500)
        self.assertEqual(self.action(aid)["ticket_error"], "x" * 300)
        self.assertEqual(self.action(aid)["status"], "approved")

    def test_mark_ticket_error_works_only_on_dev_requests(self):
        mid = self.queue()
        with self.assertRaises(ValueError):
            loan_crm.mark_ticket_error(self.conn, mid, "nope")
        self.assertIsNone(self.action(mid)["ticket_error"])
        with self.assertRaises(KeyError):
            loan_crm.mark_ticket_error(self.conn, 99, "nope")

    def test_mark_ticket_error_logs_ticket_failed(self):
        aid = self.approved()
        loan_crm.mark_ticket_error(self.conn, aid, "Jira isn't set up: add email in Tickets settings")
        events = loan_crm.get_log(self.conn, RUN)
        self.assertEqual(events[-1]["event"], "ticket-failed")
        self.assertIn(f"#{aid}", events[-1]["detail"])

    def test_a_failed_attempt_can_be_retried_and_success_clears_the_error(self):
        aid = self.approved()
        loan_crm.mark_ticket_error(self.conn, aid, "first failure")
        loan_crm.mark_ticket_error(self.conn, aid, "second failure")
        loan_crm.mark_ticket(self.conn, aid, "DEV-9", "https://jira.example.test/browse/DEV-9")
        a = self.action(aid)
        self.assertEqual((a["status"], a["ticket_key"]), ("sent", "DEV-9"))
        self.assertFalse(a["ticket_error"])

    # a dev request is never a message or a change

    def test_send_message_refuses_a_dev_request(self):
        pending = self.dev()["id"]
        with self.assertRaises(ValueError) as cm:
            loan_crm.send_message(self.conn, pending)
        self.assertIn("dev request", str(cm.exception))
        approved = self.approved(title="Another gap for the dev team")
        with self.assertRaises(ValueError) as cm:
            loan_crm.send_message(self.conn, approved)
        self.assertIn("dev request", str(cm.exception))
        self.assertEqual(self.action(approved)["status"], "approved")
        ob = loan_crm.outbox_dir(self.db)
        self.assertFalse(ob.exists() and any(ob.iterdir()))

    def test_apply_change_refuses_a_dev_request(self):
        pending = self.dev()["id"]
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, pending)
        self.assertIn("dev request", str(cm.exception))
        approved = self.approved(title="Another gap for the dev team")
        with self.assertRaises(ValueError) as cm:
            loan_crm.apply_change(self.conn, approved)
        self.assertIn("dev request", str(cm.exception))
        self.assertEqual(self.action(approved)["status"], "approved")

    def test_a_dev_request_does_not_start_a_message_cooldown(self):
        self.dev(deal_ids="D-101")
        self.assertEqual(self.queue(), 2)

    def test_dev_request_ids_picks_out_the_dev_requests(self):
        m = self.queue()
        d = self.dev()["id"]
        self.assertEqual(loan_crm.dev_request_ids(self.conn, [m, d, 99]), {d})
        self.assertEqual(loan_crm.dev_request_ids(self.conn, []), set())

    def test_a_dev_ticket_is_not_counted_as_a_sent_message(self):
        aid = self.approved()
        loan_crm.mark_ticket(self.conn, aid, "DEV-7", "https://jira.example.test/browse/DEV-7")
        s = loan_crm.pipeline_summary(self.conn, today=TODAY)["activity_last_24h"]
        self.assertEqual((s["queued"], s["sent"]), (0, 0))
        self.assertEqual((s["approved"], s["rejected"]), (0, 0))

    def test_dev_requests_are_not_counted_as_approved_or_rejected_activity(self):
        loan_crm.decide(self.conn, self.dev()["id"], "approve", "Approver")
        loan_crm.decide(self.conn, self.dev(title="A second gap for the dev team")["id"], "reject", "Approver")
        zero = {"queued": 0, "approved": 0, "rejected": 0, "sent": 0, "changes_applied": 0}
        self.assertEqual(loan_crm.pipeline_summary(self.conn, today=TODAY)["activity_last_24h"], zero)
        m = self.queue()
        loan_crm.decide(self.conn, m, "approve", "Approver")  # a real message still counts
        s = loan_crm.pipeline_summary(self.conn, today=TODAY)["activity_last_24h"]
        self.assertEqual((s["queued"], s["approved"], s["rejected"]), (1, 1, 0))

    def test_old_rows_have_empty_ticket_columns(self):
        self.queue()
        for c in TICKET_COLUMNS:
            self.assertIsNone(self.action(1)[c], c)


if __name__ == "__main__":
    unittest.main()
