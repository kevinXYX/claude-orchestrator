"""S6: `python cco.py team seed` and `python cco.py team status`. Temp database, temp home; never the real demo data."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import date
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import ui_server  # noqa: E402
from team import loan_crm  # noqa: E402

RUN = "abcdef123456"


class TeamCliBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.db = os.path.join(self.root.name, "team", "loan_demo.db")
        self.config = {}
        self.orch = os.path.join(self.root.name, "orch")
        for p in (patch.object(cco, "ORCH", self.orch),
                  patch.object(cco, "installed_config", lambda: self.config),
                  patch.dict(os.environ, {"CCO_TEAM_DB": self.db})):
            p.start()
            self.addCleanup(p.stop)

    def run_cmd(self, action):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cco.team_cmd(Namespace(action=action))
        return out.getvalue()

    def conn(self):
        return contextlib.closing(loan_crm.connect(self.db))

    def seed(self):
        with self.conn() as c:
            loan_crm.seed(c, date.today())

    def queue(self, deal="D-101", email="alex.rivers@example.com"):
        with self.conn() as c:
            return loan_crm.queue_message(c, RUN, deal, "email", email, "Documents needed", "Hi, please send the payslips.\nDemo Broker",
                                          "followup-writer", "compliance-checker")

    def make_run(self, run_id, status, kind="team", pid=None):
        d = os.path.join(self.orch, "runs", run_id)
        os.makedirs(d, exist_ok=True)
        meta = {"id": run_id, "status": status, "created": "2026-12-13T01:00:00Z"}
        if kind:
            meta["kind"] = kind
        if pid is not None:
            meta["pid"] = pid
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)


class TeamSeedTest(TeamCliBase):
    def test_seed_creates_the_database_and_reports_it(self):
        out = self.run_cmd("seed")
        self.assertIn("8 deals", out)
        self.assertIn(self.db, out)
        with self.conn() as c:
            self.assertEqual(len(loan_crm.list_deals(c)), 8)

    def test_seed_resets_messages_and_the_outbox(self):
        self.seed()
        aid = self.queue()
        with self.conn() as c:
            loan_crm.decide(c, aid, "approve", "Approver")
            outfile = loan_crm.send_message(c, aid)
        self.assertTrue(os.path.exists(outfile))
        self.assertIn("8 deals", self.run_cmd("seed"))
        with self.conn() as c:
            self.assertEqual(loan_crm.list_actions(c), [])
        self.assertFalse(os.path.exists(outfile))

    def test_database_path_follows_the_dashboards_rules(self):
        other = os.path.join(self.root.name, "other", "demo.db")
        cases = [({}, self.db),  # CCO_TEAM_DB
                 ({"team": {"db": other}}, other),  # config wins
                 ({"team": {"db": "  "}}, self.db),
                 ({"team": "oops"}, self.db),
                 ({"team": {"head_model": "opus"}}, self.db)]
        for config, expected in cases:
            self.config = config
            self.assertEqual(cco.team_db_path(), expected, config)
            self.assertEqual(cco.team_db_path(), ui_server.team_db(), config)
        with patch.dict(os.environ):
            os.environ.pop("CCO_TEAM_DB")
            self.config = {}
            self.assertEqual(cco.team_db_path(), str(loan_crm.DEFAULT_DB))
            self.assertEqual(cco.team_db_path(), ui_server.team_db())

    def test_seed_uses_the_configured_database(self):
        other = os.path.join(self.root.name, "other", "demo.db")
        self.config = {"team": {"db": other}}
        self.assertIn(other, self.run_cmd("seed"))
        self.assertTrue(os.path.exists(other))
        self.assertFalse(os.path.exists(self.db))

    def test_seed_is_refused_while_a_team_run_is_alive(self):
        self.seed()
        aid = self.queue()
        self.make_run(RUN, "executing", pid=os.getpid())  # this process stands in for a live claude
        with self.assertRaises(SystemExit) as cm:
            self.run_cmd("seed")
        self.assertIn(RUN, str(cm.exception.code))
        self.assertIn("running", str(cm.exception.code))
        with self.conn() as c:
            self.assertEqual([a["id"] for a in loan_crm.list_actions(c)], [aid])  # untouched

    def test_running_states_all_block(self):
        for status in ("planning", "executing", "running", "pausing"):
            self.make_run(RUN, status, pid=os.getpid())
            self.assertEqual(cco.running_team_run(), RUN, status)

    def test_seed_goes_ahead_when_nothing_alive_is_running(self):
        self.make_run("abcdef123450", "done", pid=os.getpid())  # finished
        self.make_run("abcdef123451", "executing", pid=None)  # marked running, no process recorded
        self.make_run("abcdef123452", "executing", pid=self.dead_pid())  # dashboard died with it
        self.make_run("abcdef123453", "executing", kind=None, pid=os.getpid())  # a plan run, not a team run
        self.assertIsNone(cco.running_team_run())
        self.assertIn("8 deals", self.run_cmd("seed"))

    def test_a_corrupt_meta_file_is_ignored(self):
        d = os.path.join(self.orch, "runs", RUN)
        os.makedirs(d)
        with open(os.path.join(d, "meta.json"), "w") as f:
            f.write("{not json")
        self.assertIsNone(cco.running_team_run())

    @staticmethod
    def dead_pid():
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        return p.pid

    def test_pid_alive(self):
        self.assertTrue(cco.pid_alive(os.getpid()))
        self.assertFalse(cco.pid_alive(self.dead_pid()))
        for bad in (None, 0, -5, "12", True):
            self.assertFalse(cco.pid_alive(bad), bad)


class TeamStatusTest(TeamCliBase):
    def test_counts_by_status(self):
        self.seed()
        a1, a2, a3, a4 = (self.queue(), self.queue("D-106", "sam.whitfield@example.com"),
                          self.queue("D-102", "priya.nandakumar@example.com"), self.queue("D-103", "okafor.family@example.com"))
        with self.conn() as c:
            loan_crm.decide(c, a2, "reject", "Approver")
            loan_crm.decide(c, a3, "approve", "Approver")
            loan_crm.decide(c, a4, "approve", "Approver")
            loan_crm.send_message(c, a4)
        out = self.run_cmd("status")
        self.assertIn(self.db, out)
        for line in ("pending: 1", "approved: 1", "rejected: 1", "sent: 1"):
            self.assertIn(line, out)

    def test_zero_counts_after_a_fresh_seed(self):
        self.seed()
        out = self.run_cmd("status")
        for line in ("pending: 0", "approved: 0", "rejected: 0", "sent: 0", "applied: 0"):
            self.assertIn(line, out)

    def test_an_applied_crm_change_is_counted_as_applied(self):
        self.seed()
        with self.conn() as c:
            cid = loan_crm.propose_change(c, "r", "D-105", "stage", "conditional-approval", "Lender emailed", "p")
            loan_crm.decide(c, cid, "approve", "Approver")
            loan_crm.apply_change(c, cid)
        out = self.run_cmd("status")
        for line in ("pending: 0", "approved: 0", "sent: 0", "applied: 1"):
            self.assertIn(line, out)

    def test_no_database_yet_is_explained_and_not_created(self):
        out = self.run_cmd("status")
        self.assertIn("team seed", out)
        self.assertIn(self.db, out)
        self.assertFalse(os.path.exists(self.db))


class TeamCommandLineTest(TeamCliBase):
    def test_argparse_wiring(self):
        for action in ("seed", "status"):
            out = io.StringIO()
            with patch.object(sys, "argv", ["cco.py", "team", action]), contextlib.redirect_stdout(out):
                cco.main()
            self.assertIn("deals" if action == "seed" else "pending: 0", out.getvalue())
        with patch.object(sys, "argv", ["cco.py", "team", "nope"]), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cco.main()
        self.assertEqual(cm.exception.code, 2)

    def test_the_real_script_in_a_temp_home(self):
        home = os.path.join(self.root.name, "home")
        os.makedirs(home)
        env = dict(os.environ, USERPROFILE=home, HOME=home, CCO_TEAM_DB=self.db)

        def run(*args):
            return subprocess.run([sys.executable, os.path.join(REPO, "cco.py"), "team", *args], capture_output=True,
                                  text=True, env=env, timeout=60, cwd=self.root.name)
        seeded = run("seed")
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        self.assertIn("8 deals", seeded.stdout)
        self.assertIn(self.db, seeded.stdout)
        status = run("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("pending: 0", status.stdout)


if __name__ == "__main__":
    unittest.main()
