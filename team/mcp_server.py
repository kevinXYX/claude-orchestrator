"""MCP server ("loan") that gives the bot team access to the demo loan CRM over stdio.

Run as `python <abs path>/team/mcp_server.py` from any directory. Environment:
  CCO_TEAM_DB     path of the demo SQLite database (default: loan_crm.DEFAULT_DB)
  CCO_TEAM_RUN    run id stamped on queued messages and log events (default "manual")
  CCO_TEAM_RULES  folder with the editable rule files (default: team/workspace/rules)

The tools are thin wrappers over the plain t_* functions below, which hold the logic and are what the tests call.
Every call writes a log event. KeyError/ValueError from the CRM come back as {"error": "<message>"} so the model
can read them instead of seeing a crashed tool. Messages are only ever queued here; a person approves them in
the dashboard, and send_message refuses anything that has not been approved.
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


def t_queue_message(deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note=""):
    def work(conn):
        aid = loan_crm.queue_message(conn, run_id(), deal_id, channel, recipient, subject, body,
                                     drafted_by, checked_by, check_note)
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
        deadline = time.monotonic() + clamp_wait(max_wait_seconds)
        while True:
            status = loan_crm.decision_status(conn, ids)
            pending = [i for i in ids if status[i] == "pending"]
            left = deadline - time.monotonic()
            if not pending or left <= 0:
                break
            time.sleep(min(POLL_SECONDS, left))
        out = {"decided": {i: s for i, s in status.items() if s != "pending"}, "pending": pending}
        if pending:
            out["hint"] = "Call wait_for_decision again for the pending ids."
        return out
    return _call("wait_for_decision", f"ids={action_ids}", work)


def t_send_message(action_id):
    def work(conn):
        path = loan_crm.send_message(conn, action_id)
        return {"sent": True, "outbox_file": path.name}
    return _call("send_message", f"#{action_id}", work)


def t_list_actions(status=""):
    return _call("list_actions", f"status={status or 'any'}",
                 lambda conn: {"actions": loan_crm.list_actions(conn, run_id=run_id(), status=status or "")})


def _available_rules(d):
    if not d.is_dir():
        return []
    return sorted(p.stem for p in d.glob("*.md") if _RULE_NAME.fullmatch(p.stem) and p.is_file())


def t_get_rules(name):
    """Read <rules dir>/<name>.md fresh on every call. Only plain names in that folder are served."""
    def work(conn):
        d = rules_dir()
        if isinstance(name, str) and _RULE_NAME.fullmatch(name):
            try:
                real = (d / f"{name}.md").resolve(strict=True)
                if real.is_file() and real.parent == d.resolve():
                    return {"name": name, "text": real.read_text(encoding="utf-8")}
            except OSError:
                pass
        shown = str(name)[:60]
        raise ValueError(f"unknown rules '{shown}'; available: {', '.join(_available_rules(d)) or 'none'}")
    return _call("get_rules", str(name)[:60], work)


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
                  drafted_by: str, checked_by: str, check_note: str = "") -> dict:
    """Queue a drafted email or sms for a person to approve; nothing is sent. channel is "email" or "sms".
    recipient must be the deal's contact on file and checked_by must name the compliance-checker that passed the draft."""
    return t_queue_message(deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note)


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
def list_actions(status: str = "") -> dict:
    """List this run's queued actions, newest first, optionally only one status (pending, approved, rejected, sent)."""
    return t_list_actions(status)


@mcp.tool()
def get_rules(name: str) -> dict:
    """Read a business rules file by name (for example "sweep-rules" or "message-rules"). Rules change, so read them every time."""
    return t_get_rules(name)


if __name__ == "__main__":
    mcp.run()
