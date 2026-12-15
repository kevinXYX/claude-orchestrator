import inspect
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import run_git  # noqa: E402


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
        self.addCleanup(tmp.cleanup)  # runs last: the worktrees are removed first
        self.root = tmp.name
        self.repos = []
        gitconfig = os.path.join(self.root, "gitconfig")
        open(gitconfig, "w").close()
        env = patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": self.root, "GIT_CONFIG_GLOBAL": gitconfig,
                                      "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self.drop_worktrees)

    def drop_worktrees(self):
        for repo in self.repos:
            out = run_git.git(repo, "worktree", "list", "--porcelain")[1]
            paths = [line[len("worktree "):] for line in out.splitlines() if line.startswith("worktree ")]
            for path in paths[1:]:  # the first entry is the main work tree
                run_git.git(repo, "worktree", "remove", "--force", path)
            run_git.git(repo, "worktree", "prune")

    def make_repo(self, name="repo"):
        path = os.path.join(self.root, name)
        os.makedirs(path)
        sh(path, "init", "-q", "-b", "main")
        sh(path, "config", "user.name", "Test")
        sh(path, "config", "user.email", "test@example.com")
        write(path, "a.txt", "one\n")
        sh(path, "add", "a.txt")
        sh(path, "commit", "-q", "-m", "init")
        self.repos.append(path)
        return path

    def agent_copy(self, repo, name="agent-copy"):
        path = os.path.join(self.root, name)
        res = run_git.ensure_worktree(repo, path, "main")
        self.assertTrue(res["ok"], res)
        return path


class CurrentBranchTests(TempGit):
    def test_main_repo_reports_its_branch(self):
        self.assertEqual("main", run_git.current_branch(self.make_repo()))

    def test_detached_worktree_is_none(self):
        repo = self.make_repo()
        self.assertIsNone(run_git.current_branch(self.agent_copy(repo)))

    def test_branch_inside_worktree_is_named(self):
        wt = self.agent_copy(self.make_repo())
        sh(wt, "switch", "-q", "-c", "work")
        self.assertEqual("work", run_git.current_branch(wt))

    def test_not_a_repo_is_none(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        self.assertIsNone(run_git.current_branch(plain))


class IsCleanTests(TempGit):
    def test_clean_repo(self):
        self.assertEqual((True, ""), run_git.is_clean(self.make_repo()))

    def test_modified_tracked_file(self):
        repo = self.make_repo()
        write(repo, "a.txt", "changed\n")
        self.assertEqual((False, "1 changed files"), run_git.is_clean(repo))

    def test_counts_untracked_files_too(self):
        repo = self.make_repo()
        write(repo, "a.txt", "changed\n")
        write(repo, "new.txt", "x\n")
        self.assertEqual((False, "2 changed files"), run_git.is_clean(repo))

    def test_not_a_repo(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        ok, detail = run_git.is_clean(plain)
        self.assertFalse(ok)
        self.assertTrue(detail)

    def test_missing_folder(self):
        ok, detail = run_git.is_clean(os.path.join(self.root, "nope"))
        self.assertFalse(ok)
        self.assertTrue(detail)


class EnsureWorktreeTests(TempGit):
    def test_creates_then_reuses(self):
        repo = self.make_repo()
        wt = os.path.join(self.root, "agent-copy")
        first = run_git.ensure_worktree(repo, wt, "main")
        self.assertEqual({"ok": True, "created": True, "path": os.path.abspath(wt), "error": ""}, first)
        self.assertTrue(os.path.isfile(os.path.join(wt, ".git")))  # a worktree has a .git file, not a folder
        self.assertEqual("one\n", read(wt, "a.txt"))
        self.assertEqual(sh(repo, "rev-parse", "main"), sh(wt, "rev-parse", "HEAD"))
        self.assertIsNone(run_git.current_branch(wt))  # detached: the agent copy never holds a branch of its own
        second = run_git.ensure_worktree(repo, wt, "main")
        self.assertEqual({"ok": True, "created": False, "path": os.path.abspath(wt), "error": ""}, second)

    def test_creates_missing_parent_folders(self):
        repo = self.make_repo()
        wt = os.path.join(self.root, "deep", "er", "agent-copy")
        res = run_git.ensure_worktree(repo, wt, "main")
        self.assertTrue(res["ok"] and res["created"], res)
        self.assertTrue(os.path.isfile(os.path.join(wt, ".git")))

    def test_other_base_branch(self):
        repo = self.make_repo()
        sh(repo, "switch", "-q", "-c", "feature")
        write(repo, "f.txt", "f\n")
        sh(repo, "add", "f.txt")
        sh(repo, "commit", "-q", "-m", "feature")
        sh(repo, "switch", "-q", "main")
        wt = os.path.join(self.root, "agent-copy")
        self.assertTrue(run_git.ensure_worktree(repo, wt, "feature")["ok"])
        self.assertEqual(sh(repo, "rev-parse", "feature"), sh(wt, "rev-parse", "HEAD"))

    def test_unrelated_existing_folder(self):
        repo = self.make_repo()
        folder = os.path.join(self.root, "stuff")
        os.makedirs(folder)
        write(folder, "keep.txt", "mine\n")
        res = run_git.ensure_worktree(repo, folder, "main")
        self.assertFalse(res["ok"])
        self.assertFalse(res["created"])
        self.assertEqual("folder exists and is not a worktree of the target repo", res["error"])
        self.assertEqual("mine\n", read(folder, "keep.txt"))

    def test_empty_existing_folder_is_refused(self):
        repo = self.make_repo()
        folder = os.path.join(self.root, "empty")
        os.makedirs(folder)
        self.assertFalse(run_git.ensure_worktree(repo, folder, "main")["ok"])

    def test_the_target_repo_itself_is_refused(self):
        repo = self.make_repo()
        res = run_git.ensure_worktree(repo, repo, "main")
        self.assertFalse(res["ok"])
        self.assertEqual("folder exists and is not a worktree of the target repo", res["error"])

    def test_subfolder_of_the_target_repo_is_refused(self):
        repo = self.make_repo()
        sub = os.path.join(repo, "sub")
        os.makedirs(sub)
        self.assertFalse(run_git.ensure_worktree(repo, sub, "main")["ok"])

    def test_subfolder_of_the_worktree_is_refused(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        sub = os.path.join(wt, "sub")
        os.makedirs(sub)
        self.assertFalse(run_git.ensure_worktree(repo, sub, "main")["ok"])

    def test_checkout_of_another_repo_is_refused(self):
        repo = self.make_repo("repo")
        other = self.make_repo("other")
        res = run_git.ensure_worktree(repo, other, "main")
        self.assertFalse(res["ok"])
        self.assertFalse(res["created"])

    def test_worktree_of_another_repo_is_refused(self):
        repo = self.make_repo("repo")
        other = self.make_repo("other")
        wt = self.agent_copy(other)
        res = run_git.ensure_worktree(repo, wt, "main")
        self.assertFalse(res["ok"])
        self.assertEqual("folder exists and is not a worktree of the target repo", res["error"])

    def test_missing_base(self):
        repo = self.make_repo()
        wt = os.path.join(self.root, "agent-copy")
        res = run_git.ensure_worktree(repo, wt, "no-such-branch")
        self.assertFalse(res["ok"])
        self.assertFalse(res["created"])
        self.assertIn("no-such-branch", res["error"])
        self.assertFalse(os.path.exists(wt))

    def test_option_like_or_empty_base_is_refused(self):
        repo = self.make_repo()
        for base in ("--orphan", "-b", "", "  "):
            wt = os.path.join(self.root, "agent-copy")
            res = run_git.ensure_worktree(repo, wt, base)
            self.assertFalse(res["ok"], base)
            self.assertFalse(os.path.exists(wt), base)

    def test_target_is_not_a_repo(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        wt = os.path.join(self.root, "agent-copy")
        res = run_git.ensure_worktree(plain, wt, "main")
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])
        self.assertFalse(os.path.exists(wt))

    def test_target_is_a_missing_folder(self):
        res = run_git.ensure_worktree(os.path.join(self.root, "nope"), os.path.join(self.root, "agent-copy"), "main")
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])

    def test_relative_path_is_returned_absolute(self):
        repo = self.make_repo()
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        res = run_git.ensure_worktree(repo, "rel-copy", "main")
        self.assertTrue(res["ok"], res)
        self.assertEqual(os.path.abspath(os.path.join(self.root, "rel-copy")), res["path"])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "rel-copy", ".git")))


class ResetToBaseTests(TempGit):
    def test_back_to_base_after_work_on_a_branch(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        sh(wt, "switch", "-q", "-c", "work")
        write(wt, "b.txt", "two\n")
        sh(wt, "add", "b.txt")
        sh(wt, "commit", "-q", "-m", "work")
        work_sha = sh(wt, "rev-parse", "work")
        out = run_git.reset_to_base(wt, "main")
        self.assertTrue(out["ok"], out)
        self.assertEqual("", out["error"])
        base_sha = sh(repo, "rev-parse", "main")
        self.assertTrue(base_sha.startswith(out["head"]))
        self.assertEqual(sh(wt, "rev-parse", "--short", "HEAD"), out["head"])
        self.assertEqual(base_sha, sh(wt, "rev-parse", "HEAD"))
        self.assertIsNone(run_git.current_branch(wt))
        self.assertFalse(os.path.exists(os.path.join(wt, "b.txt")))
        self.assertEqual(work_sha, sh(repo, "rev-parse", "work"))  # the run's branch and commits are kept

    def test_follows_a_base_that_moved(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        write(repo, "c.txt", "three\n")
        sh(repo, "add", "c.txt")
        sh(repo, "commit", "-q", "-m", "more")
        out = run_git.reset_to_base(wt, "main")
        self.assertTrue(out["ok"], out)
        self.assertEqual(sh(repo, "rev-parse", "--short", "HEAD"), out["head"])
        self.assertEqual("three\n", read(wt, "c.txt"))

    def test_already_at_base(self):
        wt = self.agent_copy(self.make_repo())
        self.assertTrue(run_git.reset_to_base(wt, "main")["ok"])

    def test_refuses_with_a_modified_tracked_file(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        sh(wt, "switch", "-q", "-c", "work")
        write(wt, "b.txt", "two\n")
        sh(wt, "add", "b.txt")
        sh(wt, "commit", "-q", "-m", "work")
        head = sh(wt, "rev-parse", "HEAD")
        write(wt, "a.txt", "mine\n")
        out = run_git.reset_to_base(wt, "main")
        self.assertFalse(out["ok"])
        self.assertEqual("agent copy has uncommitted changes: 1 changed files", out["error"])
        self.assertEqual("", out["head"])
        self.assertEqual("mine\n", read(wt, "a.txt"))
        self.assertEqual(head, sh(wt, "rev-parse", "HEAD"))
        self.assertEqual("work", run_git.current_branch(wt))

    def test_refuses_with_an_untracked_file(self):
        wt = self.agent_copy(self.make_repo())
        write(wt, "scratch.txt", "x\n")
        out = run_git.reset_to_base(wt, "main")
        self.assertFalse(out["ok"])
        self.assertEqual("agent copy has uncommitted changes: 1 changed files", out["error"])
        self.assertEqual("x\n", read(wt, "scratch.txt"))

    def test_missing_base(self):
        wt = self.agent_copy(self.make_repo())
        before = sh(wt, "rev-parse", "HEAD")
        out = run_git.reset_to_base(wt, "no-such-branch")
        self.assertFalse(out["ok"])
        self.assertIn("no-such-branch", out["error"])
        self.assertEqual(before, sh(wt, "rev-parse", "HEAD"))

    def test_option_like_base_is_refused(self):
        wt = self.agent_copy(self.make_repo())
        out = run_git.reset_to_base(wt, "--orphan")
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])

    def test_not_a_repo(self):
        plain = os.path.join(self.root, "plain")
        os.makedirs(plain)
        out = run_git.reset_to_base(plain, "main")
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])
        self.assertEqual("", out["head"])


class InvalidInputTests(TempGit):
    BAD = (None, 5, b"main", ["x"], "", "   ", "a\0b")

    def test_is_clean_never_raises(self):
        for bad in self.BAD:
            ok, detail = run_git.is_clean(bad)
            self.assertFalse(ok, repr(bad))
            self.assertTrue(isinstance(detail, str) and detail, repr(bad))

    def test_ensure_worktree_never_raises(self):
        repo = self.make_repo()
        wt = os.path.join(self.root, "agent-copy")
        cases = ([(bad, wt, "main") for bad in self.BAD] + [(repo, bad, "main") for bad in self.BAD]
                 + [(repo, wt, bad) for bad in self.BAD])
        for args in cases:
            res = run_git.ensure_worktree(*args)
            self.assertFalse(res["ok"], repr(args))
            self.assertFalse(res["created"], repr(args))
            self.assertTrue(isinstance(res["error"], str) and res["error"], repr(args))
            self.assertIn("path", res)
            self.assertFalse(os.path.exists(wt), repr(args))

    def test_ensure_worktree_checks_base_for_an_existing_copy_too(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        for bad in self.BAD:
            self.assertFalse(run_git.ensure_worktree(repo, wt, bad)["ok"], repr(bad))

    def test_reset_to_base_never_raises(self):
        wt = self.agent_copy(self.make_repo())
        for args in [(bad, "main") for bad in self.BAD] + [(wt, bad) for bad in self.BAD]:
            out = run_git.reset_to_base(*args)
            self.assertFalse(out["ok"], repr(args))
            self.assertTrue(isinstance(out["error"], str) and out["error"], repr(args))
            self.assertEqual("", out["head"])


class DeletedAgentCopyTests(TempGit):
    def test_deleted_folder_gets_a_plain_hint_and_is_not_pruned(self):
        repo = self.make_repo()
        wt = self.agent_copy(repo)
        shutil.rmtree(wt)
        res = run_git.ensure_worktree(repo, wt, "main")
        self.assertFalse(res["ok"])
        self.assertFalse(res["created"])
        self.assertEqual("agent copy folder was deleted; run 'git worktree prune' in the target repo", res["error"])
        self.assertFalse(os.path.exists(wt))  # nothing recreated
        listing = sh(repo, "worktree", "list", "--porcelain")
        self.assertIn(os.path.basename(wt), listing)  # nothing pruned: the registration is still there

    def test_error_line_picks_the_fatal_line_without_progress_text(self):
        err = "Preparing worktree (detached HEAD abc1234)\nfatal: something broke\n"
        self.assertEqual("something broke", run_git._error_line(err))
        self.assertEqual("", run_git._error_line(""))

    def test_error_line_hint_for_a_missing_registered_worktree(self):
        err = ("fatal: 'C:/some/where/agent-copy' is a missing but already registered worktree;\n"
               "use 'add -f' to override, or 'prune' or 'remove' to clear\n")
        line = run_git._error_line(err)
        self.assertEqual("agent copy folder was deleted; run 'git worktree prune' in the target repo", line)
        self.assertNotIn("some", line)


class StatusTimeoutTests(unittest.TestCase):
    def test_status_waits_longer_than_the_default_for_a_cold_large_repo(self):
        done = MagicMock(returncode=0, stdout=b"", stderr=b"")
        with patch("run_git.subprocess.run", return_value=done) as run:
            self.assertEqual((True, ""), run_git.is_clean("some-folder"))
        self.assertEqual(1, run.call_count)
        self.assertGreaterEqual(run.call_args.kwargs["timeout"], 60)


class SafetyTests(unittest.TestCase):
    def test_new_helpers_never_use_destructive_git_commands(self):
        forbidden = ('"reset"', '"clean"', '"stash"', '"push"', '"-D"', '"remove"', '"prune"', '"merge"', "--hard")
        for name in ("current_branch", "is_clean", "ensure_worktree", "reset_to_base", "_status", "_is_worktree_of",
                     "_resolve_base", "_git_dirs", "_git_slow"):
            src = inspect.getsource(getattr(run_git, name))
            for bad in forbidden:
                self.assertNotIn(bad, src, f"{name} mentions {bad}")


if __name__ == "__main__":
    unittest.main()
