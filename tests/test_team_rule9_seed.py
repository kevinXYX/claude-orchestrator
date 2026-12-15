"""Sweep rule 9 (valuation age) must apply to at least one seeded demo deal, or a live sweep reports no system gap and
the bot team's hand-off to the dev team never happens. Reads the real workspace prose and a temp demo database."""
import os
import re
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import loan_crm  # noqa: E402

WORKSPACE = os.path.join(REPO, "team", "workspace")


def read(*parts):
    with open(os.path.join(WORKSPACE, *parts), encoding="utf-8") as f:
        return f.read()


def rule9_stages(text):
    """The stages in rule 9's "(stage a, b or c, and a settlement_date that is not empty)" clause."""
    rule = next(line for line in text.splitlines() if line.startswith("9. "))
    clause = re.search(r"\(stage (.+?),? and a settlement_date that is not empty\)", rule)
    assert clause, "rule 9 has no '(stage ..., and a settlement_date that is not empty)' clause"
    return set(re.split(r",\s*(?:or\s+)?|\s+or\s+", clause.group(1)))


class Rule9SeedTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        with closing(loan_crm.connect(os.path.join(root.name, "loan_demo.db"))) as conn:
            loan_crm.seed(conn, date(2026, 12, 14))
            self.deals = loan_crm.list_deals(conn)

    def test_the_stage_list_is_read_from_the_rule_text(self):
        stages = rule9_stages(read("rules", "sweep-rules.md"))
        self.assertEqual(stages, {"conditional-approval", "unconditional-approval", "settlement-booked"})
        self.assertLessEqual(stages, set(loan_crm.STAGES))

    def test_a_seeded_deal_matches_rule_9(self):
        stages = rule9_stages(read("rules", "sweep-rules.md"))
        matches = {d["id"] for d in self.deals if d["stage"] in stages and d["settlement_date"]}
        self.assertIn("D-103", matches)  # settlement booked, settles in 5 days
        self.assertTrue(matches)
        self.assertNotIn("D-102", matches)  # conditional approval, but no settlement date yet
        self.assertNotIn("D-107", matches)  # unconditional approval, but no settlement date yet

    def test_the_pipeline_checker_names_the_same_stages(self):
        stages = rule9_stages(read("rules", "sweep-rules.md"))
        checker = read(".claude", "agents", "pipeline-checker.md")
        self.assertTrue(all(stage in checker for stage in stages), sorted(stages))


class SystemGapsProseTests(unittest.TestCase):
    def test_an_empty_section_is_its_own_none_line(self):
        lines = read(".claude", "agents", "pipeline-checker.md").splitlines()
        at = lines.index("SYSTEM GAPS")
        self.assertTrue(lines[at + 1].startswith("- rule <n> | needs: "))
        self.assertNotIn("none", lines[at + 1])  # "deals: ... (or "none")" would read as the deal list "none"
        self.assertEqual(lines[at + 2], "- none")

    def test_the_head_passes_empty_deal_ids_when_the_line_names_no_deal(self):
        skill = read(".claude", "skills", "head-of-staff", "SKILL.md")
        self.assertIn('deal_ids ""', skill)


if __name__ == "__main__":
    unittest.main()
