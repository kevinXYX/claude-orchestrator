"""MCP server ("loan") that gives the bot team access to the demo loan CRM over stdio.

Run as `python <abs path>/team/mcp_server.py` from any directory. Environment:
  CCO_TEAM_DB     path of the demo SQLite database (default: loan_crm.DEFAULT_DB)
  CCO_TEAM_RUN    run id stamped on queued messages and log events (default "manual")
  CCO_TEAM_RULES  folder with the editable rule files (default: team/workspace/rules)

The tools are thin wrappers over the plain t_* functions below, which hold the logic and are what the tests call.
Every call writes a log event. KeyError/ValueError from the CRM come back as {"error": "<message>"} so the model
can read them instead of seeing a crashed tool. Messages are only ever queued here; a person approves them in
the dashboard, and send_message refuses anything that has not been approved. CRM changes work the same way
(propose_change, a person approves, apply_change). queue_message reads <rules dir>/guardrails.json on every call and
refuses to queue if a rule is broken or the file is invalid (fail closed). The tool names are team/tool_names.py TOOLS.
list_actions shows this run's actions unless all_runs is true.
A dev request (raise_dev_request) is a third kind of action for a person to approve; the dashboard then makes the Jira
ticket. The Head never sends, applies or waits on one, so wait_for_decision skips them and list_actions leaves them out
unless asked for kind "dev-request".
"""
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import anyio.to_thread
from mcp.server.fastmcp import FastMCP

REPO = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from team import loan_crm  # noqa: E402

DEFAULT_RULES_DIR = REPO / "team" / "workspace" / "rules"
POLL_SECONDS = 2
DEFAULT_WAIT = 40
MAX_WAIT = 45
BUSY_MESSAGE = "database busy, try again"
_RULE_NAME = re.compile(r"[a-z0-9-]+")


def run_id():
    return os.environ.get("CCO_TEAM_RUN") or "manual"


def rules_dir():
    env = os.environ.get("CCO_TEAM_RULES", "")
    return Path(env) if env else DEFAULT_RULES_DIR


def clamp_wait(value):
    """Seconds to wait for a decision: whole number clamped to 0..45 (40 if it is not a number)."""
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        n = DEFAULT_WAIT
    return max(0, min(MAX_WAIT, n))


def _call(tool, detail, fn):
    """Open a connection, run fn(conn), turn KeyError/ValueError (and a busy database) into {"error": msg}, log the call."""
    try:
        conn = loan_crm.connect()
    except sqlite3.OperationalError:
        return {"error": BUSY_MESSAGE}
    try:
        error = None
        try:
            result = fn(conn)
        except (KeyError, ValueError) as e:
            error = str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
            result = {"error": error}
        except sqlite3.OperationalError:
            conn.rollback()
            error = BUSY_MESSAGE
            result = {"error": error}
        note = detail if error is None else f"{detail} -> error: {error}"
        try:
            loan_crm.log_event(conn, run_id(), "mcp", tool, note[:300])
        except sqlite3.OperationalError:
            pass  # the log is best effort: if the database is busy the work may already be done, so still report it
        return result
    finally:
        conn.close()


def t_list_deals(stage=""):
    return _call("list_deals", f"stage={stage or 'all'}",
                 lambda conn: {"deals": loan_crm.list_deals(conn, stage or "")})


def t_get_deal(deal_id):
    return _call("get_deal", str(deal_id), lambda conn: loan_crm.get_deal(conn, deal_id))


def t_add_note(deal_id, text, author):
    return _call("add_note", str(deal_id),
                 lambda conn: {"note_id": loan_crm.add_note(conn, deal_id, author, text)})


def t_queue_message(deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note="",
                    purpose="service"):
    def work(conn):
        # read on every call so an edit takes effect at once; a broken file raises ValueError, so nothing is queued
        guardrails = loan_crm.load_guardrails(rules_dir())
        aid = loan_crm.queue_message(conn, run_id(), deal_id, channel, recipient, subject, body,
                                     drafted_by, checked_by, check_note, purpose=purpose, guardrails=guardrails)
        return {"action_id": aid, "status": "pending", "message": "Queued for a person to approve in the dashboard."}
    return _call("queue_message", f"{deal_id} {channel}: {subject}", work)


def _ids(action_ids):
    if isinstance(action_ids, (str, bytes)) or not hasattr(action_ids, "__iter__"):
        raise ValueError("action_ids must be a list of action ids")
    try:
        return list(dict.fromkeys(int(i) for i in action_ids))
    except (TypeError, ValueError):
        raise ValueError("action_ids must be a list of whole numbers") from None


def t_wait_for_decision(action_ids, max_wait_seconds=DEFAULT_WAIT):
    def work(conn):
        ids = _ids(action_ids)
        # a dev request is for the dashboard and a person, not for the Head: never wait on it
        dev = loan_crm.dev_request_ids(conn, ids)
        ignored = [i for i in ids if i in dev]
        ids = [i for i in ids if i not in dev]
        deadline = time.monotonic() + clamp_wait(max_wait_seconds)
        while True:
            status = loan_crm.decision_status(conn, ids)
            pending = [i for i in ids if status[i] == "pending"]
            left = deadline - time.monotonic()
            if not pending or left <= 0:
                break
            time.sleep(min(POLL_SECONDS, left))
        out = {"decided": {i: s for i, s in status.items() if s != "pending"}, "pending": pending}
        if ignored:
            out["ignored"] = ignored
            out["note"] = "Dev requests are not waited on: the dashboard makes the ticket once a person approves."
        if pending:
            out["hint"] = "Call wait_for_decision again for the pending ids."
        return out
    return _call("wait_for_decision", f"ids={action_ids}", work)


def t_send_message(action_id):
    def work(conn):
        path = loan_crm.send_message(conn, action_id)
        return {"sent": True, "outbox_file": path.name}
    return _call("send_message", f"#{action_id}", work)


def t_list_actions(status="", kind="", all_runs=False):
    """This run's actions, newest first (the default). all_runs=True lists every run's, for the carry-over step.

    Dev requests are left out unless kind is "dev-request": the carry-over must never try to send one."""
    run = "" if all_runs else run_id()

    def work(conn):
        actions = loan_crm.list_actions(conn, run_id=run, status=status or "", kind=kind or "")
        if not kind:
            actions = [a for a in actions if a["kind"] != loan_crm.DEV_REQUEST]
        return {"actions": actions}
    return _call("list_actions", f"status={status or 'any'} kind={kind or 'any'}" + (" all runs" if all_runs else ""), work)


# the guardrails are rule "guardrails" and live in guardrails.json; every other rule is <name>.md
GUARDRAILS_RULE = "guardrails"


def _rule_file(name):
    return loan_crm.GUARDRAILS_FILE if name == GUARDRAILS_RULE else f"{name}.md"


def _available_rules(d):
    if not d.is_dir():
        return []
    names = {p.stem for p in d.glob("*.md") if _RULE_NAME.fullmatch(p.stem) and p.is_file()}
    if (d / loan_crm.GUARDRAILS_FILE).is_file():
        names.add(GUARDRAILS_RULE)
    return sorted(names)


def t_get_rules(name):
    """Read a rule file fresh on every call: <rules dir>/<name>.md, or guardrails.json for "guardrails".

    Only plain names in that folder are served."""
    def work(conn):
        d = rules_dir()
        if isinstance(name, str) and _RULE_NAME.fullmatch(name):
            try:
                real = (d / _rule_file(name)).resolve(strict=True)
                if real.is_file() and real.parent == d.resolve():
                    return {"name": name, "text": real.read_text(encoding="utf-8-sig" if name == GUARDRAILS_RULE else "utf-8")}
            except OSError:
                pass
        shown = str(name)[:60]
        raise ValueError(f"unknown rules '{shown}'; available: {', '.join(_available_rules(d)) or 'none'}")
    return _call("get_rules", str(name)[:60], work)


def t_escalate(deal_id, kind, reason, raised_by):
    def work(conn):
        eid = loan_crm.escalate(conn, run_id(), deal_id, raised_by, kind, reason)
        return {"escalation_id": eid, "status": "open",
                "message": "A person will see this in the dashboard. You cannot resolve it yourself."}
    return _call("escalate", f"{deal_id or 'run'} {kind}", work)


def t_propose_change(deal_id, field, new_value, reason, proposed_by):
    def work(conn):
        aid = loan_crm.propose_change(conn, run_id(), deal_id, field, new_value, reason, proposed_by)
        return {"action_id": aid, "status": "pending",
                "message": "Proposed. A person must approve it in the dashboard; then call apply_change."}
    return _call("propose_change", f"{deal_id} {field}={new_value}", work)


def t_apply_change(action_id):
    def work(conn):
        return {"applied": True, **loan_crm.apply_change(conn, action_id)}
    return _call("apply_change", f"#{action_id}", work)


def t_pipeline_summary():
    return _call("pipeline_summary", "all", lambda conn: loan_crm.pipeline_summary(conn))


def t_save_briefing(title, body):
    def work(conn):
        bid = loan_crm.save_briefing(conn, run_id(), title, body)
        return {"briefing_id": bid, "message": "Saved. It shows in the dashboard."}
    return _call("save_briefing", str(title)[:60], work)


def t_save_call_task(deal_id, reason, talking_points, priority="normal"):
    def work(conn):
        tid = loan_crm.save_call_task(conn, run_id(), deal_id, reason, talking_points, priority)
        return {"task_id": tid, "status": "open"}
    return _call("save_call_task", f"{deal_id} {priority}", work)


def t_raise_dev_request(title, problem, suggested_change, acceptance, rule="", deal_ids=""):
    def work(conn):
        row = loan_crm.raise_dev_request(conn, run_id(), title, problem, suggested_change, acceptance,
                                         rule=rule, deal_ids=deal_ids)
        return {"action_id": row["id"], "status": "pending",
                "message": "Raised. A person approves it in the dashboard, which then creates the Jira ticket for "
                           "the dev team. You do not send, apply or wait for it."}
    # the log gets the rule and deal ids, not the free text: a refused title may be the very thing that was refused
    return _call("raise_dev_request", f"rule={str(rule or '-')[:40]} deals={str(deal_ids or '-')[:60]}", work)


# --- MCP tools -----------------------------------------------------------------

mcp = FastMCP("loan")


@mcp.tool()
def list_deals(stage: str = "") -> dict:
    """List the demo loan deals, optionally only one stage (for example "docs-outstanding"). Returns {"deals": [...]}."""
    return t_list_deals(stage)


@mcp.tool()
def get_deal(deal_id: str) -> dict:
    """Get one deal by id (for example "D-101") with its contact details and notes_log. Unknown id gives {"error": ...}."""
    return t_get_deal(deal_id)


@mcp.tool()
def add_note(deal_id: str, text: str, author: str) -> dict:
    """Add a short note to a deal's notes log. author is your own role name, for example "head-of-staff"."""
    return t_add_note(deal_id, text, author)


@mcp.tool()
def queue_message(deal_id: str, channel: str, recipient: str, subject: str, body: str,
                  drafted_by: str, checked_by: str, check_note: str = "", purpose: str = "service") -> dict:
    """Queue a drafted email or sms for a person to approve; nothing is sent. channel is "email" or "sms";
    purpose is "service" (default) or "marketing". recipient must be the deal's contact on file and checked_by must
    name the compliance-checker that passed the draft. Refused if it breaks a guardrail (the error names each rule)."""
    return t_queue_message(deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note, purpose)


@mcp.tool()
async def wait_for_decision(action_ids: list[int], max_wait_seconds: int = 40) -> dict:
    """Wait up to max_wait_seconds (0 to 45) for a person to approve or reject the queued action ids.
    Returns the decided ids with their status and the ids still pending; if any are pending, call it again."""
    # the wait can take 45 s: run it in a worker thread so the server's event loop stays free
    return await anyio.to_thread.run_sync(t_wait_for_decision, action_ids, max_wait_seconds)


@mcp.tool()
def send_message(action_id: int) -> dict:
    """Send one action to the outbox folder. Only works after a person approved it; anything else returns {"error": ...}."""
    return t_send_message(action_id)


@mcp.tool()
def list_actions(status: str = "", kind: str = "", all_runs: bool = False) -> dict:
    """List queued actions (messages and CRM changes), newest first. This run's only, unless all_runs is true.
    Optionally filter by status (pending, approved, rejected, sent, applied) and kind ("message" or "change")."""
    return t_list_actions(status, kind, all_runs)


@mcp.tool()
def get_rules(name: str) -> dict:
    """Read a business rules file by name (for example "sweep-rules", "message-rules" or "guardrails"). Rules change, so read them every time."""
    return t_get_rules(name)


@mcp.tool()
def escalate(deal_id: str, kind: str, reason: str, raised_by: str) -> dict:
    """Hand something to a person. deal_id is "" for the whole run. kind: failed-check, guardrail, tool-error,
    needs-judgement or other. reason is plain text, 500 characters at most. Only a person can resolve it."""
    return t_escalate(deal_id, kind, reason, raised_by)


@mcp.tool()
def propose_change(deal_id: str, field: str, new_value: str, reason: str, proposed_by: str) -> dict:
    """Propose a CRM change for a person to approve; nothing changes yet. field: stage, settlement_date (YYYY-MM-DD)
    or docs_outstanding. After approval, call apply_change with the action id."""
    return t_propose_change(deal_id, field, new_value, reason, proposed_by)


@mcp.tool()
def apply_change(action_id: int) -> dict:
    """Apply a CRM change a person has approved. Refused if it is not approved or the field changed since the proposal."""
    return t_apply_change(action_id)


@mcp.tool()
def pipeline_summary() -> dict:
    """Counts and loan totals by stage, settlements and approval expiries in the next 7 days, last-24-hour activity, open escalations and call tasks."""
    return t_pipeline_summary()


@mcp.tool()
def save_briefing(title: str, body: str) -> dict:
    """Save the founder's daily briefing (title up to 120 characters, body up to 6000). It shows in the dashboard."""
    return t_save_briefing(title, body)


@mcp.tool()
def save_call_task(deal_id: str, reason: str, talking_points: str, priority: str = "normal") -> dict:
    """Add a deal to the call list with a reason and talking points. priority is "high" or "normal". One open task per deal."""
    return t_save_call_task(deal_id, reason, talking_points, priority)


@mcp.tool()
def raise_dev_request(title: str, problem: str, suggested_change: str, acceptance: str,
                      rule: str = "", deal_ids: str = "") -> dict:
    """Use when a rule needs data or a feature the CRM doesn't have. A person approves it, then the dashboard
    creates a Jira ticket for the dev team. Name deals by id only, never client names or contact details;
    one request per gap. acceptance says how to test the change; rule and deal_ids ("D-101, D-104") are optional."""
    return t_raise_dev_request(title, problem, suggested_change, acceptance, rule, deal_ids)


if __name__ == "__main__":
    mcp.run()
