"""Tests for board.py: plan text -> kanban data (columns of step cards with holder and Log decisions).

Pure functions on fictional plan text. Nothing here touches a real plan file or the real home.
"""
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import board  # noqa: E402

COLUMN_ORDER = [("todo", "To do"), ("coding", "Coding"), ("review", "Review"),
                ("fixing", "Fixing"), ("done", "Done"), ("blocked", "Blocked")]


def plan(log_lines=(), statuses=None, agents=None, steps=("S1", "S2", "S3", "S5", "S6")):
    """A fictional plan: title, goal, one header per step id, then the Log lines as given."""
    statuses, agents = statuses or {}, agents or {}
    out = ["# Demo plan for my-app", "Goal: show a board.", "", "## Steps"]
    for sid in steps:
        out.append(f"### {sid} Step {sid} title [risk: med] [agent: {agents.get(sid, 'coder')}] [after: -]")
        out.append("Files: a.py")
        if sid in statuses:
            out.append(f"Status: {statuses[sid]}")
        out.append("")
    out.append("## Log")
    out += list(log_lines)
    return "\n".join(out) + "\n"


def cards(b):
    return {c["id"]: c for col in b["columns"] for c in col["cards"]}


def column_of(b, sid):
    return next(col["key"] for col in b["columns"] if any(c["id"] == sid for c in col["cards"]))


class StepParsing(unittest.TestCase):
    def test_header_fields(self):
        text = ("# My plan\n## Steps\n"
                "### S1 board.py: plan data - first  [risk: HIGH] [agent: senior-coder] [after: -]\n"
                "Status: todo\n"
                "### S2 plain title\n")
        c = cards(board.build_board(text))
        self.assertEqual(c["S1"]["title"], "board.py: plan data - first")
        self.assertEqual(c["S1"]["risk"], "high")
        self.assertEqual(c["S1"]["agent"], "senior-coder")
        self.assertEqual(c["S2"]["title"], "plain title")
        self.assertEqual(c["S2"]["risk"], "")
        self.assertEqual(c["S2"]["agent"], "coder")  # default agent

    def test_title_and_column_order(self):
        b = board.build_board(plan())
        self.assertEqual(b["title"], "Demo plan for my-app")
        self.assertEqual([(col["key"], col["label"]) for col in b["columns"]], COLUMN_ORDER)

    def test_card_has_exactly_the_documented_keys(self):
        b = board.build_board(plan(["- 15:25 S1 reviewer FIX (x)"]))
        self.assertEqual(sorted(cards(b)["S1"]), sorted(
            ["id", "title", "risk", "agent", "status", "raw_status", "holder", "decisions", "latest"]))

    def test_cards_keep_plan_order_inside_a_column(self):
        b = board.build_board(plan())
        todo = next(col for col in b["columns"] if col["key"] == "todo")
        self.assertEqual([c["id"] for c in todo["cards"]], ["S1", "S2", "S3", "S5", "S6"])


class StatusAndHolder(unittest.TestCase):
    def test_review_status_goes_to_review_with_reviewer_holder(self):
        b = board.build_board(plan(statuses={"S1": "review"}))
        self.assertEqual(column_of(b, "S1"), "review")
        self.assertEqual(cards(b)["S1"]["status"], "review")
        self.assertEqual(cards(b)["S1"]["holder"], "reviewer")

    def test_coding_status_holder_is_the_steps_agent(self):
        b = board.build_board(plan(statuses={"S1": "coding", "S2": "coding"}, agents={"S1": "senior-coder"}))
        self.assertEqual(cards(b)["S1"]["holder"], "senior-coder")
        self.assertEqual(cards(b)["S2"]["holder"], "coder")
        self.assertEqual(column_of(b, "S1"), "coding")

    def test_fixing_holder_is_the_steps_agent(self):
        b = board.build_board(plan(statuses={"S1": "fixing"}, agents={"S1": "senior-coder"}))
        self.assertEqual(column_of(b, "S1"), "fixing")
        self.assertEqual(cards(b)["S1"]["holder"], "senior-coder")

    def test_done_blocked_and_todo_have_no_holder(self):
        b = board.build_board(plan(statuses={"S1": "done", "S2": "blocked"}))
        self.assertEqual(column_of(b, "S1"), "done")
        self.assertEqual(column_of(b, "S2"), "blocked")
        for sid in ("S1", "S2", "S3"):
            self.assertIsNone(cards(b)[sid]["holder"])

    def test_unknown_status_goes_to_todo_and_keeps_raw_status(self):
        b = board.build_board(plan(statuses={"S1": "In progress"}))
        self.assertEqual(column_of(b, "S1"), "todo")
        self.assertEqual(cards(b)["S1"]["status"], "todo")
        self.assertEqual(cards(b)["S1"]["raw_status"], "in")
        self.assertIsNone(cards(b)["S1"]["holder"])

    def test_no_status_line_is_todo(self):
        b = board.build_board(plan())
        self.assertEqual(column_of(b, "S1"), "todo")
        self.assertEqual(cards(b)["S1"]["status"], "todo")

    def test_status_is_the_first_word_lowercased(self):
        b = board.build_board(plan(statuses={"S1": "DONE (reviewed twice)"}))
        self.assertEqual(column_of(b, "S1"), "done")

    def test_progress_counts_done_cards(self):
        b = board.build_board(plan(statuses={"S1": "done", "S2": "done", "S3": "coding"}))
        self.assertEqual(b["progress"], {"done": 2, "total": 5})


class LogDecisions(unittest.TestCase):
    def test_reviewer_fix_with_parenthesised_text(self):
        line = "- 15:25 S1 reviewer FIX (curly-quote PowerShell injection, config lock) -> back to S1 coder"
        c = cards(board.build_board(plan([line])))
        self.assertEqual(c["S1"]["decisions"], [
            {"time": "15:25", "who": "reviewer", "verdict": "FIX", "text": "curly-quote PowerShell injection, config lock"}])
        self.assertEqual(c["S1"]["latest"], "FIX")
        self.assertEqual(c["S2"]["decisions"], [])
        self.assertIsNone(c["S2"]["latest"])

    def test_plus_joined_ids_each_get_the_decision(self):
        c = cards(board.build_board(plan(["- 15:30 S5+S6 coder DONE (node --check ok)"])))
        want = {"time": "15:30", "who": "coder", "verdict": "DONE", "text": "node --check ok"}
        self.assertEqual(c["S5"]["decisions"], [want])
        self.assertEqual(c["S6"]["decisions"], [want])

    def test_and_joined_ids(self):
        c = cards(board.build_board(plan(["- 15:30 S2 and S3 coder DONE (ok)"])))
        self.assertEqual([d["verdict"] for d in c["S2"]["decisions"]], ["DONE"])
        self.assertEqual([d["verdict"] for d in c["S3"]["decisions"]], ["DONE"])
        self.assertEqual(c["S1"]["decisions"], [])

    def test_clauses_split_on_semicolons_with_default_who_and_lowercase_verdict(self):
        c = cards(board.build_board(plan(["- 15:31 S2 coding; S3 dispatched to senior-coder"])))
        self.assertEqual(len(c["S2"]["decisions"]), 1)
        self.assertEqual(c["S2"]["decisions"][0]["who"], "planner")
        self.assertEqual(c["S2"]["decisions"][0]["verdict"], "coding")
        self.assertEqual(c["S2"]["decisions"][0]["time"], "15:31")
        self.assertEqual(len(c["S3"]["decisions"]), 1)
        self.assertEqual(c["S3"]["decisions"][0]["who"], "senior-coder")
        self.assertEqual(c["S3"]["decisions"][0]["verdict"], "dispatched")
        self.assertEqual(c["S3"]["decisions"][0]["time"], "15:31")

    def test_first_role_word_wins_over_a_later_hyphenated_one(self):
        c = cards(board.build_board(plan(["- 16:05 S3 reviewer FIX (commit without pathspec) -> senior-coder"])))
        self.assertEqual(c["S3"]["decisions"][0]["who"], "reviewer")
        self.assertEqual(c["S3"]["decisions"][0]["verdict"], "FIX")

    def test_id_range_expands_and_final_reviewer_is_not_reviewer(self):
        c = cards(board.build_board(plan(["- 17:00 S1-S3 final-reviewer PASS"])))
        for sid in ("S1", "S2", "S3"):
            self.assertEqual(len(c[sid]["decisions"]), 1, sid)
            self.assertEqual(c[sid]["decisions"][0]["who"], "final-reviewer")
            self.assertEqual(c[sid]["decisions"][0]["verdict"], "PASS")
        self.assertEqual(c["S5"]["decisions"], [])

    def test_senior_coder_is_not_counted_as_coder(self):
        c = cards(board.build_board(plan(["- 12:00 S1 senior-coder DONE (ok)"])))
        self.assertEqual(c["S1"]["decisions"][0]["who"], "senior-coder")

    def test_design_reviewer_is_not_reviewer(self):
        c = cards(board.build_board(plan(["- 12:00 S1 design-reviewer PASS (ok)"])))
        self.assertEqual(c["S1"]["decisions"][0]["who"], "design-reviewer")

    def test_line_for_a_step_that_does_not_exist_is_ignored(self):
        b = board.build_board(plan(["- 15:45 H1 planner hotfix (rename the helper)",
                                    "- 15:46 S9 reviewer PASS (no such step)"]))
        self.assertEqual([c["decisions"] for c in cards(b).values()], [[]] * 5)

    def test_line_without_time_keeps_an_empty_time(self):
        c = cards(board.build_board(plan(["- note without time S2 senior-coder BLOCKED (needs a key)"])))
        self.assertEqual(c["S2"]["decisions"], [
            {"time": "", "who": "senior-coder", "verdict": "BLOCKED", "text": "needs a key"}])

    def test_ten_decisions_keep_the_last_eight(self):
        verdicts = ["FIX", "PASS"] * 5
        lines = [f"- 10:{i:02d} S1 reviewer {v} (round {i + 1})" for i, v in enumerate(verdicts)]
        c = cards(board.build_board(plan(lines)))
        got = c["S1"]["decisions"]
        self.assertEqual(len(got), 8)
        self.assertEqual(got[0]["text"], "round 3")
        self.assertEqual(got[-1]["text"], "round 10")
        self.assertEqual(c["S1"]["latest"], verdicts[-1])

    def test_whole_log_is_read_not_just_the_last_twenty(self):
        lines = ["- 09:00 S1 coder DONE (the first one)"] + [f"- 09:{i:02d} S2 coder DONE (x)" for i in range(1, 30)]
        c = cards(board.build_board(plan(lines)))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "the first one")

    def test_decisions_are_chronological_in_log_order(self):
        lines = ["- 10:00 S1 coder DONE (a)", "- 10:05 S1 reviewer FIX (b)", "- 10:10 S1 coder DONE (c)"]
        c = cards(board.build_board(plan(lines)))
        self.assertEqual([d["text"] for d in c["S1"]["decisions"]], ["a", "b", "c"])
        self.assertEqual(c["S1"]["latest"], "DONE")

    def test_verdict_falls_back_to_note(self):
        c = cards(board.build_board(plan(["- 10:00 S1 asked a question about the layout"])))
        self.assertEqual(c["S1"]["decisions"][0]["verdict"], "note")
        self.assertEqual(c["S1"]["decisions"][0]["who"], "planner")
        self.assertEqual(c["S1"]["decisions"][0]["text"], "asked a question about the layout")

    def test_uppercase_verdict_beats_a_lowercase_one(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder done earlier, now PARTIAL (half of it)"])))
        self.assertEqual(c["S1"]["decisions"][0]["verdict"], "PARTIAL")

    def test_review_verdict_does_not_match_reviewer(self):
        c = cards(board.build_board(plan(["- 10:00 S1 reviewer started"])))
        self.assertEqual(c["S1"]["decisions"][0]["verdict"], "note")
        self.assertEqual(c["S1"]["decisions"][0]["who"], "reviewer")

    def test_text_without_parentheses_is_the_clause_minus_time_and_ids(self):
        c = cards(board.build_board(plan(["- 15:30 S5+S6 coder DONE"])))
        self.assertEqual(c["S5"]["decisions"][0]["text"], "coder DONE")

    def test_text_whitespace_is_collapsed_and_nested_parentheses_kept(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE (ran   the  suite (731 ok)\t today)"])))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "ran the suite (731 ok) today")

    def test_semicolon_inside_parentheses_does_not_split_the_clause(self):
        c = cards(board.build_board(plan(["- 10:00 S1 reviewer FIX (config lock; quoting) -> S1 coder"])))
        self.assertEqual(len(c["S1"]["decisions"]), 1)
        self.assertEqual(c["S1"]["decisions"][0]["text"], "config lock; quoting")

    def test_unbalanced_parenthesis_still_splits_on_semicolons(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE :( ; S2 coder DONE (fine)"])))
        self.assertEqual(len(c["S1"]["decisions"]), 1)
        self.assertEqual(c["S2"]["decisions"][0]["text"], "fine")

    def test_long_text_is_clipped_to_200_chars_with_dots(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE (" + "x" * 500 + ")"])))
        text = c["S1"]["decisions"][0]["text"]
        self.assertEqual(len(text), 200)
        self.assertTrue(text.endswith("..."))
        short = cards(board.build_board(plan(["- 10:00 S1 coder DONE (" + "y" * 200 + ")"])))
        self.assertEqual(short["S1"]["decisions"][0]["text"], "y" * 200)

    def test_log_only_counts_under_the_log_heading(self):
        text = plan(["- 10:00 S1 coder DONE (in the log)"]).replace(
            "## Log", "## Notes\n- 09:00 S2 coder DONE (not the log)\n\n## Log")
        c = cards(board.build_board(text))
        self.assertEqual(c["S2"]["decisions"], [])
        self.assertEqual(len(c["S1"]["decisions"]), 1)


class SentenceSplit(unittest.TestCase):
    STEPS = ("S1", "S2", "S3", "S4", "S5", "S6")

    def test_later_sentence_gets_its_own_decision_and_does_not_inherit_done(self):
        line = "- 17:12 S2 senior-coder DONE (present.py, 27 tests). Notes for S4: resolve() returns the config spelling"
        c = cards(board.build_board(plan([line], steps=self.STEPS)))
        self.assertEqual(c["S2"]["decisions"], [
            {"time": "17:12", "who": "senior-coder", "verdict": "DONE", "text": "present.py, 27 tests"}])
        self.assertEqual(len(c["S4"]["decisions"]), 1)
        self.assertEqual(c["S4"]["decisions"][0]["who"], "planner")
        self.assertEqual(c["S4"]["decisions"][0]["verdict"], "note")
        self.assertEqual(c["S4"]["decisions"][0]["time"], "17:12")
        self.assertEqual(c["S4"]["decisions"][0]["text"], "Notes for: resolve() returns the config spelling")
        self.assertNotEqual(c["S4"]["latest"], "DONE")

    def test_semicolon_then_period_split_a_line_into_three_clauses(self):
        line = "- 15:10 S1 coder DONE (42 tests ok); sent to reviewer. S5 coder dispatched in parallel"
        c = cards(board.build_board(plan([line])))
        self.assertEqual(c["S1"]["decisions"], [{"time": "15:10", "who": "coder", "verdict": "DONE", "text": "42 tests ok"}])
        self.assertEqual(len(c["S5"]["decisions"]), 1)
        self.assertEqual(c["S5"]["decisions"][0]["who"], "coder")
        self.assertEqual(c["S5"]["decisions"][0]["verdict"], "dispatched")
        self.assertEqual(c["S2"]["decisions"], [])

    def test_file_like_dots_do_not_split(self):
        lines = ["- 10:00 S1 coder DONE run_git.py and cco.ps_quote changed, node --check ok.",
                 "- 10:01 S2 reviewer PASS (run_git.py, cco.ps_quote, node --check ok.)"]
        c = cards(board.build_board(plan(lines)))
        self.assertEqual([d["verdict"] for d in c["S1"]["decisions"]], ["DONE"])
        self.assertEqual(c["S1"]["decisions"][0]["text"], "coder DONE run_git.py and cco.ps_quote changed, node --check ok.")
        self.assertEqual(c["S2"]["decisions"][0]["text"], "run_git.py, cco.ps_quote, node --check ok.")

    def test_period_inside_parentheses_does_not_split(self):
        c = cards(board.build_board(plan(["- 10:00 S1 reviewer FIX (first thing. second thing) -> S1 coder"])))
        self.assertEqual(len(c["S1"]["decisions"]), 1)
        self.assertEqual(c["S1"]["decisions"][0]["text"], "first thing. second thing")

    def test_sentence_without_ids_is_ignored(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE (a). Everything else is fine. Nothing to see"])))
        self.assertEqual(len(c["S1"]["decisions"]), 1)
        self.assertEqual(sum(len(card["decisions"]) for card in c.values()), 1)

    def test_unbalanced_parenthesis_still_splits_on_periods(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE :( . S2 coder DONE (fine). S3 coder DONE (x)"])))
        self.assertEqual(c["S2"]["decisions"][0]["text"], "fine")
        self.assertEqual(c["S3"]["decisions"][0]["text"], "x")


class FuzzyTimes(unittest.TestCase):
    def test_fuzzy_minute_is_the_time_and_not_in_the_text(self):
        c = cards(board.build_board(plan(["- 10:1x S1 coder DONE (a)", "- 09:3x S2 reviewer PASS"])))
        self.assertEqual(c["S1"]["decisions"][0]["time"], "10:1x")
        self.assertEqual(c["S1"]["decisions"][0]["text"], "a")
        self.assertEqual(c["S2"]["decisions"][0]["time"], "09:3x")
        self.assertEqual(c["S2"]["decisions"][0]["text"], "reviewer PASS")

    def test_single_digit_hour_and_plain_times_still_work(self):
        c = cards(board.build_board(plan(["- 9:05 S1 coder DONE (a)", "- 10:15 S2 coder DONE (b)"])))
        self.assertEqual(c["S1"]["decisions"][0]["time"], "9:05")
        self.assertEqual(c["S2"]["decisions"][0]["time"], "10:15")

    def test_a_line_that_merely_starts_with_digits_has_no_time(self):
        c = cards(board.build_board(plan(["- 1:x S1 coder DONE (a)"])))
        self.assertEqual(c["S1"]["decisions"][0]["time"], "")


class IdForms(unittest.TestCase):
    def test_slash_list_expands(self):
        c = cards(board.build_board(plan(["- 10:00 S12/13/16 coder DONE"], steps=("S12", "S13", "S14", "S16"))))
        for sid in ("S12", "S13", "S16"):
            self.assertEqual(len(c[sid]["decisions"]), 1, sid)
            self.assertEqual(c[sid]["decisions"][0]["text"], "coder DONE")
        self.assertEqual(c["S14"]["decisions"], [])

    def test_uppercase_suffix_maps_to_the_base_step(self):
        c = cards(board.build_board(plan(["- 10:00 S14A reviewer FIX (x)"], steps=("S14", "S15"))))
        self.assertEqual([d["verdict"] for d in c["S14"]["decisions"]], ["FIX"])
        self.assertEqual(c["S15"]["decisions"], [])

    def test_uppercase_suffix_that_is_itself_a_step_stays(self):
        c = cards(board.build_board(plan(["- 10:00 S14A reviewer FIX (x)"], steps=("S14", "S14A"))))
        self.assertEqual(c["S14"]["decisions"], [])
        self.assertEqual(len(c["S14A"]["decisions"]), 1)

    def test_base_and_suffixed_id_in_one_clause_count_once(self):
        c = cards(board.build_board(plan(["- 10:00 S14 and S14A coder DONE (x)"], steps=("S14",))))
        self.assertEqual(len(c["S14"]["decisions"]), 1)

    def test_uppercase_suffix_without_a_base_step_is_ignored(self):
        c = cards(board.build_board(plan(["- 10:00 S14A coder DONE (x)"], steps=("S1",))))
        self.assertEqual(c["S1"]["decisions"], [])

    def test_lowercase_suffix_is_a_real_id_and_does_not_map_to_the_base(self):
        lines = ["- 10:00 S8b coder DONE (y)", "- 10:01 S8c coder DONE (z)"]
        c = cards(board.build_board(plan(lines, steps=("S8", "S8b"))))
        self.assertEqual([d["text"] for d in c["S8b"]["decisions"]], ["y"])
        self.assertEqual(c["S8"]["decisions"], [])


class FallbackTextCleanup(unittest.TestCase):
    STEPS = ("S1", "S2", "S3", "S4")

    def test_parentheses_that_held_only_ids_disappear(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder note (S4)", "- 10:01 S2 coder note(S3)"], steps=self.STEPS)))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "coder note")
        self.assertEqual(c["S2"]["decisions"][0]["text"], "coder note")
        self.assertEqual(c["S4"]["decisions"][0]["text"], "coder note")

    def test_dangling_separators_and_empty_parentheses_are_dropped(self):
        c = cards(board.build_board(plan(["- 10:00 S1 -> S2 asked about layout ( )"], steps=self.STEPS)))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "asked about layout")
        self.assertEqual(c["S2"]["decisions"][0]["text"], "asked about layout")

    def test_id_followed_by_a_colon_leaves_no_gap_before_it(self):
        c = cards(board.build_board(plan(["- 10:00 asked about S2: the layout"], steps=self.STEPS)))
        self.assertEqual(c["S2"]["decisions"][0]["text"], "asked about: the layout")

    def test_space_left_before_a_closing_paren_or_period_is_dropped(self):
        lines = ["- 10:00 S1 note (H1 reviewed with S2)", "- 10:01 S3 coder paused after S4."]
        c = cards(board.build_board(plan(lines, steps=self.STEPS)))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "note (H1 reviewed with)")
        self.assertEqual(c["S3"]["decisions"][0]["text"], "coder paused after.")

    def test_trailing_colon_is_dropped(self):
        lines = ["- 10:00 Notes for S4:", "- 10:01 S1 note (notes for S2:)"]
        c = cards(board.build_board(plan(lines, steps=self.STEPS)))
        self.assertEqual(c["S4"]["decisions"][0]["text"], "Notes for")
        self.assertEqual(c["S1"]["decisions"][0]["text"], "note (notes for)")

    def test_empty_parentheses_after_a_verdict_are_left_alone(self):
        c = cards(board.build_board(plan(["- 10:00 S1 coder DONE ()"], steps=self.STEPS)))
        self.assertEqual(c["S1"]["decisions"][0]["text"], "")


class WhoOutsideParentheses(unittest.TestCase):
    def test_role_named_only_inside_parentheses_is_not_the_speaker(self):
        line = "- 10:00 S12/13/16 fix round done (only in the senior-coder's in-progress files)"
        c = cards(board.build_board(plan([line], steps=("S12", "S13", "S16"))))
        for sid in ("S12", "S13", "S16"):
            d = c[sid]["decisions"][0]
            self.assertEqual(d["who"], "planner", sid)
            self.assertEqual(d["verdict"], "done")
            self.assertEqual(d["text"], "only in the senior-coder's in-progress files")

    def test_role_outside_wins_even_when_a_different_role_comes_first_inside(self):
        line = "- 10:00 S2 fix round DONE (only in the senior-coder's files) by reviewer"
        c = cards(board.build_board(plan([line])))
        self.assertEqual(c["S2"]["decisions"][0]["who"], "reviewer")

    def test_role_before_parentheses_still_found(self):
        c = cards(board.build_board(plan(["- 10:00 S2 coder DONE (reviewer asked for nothing)"])))
        self.assertEqual(c["S2"]["decisions"][0]["who"], "coder")

    def test_unclosed_parenthesis_does_not_hide_the_role_after_it(self):
        c = cards(board.build_board(plan(["- 10:00 S2 :( coder DONE"])))
        self.assertEqual(c["S2"]["decisions"][0]["who"], "coder")


class EdgeCases(unittest.TestCase):
    def _assert_empty(self, b):
        self.assertEqual([(col["key"], col["label"]) for col in b["columns"]], COLUMN_ORDER)
        self.assertTrue(all(col["cards"] == [] for col in b["columns"]))
        self.assertEqual(b["progress"], {"done": 0, "total": 0})

    def test_empty_text(self):
        b = board.build_board("")
        self._assert_empty(b)
        self.assertEqual(b["title"], "")

    def test_text_without_steps(self):
        self._assert_empty(board.build_board("# Only a title\nGoal: nothing\n## Log\n- 10:00 S1 coder DONE (x)\n"))

    def test_none_text_is_treated_as_empty(self):
        self._assert_empty(board.build_board(None))


class HideText(unittest.TestCase):
    LINE = "- 15:25 S1 reviewer FIX (curly-quote PowerShell injection, config lock) -> back to S1 coder"

    def test_hide_text_blanks_titles_and_decision_text_only(self):
        b = board.build_board(plan([self.LINE]), hide_text=True)
        self.assertEqual(b["title"], "")
        c = cards(b)
        self.assertTrue(all(card["title"] == "" for card in c.values()))
        self.assertEqual(c["S1"]["decisions"], [{"time": "15:25", "who": "reviewer", "verdict": "FIX", "text": ""}])
        self.assertEqual(c["S1"]["latest"], "FIX")
        self.assertEqual(c["S1"]["agent"], "coder")
        self.assertEqual(b["progress"]["total"], 5)

    def test_hide_text_leaves_no_plan_text_anywhere_in_the_result(self):
        b = board.build_board(plan([self.LINE]), hide_text=True)
        blob = repr(b)
        for word in ("Demo plan", "my-app", "curly", "Step S1"):
            self.assertNotIn(word, blob)

    def test_default_shows_the_text(self):
        b = board.build_board(plan([self.LINE]))
        self.assertEqual(b["title"], "Demo plan for my-app")
        self.assertEqual(cards(b)["S1"]["title"], "Step S1 title")


if __name__ == "__main__":
    unittest.main()
