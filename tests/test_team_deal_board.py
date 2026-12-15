"""S3: team/deal_board.py turns one bot team run's data into a deal board (columns of deal cards).

Fixtures are the fictional demo deals D-101..D-108, with the bots' return formats copied from
team/workspace/.claude/agents/*.md. Nothing here opens a database or a server."""
import os
import sys
import unittest
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from team import deal_board  # noqa: E402

T0 = 1_800_000_000.0
STAGES = {101: "docs-outstanding", 102: "conditional-approval", 103: "settlement-booked", 104: "lead",
          105: "submitted", 106: "docs-outstanding", 107: "unconditional-approval", 108: "settled"}
DEALS = [{"id": f"D-{n}", "client": f"Client {n}", "stage": stage} for n, stage in STAGES.items()]
KEYS = ["unchecked", "needs", "drafted", "checked", "waiting", "sent", "calls", "escalated", "none"]
LABELS = ["Not checked yet", "Needs action", "Drafted", "Checked", "Waiting for you", "Sent", "Call list",
          "Escalated", "No action"]

PIPELINE = (
    "NEEDS ACTION\n"
    "- D-104 | Client 104 | lead | rule 4: last contact 9 days ago | urgency normal | message: friendly check-in\n"
    "\n"
    "NO ACTION\n"
    "- D-108 | Settled on 2026-12-04, so rule 6 applies and there is no client message.\n"
    "\n"
    "MISSING DATA\n"
    "- none\n"
)
DRAFT_104 = (
    "DRAFT D-104\n"
    "channel: email\n"
    "purpose: service\n"
    "recipient: client104@example.com\n"
    "subject: Checking in on your home loan enquiry\n"
    "body:\n"
    "Hi Client 104,\n"
    "\n"
    "Thanks for getting in touch.\n"
)
PASS_104 = "D-104 | PASS | friendly, no promises"


def iso(n):
    """A created_at/decided_at string as loan_crm writes it: local time, naive, to the second."""
    return datetime.fromtimestamp(T0 + n).isoformat(timespec="seconds")


def ret(who, text, n):
    """A timeline item of kind "return", as ui_server.team_timeline builds it."""
    return {"ts": T0 + n, "clock": "", "elapsed": "", "kind": "return", "who": who, "to": "Operations Manager", "text": text}


def action(aid, deal, n, status="pending", **more):
    row = {"id": aid, "run_id": "r1", "deal_id": deal, "channel": "email", "recipient": "x@example.com",
           "subject": "Hello", "body": "Hi", "drafted_by": "followup-writer", "checked_by": "compliance-checker",
           "check_note": "", "status": status, "decided_by": "", "decided_at": "", "decision_note": "",
           "created_at": iso(n), "sent_at": "", "kind": "message", "purpose": "service", "field": None,
           "old_value": None, "new_value": None, "applied_at": ""}
    row.update(more)
    return row


def run_example(*, pipeline=PIPELINE, draft=DRAFT_104, compliance=PASS_104, actions=(), escalations=(), call_tasks=(),
                extra=(), run_started=None):
    timeline = []
    if pipeline is not None:
        timeline.append(ret("pipeline-checker", pipeline, 10))
    if draft is not None:
        timeline.append(ret("followup-writer", draft, 20))
    if compliance is not None:
        timeline.append(ret("compliance-checker", compliance, 30))
    timeline.extend(extra)
    return deal_board.build(DEALS, list(actions), list(escalations), list(call_tasks), timeline, run_started)


def column_of(board, deal):
    for col in board["columns"]:
        for card in col["cards"]:
            if card["deal"] == deal:
                return col["key"]
    return None


def card_of(board, deal):
    for col in board["columns"]:
        for card in col["cards"]:
            if card["deal"] == deal:
                return card
    return None


def said(card):
    return [f"{d['bot']}: {d['text']}" for d in card["decisions"]]


class DealBoardTests(unittest.TestCase):
    def test_no_run_puts_every_deal_in_unchecked(self):
        board = deal_board.build(DEALS, [], [], [], [])
        self.assertEqual([c["key"] for c in board["columns"]], KEYS)
        self.assertEqual([c["label"] for c in board["columns"]], LABELS)
        unchecked = board["columns"][0]
        self.assertEqual([c["deal"] for c in unchecked["cards"]], [d["id"] for d in DEALS])
        self.assertEqual(board["counts"], {**{k: 0 for k in KEYS}, "unchecked": 8})
        card = unchecked["cards"][0]
        self.assertEqual({k: card[k] for k in ("deal", "client", "stage", "column")},
                         {"deal": "D-101", "client": "Client 101", "stage": "docs-outstanding", "column": "unchecked"})
        self.assertEqual(card["decisions"], [])
        for col in board["columns"][1:]:
            self.assertEqual(col["cards"], [])

    def test_pending_message_is_waiting_with_four_decisions_in_order(self):
        board = run_example(actions=[action(1, "D-104", 40)])
        self.assertEqual(column_of(board, "D-104"), "waiting")
        card = card_of(board, "D-104")
        self.assertEqual([d["bot"] for d in card["decisions"]],
                         ["pipeline checker", "follow-up writer", "compliance checker", "Operations Manager"])
        pipeline, writer, compliance, queued = card["decisions"]
        self.assertEqual(pipeline["rule"], "4")
        self.assertEqual(pipeline["text"], "rule 4: last contact 9 days ago -> message: friendly check-in")
        self.assertEqual(pipeline["section"], "NEEDS ACTION")
        self.assertEqual(writer["text"], "drafted: Checking in on your home loan enquiry")
        self.assertEqual((compliance["verdict"], compliance["text"]), ("PASS", "friendly, no promises"))
        self.assertEqual(queued["text"], "queued for approval")
        self.assertEqual(column_of(board, "D-108"), "none")
        self.assertEqual([c for c in board["counts"] if board["counts"][c]], ["unchecked", "waiting", "none"])
        self.assertEqual(board["counts"]["unchecked"], 6)
        self.assertEqual(sum(board["counts"].values()), 8)

    def test_approved_and_sent_ends_in_sent(self):
        row = action(1, "D-104", 40, status="sent", decided_by="Demo Approver", decided_at=iso(50), sent_at=iso(60))
        board = run_example(actions=[row])
        self.assertEqual(column_of(board, "D-104"), "sent")
        self.assertEqual(said(card_of(board, "D-104"))[-3:],
                         ["Operations Manager: queued for approval", "you: approved", "server: sent"])
        self.assertEqual(board["counts"]["sent"], 1)

    def test_rejected_with_a_call_task_goes_to_calls(self):
        row = action(1, "D-104", 40, status="rejected", decided_at=iso(50), decision_note="Client asked for a call instead")
        task = {"id": 1, "run_id": "r1", "deal_id": "D-104", "reason": "asked for a call", "talking_points": "",
                "priority": "high", "status": "open", "created_at": iso(60)}
        board = run_example(actions=[row], call_tasks=[task])
        self.assertEqual(column_of(board, "D-104"), "calls")
        texts = said(card_of(board, "D-104"))
        self.assertIn("you: rejected: Client asked for a call instead", texts)
        self.assertEqual(texts[-1], "Operations Manager: call task saved")

    def test_call_task_is_credited_to_the_call_list_writer_when_it_prepared_the_call(self):
        task = {"id": 1, "run_id": "r1", "deal_id": "D-102", "reason": "expires soon", "priority": "high",
                "status": "open", "created_at": iso(60)}
        call = "CALL D-102 | priority high | reason: approval expires 2026-12-17 | talking points: a; b; c"
        board = run_example(pipeline=None, draft=None, compliance=None, call_tasks=[task],
                            extra=[ret("call-list-writer", call, 15)])
        self.assertEqual(column_of(board, "D-102"), "calls")
        self.assertEqual(said(card_of(board, "D-102")),
                         ["call-list writer: call, priority high: approval expires 2026-12-17",
                          "call-list writer: call task saved"])
        other = {**task, "deal_id": "D-103"}
        board = run_example(pipeline=None, draft=None, compliance=None, call_tasks=[other])
        self.assertEqual(said(card_of(board, "D-103")), ["Operations Manager: call task saved"])

    def test_rejected_without_a_call_task_goes_to_none(self):
        row = action(1, "D-104", 40, status="rejected", decided_at=iso(50), decision_note="Not now")
        board = run_example(actions=[row])
        self.assertEqual(column_of(board, "D-104"), "none")
        self.assertEqual(said(card_of(board, "D-104"))[-1], "you: rejected: Not now")

    def test_rejected_without_a_note_says_just_rejected(self):
        row = action(1, "D-104", 40, status="rejected", decided_at=iso(50))
        self.assertEqual(said(card_of(run_example(actions=[row]), "D-104"))[-1], "you: rejected")

    def test_compliance_fix_without_a_queued_action_is_drafted(self):
        pipeline = ("NEEDS ACTION\n- D-101 | Client 101 | docs-outstanding | rule 1: documents outstanding"
                    " | urgency normal | message: chase documents\n")
        draft = "DRAFT D-101\nchannel: sms\npurpose: service\nrecipient: 0400 000 101\nbody:\nHi, please send the payslips.\n"
        fix = "D-101 | FIX | rule 3: promises approval (\"you will be approved\")"
        board = run_example(pipeline=pipeline, draft=draft, compliance=fix)
        self.assertEqual(column_of(board, "D-101"), "drafted")
        card = card_of(board, "D-101")
        self.assertEqual(card["decisions"][-1]["verdict"], "FIX")
        self.assertEqual(card["decisions"][-1]["bot"], "compliance checker")
        self.assertEqual(card["decisions"][1]["text"], "drafted: Hi, please send the payslips.")  # an sms has no subject

    def test_a_fix_without_any_draft_return_is_still_drafted(self):
        board = run_example(pipeline=None, draft=None, compliance="D-101 | FIX | rule 3: broken")
        self.assertEqual(column_of(board, "D-101"), "drafted")

    def test_the_latest_compliance_verdict_decides(self):
        fix_then_pass = [ret("compliance-checker", "D-104 | FIX | rule 2: too long", 25),
                         ret("compliance-checker", "D-104 | PASS | fixed", 35)]
        board = run_example(compliance=None, extra=fix_then_pass)
        self.assertEqual(column_of(board, "D-104"), "checked")
        self.assertEqual([d["verdict"] for d in card_of(board, "D-104").get("decisions") if d["verdict"]], ["FIX", "PASS"])
        pass_then_fix = [ret("compliance-checker", "D-104 | PASS | ok", 25),
                         ret("compliance-checker", "D-104 | FIX | rule 2: too long", 35)]
        self.assertEqual(column_of(run_example(compliance=None, extra=pass_then_fix), "D-104"), "drafted")

    def test_compliance_pass_not_queued_is_checked(self):
        board = run_example()
        self.assertEqual(column_of(board, "D-104"), "checked")
        self.assertEqual(said(card_of(board, "D-104"))[2], "compliance checker: friendly, no promises")

    def test_a_draft_without_a_check_is_drafted(self):
        self.assertEqual(column_of(run_example(compliance=None), "D-104"), "drafted")

    def test_in_needs_action_without_a_draft_is_needs(self):
        board = run_example(draft=None, compliance=None)
        self.assertEqual(column_of(board, "D-104"), "needs")
        self.assertEqual(board["counts"]["needs"], 1)

    def test_an_open_escalation_wins_even_with_a_draft(self):
        esc = {"id": 1, "run_id": "r1", "deal_id": "D-106", "raised_by": "pipeline-checker", "kind": "needs-judgement",
               "reason": "Client disputes the fee", "status": "open", "created_at": iso(45)}
        draft = "DRAFT D-106\nchannel: email\nsubject: About your fee\nbody:\nHi\n"
        board = run_example(draft=draft, compliance="D-106 | PASS | ok", escalations=[esc])
        self.assertEqual(column_of(board, "D-106"), "escalated")
        self.assertEqual(said(card_of(board, "D-106"))[-1], "Operations Manager: escalated: Client disputes the fee")
        # even a sent message does not outrank an open escalation
        sent = action(2, "D-106", 40, status="sent", decided_at=iso(41), sent_at=iso(42))
        self.assertEqual(column_of(run_example(actions=[sent], escalations=[esc]), "D-106"), "escalated")

    def test_a_resolved_escalation_does_not_move_the_card(self):
        esc = {"id": 1, "run_id": "r1", "deal_id": "D-106", "kind": "other", "reason": "Done", "status": "resolved",
               "created_at": iso(45)}
        self.assertEqual(column_of(run_example(escalations=[esc]), "D-106"), "unchecked")

    def test_a_whole_run_escalation_has_no_card(self):
        esc = {"id": 1, "run_id": "r1", "deal_id": "", "kind": "tool-error", "reason": "db down", "status": "open",
               "created_at": iso(45)}
        board = run_example(escalations=[esc])
        self.assertEqual(sum(board["counts"].values()), 8)
        self.assertEqual(board["counts"]["escalated"], 0)

    def test_garbage_in_a_return_gives_no_decisions_and_no_crash(self):
        garbage = ("\x00\x01 ??? | | |\n|||\nCALL\nDRAFT\nD-104\n- | PASS | x\nD-104 | MAYBE | hmm\n"
                   "NEEDS ACTION\n- D-104\n- D-104 | only | three\n- D-999 | Nobody | lead | rule 1: x | urgency high | flag: y\n"
                   "{\"not\": \"a report\"}\n☃ \U0001f600\n")
        for who in ("pipeline-checker", "followup-writer", "compliance-checker", "call-list-writer", "mystery-bot"):
            board = deal_board.build(DEALS, [], [], [], [ret(who, garbage, 10)])
            self.assertEqual(board["counts"]["unchecked"], 8, who)
            for col in board["columns"]:
                for card in col["cards"]:
                    self.assertEqual(card["decisions"], [], who)

    def test_odd_timeline_items_and_rows_do_not_crash(self):
        weird = [None, 5, "x", {}, {"kind": "return"}, {"kind": "return", "who": "pipeline-checker", "text": None},
                 {"kind": "return", "who": None, "text": "NEEDS ACTION"},
                 {"kind": "return", "who": "pipeline-checker", "text": 12345, "ts": "soon"},
                 {"kind": "return", "who": "compliance-checker", "text": PASS_104, "ts": None}]
        empty = [None, {}, {"deal_id": None}, {"deal_id": "D-999", "status": "open", "created_at": iso(1)}]
        actions = empty + [{"deal_id": "D-104", "created_at": "not a date", "status": None}]
        board = deal_board.build(DEALS + [None, {"id": ""}], actions, empty, empty, weird)
        self.assertEqual(sum(board["counts"].values()), 8)
        self.assertEqual(column_of(board, "D-104"), "checked")  # the one good item still counts

    def test_rows_and_items_before_run_started_are_ignored(self):
        old_action = action(1, "D-104", -500)  # a pending message left over from an earlier run
        old_esc = {"id": 1, "deal_id": "D-106", "reason": "old", "status": "open", "created_at": iso(-400)}
        old_task = {"id": 1, "deal_id": "D-102", "reason": "old", "priority": "normal", "status": "open",
                    "created_at": iso(-300)}
        old_return = ret("compliance-checker", "D-107 | FIX | rule 1: old run", -200)
        new_return = ret("compliance-checker", "D-107 | PASS | this run", 5)
        kwargs = dict(pipeline=None, draft=None, compliance=None, actions=[old_action], escalations=[old_esc],
                      call_tasks=[old_task], extra=[old_return, new_return])
        everything = run_example(**kwargs)
        self.assertEqual(column_of(everything, "D-104"), "waiting")  # no run_started: all of it counts
        self.assertEqual(column_of(everything, "D-106"), "escalated")
        self.assertEqual(column_of(everything, "D-102"), "calls")
        for started in (T0, datetime.fromtimestamp(T0), datetime.fromtimestamp(T0, tz=timezone.utc), iso(0),
                        datetime.fromtimestamp(T0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")):
            board = run_example(**kwargs, run_started=started)
            self.assertEqual(column_of(board, "D-104"), "unchecked", repr(started))
            self.assertEqual(column_of(board, "D-106"), "unchecked", repr(started))
            self.assertEqual(column_of(board, "D-102"), "unchecked", repr(started))
            self.assertEqual(said(card_of(board, "D-107")), ["compliance checker: this run"], repr(started))
            self.assertEqual(column_of(board, "D-107"), "checked", repr(started))

    def test_rows_exactly_at_run_started_count(self):
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[action(1, "D-104", 0)], run_started=T0)
        self.assertEqual(column_of(board, "D-104"), "waiting")

    def test_unparseable_run_started_means_all(self):
        board = run_example(actions=[action(1, "D-104", -500)], run_started="whenever")
        self.assertEqual(column_of(board, "D-104"), "waiting")

    def test_change_proposed_approved_and_applied(self):
        pipeline = ("NEEDS ACTION\n- D-105 | Client 105 | submitted | rule 7: note says the lender emailed an approval"
                    " | urgency normal | change: stage -> conditional-approval\n")
        change = action(1, "D-105", 40, status="pending", kind="change", channel="crm", field="stage",
                        old_value="submitted", new_value="conditional-approval", checked_by="")
        board = run_example(pipeline=pipeline, draft=None, compliance=None, actions=[change])
        self.assertEqual(column_of(board, "D-105"), "waiting")
        self.assertEqual(said(card_of(board, "D-105"))[-1], "Operations Manager: change proposed: stage -> conditional-approval")
        applied = {**change, "status": "applied", "decided_by": "Demo Approver", "decided_at": iso(50), "applied_at": iso(60)}
        board = run_example(pipeline=pipeline, draft=None, compliance=None, actions=[applied])
        self.assertEqual(column_of(board, "D-105"), "sent")
        self.assertEqual(said(card_of(board, "D-105"))[-2:], ["you: approved", "server: change applied"])
        # a change needs no compliance check, so no compliance decision is invented from its empty checked_by
        self.assertNotIn("compliance checker", [d["bot"] for d in card_of(board, "D-105")["decisions"]])

    def test_queued_message_without_a_compliance_return_shows_who_checked_it(self):
        row = action(1, "D-104", 40, checked_by="compliance-checker", check_note="rules 1-11 met; 84 words")
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[row])
        self.assertEqual(said(card_of(board, "D-104")),
                         ["compliance checker: rules 1-11 met; 84 words", "Operations Manager: queued for approval"])
        self.assertEqual(card_of(board, "D-104")["decisions"][0]["verdict"], "PASS")
        # ...but a compliance return that is there is not repeated
        again = run_example(actions=[row])
        self.assertEqual([d["bot"] for d in card_of(again, "D-104")["decisions"]].count("compliance checker"), 1)

    def test_approved_but_not_yet_sent_stays_out_of_waiting_and_sent(self):
        row = action(1, "D-104", 40, status="approved", decided_at=iso(50))
        board = run_example(actions=[row])
        self.assertEqual(column_of(board, "D-104"), "checked")
        self.assertEqual(said(card_of(board, "D-104"))[-1], "you: approved")

    def test_an_approved_change_that_is_not_applied_yet_is_checked_not_needs(self):
        pipeline = ("NEEDS ACTION\n- D-105 | Client 105 | submitted | rule 7: note says the lender emailed an approval"
                    " | urgency normal | change: stage -> conditional-approval\n")
        change = action(1, "D-105", 40, status="approved", kind="change", channel="crm", field="stage",
                        old_value="submitted", new_value="conditional-approval", checked_by="", decided_at=iso(50))
        board = run_example(pipeline=pipeline, draft=None, compliance=None, actions=[change])
        self.assertEqual(column_of(board, "D-105"), "checked")
        self.assertEqual(said(card_of(board, "D-105"))[-1], "you: approved")

    def test_an_approved_message_is_checked_even_if_the_last_verdict_was_a_fix(self):
        row = action(1, "D-104", 40, status="approved", decided_at=iso(50))
        fixed = [ret("compliance-checker", "D-104 | FIX | rule 2: too long", 25),
                 ret("compliance-checker", "D-104 | FIX | rule 3: still wrong", 35)]
        board = run_example(compliance=None, extra=fixed, actions=[row])
        self.assertEqual(column_of(board, "D-104"), "checked")

    def test_column_precedence(self):
        """escalated > sent > waiting > calls > rejected (none) > approved (checked) > checked/drafted > needs > none."""
        def task(deal):
            return {"id": 1, "deal_id": deal, "reason": "call", "priority": "normal", "status": "open", "created_at": iso(60)}
        esc = {"id": 1, "deal_id": "D-101", "reason": "stuck", "status": "open", "created_at": iso(45)}
        actions = [
            action(1, "D-101", 40, status="sent", decided_at=iso(41), sent_at=iso(42)),                  # + open escalation
            action(2, "D-102", 40, status="sent", decided_at=iso(41), sent_at=iso(42)),                  # sent beats waiting
            action(3, "D-102", 43),                                                                      #   and a pending one
            action(4, "D-103", 40),                                                                      # waiting beats calls
            action(5, "D-104", 40, status="rejected", decided_at=iso(41), decision_note="call me"),      # calls beats none
            action(6, "D-105", 40, status="rejected", decided_at=iso(41)),                               # none beats checked
            action(7, "D-106", 40, status="approved", decided_at=iso(41)),                               # approved is checked
        ]
        pipeline = "NEEDS ACTION\n" + "".join(
            f"- D-{n} | Client {n} | lead | rule 4: x | urgency normal | message: y\n" for n in (101, 102, 103, 104, 105, 106, 107))
        compliance = "\n".join(f"D-{n} | FIX | rule 2: too long" for n in (105, 106, 107))
        board = run_example(pipeline=pipeline, draft=None, compliance=compliance, actions=actions, escalations=[esc],
                            call_tasks=[task("D-102"), task("D-103"), task("D-104")])
        self.assertEqual([column_of(board, f"D-{n}") for n in (101, 102, 103, 104, 105, 106, 107, 108)],
                         ["escalated", "sent", "waiting", "calls", "none", "checked", "drafted", "unchecked"])

    def test_a_pending_message_with_a_call_task_shows_in_waiting(self):
        task = {"id": 1, "deal_id": "D-104", "reason": "call", "priority": "normal", "status": "open", "created_at": iso(60)}
        board = run_example(actions=[action(1, "D-104", 40)], call_tasks=[task])
        self.assertEqual(column_of(board, "D-104"), "waiting")
        self.assertEqual(said(card_of(board, "D-104"))[-1], "Operations Manager: call task saved")  # the task is still listed

    def test_times_compare_in_whole_seconds_and_a_return_goes_first_in_the_same_second(self):
        # the report arrives at 30.9 s; the row was stamped 30 s (the database drops the fraction): same second
        late_return = ret("compliance-checker", PASS_104, 30.9)
        row = action(1, "D-104", 30)
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[row], extra=[late_return])
        self.assertEqual([d["bot"] for d in card_of(board, "D-104")["decisions"]], ["compliance checker", "Operations Manager"])
        # the return keeps its place even when the row's own decisions were generated around it
        approved = action(1, "D-104", 30, status="approved", decided_at=iso(31), checked_by="")
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[approved],
                            extra=[ret("compliance-checker", PASS_104, 30.4)])
        self.assertEqual(said(card_of(board, "D-104")),
                         ["compliance checker: friendly, no promises", "Operations Manager: queued for approval", "you: approved"])
        # a later second is still later
        early_row = action(1, "D-104", 29, checked_by="")
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[early_row],
                            extra=[ret("compliance-checker", PASS_104, 30.1)])
        self.assertEqual([d["bot"] for d in card_of(board, "D-104")["decisions"]], ["Operations Manager", "compliance checker"])

    def test_run_started_is_compared_in_whole_seconds_too(self):
        row = action(1, "D-104", 0)  # stamped at the second the run began
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[row], run_started=T0 + 0.6,
                            extra=[ret("compliance-checker", PASS_104, 0.2)])
        self.assertEqual([d["bot"] for d in card_of(board, "D-104")["decisions"]], ["compliance checker", "Operations Manager"])
        board = run_example(pipeline=None, draft=None, compliance=None, actions=[row], run_started=T0 + 1.0)
        self.assertEqual(column_of(board, "D-104"), "unchecked")

    def test_decisions_are_chronological_whatever_the_input_order(self):
        row = action(1, "D-104", 40, status="sent", decided_at=iso(50), sent_at=iso(60))
        timeline = [ret("compliance-checker", PASS_104, 30), ret("followup-writer", DRAFT_104, 20),
                    ret("pipeline-checker", PIPELINE, 10)]
        board = deal_board.build(DEALS, [row], [], [], timeline)
        self.assertEqual([d["bot"] for d in card_of(board, "D-104")["decisions"]],
                         ["pipeline checker", "follow-up writer", "compliance checker", "Operations Manager", "you", "server"])

    def test_pipeline_checker_real_format(self):
        text = (
            "NEEDS ACTION\n"
            "- D-101 | Client 101 | docs-outstanding | rule 1: documents outstanding, last contact 2026-12-08, 6 days before"
            " 2026-12-14 | urgency normal | message: chase the outstanding payslips\n"
            "- D-102 | Client 102 | conditional-approval | rule 2: approval expires 2026-12-17 | urgency high"
            " | message: chase the valuation report\n"
            "- D-102 | Client 102 | conditional-approval | rule 2 (expires within 3 days): 3 days from 2026-12-14"
            " | urgency high | call: confirm the client has seen the approval\n"
            "- D-105 | Client 105 | submitted | rule 7: note says \"lender emailed an approval\" | urgency normal"
            " | change: stage -> conditional-approval\n"
            "\n"
            "NO ACTION\n"
            "- D-106 | Docs outstanding, but last contact was only 1 day ago, so rule 1 does not apply.\n"
            "\n"
            "Rule 8 memory check: D-101, D-102 and D-105 all have empty recent_actions.\n"
            "\n"
            "MISSING DATA\n"
            "- D-103 | settlement date\n"
            "- none\n"
            "agentId: ad1c91de408c6501d\n"
            "<usage>subagent_tokens: 8537\n"
            "tool_uses: 8\n"
            "duration_ms: 10179</usage>"
        )
        board = deal_board.build(DEALS, [], [], [], [ret("pipeline-checker", text, 10)])
        d101 = card_of(board, "D-101")["decisions"]
        self.assertEqual(len(d101), 1)
        self.assertEqual(d101[0]["rule"], "1")
        self.assertTrue(d101[0]["text"].endswith("-> message: chase the outstanding payslips"))
        d102 = card_of(board, "D-102")["decisions"]
        self.assertEqual([d["rule"] for d in d102], ["2", "2"])
        self.assertIn("rule 2 (expires within 3 days)", d102[1]["text"])
        d106 = card_of(board, "D-106")["decisions"]
        self.assertEqual((d106[0]["section"], d106[0]["rule"]), ("NO ACTION", ""))
        self.assertTrue(d106[0]["text"].startswith("no action: Docs outstanding"))
        d103 = card_of(board, "D-103")["decisions"]
        self.assertEqual((d103[0]["section"], d103[0]["text"]), ("MISSING DATA", "missing data: settlement date"))
        self.assertEqual([column_of(board, d) for d in ("D-101", "D-102", "D-103", "D-105", "D-106", "D-107", "D-108")],
                         ["needs", "needs", "needs", "needs", "none", "unchecked", "unchecked"])

    def test_a_system_gaps_section_changes_nothing_on_the_board(self):
        gap = ("rule 9 | needs: valuation date | why: the CRM stores no valuation date, so rule 9 cannot be applied"
               " | deals: D-102, D-107\n")
        for gaps in ("SYSTEM GAPS\n- " + gap, "SYSTEM GAPS\n- none\n", "SYSTEM GAPS\nnone\n", "SYSTEM GAPS\n"):
            with_gaps = run_example(pipeline=PIPELINE + "\n" + gaps)
            self.assertEqual(with_gaps, run_example(), gaps)
        card = card_of(run_example(pipeline=PIPELINE + "\nSYSTEM GAPS\n- " + gap), "D-102")  # named in the gap line
        self.assertEqual((card["column"], card["decisions"]), ("unchecked", []))

    def test_a_line_under_system_gaps_is_never_a_decision_on_a_deal(self):
        text = PIPELINE + "\nSYSTEM GAPS\n- D-102 | needs: valuation date\n- D-107 | rule 9 | needs: valuation date\n"
        board = run_example(pipeline=text)
        self.assertEqual(said(card_of(board, "D-102")), [])
        self.assertEqual(said(card_of(board, "D-107")), [])
        self.assertEqual(board["counts"]["unchecked"], 6)  # D-104 needs action and D-108 has no action, as before

    def test_a_system_gaps_section_after_a_real_report_leaves_every_decision_alone(self):
        text = ("NEEDS ACTION\n- D-101 | Client 101 | docs-outstanding | rule 1: last contact 6 days ago | urgency normal"
                " | message: chase the payslips\n\nNO ACTION\n- D-106 | Contact was yesterday.\n\n"
                "MISSING DATA\n- D-103 | settlement date\n\n"
                "SYSTEM GAPS\n- rule 9 | needs: valuation date | why: not stored | deals: D-102, D-107\n"
                "agentId: ad1c91de408c6501d\n")
        board = deal_board.build(DEALS, [], [], [], [ret("pipeline-checker", text, 10)])
        self.assertEqual([column_of(board, d) for d in ("D-101", "D-102", "D-103", "D-106", "D-107")],
                         ["needs", "unchecked", "needs", "none", "unchecked"])
        self.assertEqual([len(card_of(board, d)["decisions"]) for d in ("D-101", "D-103", "D-106")], [1, 1, 1])
        self.assertEqual(card_of(board, "D-103")["decisions"][0]["text"], "missing data: settlement date")

    def test_followup_writer_drafts_one_decision_per_block(self):
        text = (
            "DRAFT D-102\nchannel: email\npurpose: service\nrecipient: a@example.com\nsubject: Valuation report needed\n"
            "body:\nHi,\n\nPlease send it.\n\n"
            "DRAFT D-104\nchannel: email\npurpose: service\nrecipient: b@example.com\nsubject:\nbody:\nHello again,\n\nBye\n\n"
            "DRAFT D-107\nchannel: email\n"
        )
        board = deal_board.build(DEALS, [], [], [], [ret("followup-writer", text, 10)])
        self.assertEqual(said(card_of(board, "D-102")), ["follow-up writer: drafted: Valuation report needed"])
        self.assertEqual(said(card_of(board, "D-104")), ["follow-up writer: drafted: Hello again,"])
        self.assertEqual(said(card_of(board, "D-107")), ["follow-up writer: drafted"])
        self.assertEqual([column_of(board, d) for d in ("D-102", "D-104", "D-107")], ["drafted"] * 3)

    def test_compliance_checker_real_format_with_wrapper_lines(self):
        text = ("D-102 | PASS | Rules 1-11 and guardrails met. 77 words.\n"
                "D-101 | FIX | rule 4: says \"guaranteed\"; guardrail banned-phrase: guaranteed\n"
                "agentId: a2ce42312241b9854\n<usage>subagent_tokens: 8152\ntool_uses: 6</usage>")
        board = deal_board.build(DEALS, [], [], [], [ret("compliance-checker", text, 10)])
        self.assertEqual([(d["verdict"], d["text"]) for d in card_of(board, "D-102")["decisions"]],
                         [("PASS", "Rules 1-11 and guardrails met. 77 words.")])
        self.assertEqual(card_of(board, "D-101")["decisions"][0]["text"],
                         "rule 4: says \"guaranteed\"; guardrail banned-phrase: guaranteed")
        self.assertEqual((column_of(board, "D-102"), column_of(board, "D-101")), ("checked", "drafted"))

    def test_the_full_report_is_preferred_over_the_clipped_text(self):
        full = PIPELINE + "\n" + "x" * 400
        item = {**ret("pipeline-checker", PIPELINE[:60], 10), "full": full}
        board = deal_board.build(DEALS, [], [], [], [item])
        self.assertEqual(column_of(board, "D-108"), "none")  # the 60-character excerpt alone would not have reached it
        clipped_only = deal_board.build(DEALS, [], [], [], [ret("pipeline-checker", PIPELINE[:60], 10)])
        self.assertEqual(column_of(clipped_only, "D-108"), "unchecked")

    def test_bot_names_match_however_the_timeline_spells_them(self):
        for who in ("compliance-checker", "Compliance Checker", "compliance_checker"):
            board = deal_board.build(DEALS, [], [], [], [ret(who, PASS_104, 10)])
            self.assertEqual(column_of(board, "D-104"), "checked", who)
        board = deal_board.build(DEALS, [], [], [], [ret("follow-up-writer", DRAFT_104, 10)])
        self.assertEqual(column_of(board, "D-104"), "drafted")

    def test_only_returns_are_parsed_and_unknown_deals_are_dropped(self):
        handoff = {**ret("compliance-checker", PASS_104, 10), "kind": "handoff"}
        self.assertEqual(deal_board.build(DEALS, [], [], [], [handoff])["counts"]["unchecked"], 8)
        stranger = ret("compliance-checker", "D-999 | PASS | ok", 10)
        board = deal_board.build(DEALS, [action(1, "D-999", 5)], [], [], [stranger])
        self.assertEqual(board["counts"]["unchecked"], 8)
        self.assertEqual(sum(board["counts"].values()), 8)

    def test_long_text_is_clipped_and_whitespace_collapsed(self):
        reason = "word   " * 200
        board = deal_board.build(DEALS, [], [], [], [ret("compliance-checker", f"D-104 | FIX | {reason}", 10)])
        text = card_of(board, "D-104")["decisions"][0]["text"]
        self.assertLessEqual(len(text), 300)
        self.assertTrue(text.endswith("..."))
        self.assertNotIn("  ", text)

    def test_card_fields_come_from_the_deal_row(self):
        board = deal_board.build([{"id": "D-101", "client": None, "stage": "lead", "notes": "ignored"}], [], [], [], [])
        card = board["columns"][0]["cards"][0]
        self.assertEqual(card, {"deal": "D-101", "client": "", "stage": "lead", "column": "unchecked", "decisions": []})

    def test_empty_inputs(self):
        board = deal_board.build([], [], [], [], [])
        self.assertEqual([c["key"] for c in board["columns"]], KEYS)
        self.assertEqual(board["counts"], {k: 0 for k in KEYS})
        board = deal_board.build(None, None, None, None, None)
        self.assertEqual(sum(board["counts"].values()), 0)

    def test_build_does_not_change_its_inputs(self):
        import copy
        row = action(1, "D-104", 40)
        timeline = [ret("pipeline-checker", PIPELINE, 10)]
        before = copy.deepcopy((DEALS, [row], timeline))
        deal_board.build(DEALS, [row], [], [], timeline)
        self.assertEqual((DEALS, [row], timeline), before)


if __name__ == "__main__":
    unittest.main()
