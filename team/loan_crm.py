"""Demo loan-pipeline CRM (SQLite) for the bot team demo.

All data is FICTIONAL: made-up names, example.com emails, 0400 000 1xx mobiles, "Lender A/B/C".
Nothing here contacts anyone: "send" writes a text file to the outbox folder next to the database.

The action lifecycle is the demo's security control:
  pending -> approved | rejected (by a person, via decide) -> sent (only from approved, via send_message).
"""
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_DB = Path.home() / ".claude" / "orchestrator" / "team" / "loan_demo.db"

CHANNELS = ("email", "sms")
MAX_BODY = 2000

SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    id TEXT PRIMARY KEY,
    client TEXT,
    contact_email TEXT,
    contact_mobile TEXT,
    broker TEXT,
    stage TEXT,
    lender TEXT,
    loan_amount INTEGER,
    docs_outstanding TEXT,
    last_contact TEXT,
    approval_expires TEXT,
    settlement_date TEXT,
    notes TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    deal_id TEXT,
    channel TEXT,
    recipient TEXT,
    subject TEXT,
    body TEXT,
    drafted_by TEXT,
    checked_by TEXT,
    check_note TEXT,
    status TEXT,
    decided_by TEXT,
    decided_at TEXT,
    decision_note TEXT,
    created_at TEXT,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS deal_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id TEXT,
    author TEXT,
    text TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    ts TEXT,
    actor TEXT,
    event TEXT,
    detail TEXT
);
"""

_TABLES = ("deals", "actions", "deal_notes", "log")


def db_path():
    env = os.environ.get("CCO_TEAM_DB", "")
    return Path(env) if env else DEFAULT_DB


def outbox_dir(db):
    return Path(db).parent / "outbox"


def _now():
    return datetime.now().isoformat(timespec="seconds")


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def connect(path=None):
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    init_db(conn)
    return conn


def _db_file(conn):
    """Path of the main database file behind conn, or None for an in-memory database."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def _outbox_for(conn):
    f = _db_file(conn)
    return outbox_dir(f) if f else None


def _log(conn, run_id, actor, event, detail=""):
    conn.execute(
        "INSERT INTO log (run_id, ts, actor, event, detail) VALUES (?, ?, ?, ?, ?)",
        (run_id or "", _now(), actor or "", event, detail or ""),
    )


def log_event(conn, run_id, actor, event, detail=""):
    _log(conn, run_id, actor, event, detail)
    conn.commit()


def get_log(conn, run_id):
    rows = conn.execute("SELECT * FROM log WHERE run_id = ? ORDER BY id", (run_id or "",)).fetchall()
    return [dict(r) for r in rows]


# --- demo data ---------------------------------------------------------------

# (id, client, email, stage, lender, amount, docs, last_contact offset, approval_expires offset,
#  settlement_date offset, notes). Offsets are days from today; None = NULL.
_DEALS = [
    ("D-101", "Alex Rivers", "alex.rivers@example.com", "docs-outstanding", "Lender A", 620000,
     "2 recent payslips, 3 months bank statements", -6, None, None,
     "Waiting on payslips and bank statements."),
    ("D-102", "Priya Nandakumar", "priya.nandakumar@example.com", "conditional-approval", "Lender B", 845000,
     "valuation report", -2, 3, None,
     "Conditional approval issued; valuation report still needed."),
    ("D-103", "Tom and Mia Okafor", "okafor.family@example.com", "settlement-booked", "Lender A", 710000,
     "", -1, None, 5,
     "Settlement is booked."),
    ("D-104", "Jordan Blake", "jordan.blake@example.com", "lead", "", 0,
     "", -9, None, None,
     "Enquiry received; no application started."),
    ("D-105", "Grace Liu", "grace.liu@example.com", "submitted", "Lender C", 530000,
     "", -2, None, None,
     "Application with the lender for assessment."),
    ("D-106", "Sam Whitfield", "sam.whitfield@example.com", "docs-outstanding", "Lender B", 455000,
     "photo ID", -1, None, None,
     "Photo ID still to be supplied."),
    ("D-107", "Noah Fernandes", "noah.fernandes@example.com", "unconditional-approval", "Lender C", 980000,
     "", -4, None, None,
     "Unconditional approval received; settlement date not yet booked."),
    ("D-108", "Ella Martin", "ella.martin@example.com", "settled", "Lender A", 390000,
     "", -10, None, -10,
     "Settled."),
]


def seed(conn, today: date):
    """Wipe all four tables, insert the 8 fictional demo deals, then delete the outbox *.txt files. Returns 8."""
    def iso(offset):
        return None if offset is None else (today + timedelta(days=offset)).isoformat()

    try:
        for t in _TABLES:
            conn.execute(f"DELETE FROM {t}")
        # restart AUTOINCREMENT ids so a fresh demo starts at action #1 again
        conn.execute("DELETE FROM sqlite_sequence WHERE name IN (?, ?, ?)", ("actions", "deal_notes", "log"))
        for (did, client, email, stage, lender, amount, docs, lc, exp, settle, notes) in _DEALS:
            conn.execute(
                "INSERT INTO deals (id, client, contact_email, contact_mobile, broker, stage, lender, loan_amount, "
                "docs_outstanding, last_contact, approval_expires, settlement_date, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (did, client, email, "0400 000 1" + did[-2:], "Demo Broker", stage, lender, amount,
                 docs, iso(lc), iso(exp), iso(settle), notes),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    # only after the database wipe is committed: a failed reseed must not lose the outbox files
    ob = _outbox_for(conn)
    if ob is not None and ob.is_dir():
        for f in ob.glob("*.txt"):
            f.unlink()
    return len(_DEALS)


# --- deals and notes ---------------------------------------------------------

def list_deals(conn, stage=""):
    if stage:
        rows = conn.execute("SELECT * FROM deals WHERE stage = ? ORDER BY id", (stage,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM deals ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def _deal_row(conn, deal_id):
    row = conn.execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown deal {deal_id}")
    return row


def get_deal(conn, deal_id):
    deal = dict(_deal_row(conn, deal_id))
    notes = conn.execute("SELECT * FROM deal_notes WHERE deal_id = ? ORDER BY id", (deal_id,)).fetchall()
    deal["notes_log"] = [dict(n) for n in notes]
    return deal


def add_note(conn, deal_id, author, text):
    _deal_row(conn, deal_id)
    text = (text or "").strip()
    if not text:
        raise ValueError("note text is empty")
    cur = conn.execute(
        "INSERT INTO deal_notes (deal_id, author, text, created_at) VALUES (?, ?, ?, ?)",
        (deal_id, author or "", text, _now()),
    )
    _log(conn, "", author, "note", f"{deal_id}: {text[:120]}")
    conn.commit()
    return cur.lastrowid


# --- action lifecycle --------------------------------------------------------

def _norm(s):
    return (s or "").strip().casefold()


def queue_message(conn, run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note=""):
    """Queue a draft as PENDING. Only to the deal's contact on file, and only after the compliance check."""
    deal = _deal_row(conn, deal_id)
    if channel not in CHANNELS:
        raise ValueError(f"channel must be 'email' or 'sms', not {channel!r}")
    on_file = deal["contact_email"] if channel == "email" else deal["contact_mobile"]
    if not _norm(recipient) or _norm(recipient) != _norm(on_file):
        raise ValueError(f"recipient is not the contact on file for {deal_id}")
    body = body or ""
    if not body.strip():
        raise ValueError("body is empty")
    if len(body) > MAX_BODY:
        raise ValueError(f"body is too long ({len(body)} characters, maximum {MAX_BODY})")
    if not (checked_by or "").strip():
        raise ValueError("a draft must pass the compliance check before it is queued")
    cur = conn.execute(
        "INSERT INTO actions (run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, "
        "check_note, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
        (run_id or "", deal_id, channel, on_file, subject or "", body, drafted_by or "",
         checked_by.strip(), check_note or "", _now()),
    )
    aid = cur.lastrowid
    _log(conn, run_id, drafted_by, "queued", f"#{aid} {deal_id} {channel} to {on_file}: {subject or ''}")
    conn.commit()
    return aid


def _action_row(conn, action_id):
    row = conn.execute("SELECT * FROM actions WHERE id = ?", (action_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown action {action_id}")
    return row


def decide(conn, action_id, decision, decided_by, note=""):
    """A person approves or rejects a pending action. Only pending actions can be decided."""
    row = _action_row(conn, action_id)
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")
    new_status = "approved" if decision == "approve" else "rejected"
    if row["status"] != "pending":
        raise ValueError(f"action {action_id} is already {row['status']}")
    cur = conn.execute(
        "UPDATE actions SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? "
        "WHERE id = ? AND status = 'pending'",
        (new_status, decided_by or "", _now(), note or "", action_id),
    )
    if cur.rowcount != 1:  # someone decided it between the read and the update
        conn.rollback()
        current = _action_row(conn, action_id)["status"]
        raise ValueError(f"action {action_id} is already {current}")
    _log(conn, row["run_id"], decided_by, "decided",
         f"{new_status} #{action_id} {row['deal_id']}" + (f": {note}" if note else ""))
    conn.commit()


def decision_status(conn, ids):
    """{id: status} for each id; ids that do not exist map to "unknown"."""
    out = {}
    for i in ids:
        row = conn.execute("SELECT status FROM actions WHERE id = ?", (i,)).fetchone()
        out[i] = row["status"] if row else "unknown"
    return out


def _header(value):
    return " ".join(str(value or "").split())


def send_message(conn, action_id):
    """Write the approved message to the outbox folder and mark it sent. Refuses anything not approved by a person."""
    row = _action_row(conn, action_id)
    if row["status"] != "approved":
        raise ValueError(f"action {action_id} has not been approved by a person (status: {row['status']})")
    ob = _outbox_for(conn)
    if ob is None:
        raise ValueError("this database has no file, so there is no outbox folder to write to")
    sent_at = _now()
    # claim the action first so two callers cannot both send it; committed only after the file is written
    cur = conn.execute(
        "UPDATE actions SET status = 'sent', sent_at = ? WHERE id = ? AND status = 'approved'",
        (sent_at, action_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        current = _action_row(conn, action_id)["status"]
        raise ValueError(f"action {action_id} has not been approved by a person (status: {current})")
    path = ob / f"{row['id']}-{row['deal_id']}.txt"  # the stored id, not whatever spelling the caller passed
    text = (
        f"To: {_header(row['recipient'])}\n"
        f"Channel: {_header(row['channel'])}\n"
        f"Subject: {_header(row['subject'])}\n"
        f"Approved by: {_header(row['decided_by'])}\n"
        f"Approved at: {_header(row['decided_at'])}\n"
        f"\n{row['body']}\n"
    )
    try:
        ob.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        _log(conn, row["run_id"], "outbox", "sent", f"#{row['id']} {row['deal_id']} -> {path.name}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return path


def list_actions(conn, run_id="", status=""):
    sql, args = "SELECT * FROM actions", []
    where = []
    if run_id:
        where.append("run_id = ?")
        args.append(run_id)
    if status:
        where.append("status = ?")
        args.append(status)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]
