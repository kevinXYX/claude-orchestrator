"""S8: the repo is safe to publish. A .gitignore for local data, a neutral approver name, nothing personal in the files."""
import fnmatch
import json
import os
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import ui_server  # noqa: E402

IGNORED = ["__pycache__/", "*.pyc", "limits.json", "*.db", "*.db-wal", "*.db-shm", "outbox/",
           "trace-*/", ".claude/settings.local.json"]  # trace-*/ = default folders of `team trace`; the settings file may hold paths
SKIP_DIRS = {".git", "__pycache__", "outbox"}
SKIP_FILES = ["limits.json", "*.pyc", "*.db", "*.db-wal", "*.db-shm", "settings.local.json"]  # the same files .gitignore keeps out
# Built from pieces so that this file does not trip its own scan.
PERSONAL = {
    "the owner's first name": re.compile("kev" + "in", re.I),
    "the Windows user name": re.compile(r"\b" + "om" + "en" + r"\b", re.I),
    "a Windows user folder": re.compile(r"[a-z]:\\+users", re.I),
    "a mail address at the free provider": re.compile("@" + "gm" + "ail", re.I),
}


def publishable_files():
    for folder, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not fnmatch.fnmatch(d, "trace-*")]
        for name in files:
            if not any(fnmatch.fnmatch(name, pat) for pat in SKIP_FILES):
                yield os.path.join(folder, name)


def read_text(path):
    with open(path, "rb") as f:
        data = f.read()
    return None if b"\0" in data else data.decode("utf-8", "replace")


class GitignoreTest(unittest.TestCase):
    def test_local_data_is_ignored(self):
        with open(os.path.join(REPO, ".gitignore"), encoding="utf-8") as f:
            lines = {line.strip() for line in f}
        for pattern in IGNORED:
            self.assertIn(pattern, lines)

    def test_the_live_usage_file_stays_on_disk_but_is_ignored(self):
        # limits.json is this PC's plan usage; it must not be published, and it is not deleted here
        with open(os.path.join(REPO, ".gitignore"), encoding="utf-8") as f:
            self.assertIn("limits.json", [line.strip() for line in f])


class ApproverNameTest(unittest.TestCase):
    def test_repo_config_uses_the_neutral_default(self):
        with open(os.path.join(REPO, "config.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["team"]["approver_name"], ui_server.TEAM_DEFAULTS["approver_name"])
        self.assertEqual(ui_server.TEAM_DEFAULTS["approver_name"], "Dashboard user")

    def test_an_installed_team_block_replaces_the_repo_one_as_a_whole(self):
        """installed_config() is a shallow merge, so a local team block has to carry every key it wants to keep."""
        with tempfile.TemporaryDirectory() as orch, patch.object(cco, "ORCH", orch):
            with open(os.path.join(orch, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"team": {"approver_name": "Local Name"}}, f)
            self.assertEqual(cco.installed_config()["team"], {"approver_name": "Local Name"})
            cfg = ui_server.team_config()
            self.assertEqual(cfg["approver_name"], "Local Name")
            self.assertEqual((cfg["head_model"], cfg["budget_usd"]), ("sonnet", 2.0))  # missing keys fall back to the defaults
            self.assertIn("roles", cco.installed_config())  # the rest of the repo config still shows through


class NothingPersonalTest(unittest.TestCase):
    def test_no_personal_names_or_paths_in_the_publishable_files(self):
        hits = []
        for path in publishable_files():
            text = read_text(path)
            if text is None:
                continue
            for what, pattern in PERSONAL.items():
                for m in pattern.finditer(text):
                    line = text.count("\n", 0, m.start()) + 1
                    hits.append(f"{os.path.relpath(path, REPO)}:{line} has {what}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
