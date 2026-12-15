"""Tests for present.py: the server-side masking behind the dashboard's presentation mode.

Every test runs on a temp orchestrator folder with a placeholder showcase.json. Nothing here reads the real home.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import present  # noqa: E402
import showcase  # noqa: E402

CONFIG = {
    "title": "Demo",
    "projects": [
        {"alias": "My app", "show_titles": True, "plans": ["my-app"]},
        {"alias": "Client A", "show_titles": False, "plans": ["client-folder"]},
    ],
    "never_show": ["Client Company Name", "acme"],
}
PREFIX = "Presentation mode needs a valid showcase.json in ~/.claude/orchestrator (see docs/showcase.example.json): "


def project_row(label, **extra):
    row = {"name": "C--work-" + label, "label": label, "path": "C:\\work\\" + label, "last_active": "2026-12-14T10:00:00Z",
           "active": False, "sessions": 2, "plans": 1, "cost_7d": 1.25, "queue_count": 0}
    row.update(extra)
    return row


def plan(name, title, mtime, goal="Ship the next part", log=None):
    return {"file": "C:\\orch\\plans\\x\\" + name, "name": name, "mtime": mtime, "title": title, "goal": goal,
            "steps": [{"id": "S1", "title": "Patch the cart", "risk": "high", "model": "", "status": "done"},
                      {"id": "S2", "title": "Write the docs", "risk": "low", "model": "", "status": "todo"}],
            "log": log if log is not None else ["10:00 S1 coder DONE (cart patched)"],
            "text": "# " + title + "\nGoal: ship\n### S1 Patch the cart [risk: high]\nStatus: done\n"}


def detail_payload(label, plan_title, session_title):
    return {
        "name": "C--work-" + label, "label": label, "path": "C:\\work\\" + label,
        "sessions": [{"id": "0f0e0d0c-0b0a-0908-0706-050403020100", "title": session_title,
                      "last_active": "2026-12-14T10:00:00Z", "active": False, "ctx": 1200, "model": "opus", "idle_min": 5,
                      "cache_warm": True, "subagents": 3, "subagents_running": 1, "cost_7d": 0.75, "paused": False,
                      "elsewhere": "C:\\work\\elsewhere"}],
        "plans": [plan("2026-12-14-newer.md", plan_title, 200.0), plan("2026-12-01-older.md", "Older task", 100.0)],
        "runs": [{"id": "0123456789ab", "project_path": "C:\\work\\" + label, "task": "do the " + plan_title,
                  "status": "done", "created": "2026-12-14T09:00:00Z", "finished": "2026-12-14T09:30:00Z",
                  "mode": "full", "messages": [{"text": "hello"}]}],
        "queue": [{"id": "abcdef012345", "project_path": "C:\\work\\" + label, "task": "next " + plan_title,
                   "status": "queued", "waiting": "Starts after the next one", "created": "2026-12-14T09:00:00Z"}],
        "usage": {"total": 2.5, "agent": {"coder": 1.0, "reviewer": 1.5}, "model": {"opus": 2.5}},
        "usage_ready": True,
        "quality": {"days": 7, "agents": {"reviewer": {"PASS": 3}}, "reviews": 3, "fix_rate": None, "hint": None},
        "design": {"path": "C:\\work\\" + label + "\\design", "artboards": 2},
    }


def board_payload(title, card_title, text):
    return {"title": title, "progress": {"done": 1, "total": 2},
            "columns": [{"key": "todo", "label": "To do", "cards": []},
                        {"key": "review", "label": "Review", "cards": [
                            {"id": "S1", "title": card_title, "risk": "high", "agent": "coder", "status": "review",
                             "raw_status": "review", "holder": "reviewer", "latest": "FIX",
                             "decisions": [{"time": "15:25", "who": "reviewer", "verdict": "FIX", "text": text}]}]}]}


def all_strings(obj):
    """Every str value and dict key in a JSON-like value."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from all_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from all_strings(v)


class PresentBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cco-present-")
        self.orch = os.path.join(self.tmp, "orchestrator")
        self.home = os.path.join(self.tmp, "home", "tester")
        os.makedirs(self.orch)
        os.makedirs(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, cfg=None, raw=None):
        with open(os.path.join(self.orch, "showcase.json"), "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(cfg or CONFIG))

    def presenter(self, cfg=None):
        self.write_config(cfg)
        return present.Presenter.load(self.orch, self.home)

    def assertNoLeak(self, obj, p):
        """Every string value and key on its own (json.dumps escapes line breaks and NBSPs), then the whole dump."""
        for text in all_strings(obj):
            self.assertIsNone(showcase.leak_check(text, p.deny), text)
        self.assertIsNone(showcase.leak_check(json.dumps(obj), p.deny))

    def assertNoKey(self, obj, key):
        if isinstance(obj, dict):
            self.assertNotIn(key, obj)
            for v in obj.values():
                self.assertNoKey(v, key)
        elif isinstance(obj, list):
            for v in obj:
                self.assertNoKey(v, key)


class LoadTests(PresentBase):
    def test_missing_config_raises_with_the_message(self):
        with self.assertRaises(present.PresentError) as ctx:
            present.Presenter.load(self.orch, self.home)
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith(PREFIX), msg)
        self.assertIn("does not exist", msg)
        self.assertNotIn(self.orch, msg)  # the reason names the file, not the folder path

    def test_malformed_json_raises(self):
        self.write_config(raw="{not json")
        with self.assertRaises(present.PresentError) as ctx:
            present.Presenter.load(self.orch, self.home)
        self.assertTrue(str(ctx.exception).startswith(PREFIX))
        self.assertNotIn(self.orch, str(ctx.exception))

    def test_invalid_config_raises(self):
        self.write_config({"title": "Demo", "projects": [], "never_show": []})
        with self.assertRaises(present.PresentError) as ctx:
            present.Presenter.load(self.orch, self.home)
        self.assertTrue(str(ctx.exception).startswith(PREFIX))
        self.assertIn('"projects"', str(ctx.exception))

    def test_deny_list_is_the_showcase_one(self):
        p = self.presenter()
        expected = showcase.build_deny_list(showcase.load_config(os.path.join(self.orch, "showcase.json")), self.home)
        self.assertEqual([r for r, _ in p.deny], [r for r, _ in expected])


class MappingTests(PresentBase):
    def test_resolve(self):
        p = self.presenter()
        self.assertEqual(p.resolve("client-a"), "client-folder")
        self.assertEqual(p.resolve("my-app"), "my-app")
        self.assertIsNone(p.resolve("client-folder"))
        self.assertIsNone(p.resolve("nope"))
        self.assertIsNone(p.resolve(None))

    def test_public(self):
        p = self.presenter()
        self.assertEqual(p.public("client-folder"), {"id": "client-a", "alias": "Client A", "show_titles": False})
        self.assertEqual(p.public("Client-Folder"), {"id": "client-a", "alias": "Client A", "show_titles": False})
        self.assertEqual(p.public("my-app"), {"id": "my-app", "alias": "My app", "show_titles": True})
        self.assertIsNone(p.public("other-repo"))
        p.public("client-folder")["alias"] = "changed"  # callers get a copy
        self.assertEqual(p.public("client-folder")["alias"], "Client A")

    def test_two_labels_on_one_alias(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["projects"][1]["plans"] = ["client-folder", "client-folder-2"]
        p = self.presenter(cfg)
        self.assertEqual(p.public("client-folder")["id"], "client-a")
        self.assertEqual(p.public("client-folder-2")["id"], "client-a-2")
        self.assertEqual(p.resolve("client-a-2"), "client-folder-2")

    def test_slug_collision_between_aliases_stays_unique(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["projects"].append({"alias": "Client-A!", "show_titles": False, "plans": ["second-folder"]})
        p = self.presenter(cfg)
        self.assertEqual(p.public("client-folder")["id"], "client-a")
        other = p.public("second-folder")["id"]
        self.assertNotEqual(other, "client-a")
        self.assertEqual(p.resolve(other), "second-folder")

    def test_alias_that_hits_never_show_gets_an_opaque_id(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Big Corp")
        cfg["projects"].append({"alias": "Big Corp demo", "show_titles": False, "plans": ["demo-folder"]})
        p = self.presenter(cfg)
        self.assertEqual(p.public("demo-folder")["id"], "project-3")
        self.assertEqual(p.resolve("project-3"), "demo-folder")
        out = p.projects({"projects": [project_row("demo-folder")]})
        self.assertEqual((out["projects"][0]["id"], out["projects"][0]["label"]), ("project-3", "(hidden)"))
        self.assertNoLeak(out, p)

    def test_slug_that_spells_never_show_with_hyphens_gets_an_opaque_id(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Big Corp")
        cfg["projects"].append({"alias": "Big-Corp", "show_titles": True, "plans": ["demo-folder"]})
        p = self.presenter(cfg)
        self.assertIsNone(showcase.leak_check("Big-Corp", p.deny))  # the alias alone does not hit
        self.assertEqual(p.public("demo-folder")["id"], "project-3")

    def test_alias_that_spells_a_masked_folder_gets_an_opaque_id(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["projects"].append({"alias": "Second Folder", "show_titles": False, "plans": ["second folder"]})
        p = self.presenter(cfg)
        self.assertEqual(p.public("second folder")["id"], "project-3")
        self.assertIsNone(p.resolve("second-folder"))

    def test_suffix_that_completes_a_denied_name_is_skipped(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Client A 2")
        cfg["projects"][1]["plans"] = ["client-folder", "client-folder-2"]
        p = self.presenter(cfg)
        self.assertEqual(p.public("client-folder")["id"], "client-a")
        self.assertEqual(p.public("client-folder-2")["id"], "client-a-3")


class ScrubTests(PresentBase):
    def test_scrub_example(self):
        p = self.presenter()
        self.assertEqual(p.scrub({"t": "work for Client  Company\nName", "ok": "Lane step 3", "acme": 1}),
                         {"t": "(hidden)", "ok": "Lane step 3"})

    def test_scrub_email_and_drive_path(self):
        p = self.presenter()
        self.assertEqual(p.scrub("mail someone@example.com today"), "(hidden)")
        self.assertEqual(p.scrub("see C:\\work\\notes.txt"), "(hidden)")
        self.assertEqual(p.scrub("see d:/work/notes.txt"), "(hidden)")

    def test_scrub_walks_nested_values_and_copies(self):
        p = self.presenter()
        src = {"a": [{"b": "ACME"}, "fine", 3, None, True, 1.5], "c": {"d": {"e": "client-folder notes"}},
               "f": ("x", "acme")}
        out = p.scrub(src)
        self.assertEqual(out["a"], [{"b": "(hidden)"}, "fine", 3, None, True, 1.5])
        self.assertEqual(out["c"], {"d": {"e": "(hidden)"}})
        self.assertEqual(list(out["f"]), ["x", "(hidden)"])
        self.assertEqual(src["a"][0]["b"], "ACME")  # the input is not changed
        self.assertIsNot(out["a"], src["a"])

    def test_leak_helper_sees_split_names_that_a_json_dump_hides(self):
        p = self.presenter()
        for text in ("Client Company\nName", "Client Company Name"):
            self.assertIsNone(showcase.leak_check(json.dumps({"t": text}), p.deny))  # the dump alone misses it
            with self.assertRaises(AssertionError):
                self.assertNoLeak({"t": text}, p)
            with self.assertRaises(AssertionError):
                self.assertNoLeak({text: 1}, p)
            self.assertEqual(p.scrub({"t": text, text: 1}), {"t": "(hidden)"})

    def test_scrub_hides_names_spelled_with_separators(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Big Corp")
        p = self.presenter(cfg)
        for text in ("talk to big-corp team", "port big-corp layout", "big_corp-site", "Big_Corp.x"):
            self.assertEqual(p.scrub(text), "(hidden)", text)
            self.assertEqual(p.scrub({text: 1, "ok": 2}), {"ok": 2}, text)
        self.assertEqual(p.scrub("big corporate-ish"), "(hidden)")  # long entries match inside words, as in showcase
        self.assertEqual(p.scrub("2026-12-14T10:00:00Z"), "2026-12-14T10:00:00Z")

    def test_detail_and_board_hide_separator_spellings_in_every_field(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Big Corp")
        cfg["projects"].append({"alias": "Big_Corp.x", "show_titles": True, "plans": ["demo-folder"]})
        p = self.presenter(cfg)
        payload = detail_payload("my-app", "Board for the app", "call")
        payload["plans"][0]["goal"] = "talk to big-corp team"
        payload["plans"][0]["steps"][0]["title"] = "port big-corp layout"
        payload["plans"][0]["log"] = ["big_corp-site"]
        out = p.detail(payload, "my-app")
        first = out["plans"][0]
        self.assertEqual((first["goal"], first["steps"][0]["title"], first["log"]), ("(hidden)", "(hidden)", ["(hidden)"]))
        rows = p.projects({"projects": [project_row("demo-folder"), project_row("my-app")]})["projects"]
        self.assertEqual([(r["id"], r["label"]) for r in rows], [("my-app", "My app"), ("project-3", "(hidden)")])
        self.assertNoLeak(out, p)
        board = p.board(board_payload("Board for the app", "port big-corp layout", "big_corp-site"), "my-app")
        card = board["columns"][1]["cards"][0]
        self.assertEqual((card["title"], card["decisions"][0]["text"]), ("(hidden)", "(hidden)"))

    def test_scrub_hides_html_escaped_and_home_hits(self):
        p = self.presenter()
        self.assertEqual(p.scrub("Client&#32;Company&nbsp;Name"), "(hidden)")
        self.assertEqual(p.scrub("ran by tester today"), "(hidden)")  # the user name from the home path
        self.assertEqual(p.scrub({"tester": 1, "ok": 2}), {"ok": 2})


class ProjectsTests(PresentBase):
    def payload(self):
        return {"projects": [project_row("other-repo"), project_row("client-folder", queue_count=2),
                             project_row("my-app", repo_only=True, name="repo:C:\\work\\my-app")],
                "usage_ready": True, "usage_error": "scan failed at C:\\work\\client-folder", "refs_ready": True,
                "limits": None, "wrapup_at": 80}

    def test_projects_example(self):
        p = self.presenter()
        out = p.projects(self.payload())
        rows = out["projects"]
        self.assertEqual([(r["id"], r["label"], r["masked"]) for r in rows],
                         [("my-app", "My app", False), ("client-a", "Client A", True)])
        self.assertEqual([r["name"] for r in rows], ["my-app", "client-a"])  # the UI's name is the opaque id
        self.assertNoKey(out, "path")
        self.assertEqual(rows[1]["queue_count"], 2)  # other fields kept
        self.assertTrue(rows[0]["repo_only"])
        self.assertEqual(out["wrapup_at"], 80)
        self.assertEqual(out["usage_error"], "(hidden)")
        self.assertNoLeak(out, p)

    def test_projects_keeps_one_row_per_id(self):
        p = self.presenter()
        payload = self.payload()
        payload["projects"].append(project_row("Client-Folder", sessions=9))
        rows = p.projects(payload)["projects"]
        self.assertEqual([r["id"] for r in rows], ["my-app", "client-a"])
        self.assertEqual(rows[1]["sessions"], 2)  # the first row in the payload's order wins

    def test_projects_does_not_change_the_input(self):
        p = self.presenter()
        payload = self.payload()
        before = copy.deepcopy(payload)
        p.projects(payload)
        self.assertEqual(payload, before)


class DetailTests(PresentBase):
    def test_masked_detail_example(self):
        p = self.presenter()
        out = p.detail(detail_payload("client-folder", "Acme checkout fix", "acme call"), "client-folder")
        self.assertEqual(out["name"], "client-a")
        self.assertEqual(out["id"], "client-a")
        self.assertEqual(out["label"], "Client A")
        self.assertTrue(out["masked"])
        self.assertNotIn("path", out)
        self.assertEqual([pl["name"] for pl in out["plans"]], ["task-1", "task-2"])  # newest first
        first = out["plans"][0]
        self.assertEqual(first, {"name": "task-1", "title": "", "goal": "", "log": [],
                                 "steps": [{"id": "S1", "status": "done", "risk": "high"},
                                           {"id": "S2", "status": "todo", "risk": "low"}]})
        self.assertEqual(out["sessions"], [])
        self.assertEqual(out["runs"], [])
        self.assertEqual(out["queue"], [])
        self.assertIsNone(out["design"])
        self.assertEqual(out["usage"], {"total": 2.5, "agent": {"coder": 1.0, "reviewer": 1.5}, "model": {"opus": 2.5}})
        self.assertEqual(out["quality"]["reviews"], 3)
        self.assertTrue(out["usage_ready"])
        self.assertNoLeak(out, p)
        dumped = json.dumps(out).lower()
        for word in ("checkout", "cart", "older", "ship", "elsewhere", "hello"):
            self.assertNotIn(word, dumped)

    def test_masked_detail_keeps_only_usage_and_quality_numbers(self):
        p = self.presenter()
        payload = detail_payload("client-folder", "Acme checkout fix", "acme call")
        payload["usage"] = {"total": 2.5, "note": "free text", "agent": {"coder": 1.0, "client-bot": 0.5, "main": 1.0},
                            "model": {"opus-4.5": 2.0, "sonnet": 0.5, "custom model": 0.1}, "by": ["x", 1]}
        payload["quality"] = {"days": 7, "agents": {"reviewer": {"PASS": 3, "FIX": 1, "odd": 2}}, "reviews": 4,
                              "fix_rate": None, "hint": "Reviewers sent back 25% of steps"}
        payload["usage_ready"] = "yes"
        out = p.detail(payload, "client-folder")
        self.assertEqual(out["usage"], {"total": 2.5, "agent": {"coder": 1.0, "main": 1.0},
                                        "model": {"opus-4.5": 2.0, "sonnet": 0.5}})
        self.assertEqual(out["quality"], {"days": 7, "agents": {"reviewer": {"PASS": 3, "FIX": 1}}, "reviews": 4,
                                          "fix_rate": None})
        self.assertIsNone(out["usage_ready"])
        payload["usage"], payload["quality"] = "text", None
        out = p.detail(payload, "client-folder")
        self.assertIsNone(out["usage"])
        self.assertIsNone(out["quality"])

    def test_masked_detail_drops_unknown_fields(self):
        p = self.presenter()
        payload = detail_payload("client-folder", "Acme checkout fix", "acme call")
        payload["notes"] = "free text from a later version"
        self.assertNotIn("notes", p.detail(payload, "client-folder"))

    def test_own_detail_example(self):
        p = self.presenter()
        out = p.detail(detail_payload("my-app", "Board for the app", "planning call"), "my-app")
        self.assertEqual((out["name"], out["id"], out["label"], out["masked"]), ("my-app", "my-app", "My app", False))
        self.assertNotIn("path", out)
        self.assertEqual([pl["title"] for pl in out["plans"]], ["Board for the app", "Older task"])
        self.assertEqual(out["plans"][0]["name"], "2026-12-14-newer.md")
        self.assertEqual(out["plans"][0]["steps"][0]["title"], "Patch the cart")
        self.assertEqual(out["plans"][0]["log"], ["10:00 S1 coder DONE (cart patched)"])
        for pl in out["plans"]:
            self.assertNotIn("text", pl)
            self.assertNotIn("file", pl)
        session = out["sessions"][0]
        for key in ("title", "id", "elsewhere"):
            self.assertNotIn(key, session)
        self.assertEqual((session["last_active"], session["subagents"], session["cost_7d"]),
                         ("2026-12-14T10:00:00Z", 3, 0.75))
        self.assertEqual(out["runs"], [{"id": "0123456789ab", "status": "done", "created": "2026-12-14T09:00:00Z",
                                        "finished": "2026-12-14T09:30:00Z"}])
        self.assertEqual(out["queue"], [{"id": "abcdef012345", "status": "queued"}])
        self.assertEqual(out["design"], {"artboards": 2})
        self.assertNoLeak(out, p)

    def test_own_detail_scrubs_hits(self):
        p = self.presenter()
        payload = detail_payload("my-app", "Work for Acme", "call")
        payload["plans"][1]["log"] = ["10:00 S1 coder DONE (call with Client Company\nName)",
                                      "10:05 S2 coder DONE (Client Company Name)", "10:10 S2 reviewer PASS"]
        out = p.detail(payload, "my-app")
        self.assertEqual(out["plans"][0]["title"], "(hidden)")
        self.assertEqual(out["plans"][1]["log"], ["(hidden)", "(hidden)", "10:10 S2 reviewer PASS"])
        self.assertNoLeak(out, p)

    def test_own_plan_with_a_denied_file_name_is_named_task_n(self):
        cfg = copy.deepcopy(CONFIG)
        cfg["never_show"].append("Big Corp")
        p = self.presenter(cfg)
        payload = detail_payload("my-app", "Board for the app", "call")
        payload["plans"][1].update(name="2026-12-01-big-corp-fix.md", title="2026-12-01-big-corp-fix")
        payload["plans"].append(plan("2026-11-01-acme.md", "Older again", 50.0))
        out = p.detail(payload, "my-app")
        self.assertEqual([pl["name"] for pl in out["plans"]], ["2026-12-14-newer.md", "task-2", "task-3"])
        self.assertEqual(out["plans"][1]["title"], "(hidden)")
        self.assertNoLeak(out, p)
        files = ["2026-12-14-newer.md", "2026-12-01-big-corp-fix.md", "2026-11-01-acme.md"]
        self.assertEqual(p.plan_file("my-app", "task-2", files), "2026-12-01-big-corp-fix.md")
        self.assertEqual(p.plan_file("my-app", "task-3", files), "2026-11-01-acme.md")
        self.assertIsNone(p.plan_file("my-app", "task-1", files))  # its real name is shown, so only that selects it
        self.assertIsNone(p.plan_file("my-app", "2026-11-01-acme.md", files))  # a hidden name is not accepted
        self.assertEqual(p.plan_file("my-app", "2026-12-14-newer.md", files), "2026-12-14-newer.md")

    def test_detail_of_an_unmapped_label_is_refused(self):
        p = self.presenter()
        with self.assertRaises(KeyError) as ctx:
            p.detail(detail_payload("other-repo", "x", "y"), "other-repo")
        self.assertNotIn("other-repo", str(ctx.exception))


class BoardTests(PresentBase):
    def test_masked_board_is_blanked_and_scrubbed(self):
        p = self.presenter()
        out = p.board(board_payload("Acme checkout fix", "Patch the cart", "curly quote bug"), "client-folder")
        self.assertEqual(out["title"], "")
        card = out["columns"][1]["cards"][0]
        self.assertEqual((card["title"], card["decisions"][0]["text"]), ("", ""))
        self.assertEqual((card["id"], card["latest"], card["decisions"][0]["verdict"]), ("S1", "FIX", "FIX"))
        self.assertNoLeak(out, p)

    def test_masked_board_keeps_only_board_keys(self):
        p = self.presenter()
        board = board_payload("t", "c", "x")
        board.update(file="plan.md", note="free text")
        board["progress"]["label"] = "free text"
        board["columns"][1]["hint"] = "free text"
        card = board["columns"][1]["cards"][0]
        card.update(note="free text", goal="free text")
        card["decisions"][0]["raw"] = "free text"
        out = p.board(board, "client-folder")
        self.assertEqual(set(out), {"title", "progress", "columns"})
        self.assertEqual(out["progress"], {"done": 1, "total": 2})
        self.assertEqual(set(out["columns"][1]), {"key", "label", "cards"})
        card = out["columns"][1]["cards"][0]
        self.assertEqual(set(card), {"id", "title", "risk", "agent", "status", "raw_status", "holder", "decisions", "latest"})
        self.assertEqual(card["decisions"], [{"time": "15:25", "who": "reviewer", "verdict": "FIX", "text": ""}])
        self.assertNotIn("free text", json.dumps(out))

    def test_own_board_keeps_text_and_scrubs_hits(self):
        p = self.presenter()
        out = p.board(board_payload("Board for the app", "Patch the cart", "mail someone@example.com"), "my-app")
        card = out["columns"][1]["cards"][0]
        self.assertEqual((out["title"], card["title"]), ("Board for the app", "Patch the cart"))
        self.assertEqual(card["decisions"][0]["text"], "(hidden)")
        self.assertNoLeak(out, p)

    def test_board_of_an_unmapped_label_is_refused(self):
        p = self.presenter()
        with self.assertRaises(KeyError):
            p.board(board_payload("t", "c", "x"), "other-repo")


class PlanFileTests(PresentBase):
    def test_plan_file_example(self):
        p = self.presenter()
        self.assertEqual(p.plan_file("client-folder", "task-2", ["b.md", "a.md"]), "a.md")
        self.assertEqual(p.plan_file("client-folder", "task-1", ["b.md", "a.md"]), "b.md")
        self.assertIsNone(p.plan_file("client-folder", "task-3", ["b.md", "a.md"]))

    def test_plan_file_rejects_other_names_for_masked(self):
        p = self.presenter()
        for name in ("task-0", "task--1", "task-01", "a.md", "../a.md", "", None, "task-1 "):
            self.assertIsNone(p.plan_file("client-folder", name, ["b.md", "a.md"]), name)

    def test_plan_file_for_own_project_uses_real_names(self):
        p = self.presenter()
        self.assertEqual(p.plan_file("my-app", "a.md", ["b.md", "a.md"]), "a.md")
        self.assertIsNone(p.plan_file("my-app", "c.md", ["b.md", "a.md"]))

    def test_plan_file_unmapped_label(self):
        p = self.presenter()
        self.assertIsNone(p.plan_file("other-repo", "task-1", ["b.md"]))


if __name__ == "__main__":
    unittest.main()
