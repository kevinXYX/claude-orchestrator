import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import run_git  # noqa: E402
import ui_server  # noqa: E402

SID = "8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"


def write(repo, name, text):
    with open(os.path.join(repo, name), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read(repo, name):
    with open(os.path.join(repo, name), encoding="utf-8") as f:
        return f.read()


def sh(repo, *args):
    code, out, err = run_git.git(repo, *args)
    if code != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {err}")
    return out.strip()


class TempGit(unittest.TestCase):
    """Every repo lives in a temp dir; git may not look above it or read the user's config."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        gitconfig = os.path.join(self.root, "gitconfig")
        open(gitconfig, "w").close()
        env = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.root, "GIT_CONFIG_GLOBAL": gitconfig,
                                      "GIT_CONFIG_NOSYSTEM": "1", "CCO_NOTIFY": "off"})
        env.start()
        self.addCleanup(env.stop)

    def make_repo(self, name="repo", commit=True):
        path = os.path.join(self.root, name)
        os.makedirs(path)
        sh(path, "init", "-q", "-b", "main")
        sh(path, "config", "user.name", "Test")
        sh(path, "config", "user.email", "test@example.com")
        if commit:
            write(path, "a.txt", "one\n")
            sh(path, "add", "a.txt")
            sh(path, "commit", "-q", "-m", "init")
        return path

    def current(self, repo):
        return sh(repo, "rev-parse", "--abbrev-ref", "HEAD")


class PrepareBranchTest(TempGit):
    def test_clean_repo_gets_its_own_branch(self):
        repo = self.make_repo()
        base = sh(repo, "rev-parse", "--short", "HEAD")
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix the login page!\nmore detail")
        self.assertEqual(info, {"enabled": True, "branch": "cco/fix-the-login-page-abcdef", "base": base,
                                "from_branch": "main", "dirty_at_start": []})
        self.assertEqual(self.current(repo), "cco/fix-the-login-page-abcdef")

    def test_uncommitted_changes_are_recorded_and_carried_over(self):
        repo = self.make_repo()
        write(repo, "a.txt", "changed\n")
        write(repo, "b.txt", "new\n")
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix it")
        self.assertTrue(info["enabled"])
        self.assertEqual(sorted(info["dirty_at_start"]), ["a.txt", "b.txt"])
        self.assertEqual(self.current(repo), info["branch"])
        self.assertEqual(read(repo, "a.txt"), "changed\n")
        self.assertEqual(read(repo, "b.txt"), "new\n")

    def test_rename_records_the_target(self):
        repo = self.make_repo()
        sh(repo, "mv", "a.txt", "c d.txt")
        info = run_git.prepare_branch(repo, "abcdef123456", "Rename")
        self.assertEqual(info["dirty_at_start"], ["c d.txt"])

    def test_not_a_repository(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        self.assertEqual(run_git.prepare_branch(plain, "abcdef123456", "x"),
                         {"enabled": False, "reason": "not a git repository"})

    def test_repository_without_commits(self):
        repo = self.make_repo(commit=False)
        self.assertEqual(run_git.prepare_branch(repo, "abcdef123456", "x"),
                         {"enabled": False, "reason": "the repository has no commits yet"})

    def test_merge_in_progress(self):
        repo = self.make_repo()
        write(repo, os.path.join(".git", "MERGE_HEAD"), sh(repo, "rev-parse", "HEAD") + "\n")
        self.assertEqual(run_git.prepare_branch(repo, "abcdef123456", "x"),
                         {"enabled": False, "reason": "a merge or rebase is in progress"})
        self.assertEqual(self.current(repo), "main")

    def test_rebase_in_progress_seen_from_a_subfolder(self):
        repo = self.make_repo()
        os.makedirs(os.path.join(repo, "sub", "deep"))
        os.makedirs(os.path.join(repo, ".git", "rebase-merge"))
        info = run_git.prepare_branch(os.path.join(repo, "sub", "deep"), "abcdef123456", "x")
        self.assertEqual(info["reason"], "a merge or rebase is in progress")

    def test_existing_branch_gets_a_suffix(self):
        repo = self.make_repo()
        sh(repo, "branch", "cco/fix-the-login-page-abcdef")
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix the login page!")
        self.assertEqual(info["branch"], "cco/fix-the-login-page-abcdef-2")
        again = run_git.prepare_branch(repo, "abcdef123456", "Fix the login page!")
        self.assertEqual(again["branch"], "cco/fix-the-login-page-abcdef-3")
        self.assertEqual(again["from_branch"], "cco/fix-the-login-page-abcdef-2")

    def test_switch_failure_gives_gits_reason_and_changes_nothing(self):
        repo = self.make_repo()
        sh(repo, "branch", "cco")  # refs/heads/cco blocks every cco/... branch
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix it")
        self.assertFalse(info["enabled"])
        self.assertIn("cco", info["reason"])
        self.assertNotIn("\n", info["reason"])
        self.assertEqual(self.current(repo), "main")

    def test_status_failure_disables_rather_than_claiming_a_clean_tree(self):
        repo = self.make_repo()
        with patch("run_git.dirty_paths", return_value=None):
            info = run_git.prepare_branch(repo, "abcdef123456", "x")
        self.assertEqual(info, {"enabled": False, "reason": "git status failed"})
        self.assertEqual(self.current(repo), "main")

    def test_switch_that_reports_failure_but_happened_counts(self):
        repo = self.make_repo()
        real = run_git.git

        def flaky(cwd, *args):
            out = real(cwd, *args)
            return (1, "", "timed out") if args[:2] == ("switch", "-c") else out
        with patch("run_git.git", side_effect=flaky):
            info = run_git.prepare_branch(repo, "abcdef123456", "Fix it")
        self.assertTrue(info["enabled"])
        self.assertEqual(self.current(repo), info["branch"])

    def test_detached_head_is_reported_as_head(self):
        repo = self.make_repo()
        sh(repo, "switch", "-q", "--detach", "HEAD")
        info = run_git.prepare_branch(repo, "abcdef123456", "x")
        self.assertEqual(info["from_branch"], "HEAD")
        self.assertEqual(self.current(repo), info["branch"])

    def test_slug(self):
        self.assertEqual(run_git.slug("One two three four five six seven"), "one-two-three-four-five-six")
        self.assertEqual(run_git.slug("  !!! \nsecond"), "task")
        self.assertEqual(run_git.slug(""), "task")
        self.assertEqual(run_git.slug("a" * 39 + " tail"), "a" * 39)  # cut at 40, then trimmed
        self.assertEqual(len(run_git.slug("Supercalifragilistic expialidocious wordsmithery")), 40)
        self.assertEqual(run_git.slug("Ünïcode -- Mix_ed 42"), "n-code-mix-ed-42")


class EnsureBranchTest(TempGit):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.info = run_git.prepare_branch(self.repo, "abcdef123456", "Fix the login page")

    def test_switches_back_when_clean(self):
        sh(self.repo, "switch", "-q", "main")
        run_git.ensure_branch(self.repo, self.info)
        self.assertEqual(self.current(self.repo), self.info["branch"])

    def test_refuses_when_dirty_on_another_branch(self):
        sh(self.repo, "switch", "-q", "main")
        write(self.repo, "a.txt", "user work\n")
        with self.assertRaises(ValueError) as ctx:
            run_git.ensure_branch(self.repo, self.info)
        self.assertIn("main", str(ctx.exception))
        self.assertIn(self.info["branch"], str(ctx.exception))
        self.assertEqual(self.current(self.repo), "main")
        self.assertEqual(read(self.repo, "a.txt"), "user work\n")

    def test_untracked_file_counts_as_dirty(self):
        sh(self.repo, "switch", "-q", "main")
        write(self.repo, "new.txt", "x\n")
        with self.assertRaises(ValueError):
            run_git.ensure_branch(self.repo, self.info)
        self.assertEqual(self.current(self.repo), "main")

    def test_noop_when_already_on_it_even_if_dirty(self):
        write(self.repo, "a.txt", "agent work\n")
        run_git.ensure_branch(self.repo, self.info)
        self.assertEqual(read(self.repo, "a.txt"), "agent work\n")

    def test_noop_when_disabled_or_missing(self):
        run_git.ensure_branch(os.path.join(self.root, "missing"), None)
        run_git.ensure_branch(os.path.join(self.root, "missing"), {"enabled": False, "reason": "x"})

    def test_deleted_branch_raises(self):
        sh(self.repo, "switch", "-q", "main")
        sh(self.repo, "branch", "-D", self.info["branch"])
        with self.assertRaisesRegex(ValueError, f"This run's branch {self.info['branch']} no longer exists; start a new task"):
            run_git.ensure_branch(self.repo, self.info)
        self.assertEqual(self.current(self.repo), "main")

    def test_status_failure_does_not_tell_them_to_stash(self):
        sh(self.repo, "switch", "-q", "main")
        real = run_git.git
        with patch("run_git.git", side_effect=lambda cwd, *a: (128, "", "fatal: index broken\nmore") if a[0] == "status"
                   else real(cwd, *a)):
            with self.assertRaises(ValueError) as ctx:
                run_git.ensure_branch(self.repo, self.info)
        self.assertEqual(str(ctx.exception), "Couldn't read the project's git status: fatal: index broken")
        self.assertEqual(self.current(self.repo), "main")

    def test_switch_back_returns_to_the_start(self):
        sh(self.repo, "switch", "-q", "main")
        sh(self.repo, "switch", "-q", "--detach", "HEAD")
        info = run_git.prepare_branch(self.repo, "abcdef654321", "Other")
        self.assertEqual(run_git.switch_back(self.repo, info), "")
        self.assertEqual(self.current(self.repo), "HEAD")
        self.assertEqual(run_git.switch_back(self.repo, info), "the project is no longer on the run's branch")


class BranchCommitsTest(TempGit):
    def test_lists_commits_on_the_branch(self):
        repo = self.make_repo()
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix it")
        self.assertEqual(run_git.branch_commits(repo, info), [])
        write(repo, "s1.txt", "x\n")
        sh(repo, "add", "--", "s1.txt")
        sh(repo, "commit", "-q", "-m", "S1: add the thing")
        commits = run_git.branch_commits(repo, info)
        self.assertEqual(commits, [{"sha": sh(repo, "rev-parse", "--short", "HEAD"), "subject": "S1: add the thing"}])

    def test_empty_when_disabled_or_broken(self):
        repo = self.make_repo()
        self.assertEqual(run_git.branch_commits(repo, {"enabled": False}), [])
        self.assertEqual(run_git.branch_commits(repo, None), [])
        self.assertEqual(run_git.branch_commits(repo, {"enabled": True, "branch": "cco/gone", "base": "abc1234"}), [])


class CommitRuleGitTest(TempGit):
    def test_pathspec_commit_leaves_the_users_staged_files_out(self):
        repo = self.make_repo()
        write(repo, "user.txt", "staged by the user\n")
        sh(repo, "add", "user.txt")
        info = run_git.prepare_branch(repo, "abcdef123456", "Fix it")
        write(repo, "s1.txt", "step one\n")
        sh(repo, "add", "--", "s1.txt")  # exactly what the rule tells the planner to run
        sh(repo, "commit", "-q", "-m", "S1: step one", "--", "s1.txt")
        self.assertEqual(sh(repo, "show", "--name-only", "--format=", "HEAD"), "s1.txt")
        self.assertIn("A  user.txt", sh(repo, "status", "--porcelain=v1"))
        self.assertEqual(info["dirty_at_start"], ["user.txt"])


class RunWiringTest(TempGit):
    """start_run / message_run / resume / run_detail with launch patched out."""

    def setUp(self):
        super().setUp()
        for name, sub in (("RUNS", "runs"), ("PAUSE_DIR", "pause")):
            p = patch.object(ui_server, name, os.path.join(self.root, sub))
            p.start()
            self.addCleanup(p.stop)
        os.makedirs(ui_server.RUNS)
        orch = patch.object(cco, "ORCH", os.path.join(self.root, "orch"))
        orch.start()
        self.addCleanup(orch.stop)
        launch = patch.object(ui_server, "launch")
        self.launch = launch.start()
        self.addCleanup(launch.stop)
        for d in (ui_server._cache, ui_server.PROCS):
            p = patch.dict(d, clear=True)
            p.start()
            self.addCleanup(p.stop)
        self.repo = self.make_repo()

    def prompt(self):
        return self.launch.call_args[0][1]

    def stored(self, run_id):
        with open(os.path.join(ui_server.RUNS, run_id, "meta.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_commit_rule_without_git(self):
        self.assertEqual(ui_server.commit_rule({}), "Don't commit or push.")
        self.assertEqual(ui_server.commit_rule({"git": {"enabled": False, "reason": "x"}}), "Don't commit or push.")

    def test_commit_rule_lists_dirty_files(self):
        rule = ui_server.commit_rule({"git": {"enabled": True, "branch": "cco/x-abcdef", "base": "1234567",
                                              "from_branch": "main", "dirty_at_start": ["a.txt", "b c.txt"]}})
        self.assertIn("git branch cco/x-abcdef, created from main at 1234567", rule)
        self.assertIn("uncommitted changes before the run started: a.txt, b c.txt.", rule)
        self.assertIn("Use 1234567 as the plan's Base", rule)
        self.assertIn("`git add -- <the step's files>` then "
                      "`git commit -m \"<step id>: <step title>\" -- <the step's files>`", rule)
        self.assertIn("If a step has to change a file that already had uncommitted changes before the run, don't commit "
                      "that file; note it in the plan log.", rule)
        none = ui_server.commit_rule({"git": {"enabled": True, "branch": "b", "base": "1", "from_branch": "m",
                                              "dirty_at_start": []}})
        self.assertIn("before the run started: none.", none)

    def test_full_run_starts_on_a_branch_with_the_commit_rule(self):
        meta = ui_server.start_run({"project_path": self.repo, "task": "Fix the login page!", "mode": "full"})
        branch = meta["git"]["branch"]
        self.assertTrue(branch.startswith("cco/fix-the-login-page-"))
        self.assertEqual(self.current(self.repo), branch)
        self.assertEqual(self.stored(meta["id"])["git"], meta["git"])
        self.assertIn(branch, self.prompt())
        self.assertNotIn("Don't commit or push.", self.prompt())
        self.assertIn("Task:\nFix the login page!", self.prompt())

    def test_plan_run_branches_but_keeps_the_plan_prompt(self):
        meta = ui_server.start_run({"project_path": self.repo, "task": "Plan {this}", "mode": "plan"})
        self.assertTrue(meta["git"]["enabled"])
        self.assertEqual(self.prompt(), ui_server.PLAN_PROMPT.format(task="Plan {this}"))

    def test_turned_off_for_the_task(self):
        meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full", "commit_steps": False})
        self.assertEqual(meta["git"], {"enabled": False, "reason": "turned off for this task"})
        self.assertEqual(self.current(self.repo), "main")
        self.assertIn("Don't commit or push.", self.prompt())

    def test_setting_applies_when_the_task_does_not_say(self):
        ui_server.save_settings({"commit_steps": False})
        for value in (None, "yes"):
            meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full", "commit_steps": value})
            self.assertEqual(meta["git"]["reason"], "turned off for this task")
            ui_server.save_meta({**meta, "status": "done"})  # else it counts as another active run in the project
        meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full", "commit_steps": True})
        self.assertTrue(meta["git"]["enabled"])

    def test_non_git_project_runs_as_before(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        meta = ui_server.start_run({"project_path": plain, "task": "Fix it", "mode": "full"})
        self.assertEqual(meta["git"], {"enabled": False, "reason": "not a git repository"})
        self.assertIn("Don't commit or push.", self.prompt())

    def saved_run(self, run_id="abcdef123456", **extra):
        os.makedirs(os.path.join(ui_server.RUNS, run_id))
        meta = {"id": run_id, "project_path": self.repo, "task": "Fix the login page", "mode": "plan",
                "permission_mode": "auto", "planner": {}, "status": "awaiting-approval", "phase": "plan",
                "session_id": SID, "messages": [], "attachments": []}
        meta.update(extra)
        if meta.get("git") is True:
            meta["git"] = run_git.prepare_branch(self.repo, run_id, meta["task"])
        ui_server.save_meta(meta)
        return meta

    def test_approve_refuses_on_a_dirty_other_branch_then_switches_back(self):
        meta = self.saved_run(git=True)
        sh(self.repo, "switch", "-q", "main")
        write(self.repo, "a.txt", "user work\n")
        with self.assertRaisesRegex(ValueError, "not this run's branch"):
            ui_server.message_run({"id": meta["id"], "kind": "approve"})
        self.launch.assert_not_called()
        self.assertEqual(self.stored(meta["id"]), meta)
        self.assertEqual(self.current(self.repo), "main")
        sh(self.repo, "commit", "-q", "-am", "user commit on main")
        ui_server.message_run({"id": meta["id"], "kind": "approve", "text": "go"})
        self.assertEqual(self.current(self.repo), meta["git"]["branch"])
        self.assertIn(meta["git"]["branch"], self.prompt())
        self.assertNotIn("Don't commit or push.", self.prompt())
        self.assertIn("My notes: go", self.prompt())

    def test_follow_up_message_also_switches_back(self):
        meta = self.saved_run(git=True, status="done", phase="execute")
        sh(self.repo, "switch", "-q", "main")
        ui_server.message_run({"id": meta["id"], "text": "one more thing"})
        self.assertEqual(self.current(self.repo), meta["git"]["branch"])
        self.assertEqual(self.prompt(), "one more thing")

    def test_old_run_without_git_approves_as_before(self):
        meta = self.saved_run()
        ui_server.message_run({"id": meta["id"], "kind": "approve"})
        self.assertEqual(self.prompt(), ui_server.EXECUTE_PROMPT.format(notes="", commit="Don't commit or push."))
        self.assertTrue(self.prompt().endswith("record it in the plan log. Don't commit or push."))
        self.assertEqual(self.current(self.repo), "main")

    def test_continue_refuses_when_dirty_and_keeps_the_pause(self):
        meta = self.saved_run(git=True, status="paused", phase="execute")
        os.makedirs(ui_server.PAUSE_DIR)
        write(ui_server.PAUSE_DIR, SID, "x")
        sh(self.repo, "switch", "-q", "main")
        write(self.repo, "a.txt", "user work\n")
        with self.assertRaises(ValueError):
            ui_server.resume({"run_id": meta["id"]})
        self.assertTrue(ui_server.is_paused(SID))
        self.assertEqual(self.stored(meta["id"])["status"], "paused")
        self.launch.assert_not_called()

    def test_continue_switches_back_and_carries_the_rule(self):
        meta = self.saved_run(git=True, status="paused", phase="execute")
        sh(self.repo, "switch", "-q", "main")
        ui_server.resume({"run_id": meta["id"]})
        self.assertEqual(self.current(self.repo), meta["git"]["branch"])
        self.assertIn(meta["git"]["branch"], self.prompt())
        self.assertNotIn("Don't commit or push.", self.prompt())

    def test_old_run_continues_with_the_old_prompt(self):
        meta = self.saved_run(status="interrupted", phase="execute")
        ui_server.resume({"run_id": meta["id"]})
        self.assertTrue(self.prompt().endswith("Keep the plan file's statuses and log current. Don't commit or push."))

    def test_run_detail_lists_branch_commits(self):
        meta = self.saved_run(git=True, status="done", phase="execute")
        write(self.repo, "s1.txt", "x\n")
        sh(self.repo, "add", "--", "s1.txt")
        sh(self.repo, "commit", "-q", "-m", "S1: add the thing")
        detail = ui_server.run_detail(meta["id"], 0)
        self.assertEqual([c["subject"] for c in detail["commits"]], ["S1: add the thing"])

    def test_run_detail_caches_commits(self):
        meta = self.saved_run(git=True, status="done", phase="execute")
        with patch("ui_server.run_git.branch_commits", return_value=[]) as bc, \
                patch("ui_server.time.time", return_value=1000.0):
            ui_server.run_detail(meta["id"], 0)
            ui_server.run_detail(meta["id"], 0)
        bc.assert_called_once()

    def test_many_dirty_files_go_to_a_file(self):
        for i in range(60):
            write(self.repo, f"f{i:02}.txt", "x\n")
        meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full"})
        path = ui_server.dirty_list_path(meta)
        self.assertEqual(os.path.dirname(path), os.path.join(ui_server.RUNS, meta["id"], "attachments"))
        self.assertEqual(read(os.path.dirname(path), "dirty_at_start.txt").split(), [f"f{i:02}.txt" for i in range(60)])
        self.assertIn(f"the 60 files listed in {path}", self.prompt())
        self.assertNotIn("f59.txt", self.prompt())

    def test_another_active_run_in_the_project_blocks_branching(self):
        self.saved_run(run_id="bbbbbb123456", status="awaiting-approval")
        meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full"})
        self.assertFalse(meta["git"]["enabled"])
        self.assertTrue(meta["git"]["reason"].startswith("another run is active in this project ("))
        self.assertEqual(self.current(self.repo), "main")
        self.launch.assert_called_once()
        self.assertIn("Don't commit or push.", self.prompt())

    def test_a_finished_run_or_another_project_does_not_block(self):
        self.saved_run(run_id="bbbbbb123456", status="done")
        other = self.make_repo("other")
        self.saved_run(run_id="cccccc123456", status="executing", project_path=other)
        with patch.dict(ui_server.PROCS, {"cccccc123456": object()}):
            meta = ui_server.start_run({"project_path": self.repo, "task": "Fix it", "mode": "full"})
        self.assertTrue(meta["git"]["enabled"])

    def test_relaunch_refused_while_another_run_of_the_project_is_live(self):
        meta = self.saved_run(git=True)
        self.saved_run(run_id="bbbbbb123456", status="executing", phase="execute")
        sh(self.repo, "switch", "-q", "main")
        with patch.dict(ui_server.PROCS, {"bbbbbb123456": object()}):
            with self.assertRaisesRegex(ValueError, "Run bbbbbb123456 is still working in this project"):
                ui_server.message_run({"id": meta["id"], "kind": "approve"})
            with self.assertRaisesRegex(ValueError, "Run bbbbbb123456"):
                ui_server.resume({"run_id": meta["id"]})
        self.assertEqual(self.current(self.repo), "main")
        self.launch.assert_not_called()
        self.assertEqual(self.stored(meta["id"]), meta)

    def test_launch_failure_switches_back_and_records_why(self):
        self.launch.side_effect = RuntimeError("claude binary not found")
        with self.assertRaisesRegex(RuntimeError, "claude binary not found"):
            ui_server.start_run({"project_path": self.repo, "task": "Fix the login page", "mode": "full"})
        self.assertEqual(self.current(self.repo), "main")
        (run_id,) = os.listdir(ui_server.RUNS)
        git_meta = self.stored(run_id)["git"]
        self.assertFalse(git_meta["enabled"])
        self.assertIn("went back to main", git_meta["reason"])
        self.assertIn("cco/fix-the-login-page-", sh(self.repo, "branch", "--list", "cco/*"))  # left, never deleted

    def test_run_detail_without_git_has_no_commits_key(self):
        meta = self.saved_run(status="done")
        self.assertNotIn("commits", ui_server.run_detail(meta["id"], 0))


if __name__ == "__main__":
    unittest.main()
