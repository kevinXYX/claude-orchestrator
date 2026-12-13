import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import loan_crm  # noqa: E402

TODAY = date(2026, 12, 14)
RUN = "run-1"


class CrmTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "team" / "loan_demo.db"
        self.conn = loan_crm.connect(self.db)
        self.addCleanup(self.conn.close)  # runs before the temp dir cleanup (LIFO)
        loan_crm.seed(self.conn, TODAY)

    def queue(self, deal="D-101", recipient="alex.rivers@example.com", **kw):
        args = dict(channel="email", subject="Documents needed", body="Hi Alex, please send your payslips.",
                    drafted_by="followup-writer", checked_by="compliance-checker", check_note="ok")
        args.update(kw)
        return loan_crm.queue_message(self.conn, RUN, deal, args.pop("channel"), recipient,
                                      args.pop("subject"), args.pop("body"), args.pop("drafted_by"),
                                      args.pop("checked_by"), args.pop("check_note"))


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
                self.assertTrue({"deals", "actions", "deal_notes", "log"} <= names)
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
        self.assertEqual(self.queue(body="x" * 2000), 1)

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
                               "ID needed", "Hi Sam", "followup-writer", "compliance-checker")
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


if __name__ == "__main__":
    unittest.main()
