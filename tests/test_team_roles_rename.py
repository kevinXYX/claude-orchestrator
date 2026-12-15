"""The bot team's "Head of Staff" is called the "Operations Manager" wherever a person reads it, and the dev team's
roles carry their job titles in the docs. Ids (skill folder, bot id, agent file names, tool names) did not change."""
import glob
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import bots, deal_board  # noqa: E402

WORKSPACE = os.path.join(REPO, "team", "workspace")
OLD, NEW = "Head of Staff", "Operations Manager"
NOTE = "The Operations Manager was called Head of Staff when this trace was recorded."


def read(*parts):
    with open(os.path.join(REPO, *parts), encoding="utf-8") as f:
        return f.read()


class DisplayNameTest(unittest.TestCase):
    def test_the_bot_card_says_operations_manager_and_keeps_its_id(self):
        self.assertEqual(bots.BOTS[0], ("head-of-staff", NEW, ("sweep", "briefing")))
        self.assertEqual(bots.HEAD, "head-of-staff")
        self.assertEqual(bots.PROMPT_FILES[bots.HEAD], ".claude/skills/head-of-staff/SKILL.md")

    def test_the_deal_board_names_the_operations_manager_and_still_maps_to_the_bot_id(self):
        self.assertEqual(deal_board.HEAD, NEW)
        self.assertEqual(bots.DECISION_BOT[deal_board.HEAD], "head-of-staff")

    def test_code_strings_do_not_use_the_old_name(self):
        for rel in (("ui_server.py",), ("team", "bots.py"), ("team", "deal_board.py"), ("team", "smoke.py"),
                    ("team", "trace.py")):
            self.assertNotIn(OLD, read(*rel), "/".join(rel))


class WorkspaceProseTest(unittest.TestCase):
    def prose_files(self):
        files = [os.path.join(WORKSPACE, "CLAUDE.md"), os.path.join(WORKSPACE, "README.md")]
        files += glob.glob(os.path.join(WORKSPACE, ".claude", "agents", "*.md"))
        files += glob.glob(os.path.join(WORKSPACE, ".claude", "skills", "*", "SKILL.md"))
        files += glob.glob(os.path.join(WORKSPACE, "rules", "*.md"))
        return files

    def test_no_workspace_prose_uses_the_old_name(self):
        files = self.prose_files()
        self.assertGreaterEqual(len(files), 10)
        for path in files:
            with open(path, encoding="utf-8") as f:
                self.assertNotIn(OLD, f.read(), os.path.relpath(path, REPO))

    def test_the_skill_and_the_sub_bots_agree_on_the_name(self):
        skill = read("team", "workspace", ".claude", "skills", "head-of-staff", "SKILL.md")
        self.assertTrue(skill.startswith("---\nname: head-of-staff\n"), "the skill id stays")
        self.assertIn(f"# {NEW}\n", skill)
        self.assertIn(f"The {NEW} briefs the specialist bots", skill)
        for bot in ("followup-writer", "call-list-writer", "briefing-writer"):
            self.assertIn(f"the {NEW}", read("team", "workspace", ".claude", "agents", f"{bot}.md"), bot)

    def test_ids_and_file_names_did_not_move(self):
        self.assertTrue(os.path.isfile(os.path.join(WORKSPACE, ".claude", "skills", "head-of-staff", "SKILL.md")))
        self.assertTrue(os.path.isfile(os.path.join(REPO, "docs", "runbooks", "head-of-staff.md")))
        self.assertIn("`.claude/skills/head-of-staff/SKILL.md`", read("team", "workspace", "README.md"))


class DocsTest(unittest.TestCase):
    def test_readme_and_runbooks_use_the_new_name(self):
        for path in [os.path.join(REPO, "README.md")] + glob.glob(os.path.join(REPO, "docs", "runbooks", "*.md")):
            with open(path, encoding="utf-8") as f:
                self.assertNotIn(OLD, f.read(), os.path.relpath(path, REPO))
        self.assertTrue(read("docs", "runbooks", "head-of-staff.md").startswith(f"# {NEW}\n"))

    def test_readme_has_the_dev_team_roles_table(self):
        text = read("README.md")
        self.assertIn("Dev team roles", text)
        table = text.split("Dev team roles", 1)[1].split("\n## ", 1)[0]
        self.assertIn("| Title | Agent | What it does | Default model |", table)
        for title in ("CTO / Head of Engineering", "Architect / Team Lead", "QA Lead", "Code Reviewer", "Senior Developer",
                      "Mid Developer", "Researcher", "Design Reviewer"):
            self.assertIn(title, table, title)
        for agent in ("`planner`", "`final-reviewer`", "`reviewer`", "`senior-coder`", "`coder`", "`scout`",
                      "`design-reviewer`"):
            self.assertIn(agent, table, agent)

    def test_the_sample_trace_has_one_note_and_is_otherwise_the_recording(self):
        lines = read("docs", "sample-run", "trace.md").split("\n")
        self.assertEqual(lines[0], NOTE)
        self.assertEqual(lines[1], "")
        self.assertEqual(lines[2], "# Run trace: bot team morning sweep")
        self.assertEqual(sum(1 for line in lines if NOTE in line), 1)
        self.assertIn("| Head of Staff model |", "\n".join(lines))  # the recorded body is untouched


if __name__ == "__main__":
    unittest.main()
