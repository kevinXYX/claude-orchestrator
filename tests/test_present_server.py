"""S4: the plan board route, presentation mode and the deal board in /api/team, through a real Handler.

Every test runs a throwaway server on an ephemeral port (never 8765) over a temp home: PROJECTS, PLANS, RUNS, the
orchestrator folder, the queue, the plan limits, the team database and the page token are all patched, and the bot
team scheduler is never started. Fixtures use placeholder names only. One read of the real home happens before any patch:
the module-level `import ui_server` (here and in the other test files that do it) runs load_token() against the real
orchestrator folder, which reads ui_token and writes it only if it is missing. That is pre-existing; after it, nothing here
reads the real home.
"""
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import board  # noqa: E402
import cco  # noqa: E402
import present  # noqa: E402
import showcase  # noqa: E402
import ui_server  # noqa: E402
from team import deal_board, loan_crm  # noqa: E402

TOKEN = "test-token-for-the-presentation-server-tests"
HIDDEN = "Hidden in presentation mode"
PREFIX = "Presentation mode needs a valid showcase.json in ~/.claude/orchestrator (see docs/showcase.example.json): "
SHOWCASE = {
    "title": "Demo",
    "projects": [
        {"alias": "My app", "show_titles": True, "plans": ["my-app"]},
        {"alias": "Client A", "show_titles": False, "plans": ["client-folder"]},
    ],
    "never_show": ["Client Company Name", "acme"],
}
SID = {"my-app": "11111111-2222-4333-8444-555555555555", "client-folder": "22222222-3333-4444-8555-666666666666",
       "other-repo": "33333333-4444-4555-8666-777777777777"}
SESSION_PROMPT = {"my-app": "plan the board", "client-folder": "acme call about the cart",
                  "other-repo": "tidy the other repo"}

MY_NEW = ("# Board for the app\n"
          "Goal: Ship the board\n"
          "## Steps\n"
          "### S1 Parse the plan [risk: med] [agent: coder]\n"
          "Status: done\n"
          "### S2 Wire the route [risk: high] [agent: senior-coder]\n"
          "Status: review\n"
          "## Log\n"
          "- 15:25 S1 coder DONE (parser ok)\n"
          "- 15:30 S2 reviewer FIX (call with Client Company Name about it)\n")
MY_OLD = ("# Older notes\n"
          "### S1 Write notes [risk: low]\n"
          "Status: done\n")
CLIENT_NEW = ("# Acme checkout fix\n"
              "Goal: Fix the acme cart for Client Company Name\n"
              "## Steps\n"
              "### S1 Patch the acme cart [risk: high] [agent: senior-coder]\n"
              "Status: coding\n"
              "### S2 Write the docs [risk: low]\n"
              "Status: todo\n"
              "### S3 Ship it [risk: low]\n"
              "Status: done\n"
              "## Log\n"
              "- 10:00 S1 senior-coder dispatched (acme cart)\n"
              "- 10:05 S3 coder DONE (shipped, mailed someone@example.com)\n")
CLIENT_OLD = ("# Older client task\n"
              "### S1 First client step [risk: low]\n"
              "Status: done\n")
OTHER = "# Other repo work\n### S1 Tidy [risk: low]\nStatus: todo\n"
PLANS = {  # label -> [(file, text)], newest first
    "my-app": [("2026-12-14-board.md", MY_NEW), ("2026-12-01-acme-notes.md", MY_OLD)],
    "client-folder": [("2026-12-14-checkout.md", CLIENT_NEW), ("2026-12-02-first.md", CLIENT_OLD)],
    "other-repo": [("2026-12-10-other.md", OTHER)],
}


def strings(obj):
    """Every str value and every dict key of a JSON value (json.dumps would escape line breaks and NBSPs)."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


def leaks(obj, deny):
    """(reason, text) for every string or key that hits the deny list as is, or with "-", "_" and "." read as spaces."""
    out = []
    for s in strings(obj):
        for variant in dict.fromkeys((s, re.sub(r"[-_.]+", " ", s))):
            reason = showcase.leak_check(variant, deny)
            if reason:
                out.append((reason, s))
    return out


def assistant(*content):
    return {"type": "assistant", "message": {"content": list(content)}}


def tool_use(tid, name, **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, text):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                                      "content": [{"type": "text", "text": text}]}]}}


def at(o, ts):
    return {**o, "_ts": ts}


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ServerBase(unittest.TestCase):
    """A temp home and a Handler on an ephemeral port; presentation mode off until a test turns it on."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="cco-present-server-")
        self.addCleanup(shutil.rmtree, self.root, True)
        j = lambda *p: os.path.join(self.root, *p)
        self.orch, self.home, self.projects = j("orch"), j("home", "tester"), j("projects")
        self.plans, self.work, self.repos = j("orch", "plans"), j("work"), j("repos")
        self.db = os.path.join(self.home, "team", "loan_demo.db")
        self.ws = os.path.join(self.home, "ws")
        for d in (self.orch, self.home, self.projects, self.plans, self.work, self.repos, j("orch", "runs"),
                  os.path.join(self.ws, ".claude", "agents"), os.path.join(self.ws, "rules")):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(self.ws, ".claude", "agents", "pipeline-checker.md"), "w", encoding="utf-8") as f:
            f.write("placeholder agent\n")
        self.write_json(os.path.join(self.orch, "config.json"),
                        {"project_roots": [self.repos],
                         "team": {"approver_name": "Test Approver", "scheduler": False, "workspace": self.ws}})
        patches = [
            patch.object(cco, "ORCH", self.orch),
            patch.object(cco, "SETTINGS", j("claude-settings.json")),
            patch.object(cco, "MANIFEST", j("orch", "manifest.json")),
            patch.object(ui_server, "PROJECTS", self.projects),
            patch.object(ui_server, "PLANS", self.plans),
            patch.object(ui_server, "RUNS", j("orch", "runs")),
            patch.object(ui_server, "PAUSE_DIR", j("orch", "pause")),
            patch.object(ui_server, "DESIGNS", j("orch", "designs")),
            patch.object(ui_server, "HOME", self.home),
            patch.object(ui_server, "TOKEN", TOKEN),
            patch.object(ui_server.task_queue, "QUEUE_FILE", j("orch", "queue.json")),
            patch.object(ui_server.task_queue, "QUEUE_DIR", j("orch", "queue")),
            patch.object(ui_server.plan_limits, "current", lambda: None),
            patch.object(ui_server.plan_limits, "threshold", lambda: 95.0),
            patch.object(ui_server.notify, "toast"),
            patch.dict(os.environ, {"CCO_TEAM_DB": self.db}),
            patch.dict(ui_server._cache, clear=True),
            patch.dict(ui_server._repo_cache, {"at": 0, "folders": []}),
            patch.dict(ui_server.REPO_REFS, {"by_repo": {}}, clear=True),
            patch.dict(ui_server.USAGE, {"at": 0, "by_project": {}, "outcomes_by_project": {}, "error": None}),
            patch.dict(ui_server.PROCS, clear=True),
            patch.dict(ui_server._rendered, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.make_projects()
        self.server = ui_server.Server(("127.0.0.1", 0), ui_server.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    # ------------------------------------------------------------ fixtures

    @staticmethod
    def write_json(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def make_projects(self):
        old = time.time() - 3600  # well past ACTIVE_SECONDS, so "active" cannot flip between two reads
        for label, sid in SID.items():
            cwd = os.path.join(self.work, label)
            os.makedirs(cwd, exist_ok=True)
            pdir = os.path.join(self.projects, "C--work-" + label)
            os.makedirs(pdir)
            path = os.path.join(pdir, sid + ".jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "user", "cwd": cwd, "sessionId": sid, "timestamp": "2026-12-14T10:00:00.000Z",
                                    "message": {"role": "user", "content": SESSION_PROMPT[label]}}) + "\n")
            os.utime(path, (old, old))
            for i, (name, text) in enumerate(PLANS[label]):
                d = os.path.join(self.plans, label)
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(text)
                os.utime(os.path.join(d, name), (old - i * 100, old - i * 100))
        os.makedirs(os.path.join(self.repos, "empty-repo", ".git"))  # a repo with no session and no plans

    def write_showcase(self, cfg=None, raw=None):
        with open(os.path.join(self.orch, "showcase.json"), "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(cfg or SHOWCASE))

    def seed(self):
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.seed(conn, datetime.now().date())
        finally:
            conn.close()

    def make_run(self, run_id, created, events=()):
        os.makedirs(os.path.join(ui_server.RUNS, run_id), exist_ok=True)
        ui_server.save_meta({"id": run_id, "project_path": self.ws, "task": "x", "status": "done", "created": created,
                             "phase": "execute", "messages": [], "kind": "team",
                             "team": {"budget_usd": 2.0, "db": self.db, "job": "sweep"}})
        with open(os.path.join(ui_server.RUNS, run_id, "events.jsonl"), "w", encoding="utf-8") as f:
            for o in events:
                f.write(json.dumps(o) + "\n")

    def write_config(self, **changes):
        cfg = self.saved_config()
        cfg.update(changes)
        self.write_json(os.path.join(self.orch, "config.json"), cfg)

    def saved_config(self):
        with open(os.path.join(self.orch, "config.json"), encoding="utf-8") as f:
            return json.load(f)

    # ------------------------------------------------------------ requests

    def call(self, method, path, body=None):
        data = json.dumps(body if body is not None else {}).encode() if method == "POST" else None
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        if method == "POST":
            req.add_header("X-CCO-Token", TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def get(self, path, **query):
        return self.call("GET", path + ("?" + urllib.parse.urlencode(query) if query else ""))

    def ok(self, path, **query):
        code, out = self.get(path, **query)
        self.assertEqual(code, 200, (path, query, out))
        return out

    def turn_on(self, cfg=None):
        self.write_showcase(cfg)
        code, out = self.call("POST", "/api/settings", {"presentation": True})
        self.assertEqual((code, out.get("presentation")), (200, True), out)

    def plan_text(self, label, n):
        return PLANS[label][n][1]


class BoardRouteTest(ServerBase):
    """Presentation mode off: /api/board?name=<dashboard project name>&plan=<file name>."""

    def test_newest_plan_by_default(self):
        out = self.ok("/api/board", name="C--work-my-app")
        self.assertEqual(out, board.build_board(MY_NEW))
        self.assertEqual(out["title"], "Board for the app")
        self.assertEqual(out["progress"], {"done": 1, "total": 2})
        review = next(c for c in out["columns"] if c["key"] == "review")
        self.assertEqual([c["id"] for c in review["cards"]], ["S2"])

    def test_a_named_plan(self):
        self.assertEqual(self.ok("/api/board", name="C--work-my-app", plan="2026-12-01-acme-notes.md"),
                         board.build_board(MY_OLD))
        self.assertEqual(self.ok("/api/board", name="C--work-client-folder", plan="2026-12-02-first.md"),
                         board.build_board(CLIENT_OLD))

    def test_path_traversal_and_unknown_plans_are_refused(self):
        with open(os.path.join(self.plans, "outside.md"), "w", encoding="utf-8") as f:
            f.write("# Outside\n### S1 x\n")
        for plan in ("../x", "..\\x", "../outside.md", "..\\outside.md", "../client-folder/2026-12-14-checkout.md",
                     "a/b.md", "x\\y.md", "..", "nope.md", "2026-12-14-board", os.path.join(self.plans, "my-app",
                                                                                        "2026-12-14-board.md")):
            code, out = self.get("/api/board", name="C--work-my-app", plan=plan)
            self.assertIn(code, (400, 404), plan)
            self.assertIn("error", out)

    def test_unknown_project_or_no_plans_is_404(self):
        self.assertEqual(self.get("/api/board", name="nope")[0], 404)
        self.assertEqual(self.get("/api/board", name="..")[0], 404)
        self.assertEqual(self.get("/api/board")[0], 404)
        repo = os.path.join(self.repos, "empty-repo")
        self.assertEqual(self.get("/api/board", name="repo:" + repo)[0], 404)  # a listed project with no plans

    def test_repo_only_project_board(self):
        repo = os.path.join(self.repos, "empty-repo")
        os.makedirs(os.path.join(self.plans, "empty-repo"))
        with open(os.path.join(self.plans, "empty-repo", "2026-12-14-first.md"), "w", encoding="utf-8") as f:
            f.write(OTHER)
        self.assertEqual(self.ok("/api/board", name="repo:" + repo), board.build_board(OTHER))

    def test_off_mode_is_unchanged(self):
        self.assertFalse(self.ok("/api/settings")["presentation"])
        self.assertEqual(self.ok("/api/projects"), json.loads(json.dumps(ui_server.list_projects())))
        detail = self.ok("/api/project", name="C--work-client-folder")
        self.assertEqual(detail["label"], "client-folder")  # the real label: nothing is masked
        self.assertEqual(detail["plans"][0]["title"], "Acme checkout fix")
        self.assertEqual(self.get("/api/run", id="0123456789ab")[0], 404)  # not 403
        self.assertEqual(self.get("/api/nope")[1], {"error": "no such route"})
        self.assertEqual(self.call("POST", "/api/nope")[0], 404)

    def test_settings_lists_presentation_off_by_default(self):
        out = self.ok("/api/settings")
        self.assertEqual(set(out), {"notifications", "commit_steps", "queue_max_runs", "presentation"})
        self.assertIs(out["presentation"], False)


class PresentationSettingsTest(ServerBase):
    def test_turning_on_without_showcase_json_is_400_and_saves_nothing(self):
        code, out = self.call("POST", "/api/settings", {"presentation": True, "notifications": False})
        self.assertEqual(code, 400)
        self.assertTrue(out["error"].startswith(PREFIX), out)
        self.assertNotIn(self.orch, out["error"])
        self.assertNotIn(self.root, out["error"])
        settings = self.ok("/api/settings")
        self.assertEqual((settings["presentation"], settings["notifications"]), (False, True))
        self.assertNotIn("presentation", self.saved_config())
        self.assertEqual(self.get("/api/run", id="0123456789ab")[0], 404)  # still off

    def test_a_malformed_or_invalid_showcase_json_is_400(self):
        for raw in ("{not json", json.dumps({"title": "Demo", "projects": [], "never_show": []})):
            self.write_showcase(raw=raw)
            code, out = self.call("POST", "/api/settings", {"presentation": True})
            self.assertEqual(code, 400, raw)
            self.assertTrue(out["error"].startswith(PREFIX), out)
            self.assertFalse(self.ok("/api/settings")["presentation"])

    def test_presentation_must_be_a_bool(self):
        self.write_showcase()
        code, out = self.call("POST", "/api/settings", {"presentation": "yes"})
        self.assertEqual(code, 400)
        self.assertIn("presentation must be true or false", out["error"])

    def test_turn_on_and_off(self):
        self.turn_on()
        self.assertTrue(self.saved_config()["presentation"])
        self.assertTrue(self.ok("/api/settings")["presentation"])
        self.assertEqual(self.get("/api/run", id="0123456789ab")[0], 403)
        code, out = self.call("POST", "/api/settings", {"presentation": False})
        self.assertEqual((code, out["presentation"]), (200, False))
        self.assertEqual(self.get("/api/run", id="0123456789ab")[0], 404)
        self.assertEqual(self.ok("/api/project", name="C--work-client-folder")["label"], "client-folder")

    def test_an_unreadable_config_fails_closed_but_settings_still_answer(self):
        with open(os.path.join(self.orch, "config.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        for method, path in (("GET", "/api/projects"), ("GET", "/api/project?name=C--work-client-folder"),
                             ("GET", "/api/team"), ("GET", "/api/board?name=C--work-my-app"),
                             ("POST", "/api/queue/add"), ("POST", "/api/team/reseed")):
            self.assertEqual(self.call(method, path), (500, {"error": ui_server.PRESENT_UNREADABLE}), path)
        code, out = self.call("GET", "/api/settings")  # still answers (with what is wrong), so it can be fixed
        self.assertEqual(code, 400)
        self.assertIn("error", out)
        self.assertFalse(os.path.exists(self.db))

    def test_a_presentation_value_that_is_not_a_bool_fails_closed(self):
        self.write_config(presentation="yes")
        self.assertEqual(self.get("/api/projects"), (500, {"error": ui_server.PRESENT_UNREADABLE}))
        self.assertEqual(self.ok("/api/settings")["presentation"], True)  # shown on, so the toggle turns it off
        code, out = self.call("POST", "/api/settings", {"presentation": False})
        self.assertEqual((code, out["presentation"]), (200, False))
        self.assertEqual(self.ok("/api/project", name="C--work-client-folder")["label"], "client-folder")

    def test_another_bad_setting_does_not_break_other_routes(self):
        self.write_config(queue_max_runs="x")
        self.assertEqual(self.get("/api/projects")[0], 200)
        self.assertEqual(self.get("/api/board", name="C--work-my-app")[0], 200)

    def test_turning_off_needs_no_showcase_json(self):
        self.turn_on()
        os.remove(os.path.join(self.orch, "showcase.json"))
        code, out = self.call("POST", "/api/settings", {"presentation": False})
        self.assertEqual((code, out["presentation"]), (200, False))


class PresentationModeTest(ServerBase):
    def setUp(self):
        super().setUp()
        self.turn_on()
        self.deny = present.Presenter.load(self.orch, self.home).deny

    def assertNoLeak(self, obj):
        self.assertEqual(leaks(obj, self.deny), [])

    def test_projects_lists_only_configured_projects_by_alias(self):
        out = self.ok("/api/projects")
        self.assertEqual([(p["id"], p["name"], p["label"], p["masked"]) for p in out["projects"]],
                         [("my-app", "my-app", "My app", False), ("client-a", "client-a", "Client A", True)])
        for p in out["projects"]:
            self.assertNotIn("path", p)
        self.assertNoLeak(out)

    def test_no_allowed_response_has_a_deny_list_hit(self):
        responses = [self.ok("/api/projects"), self.ok("/api/settings"), self.ok("/api/roles")]
        for ident in ("my-app", "client-a"):
            detail = self.ok("/api/project", name=ident)
            responses += [detail, self.ok("/api/board", name=ident)]
            for plan in detail["plans"]:
                responses.append(self.ok("/api/board", name=ident, plan=plan["name"]))
        self.assertEqual(len(responses), 3 + 2 * 4)
        for out in responses:
            self.assertNoLeak(out)
        # the walk catches what a json.dumps check misses: the NBSP-split name in my-app's log became "(hidden)"
        own = self.ok("/api/project", name="my-app")
        self.assertIn("(hidden)", own["plans"][0]["log"])

    def test_routes_off_the_allow_list_are_403(self):
        for path in ("/api/session?name=x&id=y", "/api/run?id=0123456789ab", "/api/activity?session=x",
                     "/api/git?session=x", "/api/attachment?id=0123456789ab&name=1-a.png", "/api/nope", "/api/"):
            code, out = self.call("GET", path)
            self.assertEqual((code, out), (403, {"error": HIDDEN}), path)

    def test_the_page_itself_is_still_served(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("text/html", r.headers["Content-Type"])

    def test_post_routes_other_than_settings_and_team_are_403(self):
        for path in ("/api/queue/add", "/api/queue/remove", "/api/run/start", "/api/run/stop", "/api/roles",
                     "/api/open", "/api/pause", "/api/continue", "/api/nope"):
            code, out = self.call("POST", path, {"task": "x"})
            self.assertEqual((code, out), (403, {"error": HIDDEN}), path)
        self.assertFalse(os.path.exists(os.path.join(self.orch, "queue.json")))
        code, out = self.call("POST", "/api/team/reseed", {})
        self.assertEqual((code, out["deals"]), (200, 8))
        self.assertEqual(self.call("POST", "/api/team/nope", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/settings", {"notifications": False})[0], 200)

    def test_a_bot_team_run_can_start_but_a_project_run_cannot(self):
        launched = []
        for p in (patch.object(ui_server, "launch", lambda meta, prompt, resume=None: launched.append(meta["id"])),
                  patch.object(ui_server, "claude_binary", lambda: "claude")):
            p.start()
            self.addCleanup(p.stop)
        project = os.path.join(self.work, "my-app")
        for body in ({"task": "Fix the cart", "project_path": project, "mode": "full"},
                     {"kind": "Team", "job": "sweep"}, {"kind": ["team"], "job": "sweep"},
                     {"kind": "project", "task": "team", "project_path": project}, ["kind", "team"], "team"):
            code, out = self.call("POST", "/api/run/start", body)
            self.assertEqual((code, out), (403, {"error": HIDDEN}), body)
        self.assertEqual((launched, os.listdir(ui_server.RUNS)), ([], []))
        code, out = self.call("POST", "/api/run/start", {"kind": "team", "job": "briefing"})
        self.assertEqual((code, out["kind"], out["team"]["job"]), (200, "team", "briefing"))
        # a project folder in a team body is ignored: the run is in the team workspace
        ui_server.PROCS.clear()
        code, out = self.call("POST", "/api/run/start", {"kind": "team", "job": "sweep", "project_path": project})
        self.assertEqual((code, out["kind"], out["project_path"]), (200, "team", os.path.join("~", "ws")))  # folded
        self.assertEqual(len(launched), 2)

    def test_project_by_real_label_is_404_and_by_id_is_masked(self):
        for name in ("client-folder", "C--work-client-folder", "other-repo", "C--work-other-repo", "nope", ""):
            code, out = self.get("/api/project", name=name)
            self.assertEqual(code, 404, name)
            if name:
                self.assertNotIn(name, out["error"])
        self.assertEqual(self.get("/api/project")[0], 404)
        out = self.ok("/api/project", name="client-a")
        self.assertEqual((out["name"], out["label"], out["masked"]), ("client-a", "Client A", True))
        self.assertEqual([p["name"] for p in out["plans"]], ["task-1", "task-2"])
        self.assertEqual([p["title"] for p in out["plans"]], ["", ""])
        self.assertEqual([s["id"] for s in out["plans"][0]["steps"]], ["S1", "S2", "S3"])
        self.assertEqual((out["sessions"], out["runs"], out["queue"]), ([], [], []))
        self.assertNoLeak(out)

    def test_own_project_detail(self):
        out = self.ok("/api/project", name="my-app")
        self.assertEqual((out["label"], out["masked"]), ("My app", False))
        self.assertEqual([p["name"] for p in out["plans"]], ["2026-12-14-board.md", "task-2"])  # a denied file name
        self.assertEqual(out["plans"][0]["title"], "Board for the app")
        self.assertNotIn("title", out["sessions"][0])
        self.assertNoLeak(out)

    def test_masked_board(self):
        out = self.ok("/api/board", name="client-a")
        self.assertEqual(out["title"], "")
        cards = [c for col in out["columns"] for c in col["cards"]]
        self.assertEqual(sorted(c["id"] for c in cards), ["S1", "S2", "S3"])
        self.assertEqual({c["title"] for c in cards}, {""})
        self.assertEqual({d["text"] for c in cards for d in c["decisions"]}, {""})
        coding = next(col for col in out["columns"] if col["key"] == "coding")
        self.assertEqual([(c["id"], c["holder"], c["latest"]) for c in coding["cards"]], [("S1", "senior-coder", "dispatched")])
        self.assertEqual(out["progress"], {"done": 1, "total": 3})
        self.assertEqual(self.ok("/api/board", name="client-a", plan="task-1"), out)
        older = self.ok("/api/board", name="client-a", plan="task-2")
        self.assertEqual(older["progress"], {"done": 1, "total": 1})
        for plan in ("task-3", "task-0", "2026-12-14-checkout.md", "../x", "..\\x", "task-1/..", ""):
            code, body = self.get("/api/board", name="client-a", plan=plan)
            if plan == "":  # an empty plan is the default (the newest)
                self.assertEqual(code, 200)
                continue
            self.assertIn(code, (400, 404), plan)
            self.assertEqual(body, {"error": "not found"}, plan)  # never echoes what was asked for
        for name in ("client-folder", "C--work-client-folder", "other-repo"):
            self.assertEqual(self.get("/api/board", name=name)[0], 404, name)
        self.assertNoLeak(out)
        self.assertNoLeak(older)

    def test_own_board_keeps_text_and_scrubs_hits(self):
        out = self.ok("/api/board", name="my-app")
        self.assertEqual(out["title"], "Board for the app")
        cards = {c["id"]: c for col in out["columns"] for c in col["cards"]}
        self.assertEqual(cards["S1"]["title"], "Parse the plan")
        self.assertEqual(cards["S1"]["decisions"][0]["text"], "parser ok")
        self.assertEqual(cards["S2"]["decisions"][0]["text"], "(hidden)")
        self.assertEqual(self.ok("/api/board", name="my-app", plan="2026-12-14-board.md"), out)
        older = self.ok("/api/board", name="my-app", plan="task-2")  # the file whose name detail() hid
        self.assertEqual(older["title"], "Older notes")
        self.assertEqual(self.get("/api/board", name="my-app", plan="2026-12-01-acme-notes.md")[0], 404)
        self.assertEqual(self.get("/api/board", name="my-app", plan="task-1")[0], 404)  # its real name is shown
        self.assertNoLeak(out)

    def test_config_spelling_of_the_folder_matches_case_insensitively(self):
        cfg = json.loads(json.dumps(SHOWCASE))
        cfg["projects"][1]["plans"] = ["Client-Folder"]
        self.turn_on(cfg)
        self.assertEqual([p["id"] for p in self.ok("/api/projects")["projects"]], ["my-app", "client-a"])
        self.assertEqual([p["name"] for p in self.ok("/api/project", name="client-a")["plans"]], ["task-1", "task-2"])
        self.assertEqual(self.ok("/api/board", name="client-a")["progress"], {"done": 1, "total": 3})

    def test_team_is_allowed_with_demo_emails_and_home_paths_folded(self):
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.seed(conn, datetime.now().date())
            loan_crm.queue_message(conn, "abcdef123456", "D-101", "email", "alex.rivers@example.com", "Documents needed",
                                   "Hi, please send the payslips. Demo Broker", "followup-writer", "compliance-checker")
        finally:
            conn.close()
        out = self.ok("/api/team")
        self.assertIn("board", out)
        self.assertEqual(out["actions"][0]["recipient"], "alex.rivers@example.com")  # demo data, shown as it is
        self.assertTrue(out["outbox"].startswith("~"), out["outbox"])
        self.assertTrue(out["rules"] and all(r.startswith("~") for r in out["rules"]), out["rules"])
        for text in [out["outbox"]] + out["rules"]:
            self.assertIsNone(showcase.leak_check(text, self.deny), text)
        self.call("POST", "/api/settings", {"presentation": False})
        off = self.ok("/api/team")
        self.assertEqual(off["outbox"], str(loan_crm.outbox_dir(self.db)))
        self.assertTrue(all(r.startswith(self.ws) for r in off["rules"]))

    def test_team_text_is_folded_and_scrubbed_but_demo_emails_stay(self):
        self.seed()
        now = time.time()
        escaped_home = self.home.replace("\\", "\\\\")  # a path as it looks inside JSON text
        self.make_run("abcdef123456", utc(now - 7200), [
            at(assistant(tool_use("t1", "Agent", subagent_type="pipeline-checker", description="Check",
                                  prompt="Notes are in " + os.path.join(self.home, "ws", "notes.md"))), now - 5000),
            at(assistant(tool_use("t2", "Agent", subagent_type="followup-writer", description="Write",
                                  prompt="Write to Client Company Name about the cart")), now - 4900),
            at(tool_result("t2", "Done, see " + escaped_home + "\\\\out.txt"), now - 4800),
            at(assistant(tool_use("t3", "Agent", subagent_type="call-list-writer", description="Calls",
                                  prompt="ran by tester today")), now - 4700),
            at(assistant(tool_use("q1", "mcp__loan__queue_message", deal_id="D-101", channel="email",
                                  recipient="alex.rivers@example.com", subject="Documents needed", body="b")), now - 4600),
            at(assistant(tool_use("t4", "Agent", subagent_type="followup-writer", description="Copy",
                                  prompt="Copy someone@realmail.org on it")), now - 4500),
            at(assistant(tool_use("t5", "Agent", subagent_type="followup-writer", description="Copy",
                                  prompt="Copy ella@mail.example.com, not x@example.com.other.org")), now - 4400),
            at(assistant(tool_use("t6", "Agent", subagent_type="followup-writer", description="Copy",
                                  prompt="Copy ella@mail.example.com on it")), now - 4300)])
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.queue_message(conn, "abcdef123456", "D-101", "email", "alex.rivers@example.com", "Documents needed",
                                   "Hi, please send the payslips. Demo Broker", "followup-writer", "compliance-checker")
        finally:
            conn.close()
        self.write_json(os.path.join(os.path.dirname(self.db), "schedule_state.json"), {
            "schedules": {}, "alerted_runs": [],
            "alerts": [{"id": 1, "ts": "2026-12-14T00:00:01Z", "level": "error", "acked": False,
                        "text": "Morning sweep failed: log at " + os.path.join(self.home, "run.log")},
                       {"id": 2, "ts": "2026-12-14T00:00:02Z", "level": "error", "acked": False,
                        "text": "The acme sweep failed"}]})
        out = self.ok("/api/team")
        texts = [i["text"] for i in out["timeline"]]
        self.assertEqual(texts[:4], ["Check: Notes are in " + os.path.join("~", "ws", "notes.md"), "(hidden)",
                                     "Done, see ~\\\\out.txt", "(hidden)"])
        self.assertIn("alex.rivers@example.com", texts[4])  # fictional demo recipients stay visible
        self.assertEqual(texts[5:8], ["(hidden)", "(hidden)", "Copy: Copy ella@mail.example.com on it"])  # real ones not
        self.assertEqual(out["actions"][0]["recipient"], "alex.rivers@example.com")
        self.assertEqual([a["text"] for a in out["alerts"]],
                         ["(hidden)", "Morning sweep failed: log at " + os.path.join("~", "run.log")])
        demo_deny = [(r, ui_server.DEMO_EMAIL if pat is showcase.EMAIL else pat) for r, pat in self.deny]
        self.assertEqual(leaks(out, demo_deny), [])
        for s in strings(out):
            self.assertNotIn(self.home, s)
            self.assertNotIn(escaped_home, s)

    def test_settings_echo_no_error_text_while_showcase_json_is_broken(self):
        self.write_config(queue_max_runs="junk for acme")  # an int() error would echo this value
        os.remove(os.path.join(self.orch, "showcase.json"))
        self.assertEqual(self.get("/api/settings"), (500, {"error": ui_server.PRESENT_FAILED}))
        self.assertEqual(self.call("POST", "/api/settings", {"notifications": False}),
                         (500, {"error": ui_server.PRESENT_FAILED}))
        code, out = self.call("POST", "/api/settings", {"queue_max_runs": 1})  # a good value repairs it
        self.assertEqual((code, out["queue_max_runs"]), (200, 1))
        settings = self.ok("/api/settings")
        self.assertTrue(settings["presentation_error"].startswith(PREFIX))

    def test_allowed_post_errors_and_answers_are_scrubbed(self):
        cfg = self.saved_config()
        cfg["team"]["workspace"] = os.path.join(self.home, "missing-ws")
        self.write_config(team=cfg["team"])
        code, out = self.call("POST", "/api/run/start", {"kind": "team", "job": "sweep"})
        self.assertEqual((code, out["error"]),
                         (400, "the team workspace folder was not found: " + os.path.join("~", "missing-ws")))
        cfg["team"]["workspace"] = os.path.join(self.root, "elsewhere-ws")  # outside home: a drive path is hidden
        self.write_config(team=cfg["team"])
        code, out = self.call("POST", "/api/run/start", {"kind": "team", "job": "sweep"})
        self.assertEqual(code, 400)
        self.assertNotIn(self.root, out["error"])
        with patch.object(ui_server, "team_reseed", side_effect=RuntimeError("boom at " + self.home)):
            self.assertEqual(self.call("POST", "/api/team/reseed", {}), (500, {"error": ui_server.PRESENT_FAILED}))
        code, out = self.call("POST", "/api/team/reseed", {})
        self.assertEqual((code, out["deals"], out["db"]), (200, 8, os.path.join("~", "team", "loan_demo.db")))
        code, out = self.call("POST", "/api/team/decide", {"id": 999, "decision": "approve"})
        self.assertEqual(code, 404)
        self.assertEqual(leaks(out, self.deny), [])

    def test_a_broken_showcase_json_while_on_fails_closed(self):
        os.remove(os.path.join(self.orch, "showcase.json"))
        for path in ("/api/projects", "/api/project?name=client-a", "/api/board?name=client-a", "/api/roles",
                     "/api/team"):
            code, out = self.call("GET", path)
            self.assertEqual(code, 503, path)
            self.assertTrue(out["error"].startswith(PREFIX), out)
        code, out = self.call("POST", "/api/team/reseed", {})
        self.assertEqual(code, 503)
        self.assertTrue(out["error"].startswith(PREFIX), out)
        self.assertFalse(os.path.exists(self.db))
        settings = self.ok("/api/settings")  # the page can still draw the toggle and turn the mode off
        self.assertTrue(settings["presentation"])
        self.assertTrue(settings["presentation_error"].startswith(PREFIX))
        self.assertEqual(self.get("/api/run", id="0123456789ab")[0], 403)
        self.assertEqual(self.call("POST", "/api/settings", {"presentation": False})[0], 200)
        self.assertEqual(self.ok("/api/project", name="C--work-client-folder")["label"], "client-folder")


class TeamBoardTest(ServerBase):
    RUN, RUN2 = "abcdef123456", "abcdef123457"

    @staticmethod
    def columns(out):
        return {c["deal"]: c["column"] for col in out["board"]["columns"] for c in col["cards"]}

    def test_board_with_no_run_has_every_deal_unchecked(self):
        self.seed()
        out = self.ok("/api/team")
        self.assertEqual([c["key"] for c in out["board"]["columns"]], [k for k, _ in deal_board.COLUMNS])
        self.assertEqual([c["label"] for c in out["board"]["columns"]], [v for _, v in deal_board.COLUMNS])
        self.assertEqual(out["board"]["counts"]["unchecked"], 8)

    def test_board_without_a_database(self):
        out = self.ok("/api/team")
        self.assertEqual(out["board"]["counts"], {k: 0 for k, _ in deal_board.COLUMNS})
        self.assertFalse(os.path.exists(self.db))  # reading still creates no database

    def test_board_reads_the_whole_report_and_only_this_runs_rows(self):
        self.seed()
        now = time.time()
        filler = "".join(f"- D-10{n} | Nothing is due for this deal under any rule today, so there is no message.\n"
                         for n in (2, 3, 5, 7))
        report = ("NEEDS ACTION\n"
                  "- D-104 | Jordan Blake | lead | rule 4: last contact 9 days ago | urgency normal | message: check-in\n"
                  "\nNO ACTION\n" + filler + "- D-108 | Settled, so there is no client message.\n"
                  "\nMISSING DATA\n- none\n")
        self.assertGreater(report.index("D-108"), 300)  # past the timeline's 300-character clip
        self.make_run(self.RUN, utc(now - 7200), [
            at(assistant(tool_use("toolu_p1", "Agent", subagent_type="pipeline-checker", description="Check",
                                  prompt="Check the pipeline")), now - 5000),
            at(tool_result("toolu_p1", report), now - 4900)])
        self.make_run(self.RUN2, utc(now - 3600))
        conn = loan_crm.connect(self.db)
        try:
            loan_crm.queue_message(conn, self.RUN, "D-104", "email", "jordan.blake@example.com", "Checking in",
                                   "Hi Jordan, just checking in on your enquiry. Demo Broker", "followup-writer",
                                   "compliance-checker")
            loan_crm.queue_message(conn, self.RUN2, "D-101", "email", "alex.rivers@example.com", "Documents needed",
                                   "Hi, please send the payslips. Demo Broker", "followup-writer", "compliance-checker")
            loan_crm.escalate(conn, self.RUN2, "D-106", "compliance-checker", "failed-check", "Failed twice")
            loan_crm.save_call_task(conn, self.RUN2, "D-104", "Asked for a call", "Rates")
        finally:
            conn.close()
        older = self.ok("/api/team", run=self.RUN)
        cols = self.columns(older)
        self.assertEqual((cols["D-104"], cols["D-108"]), ("waiting", "none"))  # D-108 is past the 300-character clip
        self.assertEqual((cols["D-106"], cols["D-101"]), ("unchecked", "unchecked"))  # RUN2's rows are not RUN's
        self.assertIn(("D-101", "pending"), [(a["deal_id"], a["status"]) for a in older["actions"]])  # list unchanged
        self.assertEqual(json.loads(json.dumps(older["timeline"])),
                         json.loads(json.dumps(ui_server.team_timeline(self.RUN))))  # the shown timeline is not detail
        for item in older["timeline"]:
            self.assertNotIn("full", item)
        newest = self.ok("/api/team")
        self.assertEqual(newest["run"]["id"], self.RUN2)
        cols = self.columns(newest)
        self.assertEqual((cols["D-106"], cols["D-101"], cols["D-104"], cols["D-108"]),
                         ("escalated", "waiting", "calls", "unchecked"))


if __name__ == "__main__":
    unittest.main()
