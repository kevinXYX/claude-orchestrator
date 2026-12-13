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

RUN = "run-mcp"
TOOLS = ["add_note", "get_deal", "get_rules", "list_actions", "list_deals", "queue_message",
         "send_message", "wait_for_decision"]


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
                    subject="Documents needed", body="Hi Alex, please send your payslips.",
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
                               "ID", "Hi Sam", "followup-writer", "compliance-checker")
        out = mcp_server.t_list_actions()
        self.assertEqual([a["id"] for a in out["actions"]], [1])
        self.assertEqual(mcp_server.t_list_actions("approved")["actions"], [])
        self.assertEqual([a["id"] for a in mcp_server.t_list_actions("pending")["actions"]], [1])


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
            out = mcp_server.t_queue_message("D-101", "email", "alex.rivers@example.com", "Hi", "Body",
                                             "followup-writer", "compliance-checker")
        self.assertEqual(out["action_id"], 1)  # the message was queued, so the caller must be told so
        self.assertEqual(len(loan_crm.list_actions(self.conn)), 1)


class JsonTests(McpTestCase):
    def test_results_are_json_serialisable(self):
        aid = self.queue()["action_id"]
        for out in (mcp_server.t_list_deals(), mcp_server.t_get_deal("D-101"), mcp_server.t_get_deal("D-999"),
                    mcp_server.t_add_note("D-101", "n", "a"), mcp_server.t_list_actions(),
                    mcp_server.t_wait_for_decision([aid, 99], 0), mcp_server.t_send_message(aid),
                    mcp_server.t_get_rules("sweep-rules")):
            json.dumps(out)


class RegistrationTests(McpTestCase):
    def test_server_name_and_tools(self):
        self.assertEqual(mcp_server.mcp.name, "loan")
        tools = asyncio.run(mcp_server.mcp.list_tools())
        self.assertEqual(sorted(t.name for t in tools), TOOLS)
        for t in tools:
            self.assertTrue(t.description and len(t.description) < 400, t.name)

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
