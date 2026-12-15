"""Tickets, S4: tickets_config, the per-run budget, the watcher's pass (tickets_tick) and the /api/tickets routes.

Nothing here talks to Jira or the network, starts claude, or opens the real home. A fake Jira client stands in for
JiraClient, run starts and resumes are recorded instead of launched, ORCH, RUNS, PLANS, PROJECTS, PAUSE_DIR, the plan
limits and toasts point at temp folders and fakes, the Jira token comes from the environment variable, and every git
repo is a throwaway made with `git init -b main` in a temp folder. Route tests use a Handler on an ephemeral port.
"""
import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import present  # noqa: E402


def _import_ui_server():
    """ui_server reads (or creates) ORCH/ui_token when it is first imported. If this module is the first to import it
    in the process, point ORCH at a throwaway folder for that moment and put every path derived from it back after."""
    if "ui_server" in sys.modules:
        return sys.modules["ui_server"]
    tmp = tempfile.mkdtemp(prefix="cco-tickets-import-")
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
import jira_client  # noqa: E402
import run_git  # noqa: E402
import ticket_watch  # noqa: E402

JIRA_TOKEN = "tok-SECRET-0123456789"
SESSION = "8706ada0-1f34-4ade-b9fa-%012x"  # a run's Claude session id: only a run that reached claude has one
UI_TOKEN = "test-token-for-the-tickets-tests"
SITE = "https://example.atlassian.net"
EMAIL = "me@example.com"
PRIVATE_EMAIL = "someone@mailbox.test"  # not an example.com address: presentation mode must hide it
SHOWCASE = {"title": "Demo", "projects": [{"alias": "My app", "show_titles": True, "plans": ["my-app"]}],
            "never_show": ["Client Company Name"]}
JQL = 'project = LANE AND labels = "agent" AND statusCategory = "To Do" ORDER BY created ASC'
PLAN_DONE = ("# Footer fix\nGoal: Fix the footer\n## Steps\n"
             "### S1 Find the footer [risk: low] [agent: coder]\nStatus: done\n"
             "### S2 Fix the footer [risk: med] [agent: coder]\nStatus: done\n"
             "### S3 Test the footer [risk: low] [agent: coder]\nStatus: done\n"
             "## Log\n- 18:01 S1 reviewer PASS\n- 18:09 FINAL GATE PASS (all three steps reviewed)\n")


def strings(obj):
    """Every str value and every dict key of a JSON value (json.dumps would escape line breaks)."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from strings(v)


def sh(repo, *args):
    code, out, err = run_git.git(repo, *args)
    if code != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {err}")
    return out.strip()


def write(folder, name, text):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, name), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def issue(key, summary="Fix the footer", reporter="self-1", labels=("agent",), category="new",
          created="2026-12-14T09:00:00.000+0800", description="The footer overlaps the cart on small screens."):
    return {"key": key, "fields": {"summary": summary, "labels": list(labels), "created": created,
                                   "status": {"name": "To Do", "statusCategory": {"key": category}},
                                   "reporter": {"accountId": reporter}, "description": description}}


class FakeJira:
    """Records every call; `errors` maps a method name to the exception it raises."""

    def __init__(self, issues=()):
        self.site = SITE
        self.issues = list(issues)
        self.calls = []
        self.errors = {}
        self.moves = [{"id": "11", "name": "Start", "to": {"id": "3", "name": "In Progress"}},
                      {"id": "21", "name": "Send to review", "to": {"id": "4", "name": "In Review"}}]

    def _call(self, name, *args):
        self.calls.append((name,) + args)
        if name in self.errors:
            raise self.errors[name]

    def myself(self):
        self._call("myself")
        return {"accountId": "self-1", "displayName": "Test User"}

    def search(self, jql, fields, max_total=50):
        self._call("search", jql, tuple(fields), max_total)
        return [json.loads(json.dumps(i)) for i in self.issues][:max_total]

    def transitions(self, key):
        self._call("transitions", key)
        return [json.loads(json.dumps(m)) for m in self.moves]

    def transition_to(self, key, target):
        self._call("transition_to", key, target)
        return target

    def comment(self, key, paragraphs):
        self._call("comment", key, list(paragraphs))
        return "10001"

    def create_issue(self, project_key, summary, paragraphs, labels, issue_type="Task"):
        self._call("create_issue", project_key, summary, list(paragraphs), list(labels), issue_type)
        return {"key": project_key + "-99", "url": self.browse_url(project_key + "-99")}

    def browse_url(self, key):
        return SITE + "/browse/" + key

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class TicketsBase(unittest.TestCase):
    """A temp home with a throwaway target repo, the tickets block switched on, and nothing real reachable."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cco-tickets-")  # the temp folder is inside the user folder on Windows
        self.addCleanup(shutil.rmtree, self.root, True)
        j = lambda *p: os.path.join(self.root, *p)
        self.orch, self.home = j("orch"), j("home")
        for d in (self.orch, j("orch", "runs"), j("orch", "plans"), j("projects"), self.home):
            os.makedirs(d, exist_ok=True)
        gitconfig = j("gitconfig")
        open(gitconfig, "w").close()
        self.limits = None
        self.toast = MagicMock()
        patches = [
            patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.root, "GIT_CONFIG_GLOBAL": gitconfig,
                                    "GIT_CONFIG_NOSYSTEM": "1", "CCO_NOTIFY": "off", "CCO_JIRA_TOKEN": JIRA_TOKEN}),
            patch.object(cco, "ORCH", self.orch),
            patch.object(cco, "SETTINGS", j("claude-settings.json")),
            patch.object(cco, "MANIFEST", j("orch", "manifest.json")),
            patch.object(ui_server, "PROJECTS", j("projects")),
            patch.object(ui_server, "PLANS", j("orch", "plans")),
            patch.object(ui_server, "RUNS", j("orch", "runs")),
            patch.object(ui_server, "PAUSE_DIR", j("orch", "pause")),
            patch.object(ui_server, "DESIGNS", j("orch", "designs")),
            patch.object(ui_server, "HOME", self.home),
            patch.object(ui_server, "TOKEN", UI_TOKEN),
            patch.object(ui_server.task_queue, "QUEUE_FILE", j("orch", "queue.json")),
            patch.object(ui_server.task_queue, "QUEUE_DIR", j("orch", "queue")),
            patch.object(ui_server.plan_limits, "over", lambda reading=None: self.limits),
            patch.object(ui_server.plan_limits, "current", lambda: None),
            patch.object(ui_server.plan_limits, "threshold", lambda: 95.0),
            patch.object(ui_server.notify, "toast", self.toast),
            patch.object(ui_server, "_schedule_warned", set()),
            patch.dict(ui_server._cache, clear=True),
            patch.dict(ui_server.PROCS, clear=True),
            patch.dict(ui_server._rendered, clear=True),
            patch.dict(ui_server._repo_cache, {"at": float("inf"), "folders": []}),  # never scans real repo folders
            patch.dict(ui_server.REPO_REFS, {"by_repo": {}}, clear=True),
            patch.dict(ui_server.USAGE, {"at": 0, "by_project": {}, "outcomes_by_project": {}, "error": None}),
            patch.dict(ui_server._ticket_projects, clear=True),
            patch.dict(ui_server.TICKETS_RT, ui_server._fresh_tickets_rt()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.target = self.make_repo(os.path.join(self.home, "lane-demo"))
        self.worktree = os.path.join(self.orch, "worktrees", "lane-demo-agent")
        self.tickets = {"enabled": True, "site": SITE, "email": EMAIL, "project_key": "LANE", "target_path": self.target}
        self.save_tickets()

    # ------------------------------------------------------------ fixtures

    def make_repo(self, path):
        os.makedirs(path)
        sh(path, "init", "-q", "-b", "main")
        sh(path, "config", "user.name", "Test")
        sh(path, "config", "user.email", "test@example.com")
        write(path, "a.txt", "one\n")
        write(path, "setup_ok.py", "print('installed')\n")
        write(path, "setup_fail.py", "import sys\nprint('broken')\nsys.exit(3)\n")
        write(path, "setup_slow.py", "import time\nprint('slow', flush=True)\ntime.sleep(120)\n")
        sh(path, "add", "a.txt", "setup_ok.py", "setup_fail.py", "setup_slow.py")
        sh(path, "commit", "-q", "-m", "init")
        return path

    def save_tickets(self, **changes):
        self.tickets.update(changes)
        with open(os.path.join(self.orch, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"project_roots": [os.path.join(self.root, "repos")], "team": {"scheduler": False},
                       "tickets": self.tickets}, f)

    def make_project(self, folder):
        """A dashboard project (transcript folder) whose session ran in `folder`, named the way Claude Code names it."""
        name = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(folder))
        d = os.path.join(ui_server.PROJECTS, name)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "11111111-2222-4333-8444-555555555555.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "cwd": folder, "timestamp": "2026-12-14T10:00:00.000Z",
                                "message": {"role": "user", "content": "work on the ticket"}}) + "\n")
        old = time.time() - 3600
        os.utime(path, (old, old))
        return name

    def saved_tickets(self):
        with open(os.path.join(self.orch, "config.json"), encoding="utf-8") as f:
            return json.load(f)["tickets"]

    def state(self):
        return ticket_watch.load_state(os.path.join(self.orch, "tickets_state.json"))

    def put_state(self, st):
        ticket_watch.save_state(os.path.join(self.orch, "tickets_state.json"), st)

    @staticmethod
    def now():
        return datetime.now().astimezone()

    def make_run(self, run_id, **fields):
        os.makedirs(os.path.join(ui_server.RUNS, run_id), exist_ok=True)
        meta = {"id": run_id, "project_path": self.worktree, "task": "x", "status": "done", "phase": "execute",
                "created": ui_server.iso(time.time()), "messages": []}
        meta.update(fields)
        ui_server.save_meta(meta)
        return meta

    def view(self):
        return json.loads(json.dumps(ui_server.tickets_view()))


class TickBase(TicketsBase):
    """start_run and resume are recorded: a started run is "executing" and live (in PROCS) until a test changes it."""

    def setUp(self):
        super().setUp()
        self.started, self.resumed = [], []
        self.jira = FakeJira()
        for p in (patch.object(ui_server, "start_run", self.fake_start),
                  patch.object(ui_server, "resume", self.fake_resume)):
            p.start()
            self.addCleanup(p.stop)

    def fake_start(self, body):
        self.started.append(body)
        run_id = "abc%09x" % len(self.started)
        meta = self.make_run(run_id, project_path=body["project_path"], task=body["task"], status="executing",
                             git={"enabled": True, "branch": f"cco/ticket-{run_id[:6]}", "base": "abc1234",
                                  "from_branch": "HEAD"}, session_id=SESSION % len(self.started),
                             budget_usd=body.get("budget_usd"), source=body.get("source"))
        ui_server.PROCS[run_id] = object()
        return meta

    def fake_resume(self, body):
        self.resumed.append(body["run_id"])
        return {"paused": False}

    def set_run(self, run_id, **changes):
        meta = ui_server.load_meta(run_id)
        meta.update(changes)
        ui_server.save_meta(meta)
        if meta["status"] not in ui_server.RUNNING:
            ui_server.PROCS.pop(run_id, None)

    def tick(self, now=None, client=None):
        return ui_server.tickets_tick(now=now or self.now(), client=client or self.jira)

    def pick_one(self):
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual(len(self.started), 1)
        return self.state()["tickets"]["LANE-1"]["run_ids"][-1]

    def toasts(self, word):
        return [c for c in self.toast.call_args_list if word in str(c.args[0])]


# ---------------------------------------------------------------- config


class TicketsConfigTest(TicketsBase):
    def test_repo_config_json_has_the_tickets_block_switched_off_and_empty(self):
        with open(os.path.join(REPO, "config.json"), encoding="utf-8") as f:
            block = json.load(f)["tickets"]
        self.assertEqual((block["enabled"], block["site"], block["email"], block["project_key"], block["target_path"]),
                         (False, "", "", "", ""))
        self.assertEqual(block["label"], "agent")
        self.assertEqual(set(block), set(ui_server.TICKETS_DEFAULTS))

    def test_defaults_without_a_block(self):
        with open(os.path.join(self.orch, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"tickets": {}}, f)
        cfg = ui_server.tickets_config()
        self.assertEqual(cfg, ui_server.TICKETS_DEFAULTS)
        self.assertEqual((cfg["poll_seconds"], cfg["max_parallel"], cfg["run_budget_usd"], cfg["mode"]), (60, 1, 3.0, "full"))
        self.assertEqual(cfg["transitions"], {"start": "In Progress", "review": "In Review", "blocked": ""})

    def test_bad_values_fall_back_to_the_defaults_with_a_warning(self):
        bad = {"poll_seconds": 5, "max_parallel": 2, "project_key": "lane", "run_budget_usd": 99, "daily_budget_usd": 0,
               "site": "http://example.atlassian.net", "target_path": os.path.join(self.root, "nowhere"),
               "label": "a b", "transitions": "x", "setup_command": "npm ci && del *", "max_tickets_per_day": 0,
               "email": "not an email", "base_branch": "HEAD", "mode": "plan", "allowed_reporters": "a b;c"}
        with open(os.path.join(self.orch, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"tickets": bad}, f)
        with self.assertLogs("cco.ui", "WARNING") as logs:
            cfg = ui_server.tickets_config()
        for key in bad:
            self.assertEqual(cfg[key], ui_server.TICKETS_DEFAULTS[key], key)
            self.assertTrue(any(f"tickets.{key}" in line for line in logs.output), key)

    def test_good_values_are_kept_and_tidied(self):
        self.save_tickets(site=SITE + "/", allowed_reporters=["abc-1", "557058:f581"], setup_command="  npm   ci ",
                          transitions={"review": " Code Review "}, poll_seconds=120, base_branch="main")
        cfg = ui_server.tickets_config()
        self.assertEqual(cfg["site"], SITE)
        self.assertEqual(cfg["allowed_reporters"], ["abc-1", "557058:f581"])
        self.assertEqual(cfg["setup_command"], "npm ci")
        self.assertEqual(cfg["transitions"], {"start": "In Progress", "review": "Code Review", "blocked": ""})
        self.assertEqual((cfg["poll_seconds"], cfg["base_branch"], cfg["target_path"]), (120, "main", self.target))

    def test_a_worktree_inside_the_target_is_refused(self):
        self.save_tickets(worktree_path=os.path.join(self.target, "agent"))
        with self.assertLogs("cco.ui", "WARNING"):
            self.assertEqual(ui_server.tickets_config()["worktree_path"], "")
        self.assertEqual(ui_server.tickets_worktree(ui_server.tickets_config()), self.worktree)


# ---------------------------------------------------------------- per-run budget and source


class RunBudgetTest(TicketsBase):
    def setUp(self):
        super().setUp()
        self.argv = []
        for p in (patch.object(ui_server, "claude_binary", lambda: "claude"),
                  patch.object(ui_server, "launch",
                               lambda meta, prompt, resume=None: self.argv.append(ui_server.build_cmd(meta, prompt, resume)))):
            p.start()
            self.addCleanup(p.stop)

    def start(self, **extra):
        return ui_server.start_run(dict({"project_path": self.target, "task": "Fix it", "mode": "full",
                                         "commit_steps": False}, **extra))

    def test_budget_out_of_range_is_refused_before_a_run_exists(self):
        for bad in (0.1, 0.49, 50.5, "3", True, float("nan"), [3]):
            with self.assertRaises(ValueError) as caught:
                self.start(budget_usd=bad)
            self.assertEqual(str(caught.exception), "budget_usd must be between 0.5 and 50", bad)
        self.assertEqual(os.listdir(ui_server.RUNS), [])

    def test_budget_reaches_the_command_line_and_the_record(self):
        meta = self.start(budget_usd=3)
        cmd = self.argv[-1]
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "3.0")
        self.assertEqual(ui_server.load_meta(meta["id"])["budget_usd"], 3.0)

    def test_runs_without_a_budget_are_unchanged(self):
        meta = self.start()
        self.assertNotIn("--max-budget-usd", self.argv[-1])
        self.assertNotIn("budget_usd", ui_server.load_meta(meta["id"]))

    def test_resume_keeps_the_whole_budget_and_refuses_when_it_is_used_up(self):
        meta = self.start(budget_usd=3)
        meta.update(cost_total=2.5, session_id="8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2", status="interrupted")
        ui_server.save_meta(meta)
        cmd = ui_server.build_cmd(meta, "go on", resume=meta["session_id"])
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "3.0")
        meta["cost_total"] = 3.0
        ui_server.save_meta(meta)
        with self.assertRaisesRegex(ValueError, "budget for this run is used up"):
            ui_server.resume({"run_id": meta["id"]})
        self.assertEqual(ui_server.load_meta(meta["id"])["status"], "interrupted")  # refused before anything changed

    def test_a_launch_failure_marks_the_saved_record_failed_and_raises_as_before(self):
        with patch.object(ui_server, "launch", side_effect=RuntimeError("claude binary not found")):
            with self.assertRaisesRegex(RuntimeError, "^claude binary not found$"):
                self.start(budget_usd=3)
        (run_id,) = os.listdir(ui_server.RUNS)
        meta = ui_server.load_meta(run_id)
        self.assertEqual((meta["status"], meta["ended_reason"]), ("failed", "Could not start: claude binary not found"))
        self.assertTrue(meta.get("finished"))
        self.assertNotIn(run_id, ui_server.PROCS)

    def test_source_is_stored_and_checked(self):
        source = {"kind": "jira", "key": "LANE-1", "url": SITE + "/browse/LANE-1"}
        meta = self.start(budget_usd=3, source=source)
        self.assertEqual(ui_server.load_meta(meta["id"])["source"], source)
        for bad in ({"kind": "jira", "key": "lane-1", "url": SITE + "/browse/lane-1"},
                    {"kind": "jira", "key": "LANE-1", "url": "https://evil.example/browse/LANE-1"},
                    {"kind": "jira", "key": "LANE-1", "url": "https://example.atlassian.net.evil.example/x"},
                    {"kind": "other", "key": "LANE-1", "url": SITE + "/browse/LANE-1"}, "LANE-1"):
            with self.assertRaises(ValueError, msg=bad):
                self.start(source=bad)


# ---------------------------------------------------------------- the watcher's pass


class PickupTest(TickBase):
    def test_one_eligible_issue_starts_one_run_moves_and_comments(self):
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual(len(self.started), 1)
        body = self.started[0]
        self.assertEqual(body["budget_usd"], 3.0)
        self.assertEqual(ui_server.norm(body["project_path"]), ui_server.norm(self.worktree))
        self.assertEqual((body["mode"], body["permission_mode"], body["commit_steps"]), ("full", "auto", True))
        self.assertTrue(body["task"].startswith("Jira ticket LANE-1: Fix the footer\n"))
        self.assertEqual(body["task"].count("\n<<<TICKET\n"), 1)
        self.assertIn("The footer overlaps the cart", body["task"])
        self.assertEqual(body["source"], {"kind": "jira", "key": "LANE-1", "url": SITE + "/browse/LANE-1"})
        self.assertTrue(os.path.isfile(os.path.join(self.worktree, ".git")))
        self.assertEqual(self.jira.named("search"), [("search", JQL, tuple(jira_client.issue_fields()), 50)])
        self.assertEqual(self.jira.named("transition_to"), [("transition_to", "LANE-1", "In Progress")])
        comments = self.jira.named("comment")
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0][2][0].startswith("Picked up by the Claude orchestrator at "))
        st = self.state()
        t = st["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["branch"], len(t["run_ids"])), ("working", "cco/ticket-abc000", 1))
        kinds = [e["kind"] for e in st["events"]]
        for kind in ("created-copy", "picked", "moved", "commented"):
            self.assertIn(kind, kinds)
        self.assertEqual(st["watcher"]["polls_ok"], 1)
        self.assertEqual(st["watcher"]["base_branch"], "main")

        self.jira.issues.append(issue("LANE-2", created="2026-12-14T09:30:00.000+0800"))
        self.jira.calls.clear()
        self.tick()  # the run is still executing: one agent copy, one slot
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.jira.named("search"), [])
        self.assertEqual(self.view()["watcher"]["reason"], "busy: 1 running")

    def test_only_the_token_owner_counts_when_no_reporters_are_listed(self):
        self.jira.issues = [issue("LANE-1", reporter="someone-else")]
        self.tick()
        self.assertEqual(self.started, [])
        self.assertEqual(len(self.jira.named("myself")), 1)
        self.save_tickets(allowed_reporters=["someone-else"])
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_at_most_one_new_ticket_per_tick(self):
        self.jira.issues = [issue("LANE-1"), issue("LANE-2", created="2026-12-14T09:30:00.000+0800")]
        self.tick()
        self.assertEqual([b["source"]["key"] for b in self.started], ["LANE-1"])

    def test_a_ticket_from_an_approved_dev_request_is_picked_up_like_any_other(self):
        # the dashboard makes it with the token owner as reporter and labels <label>, bot-team, cco-req-<run>-<id>
        self.jira.issues = [issue("LANE-1", summary="Add a valuation date to deals (rule 9)",
                                  labels=("agent", "bot-team", "cco-req-abcdef12-3"),
                                  description="Raised by the Bot team's Operations Manager (run abcdef12).")]
        self.tick()
        self.assertEqual([b["source"]["key"] for b in self.started], ["LANE-1"])
        self.assertIn("Add a valuation date to deals (rule 9)", self.started[0]["task"])
        self.assertEqual(self.jira.named("create_issue"), [])  # the watcher never makes tickets

    def test_a_done_run_with_a_complete_reviewed_plan_moves_to_review(self):
        run_id = self.pick_one()
        write(os.path.join(ui_server.PLANS, "lane-demo-agent"), "2026-12-14-footer.md", PLAN_DONE)
        self.set_run(run_id, status="done", cost_total=1.2345, finished=ui_server.iso(time.time() + 1))
        self.jira.calls.clear()
        self.tick()
        self.assertEqual(self.jira.named("transition_to"), [("transition_to", "LANE-1", "In Review")])
        text = " ".join(self.jira.named("comment")[0][2])
        self.assertIn("3 of 3 steps", text)
        self.assertIn("final review: PASS", text)
        self.assertIn("Cost: US$1.23", text)
        self.assertEqual(self.state()["tickets"]["LANE-1"]["state"], "review")
        self.assertEqual(len(self.toasts("Ready for review: LANE-1")), 1)
        project = self.make_project(self.worktree)
        row = self.view()["tickets"][0]
        self.assertEqual((row["key"], row["run_status"], row["plan_file"]), ("LANE-1", "done", "2026-12-14-footer.md"))
        self.assertEqual(row["plan_name"], project)  # the real project name outside presentation mode
        self.assertEqual(ui_server.plan_board(row["plan_name"], row["plan_file"])["progress"], {"done": 3, "total": 3})
        self.assertEqual(row["plan"], {"done": 3, "total": 3, "pass": row["plan"]["pass"], "fix": 0, "final": "PASS"})

    def test_a_done_run_without_a_plan_needs_a_person(self):
        run_id = self.pick_one()
        self.set_run(run_id, status="done", finished=ui_server.iso(time.time() + 1))
        self.tick()
        t = self.state()["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["note"]), ("blocked", "finished but no plan file was found"))
        self.assertEqual(len(self.toasts("Needs a person: LANE-1")), 1)

    def test_an_interrupted_run_is_resumed(self):
        run_id = self.pick_one()
        self.set_run(run_id, status="interrupted")
        self.tick()
        self.assertEqual(self.resumed, [run_id])
        self.assertEqual(self.state()["tickets"]["LANE-1"]["resumes"], 1)

    def test_a_run_left_running_by_a_restart_reads_as_interrupted(self):
        run_id = self.pick_one()
        ui_server.PROCS.pop(run_id)  # the dashboard restarted: the record still says executing
        self.tick()
        self.assertEqual(self.resumed, [run_id])

    def test_the_stderr_tail_shows_a_limit_failure(self):
        run_id = self.pick_one()
        with open(os.path.join(ui_server.RUNS, run_id, "stderr.log"), "w", encoding="utf-8") as f:
            f.write("x" * 9000 + "\nClaude AI usage limit reached|1765800000\n")
        self.set_run(run_id, status="failed", result={"text": "", "error": True})
        self.tick()
        t = self.state()["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["attempts"]), ("waiting-limit", 0))
        self.assertEqual(self.resumed, [])
        self.assertNotIn("stderr_tail", ui_server.load_meta(run_id))  # read for the decision, never written

    def test_a_limit_waiting_ticket_blocks_a_new_pickup(self):
        run_id = self.pick_one()
        self.set_run(run_id, status="paused", paused_reason="Plan usage is at 97% of the 5-hour limit")  # wrap_up_runs
        self.limits = ("five_hour", 97.0, time.time() + 3600)
        self.tick()
        self.assertEqual(self.state()["tickets"]["LANE-1"]["state"], "waiting-limit")
        self.limits = None  # the reading cleared, but the wait (reset + 2 min) is not over
        self.jira.issues.append(issue("LANE-2", created="2026-12-14T09:30:00.000+0800"))
        self.tick()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.resumed, [])
        self.assertEqual(self.view()["watcher"]["reason"], "busy: 1 running")

    def test_a_run_continued_by_hand_in_the_agent_copy_holds_the_slot(self):
        run_id = self.pick_one()
        self.set_run(run_id, status="stopped")
        self.tick()  # stopped by a person: the ticket needs a person
        self.assertEqual(self.state()["tickets"]["LANE-1"]["state"], "blocked")
        self.set_run(run_id, status="executing")  # a person pressed Continue on the run itself
        ui_server.PROCS[run_id] = object()
        self.jira.issues = [issue("LANE-2", created="2026-12-14T09:30:00.000+0800")]
        self.tick()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.view()["watcher"]["reason"], "busy: 1 running")
        self.set_run(run_id, status="done")
        self.tick()
        self.assertEqual(len(self.started), 2)

    def test_an_untracked_interrupted_run_holds_the_slot_but_a_failed_one_does_not(self):
        self.tick()  # nothing to pick up: the agent copy is made
        self.make_run("abcdef0000a1", status="interrupted", session_id=SESSION % 99)  # a person's own run, no ticket
        self.jira.issues = [issue("LANE-1")]
        for status, act in (("interrupted", "Continue"), ("paused", "Continue"), ("awaiting-approval", "approve its plan")):
            self.set_run("abcdef0000a1", status=status)
            self.tick()
            self.assertEqual(self.started, [], status)
            watcher = self.view()["watcher"]
            self.assertEqual((watcher["state"], watcher["reason"]),
                             ("waiting", f"Run abcdef0000a1 holds the agent copy: open it and {act}, or Mark stopped"))
        self.assertEqual(len([a for a in self.state()["alerts"] if "abcdef0000a1" in a["text"]]), 1)
        self.set_run("abcdef0000a1", status="failed")
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_failed_moves_to_two_statuses_raise_two_alerts(self):
        self.jira.errors["transition_to"] = jira_client.JiraError(None, "no transition for this ticket")
        run_id = self.pick_one()
        write(os.path.join(ui_server.PLANS, "lane-demo-agent"), "2026-12-14-footer.md", PLAN_DONE)
        self.set_run(run_id, status="done", finished=ui_server.iso(time.time() + 1))
        self.tick()
        moves = [a["text"] for a in self.state()["alerts"] if a["text"].startswith("Could not move LANE-1")]
        self.assertEqual(len(moves), 2, moves)
        self.assertIn("In Progress", moves[0])
        self.assertIn("In Review", moves[1])

    def jira_run(self, run_id, **fields):
        return self.make_run(run_id, source={"kind": "jira", "key": "LANE-9", "url": SITE + "/browse/LANE-9"},
                             project_path=os.path.join(self.root, "elsewhere"), **fields)

    def test_a_ticket_starts_only_when_its_whole_budget_fits_under_the_daily_cap(self):
        self.save_tickets(daily_budget_usd=20, run_budget_usd=5)
        self.jira_run("abcdef000099", cost_total=15.01)
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual((self.started, self.jira.named("search")), ([], []))
        watcher = self.view()["watcher"]
        self.assertEqual((watcher["state"], watcher["reason"]),
                         ("waiting", "daily spend cap reached: today's ticket runs count US$15.01 and the next may use "
                                     "up to US$5.00, over the US$20.00 cap"))
        self.set_run("abcdef000099", cost_total=15.0)  # 15 + 5 = 20: exactly the cap still starts
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_a_ticket_run_with_no_recorded_cost_counts_its_whole_budget(self):
        self.save_tickets(daily_budget_usd=20, run_budget_usd=5)
        self.jira_run("abcdef000098", cost_total=12.0)
        self.jira_run("abcdef000099", status="failed", budget_usd=5.0, session_id=SESSION % 99)  # no cost recorded
        self.jira_run("abcdef000097", status="failed", budget_usd=5.0)  # no session: it never reached claude
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual(self.started, [])  # 12 + 5 counted, + 5 for the next run = 22, over 20
        self.assertTrue(self.view()["watcher"]["reason"].startswith(
            "daily spend cap reached: today's ticket runs count US$17.00 "), self.view()["watcher"]["reason"])
        self.assertEqual(self.view()["today"]["spend"], 17.0)

    def test_a_blocked_tickets_interrupted_run_is_named_with_one_alert_until_marked_stopped(self):
        run_id = self.pick_one()
        for _ in range(4):
            self.set_run(run_id, status="interrupted")
            self.tick()
        self.assertEqual(self.state()["tickets"]["LANE-1"]["note"], "interrupted 3 times")
        self.jira.issues = [issue("LANE-2", created="2026-12-14T09:30:00.000+0800")]
        self.tick()
        self.tick()
        self.assertEqual(len(self.started), 1)
        watcher = self.view()["watcher"]
        reason = f"Run {run_id} of LANE-1 holds the agent copy: open it and Continue, or Mark stopped"
        self.assertEqual((watcher["state"], watcher["reason"]), ("waiting", reason))
        self.assertEqual([a["text"] for a in self.state()["alerts"] if run_id in a["text"]],
                         [reason + ". No new ticket starts until then."])
        ui_server.stop_run({"id": run_id})  # the dashboard's Mark stopped: the run reads "stopped" and frees the copy
        self.assertEqual(ui_server.load_meta(run_id)["status"], "stopped")
        self.tick()
        self.assertEqual([b["source"]["key"] for b in self.started], ["LANE-1", "LANE-2"])

    def test_a_tracked_run_with_no_session_is_blocked_not_resumed(self):
        run_id = self.pick_one()
        meta = ui_server.load_meta(run_id)
        meta.pop("session_id")
        ui_server.save_meta(meta)
        self.set_run(run_id, status="interrupted")
        self.tick()
        self.assertEqual(self.resumed, [])
        t = self.state()["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["note"]), ("blocked", "the run never started"))
        self.assertIn("Needs a person: the run never started.", [c[2][0] for c in self.jira.named("comment")])
        self.assertEqual(len(self.toasts("Needs a person: LANE-1")), 1)

    def test_a_run_that_never_reached_claude_counts_nothing_toward_the_cap(self):
        self.save_tickets(daily_budget_usd=20, run_budget_usd=5)
        self.jira_run("abcdef000098", cost_total=10.0)
        for n in range(3):  # three launch failures: no session, so no spend
            self.jira_run("abcdef00009%d" % n, status="failed", budget_usd=5.0)
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.view()["today"]["spend"], 10.0)

    def test_daily_spend_cap_stops_before_any_search(self):
        self.make_run("abcdef000099", source={"kind": "jira", "key": "LANE-9", "url": SITE + "/browse/LANE-9"},
                      cost_total=10.2)
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual((self.started, self.jira.named("search")), ([], []))
        watcher = self.view()["watcher"]
        self.assertEqual(watcher["state"], "waiting")
        self.assertTrue(watcher["reason"].startswith("daily spend cap reached"), watcher["reason"])
        self.assertEqual(self.view()["today"]["spend"], 10.2)

    def test_three_jira_failures_raise_one_alert_and_one_toast(self):
        self.jira.errors["search"] = jira_client.JiraError(500, "HTTP 500")
        for _ in range(4):
            self.tick()
        st = self.state()
        self.assertEqual(len([a for a in st["alerts"] if a["level"] == "error"]), 1)
        self.assertEqual(len(self.toasts("Jira")), 1)
        w = st["watcher"]
        self.assertEqual((w["polls_failed"], w["fail_streak"], w["last_error"], w["last_ok"]), (4, 4, "HTTP 500", None))
        self.assertEqual(self.view()["watcher"]["state"], "error")
        del self.jira.errors["search"]
        self.tick()
        self.assertEqual((self.state()["watcher"]["fail_streak"], self.state()["watcher"]["last_error"]), (0, ""))

    def test_rate_limited_waits_retry_after_clamped_to_an_hour(self):
        now = self.now()
        self.jira.errors["search"] = jira_client.RateLimited(120)
        self.tick(now=now)
        self.assertEqual(ui_server.TICKETS_RT["next_poll"], now + timedelta(seconds=120))
        self.jira.errors["search"] = jira_client.RateLimited(99999)
        self.tick(now=now)
        self.assertEqual(ui_server.TICKETS_RT["next_poll"], now + timedelta(seconds=3600))
        self.assertEqual(self.state()["watcher"]["fail_streak"], 0)

    def test_a_jira_error_on_a_move_is_an_event_and_one_alert_but_the_tick_goes_on(self):
        self.jira.errors["transition_to"] = jira_client.JiraError(None, "no transition to 'In Progress' for LANE-1")
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        st = self.state()
        self.assertEqual(st["tickets"]["LANE-1"]["state"], "working")
        self.assertEqual(len(self.jira.named("comment")), 1)  # the comment after the failed move still went out
        self.assertTrue(any(e["kind"] == "error" and "no transition" in e["text"] for e in st["events"]))
        self.assertEqual(len([a for a in st["alerts"] if "LANE-1" in a["text"]]), 1)

    def test_dirty_agent_copy_blocks_pickup_with_one_alert_and_toast(self):
        self.tick()  # nothing to pick up: the agent copy is made
        write(self.worktree, "stray.txt", "left behind\n")
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.tick()
        self.assertEqual(self.started, [])
        self.assertEqual(self.jira.named("search")[1:], [])  # only the first, clean tick searched
        watcher = self.view()["watcher"]
        self.assertEqual((watcher["state"], watcher["reason"]),
                         ("error", "agent copy has uncommitted changes: 1 changed files"))
        self.assertEqual(len([a for a in self.state()["alerts"] if "uncommitted" in a["text"]]), 1)
        self.assertEqual(len(self.toasts("Agent copy")), 1)
        os.remove(os.path.join(self.worktree, "stray.txt"))
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_detached_target_without_base_branch_needs_setup(self):
        sh(self.target, "switch", "-q", "--detach", "HEAD")
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        watcher = self.view()["watcher"]
        self.assertEqual((watcher["state"], watcher["reason"]),
                         ("setup needed", "set base_branch (the target repo is on a detached HEAD)"))
        self.assertFalse(os.path.exists(self.worktree))
        self.assertEqual((self.jira.calls, self.started), ([], []))
        self.save_tickets(base_branch="main")
        self.tick()
        self.assertTrue(os.path.isdir(self.worktree))
        self.assertEqual(len(self.started), 1)

    def test_a_value_error_from_jira_client_means_setup_needed(self):
        with patch.object(ui_server.jira_client, "JiraClient", side_effect=ValueError("invalid Jira site URL")):
            ui_server.tickets_tick(now=self.now())
        watcher = self.view()["watcher"]
        self.assertEqual(watcher["state"], "setup needed")
        self.assertIn("invalid Jira site URL", watcher["reason"])
        self.assertFalse(os.path.exists(self.worktree))

    def test_missing_setup_lists_what_is_missing_and_calls_nothing(self):
        self.save_tickets(site="", email="", project_key="")
        made = MagicMock()
        with patch.dict(os.environ, {"CCO_JIRA_TOKEN": ""}), patch.object(ui_server.jira_client, "JiraClient", made):
            ui_server.tickets_tick(now=self.now())
            watcher = self.view()["watcher"]
        made.assert_not_called()
        self.assertEqual((watcher["state"], watcher["reason"]), ("setup needed", "missing: site, email, token, project_key"))
        self.assertFalse(os.path.exists(self.worktree))

    def test_switched_off_does_nothing(self):
        self.save_tickets(enabled=False)
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual((self.jira.calls, self.started), ([], []))
        self.assertEqual(self.view()["watcher"]["state"], "off")
        self.assertIsNotNone(self.state()["watcher"]["last_poll"])


class Crash(BaseException):
    """The dashboard dying at that line: no `except Exception` in the pass catches it."""


class RecoveryTest(TickBase):
    """Work the state file doesn't know about is read back from the run records (A1), and a resume refused for a used-up
    budget blocks the ticket at once (A3)."""

    def crash_after_start(self):
        """LANE-1's run starts, then the dashboard dies before the state file records it."""
        self.jira.issues = [issue("LANE-1")]
        real_save = ticket_watch.save_state

        def dying_save(path, st):
            if "LANE-1" in st["tickets"]:
                raise Crash()
            return real_save(path, st)
        with patch.object(ui_server.ticket_watch, "save_state", dying_save), self.assertRaises(Crash):
            self.tick()
        self.assertEqual(len(self.started), 1)
        self.assertNotIn("LANE-1", self.state()["tickets"])
        self.assertEqual(self.jira.named("transition_to") + self.jira.named("comment"), [])
        self.jira.calls.clear()
        ui_server.PROCS.clear()  # the restart: no live process and a fresh watcher in memory
        ui_server.TICKETS_RT.clear()
        ui_server.TICKETS_RT.update(ui_server._fresh_tickets_rt())
        return "abc%09x" % 1

    def test_a_run_started_before_a_crash_is_adopted_not_started_again(self):
        run_id = self.crash_after_start()
        self.tick()
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.jira.named("search"), [])  # the adopted ticket holds the slot
        st = self.state()
        t = st["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["run_ids"], t["summary"], t["branch"], t["url"]),
                         ("working", [run_id], "Fix the footer", "cco/ticket-abc000", SITE + "/browse/LANE-1"))
        self.assertEqual(ticket_watch.parse_time(t["picked_at"]),
                         ticket_watch.parse_time(ui_server.load_meta(run_id)["created"]))
        self.assertTrue(any(e["kind"] == "picked" and e["text"].startswith(f"Adopted run {run_id} after a restart")
                            for e in st["events"]), st["events"])
        self.assertEqual(self.jira.named("transition_to"), [("transition_to", "LANE-1", "In Progress")])
        self.assertEqual(len(self.jira.named("comment")), 1)
        self.assertEqual(self.resumed, [run_id])  # interrupted by the restart: resumed like any tracked run
        self.assertEqual(ticket_watch.picks_today(st, self.now()), 1)
        self.tick()
        self.assertEqual((len(self.started), len(self.jira.named("comment"))), (1, 1))  # adopted once

    def test_a_failed_untracked_run_is_not_adopted(self):
        run_id = self.crash_after_start()
        self.set_run(run_id, status="failed")
        self.tick()  # LANE-1 is still in To Do in Jira: picked up again as new
        self.assertEqual(len(self.started), 2)
        self.assertEqual(self.state()["tickets"]["LANE-1"]["run_ids"], ["abc%09x" % 2])

    def test_a_released_ticket_is_not_adopted_again(self):
        run_id = self.pick_one()
        self.set_run(run_id, status="stopped")
        self.tick()  # stopped by a person: the ticket needs a person
        self.assertEqual(ui_server.tickets_release({"key": "LANE-1"}), {"released": "LANE-1"})
        self.set_run(run_id, status="interrupted")  # continued by hand, then the dashboard restarted
        self.jira.issues = []
        self.tick()
        self.assertNotIn("LANE-1", self.state()["tickets"])
        self.assertEqual(self.view()["watcher"]["reason"],  # it still holds the agent copy
                         f"Run {run_id} of LANE-1 holds the agent copy: open it and Continue, or Mark stopped")

    def test_a_run_that_could_not_launch_is_failed_not_adopted_and_frees_the_slot(self):
        self.jira.issues = [issue("LANE-1")]
        with patch.object(ui_server, "start_run", REAL_START_RUN), patch.object(ui_server, "resume", REAL_RESUME), \
                patch.object(ui_server, "claude_binary", lambda: None), self.assertLogs("cco.ui", "ERROR"):
            self.tick()
            (meta,) = ui_server.all_runs()
            self.assertEqual((meta["status"], meta["ended_reason"]), ("failed", "Could not start: claude binary not found"))
            self.assertNotIn("session_id", meta)
            self.assertNotIn("LANE-1", self.state()["tickets"])
            watcher = self.view()["watcher"]
            self.assertEqual((watcher["state"], watcher["reason"]), ("error", "LANE-1 could not start: claude binary not found"))
            self.assertEqual(ui_server.tickets_active(self.state(), ui_server.all_runs(), self.worktree), 0)
            for _ in range(2):  # never adopted, and no new start until Check now
                self.tick()
            self.assertEqual(len(ui_server.all_runs()), 1)
            self.assertNotIn("LANE-1", self.state()["tickets"])
            self.assertEqual(self.view()["watcher"]["reason"],
                             "LANE-1 could not start: claude binary not found; press Check now to try again")
            self.assertEqual(self.view()["today"]["spend"], 0.0)
            ui_server.TICKETS_RT.clear()  # a restart forgets the hold
            ui_server.TICKETS_RT.update(ui_server._fresh_tickets_rt())
            self.tick()
            self.assertNotIn("LANE-1", self.state()["tickets"])  # tried again, failed again: still not tracked
            self.assertEqual(len(ui_server.all_runs()), 2)
            ui_server.tickets_check()
            self.tick()
            self.assertEqual(len(ui_server.all_runs()), 3)
        self.assertEqual(self.jira.named("transition_to") + self.jira.named("comment"), [])
        self.assertEqual(len([a for a in self.state()["alerts"] if "could not start" in a["text"]]), 2)  # once per life

    def test_a_resume_refused_for_a_used_up_budget_blocks_at_once(self):
        self.save_tickets(transitions={"blocked": "Blocked"})
        run_id = self.pick_one()
        self.set_run(run_id, status="paused", paused_reason="Plan usage is at 97% of the 5-hour limit", cost_total=3.0,
                     session_id="8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2")
        now = self.now()
        with patch.object(ui_server, "resume", REAL_RESUME), patch.object(ui_server, "launch") as launch:
            self.tick(now=now)
            self.assertEqual(self.state()["tickets"]["LANE-1"]["state"], "waiting-limit")
            self.jira.calls.clear()
            self.tick(now=now + timedelta(minutes=31))  # the wait is over, but the run's budget is spent
        launch.assert_not_called()
        st = self.state()
        t = st["tickets"]["LANE-1"]
        self.assertEqual((t["state"], t["note"]), ("blocked", "run budget used up (US$3.00)"))
        self.assertEqual(self.jira.named("transition_to"), [("transition_to", "LANE-1", "Blocked")])
        self.assertEqual(len(self.jira.named("comment")), 1)
        self.assertIn("run budget used up (US$3.00)", self.jira.named("comment")[0][2][0])
        self.assertEqual(len(self.toasts("Needs a person: LANE-1")), 1)
        self.assertFalse(any(e["kind"] == "resumed" and "wait is over" in e["text"] for e in st["events"]))
        self.assertEqual(ui_server.load_meta(run_id)["status"], "paused")  # refused before anything changed


class SetupCommandTest(TickBase):
    def setUp(self):
        super().setUp()
        if any(c.isspace() for c in sys.executable):
            self.skipTest("the Python path has a space; a setup command is split on spaces")
        self.log = os.path.join(self.orch, "worktrees", "lane-demo-agent.setup.log")
        self.jira.issues = [issue("LANE-1")]

    def setup_calls(self, popen):
        return [c for c in popen.call_args_list if c.args and isinstance(c.args[0], list)
                and os.path.normcase(str(c.args[0][0])) == os.path.normcase(sys.executable)]

    def setup_status(self):
        with open(os.path.join(self.orch, "worktrees", "lane-demo-agent.setup.json"), encoding="utf-8") as f:
            return json.load(f)

    def spy(self):
        """subprocess.Popen recorded (git's calls too: filter with setup_calls)."""
        return patch.object(ui_server.subprocess, "Popen", MagicMock(wraps=subprocess.Popen))

    def runs_of_setup(self, ticks, before=None):
        with self.spy() as popen:
            for n in range(ticks):
                if before:
                    before(n)
                self.tick()
            return len(self.setup_calls(popen))

    def test_a_failed_setup_is_an_error_and_no_ticket_starts(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_fail.py")
        with self.spy() as popen:
            self.tick()
            self.tick()  # still failed: not run again until the command changes or Check now is pressed
            calls = self.setup_calls(popen)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[0][1:], ["setup_fail.py"])
        self.assertFalse(calls[0].kwargs.get("shell", False))
        self.assertEqual(ui_server.norm(calls[0].kwargs["cwd"]), ui_server.norm(self.worktree))
        with open(self.log, encoding="utf-8", errors="replace") as f:
            self.assertIn("broken", f.read())
        watcher = self.view()["watcher"]
        self.assertEqual((watcher["state"], watcher["reason"]), ("error", f"agent copy setup failed: see {self.log}"))
        self.assertEqual(self.started, [])
        self.assertEqual(len(self.toasts("setup")), 1)
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")  # fixed in the config: tried again
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_a_successful_setup_is_an_event_and_the_pickup_goes_on(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        self.tick()
        texts = [e["text"] for e in self.state()["events"] if e["kind"] == "created-copy"]
        self.assertTrue(any("setup ok" in t for t in texts), texts)
        with open(self.log, encoding="utf-8", errors="replace") as f:
            self.assertIn("installed", f.read())
        self.assertEqual(len(self.started), 1)

    def test_an_unchanged_command_that_worked_does_not_run_again(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        self.assertEqual(self.runs_of_setup(3), 1)
        status = self.setup_status()
        self.assertEqual((status["command"], status["ok"], status["exit_code"]), (self.tickets["setup_command"], True, 0))
        self.assertIn("installed", status["tail"])

    def test_a_command_added_after_the_copy_exists_runs_once(self):
        self.jira.issues = []
        self.tick()  # the copy is made with no setup command
        self.assertTrue(os.path.isdir(self.worktree))
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        self.assertEqual(self.runs_of_setup(3), 1)

    def test_a_changed_command_runs_again(self):
        self.jira.issues = []
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        self.assertEqual(self.runs_of_setup(2), 1)
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py --again")
        self.assertEqual(self.runs_of_setup(2), 1)

    def test_a_failed_command_runs_again_only_on_check_now(self):
        self.jira.issues = []
        self.save_tickets(setup_command=f"{sys.executable} setup_fail.py")
        self.assertEqual(self.runs_of_setup(3), 1)
        self.assertEqual(self.runs_of_setup(1, before=lambda n: ui_server.tickets_check()), 1)
        self.assertEqual(self.runs_of_setup(2), 0)

    def test_while_setup_runs_the_view_says_so_and_routes_explain_the_wait(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        seen, real = {}, subprocess.Popen

        def popen(*args, **kwargs):
            argv = args[0] if args else kwargs.get("args")
            if isinstance(argv, list) and argv[1:] == ["setup_ok.py"]:
                seen["watcher"] = ui_server.tickets_view()["watcher"]
                try:
                    with ui_server._tickets_held(timeout=0.05):
                        pass
                except ValueError as exc:
                    seen["busy"] = str(exc)
            return real(*args, **kwargs)
        with patch.object(ui_server.subprocess, "Popen", popen):
            self.tick()
        self.assertEqual(seen["watcher"]["state"], "setup")
        self.assertNotIn("setup_ok", seen["watcher"]["reason"])  # never the command: presentation shows the reason
        self.assertEqual(seen["busy"], "Setting up the agent copy; try again in a few minutes.")
        self.assertEqual(self.view()["watcher"]["state"], "watching")  # done: the pass went on to the pickup

    def test_a_setup_log_that_cannot_be_written_is_a_failed_setup(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_ok.py")
        os.makedirs(self.log)  # a folder where the log file goes: opening it fails
        with self.spy() as popen:
            self.tick()
            self.assertEqual(self.setup_calls(popen), [])
        watcher = self.view()["watcher"]
        self.assertEqual((watcher["state"], watcher["reason"]), ("error", f"agent copy setup failed: see {self.log}"))
        status = self.setup_status()
        self.assertEqual((status["ok"], status["exit_code"]), (False, None))
        self.assertTrue(status["why"].startswith("the setup log could not be written"), status["why"])
        self.assertEqual(self.started, [])

    def test_a_setup_that_runs_too_long_is_stopped_with_its_process_tree(self):
        self.save_tickets(setup_command=f"{sys.executable} setup_slow.py")
        real_run = subprocess.run
        started = time.time()
        with patch.object(ui_server, "SETUP_TIMEOUT", 2), self.spy() as popen, \
                patch.object(ui_server.subprocess, "run", MagicMock(wraps=real_run)) as run:
            self.tick()
            calls = self.setup_calls(popen)
        self.assertLess(time.time() - started, 60)
        self.assertEqual(len(calls), 1)
        watcher = self.view()["watcher"]
        self.assertEqual(watcher["state"], "error")
        status = self.setup_status()
        self.assertFalse(status["ok"])
        self.assertIn("ran longer than 2 seconds", status["why"])
        if os.name == "nt":
            kills = [c.args[0] for c in run.call_args_list if c.args and isinstance(c.args[0], list)
                     and os.path.basename(str(c.args[0][0])).lower() == "taskkill.exe"]
            self.assertEqual(len(kills), 1)
            self.assertTrue(os.path.isabs(kills[0][0]))
            self.assertEqual(kills[0][1:2] + kills[0][3:], ["/PID", "/T", "/F"])
        self.assertEqual(self.started, [])


class FindProgramTest(TickBase):
    """The setup command's program comes from an absolute path or an absolute PATH folder, never the current folder."""

    def make_program(self, folder, name, script_lines):
        os.makedirs(folder, exist_ok=True)
        if os.name == "nt":
            path = os.path.join(folder, name + ".cmd")
            with open(path, "w", encoding="ascii", newline="\r\n") as f:
                f.write("@echo off\n" + "\n".join(script_lines) + "\n")
        else:
            path = os.path.join(folder, name)
            with open(path, "w", encoding="ascii", newline="\n") as f:
                f.write("#!/bin/sh\n" + "\n".join(script_lines) + "\n")
            os.chmod(path, 0o755)
        return path

    def chdir(self, folder):
        old = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, old)

    def test_never_the_current_folder_or_a_relative_path(self):
        trap = os.path.join(self.root, "dashboard-cwd")
        planted = self.make_program(trap, "agentsetup", ["echo planted"])
        self.chdir(trap)
        with patch.dict(os.environ, {"PATH": os.pathsep.join([".", "relative-bin", ""])}):
            self.assertIsNone(ui_server._find_program("agentsetup"))
            self.assertIsNone(ui_server._find_program(os.path.basename(planted)))
            self.assertIsNone(ui_server._find_program(os.path.join(".", "agentsetup")))
            self.assertIsNone(ui_server._find_program(os.path.join("dashboard-cwd", os.path.basename(planted))))
            self.assertEqual(ui_server._find_program(planted), planted)  # an absolute path is taken as given
            self.assertIsNone(ui_server._find_program(os.path.join(trap, "missing.cmd")))
        bin_dir = os.path.join(self.root, "bin")
        real = self.make_program(bin_dir, "agentsetup", ["echo real"])
        with patch.dict(os.environ, {"PATH": os.pathsep.join([".", bin_dir])}):
            self.assertEqual(ui_server.norm(ui_server._find_program("agentsetup")), ui_server.norm(real))

    def test_a_program_on_path_runs_in_the_agent_copy(self):
        bin_dir = os.path.join(self.root, "bin")
        self.make_program(bin_dir, "agentsetup", ["echo ran in %CD%" if os.name == "nt" else 'echo "ran in $(pwd)"'])
        self.chdir(self.root)
        self.save_tickets(setup_command="agentsetup")
        with patch.dict(os.environ, {"PATH": bin_dir + os.pathsep + os.environ.get("PATH", "")}):
            self.tick()
        with open(os.path.join(self.orch, "worktrees", "lane-demo-agent.setup.log"), encoding="utf-8",
                  errors="replace") as f:
            log_text = f.read()
        self.assertIn("ran in " + os.path.normcase(os.path.realpath(self.worktree)), os.path.normcase(log_text))
        self.assertTrue(any("setup ok" in e["text"] for e in self.state()["events"]))

    def test_a_program_that_is_not_found_is_a_failed_setup(self):
        self.save_tickets(setup_command="no-such-setup-program-here")
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        self.assertEqual(self.view()["watcher"]["state"], "error")
        self.assertEqual(self.started, [])
        with open(os.path.join(self.orch, "worktrees", "lane-demo-agent.setup.log"), encoding="utf-8") as f:
            self.assertIn("no-such-setup-program-here was not found", f.read())


class LoopTest(TickBase):
    def test_another_dashboard_holding_the_lock_means_no_lock(self):
        held = ui_server.acquire_scheduler_lock(ui_server.tickets_lock_path())
        self.assertIsNotNone(held)
        ticks = []
        try:
            with patch.object(ui_server, "tickets_tick", lambda *a, **k: ticks.append(1)):
                ui_server.tickets_loop(passes=1)
                self.assertEqual(ticks, [])
                self.assertEqual(self.view()["watcher"]["state"], "no-lock")
        finally:
            ui_server.release_scheduler_lock(held)
        with patch.object(ui_server, "tickets_tick", lambda *a, **k: ticks.append(1)):
            ui_server.tickets_loop(passes=1)
        self.assertEqual(ticks, [1])


# ---------------------------------------------------------------- routes


class RouteBase(TickBase):
    def setUp(self):
        super().setUp()
        self.made = MagicMock(return_value=self.jira)
        p = patch.object(ui_server.jira_client, "JiraClient", self.made)
        p.start()
        self.addCleanup(p.stop)
        self.server = ui_server.Server(("127.0.0.1", 0), ui_server.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None):
        data = json.dumps(body if body is not None else {}).encode() if method == "POST" else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if method == "POST":
            req.add_header("X-CCO-Token", UI_TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def assert_no_token(self, obj):
        import base64
        cred = base64.b64encode(f"{EMAIL}:{JIRA_TOKEN}".encode()).decode()
        for s in strings(obj):
            self.assertNotIn(JIRA_TOKEN, s)
            self.assertNotIn(cred, s)


class RouteTest(RouteBase):
    def test_get_shape_and_the_token_is_never_in_it(self):
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        code, out = self.call("GET", "/api/tickets")
        self.assertEqual(code, 200)
        self.assertEqual(set(out), {"config", "watcher", "today", "limits", "tickets", "events", "alerts"})
        cfg = out["config"]
        self.assertEqual((cfg["token_present"], cfg["token_source"]), (True, "env"))
        self.assertTrue(cfg["token_file"].endswith("jira_token (or jira_token.txt)"), cfg["token_file"])
        self.assertEqual(cfg["email"], EMAIL)
        self.assertEqual(cfg["max_parallel"], 1)
        self.assertEqual(set(ui_server.TICKETS_DEFAULTS) - set(cfg), set())  # every setting, max_parallel included
        for key in ("state", "reason", "last_poll", "last_ok", "next_poll", "started_at", "polls_ok", "polls_failed",
                    "last_error", "base_branch"):
            self.assertIn(key, out["watcher"])
        self.assertEqual(out["today"], {"tickets": 1, "max_tickets": 6, "spend": 0.0, "cap": 10.0})
        self.assertIsNone(out["limits"])
        row = out["tickets"][0]
        for key in ("key", "summary", "url", "state", "run_ids", "attempts", "resumes", "picked_at", "finished_at",
                    "cost", "branch", "note", "run_status", "plan", "plan_name", "plan_file"):
            self.assertIn(key, row)
        self.assertEqual((row["key"], row["state"], row["run_status"]), ("LANE-1", "working", "executing"))
        self.assertEqual(out["events"][0]["kind"], self.state()["events"][-1]["kind"])  # newest first
        self.assert_no_token(out)

    def test_limits_show_when_over_the_threshold(self):
        self.limits = ("five_hour", 97.0, 1765800000)
        out = self.call("GET", "/api/tickets")[1]
        self.assertEqual(out["limits"], {"window": "five_hour", "pct": 97.0, "resets_at": "2025-12-15T12:00:00Z"})

    def test_token_from_a_file_is_reported_by_source_only(self):
        with open(os.path.join(self.orch, "jira_token"), "w", encoding="utf-8") as f:
            f.write(JIRA_TOKEN + "\n")
        with patch.dict(os.environ, {"CCO_JIRA_TOKEN": ""}):
            out = self.call("GET", "/api/tickets")[1]
        self.assertEqual((out["config"]["token_present"], out["config"]["token_source"]), (True, "file"))
        self.assert_no_token(out)

    def test_test_connection_reads_only(self):
        self.jira.issues = [issue("LANE-1")]
        code, out = self.call("POST", "/api/tickets/test")
        self.assertEqual(code, 200)
        self.assertEqual(out, {"ok": True, "account": "Test User", "project_found": True, "issues_seen": 1,
                               "transitions": ["In Progress", "In Review"], "error": ""})
        self.assertEqual([c[0] for c in self.jira.calls], ["myself", "search", "transitions"])
        self.assertEqual(self.jira.calls[1][3], 5)
        self.assertEqual(self.made.call_args.args[:3], (SITE, EMAIL, JIRA_TOKEN))
        self.jira.errors["search"] = jira_client.JiraError(400, "The value 'LANE' does not exist for the field 'project'.")
        code, out = self.call("POST", "/api/tickets/test")
        self.assertEqual((code, out["ok"], out["project_found"]), (200, False, False))
        self.assertIn("does not exist", out["error"])
        self.assert_no_token(out)

    def test_test_connection_maps_a_bad_site_to_its_message(self):
        self.made.side_effect = ValueError("invalid Jira site URL")
        code, out = self.call("POST", "/api/tickets/test")
        self.assertEqual((code, out["ok"], out["error"]), (200, False, "invalid Jira site URL"))

    def test_settings_are_validated_and_saved(self):
        code, out = self.call("POST", "/api/tickets/settings", {"poll_seconds": 120, "project_key": "lane"})
        self.assertEqual(code, 400)
        self.assertTrue(out["error"].startswith("project_key "), out)
        self.assertEqual(self.saved_tickets()["project_key"], "LANE")  # nothing saved
        code, out = self.call("POST", "/api/tickets/settings", {"max_parallel": 2})
        self.assertEqual(code, 400)
        code, out = self.call("POST", "/api/tickets/settings",
                              {"project_key": "DEMO", "poll_seconds": 120, "allowed_reporters": "abc-1, def-2",
                               "transitions": {"blocked": "Blocked"}, "unknown": 1, "enabled": False})
        self.assertEqual(code, 200, out)
        saved = self.saved_tickets()
        self.assertEqual((saved["project_key"], saved["poll_seconds"], saved["allowed_reporters"], saved["enabled"]),
                         ("DEMO", 120, ["abc-1", "def-2"], True))
        self.assertEqual(saved["transitions"], {"start": "In Progress", "review": "In Review", "blocked": "Blocked"})
        self.assertNotIn("unknown", saved)
        self.assertEqual(out["config"]["project_key"], "DEMO")
        self.assert_no_token(out)

    def test_setup_command_is_validated_and_saved_trimmed(self):
        for bad in ("npm ci && del x", 'npm "ci"', "npm ci | more", 7):
            code, out = self.call("POST", "/api/tickets/settings", {"setup_command": bad})
            self.assertEqual(code, 400, bad)
            self.assertTrue(out["error"].startswith("setup_command "), out)
        self.assertEqual(self.saved_tickets().get("setup_command", ""), "")
        code, out = self.call("POST", "/api/tickets/settings", {"setup_command": "  npm   ci  "})
        self.assertEqual((code, self.saved_tickets()["setup_command"], out["config"]["setup_command"]),
                         (200, "npm ci", "npm ci"))
        self.assertEqual(self.call("POST", "/api/tickets/settings", {"setup_command": ""})[0], 200)
        self.assertEqual(self.saved_tickets()["setup_command"], "")

    def test_settings_refuse_moving_the_agent_copy_while_a_ticket_works(self):
        self.jira.issues = [issue("LANE-1")]
        self.tick()
        code, out = self.call("POST", "/api/tickets/settings", {"base_branch": "develop"})
        self.assertEqual(code, 400)
        self.assertIn("LANE-1", out["error"])
        code, out = self.call("POST", "/api/tickets/settings", {"poll_seconds": 90})
        self.assertEqual(code, 200)
        # the whole form sent back as GET showed it (other spellings of the same folders, the detected base branch,
        # the default agent copy) is no move: the caps save while the ticket works
        view = self.call("GET", "/api/tickets")[1]
        form = {"target_path": self.target.replace("\\", "/") + "/", "base_branch": view["watcher"]["base_branch"],
                "worktree_path": view["watcher"]["agent_copy"], "max_tickets_per_day": 4, "run_budget_usd": 5}
        code, out = self.call("POST", "/api/tickets/settings", form)
        self.assertEqual(code, 200, out)
        self.assertEqual((self.saved_tickets()["max_tickets_per_day"], self.saved_tickets()["run_budget_usd"]), (4, 5.0))
        out.pop("watcher")
        view = self.call("GET", "/api/tickets")[1]
        view.pop("watcher")
        self.assertEqual(out, view)  # the settings POST answers with the GET view

    def test_toggle(self):
        self.save_tickets(enabled=False, site="")
        code, out = self.call("POST", "/api/tickets/toggle", {"enabled": True})
        self.assertEqual(code, 400)
        self.assertIn("site", out["error"])
        self.assertFalse(self.saved_tickets()["enabled"])
        self.assertEqual(self.call("POST", "/api/tickets/toggle", {"enabled": "yes"})[0], 400)
        self.save_tickets(site=SITE)
        code, out = self.call("POST", "/api/tickets/toggle", {"enabled": True})
        self.assertEqual(code, 200, out)
        self.assertTrue(self.saved_tickets()["enabled"])
        self.assertTrue(ui_server.TICKETS_RT["check"])
        code, out = self.call("POST", "/api/tickets/toggle", {"enabled": False})
        self.assertEqual((code, self.saved_tickets()["enabled"], out["watcher"]["state"]), (200, False, "off"))

    def test_check_now_sets_the_flag(self):
        self.assertEqual(self.call("POST", "/api/tickets/check"), (200, {"queued": True}))
        self.assertTrue(ui_server.TICKETS_RT["check"])

    def test_release_and_alert_ack(self):
        st = ticket_watch.default_state()
        now = self.now()
        st["tickets"]["LANE-3"] = dict(ticket_watch._blank_ticket("LANE-3"), state="blocked", note="stopped")
        st["tickets"]["LANE-5"] = dict(ticket_watch._blank_ticket("LANE-5"), state="working", run_ids=["abcdef000005"])
        ticket_watch.add_alert(st, now, "warning", "LANE-3 needs a person.")
        ticket_watch.add_alert(st, now, "error", "Jira is failing.")
        self.put_state(st)
        self.assertEqual(self.call("POST", "/api/tickets/release", {"key": "LANE-3"})[0], 200)
        self.assertNotIn("LANE-3", self.state()["tickets"])
        self.assertEqual(self.call("POST", "/api/tickets/release", {"key": "LANE-3"})[0], 404)
        self.assertEqual(self.call("POST", "/api/tickets/release", {"key": "lane-3"})[0], 400)
        self.assertEqual(self.call("POST", "/api/tickets/release", {"key": "LANE-5"}),
                         (409, {"error": "LANE-5 is still in work (working): stop its run in the dashboard first"}))
        self.assertIn("LANE-5", self.state()["tickets"])
        code, out = self.call("POST", "/api/tickets/alerts/ack", {"id": 1})
        self.assertEqual((code, [a["id"] for a in out["alerts"]]), (200, [2]))
        self.assertEqual(self.call("POST", "/api/tickets/alerts/ack", {"id": 9})[0], 404)
        self.assertEqual(self.call("POST", "/api/tickets/alerts/ack", {"id": "x"})[0], 400)
        code, out = self.call("POST", "/api/tickets/alerts/ack", {"id": "all"})
        self.assertEqual((code, out["alerts"]), (200, []))
        alerts = self.call("GET", "/api/tickets")[1]["alerts"]
        self.assertEqual([a["acked"] for a in alerts], [True, True])  # the last acked ones still show

    def test_budget_out_of_range_is_a_400_on_run_start(self):
        with patch.object(ui_server, "start_run", REAL_START_RUN), patch.object(ui_server, "launch") as launch:
            code, out = self.call("POST", "/api/run/start", {"project_path": self.target, "task": "x", "budget_usd": 0.1})
        self.assertEqual((code, out), (400, {"error": "budget_usd must be between 0.5 and 50"}))
        launch.assert_not_called()


REAL_START_RUN = ui_server.start_run  # the module's own, before any test patches it
REAL_RESUME = ui_server.resume


class PresentationTest(RouteBase):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.orch, "showcase.json"), "w", encoding="utf-8") as f:
            json.dump(SHOWCASE, f)
        self.save_tickets(email=PRIVATE_EMAIL, allowed_reporters=["acct-private-7"], setup_command="npm ci")
        st = ticket_watch.default_state()
        now = self.now()
        self.make_run("abcdef000004", finished=ui_server.iso(time.time() + 5))
        write(os.path.join(ui_server.PLANS, "lane-demo-agent"), "2026-12-14-footer.md", PLAN_DONE)
        self.project = self.make_project(self.worktree)
        st["tickets"]["LANE-4"] = dict(ticket_watch._blank_ticket("LANE-4"), state="review", run_ids=["abcdef000004"],
                                       summary="Footer for Client Company Name", url=SITE + "/browse/LANE-4")
        ticket_watch.add_event(st, now, "LANE-4", "error", f"Jira says {PRIVATE_EMAIL} has no access")
        ticket_watch.add_event(st, now, "LANE-4", "moved", f"Moved; see {SITE}/browse/LANE-4")
        ticket_watch.add_alert(st, now, "warning", f"Agent copy at {self.worktree} needs a person")
        self.put_state(st)
        code, out = self.call("POST", "/api/settings", {"presentation": True})
        self.assertEqual((code, out.get("presentation")), (200, True), out)

    def show(self, show_titles=True, label="lane-demo-agent"):
        cfg = dict(SHOWCASE, projects=SHOWCASE["projects"] + [{"alias": "Agent copy", "show_titles": show_titles,
                                                                "plans": [label]}])
        with open(os.path.join(self.orch, "showcase.json"), "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return present.Presenter(cfg, self.home).public(label)

    def assert_hidden(self, out):
        """No configured e-mail, site host, hidden word or home path in any string or key."""
        host = SITE.split("://", 1)[1].lower()
        variants = (self.home.lower(), self.home.replace("\\", "/").lower())
        for s in strings(out):
            low = s.lower()
            for bad in (PRIVATE_EMAIL, host, "client company name") + variants:
                self.assertNotIn(bad, low, s)
        self.assert_no_token(out)

    def test_the_view_is_scrubbed(self):
        code, out = self.call("GET", "/api/tickets")
        self.assertEqual(code, 200, out)
        self.assert_hidden(out)
        self.assertEqual((out["config"]["site"], out["config"]["api_base"], out["tickets"][0]["url"]), ("", "", ""))
        self.assertEqual((out["config"]["allowed_reporters"], out["config"]["setup_command"]), ([], ""))
        for s in strings(out):
            self.assertNotIn("acct-private-7", s)
            self.assertNotIn("npm ci", s)
        self.assertTrue(out["config"]["target_path"].startswith("~"), out["config"]["target_path"])
        self.assertEqual(out["tickets"][0]["key"], "LANE-4")
        self.assertEqual(out["tickets"][0]["plan"]["final"], "PASS")

    def test_plan_name_is_the_presented_project_and_its_board_opens(self):
        shown = self.show()
        row = self.call("GET", "/api/tickets")[1]["tickets"][0]
        self.assertEqual((row["plan_name"], row["plan_file"]), (shown["id"], "2026-12-14-footer.md"))
        self.assertNotEqual(row["plan_name"], self.project)
        code, board_out = self.call("GET", f"/api/board?name={row['plan_name']}&plan={row['plan_file']}")
        self.assertEqual((code, board_out.get("progress")), (200, {"done": 3, "total": 3}), board_out)

    def test_a_client_project_names_its_plan_task_n(self):
        shown = self.show(show_titles=False)
        row = self.call("GET", "/api/tickets")[1]["tickets"][0]
        self.assertEqual((row["plan_name"], row["plan_file"]), (shown["id"], "task-1"))
        code, board_out = self.call("GET", f"/api/board?name={row['plan_name']}&plan=task-1")
        self.assertEqual((code, board_out.get("progress")), (200, {"done": 3, "total": 3}), board_out)

    def test_a_project_not_shown_has_no_plan_link(self):
        row = self.call("GET", "/api/tickets")[1]["tickets"][0]
        self.assertEqual((row["plan_name"], row["plan_file"]), (None, None))
        self.assertEqual(row["plan"]["done"], 3)  # the counts still show

    def test_the_toggle_answer_is_the_presented_view(self):
        shown = self.show()
        code, out = self.call("POST", "/api/tickets/toggle", {"enabled": True})
        self.assertEqual(code, 200, out)
        self.assert_hidden(out)
        self.assertEqual(out["tickets"][0]["plan_name"], shown["id"])
        self.assertEqual(out, self.call("GET", "/api/tickets")[1] | {"watcher": out["watcher"]})

    def test_only_check_and_toggle_answer(self):
        for path, body in (("/api/tickets/settings", {"poll_seconds": 90}), ("/api/tickets/test", {}),
                           ("/api/tickets/release", {"key": "LANE-4"}), ("/api/tickets/alerts/ack", {"id": "all"})):
            self.assertEqual(self.call("POST", path, body), (403, {"error": ui_server.PRESENT_HIDDEN}), path)
        self.assertEqual(self.call("POST", "/api/tickets/check"), (200, {"queued": True}))
        code, out = self.call("POST", "/api/tickets/toggle", {"enabled": False})
        self.assertEqual(code, 200, out)
        self.assert_hidden(out)
        self.assertEqual(self.made.call_count, 0)
        self.assertIn("LANE-4", self.state()["tickets"])


if __name__ == "__main__":
    unittest.main()
