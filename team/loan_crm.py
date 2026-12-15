"""Demo loan-pipeline CRM (SQLite) for the bot team demo.

All data is FICTIONAL: made-up names, example.com emails, 0400 000 1xx mobiles, "Lender A/B/C".
Nothing here contacts anyone: "send" writes a text file to the outbox folder next to the database.

The action lifecycle is the demo's security control. An action is a message or a CRM change:
  pending -> approved | rejected (by a person, via decide)
  approved -> sent (a message, via send_message) or applied (a change, via apply_change).
Messages must also pass the guardrails (guardrails.json) before they can be queued at all.
A third kind, the dev request (raise_dev_request), asks the dev team for something the CRM cannot do. A person
approves it like the others, but no bot sends it: the dashboard creates the Jira ticket and records it with
mark_ticket (approved -> sent) or mark_ticket_error (stays approved, so it can be retried).
"""
import copy
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_DB = Path.home() / ".claude" / "orchestrator" / "team" / "loan_demo.db"

CHANNELS = ("email", "sms")
PURPOSES = ("service", "marketing")
MAX_BODY = 2000

STAGES = ("lead", "application", "docs-outstanding", "submitted", "conditional-approval",
          "unconditional-approval", "settlement-booked", "settled")
CHANGE_FIELDS = ("stage", "settlement_date", "docs_outstanding")
ESCALATION_KINDS = ("failed-check", "guardrail", "tool-error", "needs-judgement", "other")
PRIORITIES = ("high", "normal")
MAX_DOCS = 200
MAX_ESCALATION_REASON = 500
MAX_BRIEFING_TITLE = 120
MAX_BRIEFING_BODY = 6000

DEV_REQUEST = "dev-request"  # the action kind (the others are 'message' and 'change')
MIN_DEV_TITLE = 8
MAX_DEV_TITLE = 120
MAX_DEV_TEXT = 1000  # problem, suggested change, acceptance
MAX_DEV_RULE = 40
MAX_DEV_DEALS = 10
MAX_DEV_PER_RUN = 3
MAX_TICKET_ERROR = 300
DEV_PRIVACY = "dev tickets leave this PC: name deals by id (like D-101), never client names or contact details"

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
    sent_at TEXT,
    kind TEXT NOT NULL DEFAULT 'message',
    purpose TEXT DEFAULT 'service',
    field TEXT,
    old_value TEXT,
    new_value TEXT,
    applied_at TEXT,
    ticket_key TEXT,
    ticket_url TEXT,
    ticket_error TEXT,
    ticket_at TEXT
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
CREATE TABLE IF NOT EXISTS escalations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    deal_id TEXT,
    raised_by TEXT,
    kind TEXT,
    reason TEXT,
    status TEXT,
    created_at TEXT,
    resolved_by TEXT,
    resolved_at TEXT,
    resolution_note TEXT
);
CREATE TABLE IF NOT EXISTS briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    title TEXT,
    body TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS call_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    deal_id TEXT,
    reason TEXT,
    talking_points TEXT,
    priority TEXT,
    status TEXT,
    created_at TEXT,
    done_by TEXT,
    done_at TEXT
);
"""

# columns added to `actions` after the first (13 Dec) schema; init_db adds any that an existing database lacks
_ACTION_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'message'"),
    ("purpose", "TEXT DEFAULT 'service'"),
    ("field", "TEXT"),
    ("old_value", "TEXT"),
    ("new_value", "TEXT"),
    ("applied_at", "TEXT"),
    ("ticket_key", "TEXT"),
    ("ticket_url", "TEXT"),
    ("ticket_error", "TEXT"),
    ("ticket_at", "TEXT"),
)

_TABLES = ("deals", "actions", "deal_notes", "log", "escalations", "briefings", "call_tasks")
_SEQUENCE_TABLES = ("actions", "deal_notes", "log", "escalations", "briefings", "call_tasks")


def db_path():
    env = os.environ.get("CCO_TEAM_DB", "")
    return Path(env) if env else DEFAULT_DB


def outbox_dir(db):
    return Path(db).parent / "outbox"


def briefings_dir(db):
    return Path(db).parent / "briefings"


def _now():
    return datetime.now().isoformat(timespec="seconds")


def init_db(conn):
    """Create what is missing. A database made by an older SCHEMA gets the newer `actions` columns added."""
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(actions)")}
    for name, decl in _ACTION_COLUMNS:
        if name in have:
            continue
        try:
            conn.execute(f"ALTER TABLE actions ADD COLUMN {name} {decl}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():  # another connection migrated it first
                raise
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


def _briefings_for(conn):
    f = _db_file(conn)
    return briefings_dir(f) if f else None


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


# --- guardrails --------------------------------------------------------------

# Same values as team/workspace/rules/guardrails.json (a test keeps the two in step). Used when that file is absent
# and whenever queue_message is called without guardrails, so a direct caller cannot skip them.
DEFAULT_GUARDRAILS = {
    "cooldown_days": 3,
    "sign_off": "Demo Broker",
    "sms_max_chars": 300,
    "email_max_words": 120,
    "banned_phrases": [
        "guaranteed",
        "guarantee",
        "pre-approved",
        "will be approved",
        "lowest rate",
        "risk-free",
        "no credit check",
        "ASAP",
    ],
    "block_id_numbers": True,
    "marketing_opt_out": {"email": "unsubscribe", "sms": "STOP"},
}

GUARDRAILS_FILE = "guardrails.json"

# Looks like an account, tax-file, card, ID or phone number: 8 or more digits in a row, or digit blocks split by a
# space or hyphen: 3-3-3 (123 456 789), 4-3-3 (a phone: 0400 000 101) and 4-4 (1234 5678, a card's first groups).
# Dates (2026-12-17, 17/12/2026, 17.12.2026, ISO date-times) have no such blocks; a year range (2026-2027) is allowed.
_NUMBER_RE = re.compile(
    r"\d{8,}"
    r"|(?<!\d)\d{3}[ -]\d{3}[ -]\d{3}(?!\d)"
    r"|(?<!\d)\d{4}[ -]\d{3}[ -]\d{3}(?!\d)"
    r"|(?<!\d)(?!(?:19|20)\d{2}[ -](?:19|20)\d{2}(?!\d))\d{4}[ -]\d{4}(?!\d)")


def _bad_guardrails(detail):
    return ValueError(f"guardrails.json is not valid: {detail}; nothing can be queued until it is fixed")


def _whole_number(key, value, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _bad_guardrails(f"{key} must be a whole number of at least {minimum}")
    return value


def _sign_off(key, value):
    # an empty sign-off would switch the rule off, so the file is refused instead (fail closed)
    if not isinstance(value, str) or not value.strip():
        raise _bad_guardrails(f"{key} must be non-empty text")
    return value


def _phrase_list(key, value):
    # an empty list, or a phrase such as "-" with no letter or digit (it would match nothing), would look like a rule
    # while blocking nothing, so the file is refused instead (fail closed)
    if (not isinstance(value, list) or not value
            or not all(isinstance(p, str) and any(c.isalnum() for c in p) for p in value)):
        raise _bad_guardrails(f"{key} must be a non-empty list of text phrases, each with at least one letter or digit")
    return list(value)


def _flag(key, value):
    if not isinstance(value, bool):
        raise _bad_guardrails(f"{key} must be true or false")
    return value


def _opt_outs(key, value):
    if not isinstance(value, dict):
        raise _bad_guardrails(f"{key} must be an object with an 'email' and an 'sms' text")
    out = dict(DEFAULT_GUARDRAILS[key])
    for channel, text in value.items():
        if not isinstance(text, str) or not text.strip():
            raise _bad_guardrails(f"{key}.{channel} must be non-empty text")
        out[channel] = text
    return out


_GUARDRAIL_CHECKS = {
    "cooldown_days": lambda k, v: _whole_number(k, v, 0),
    "sign_off": _sign_off,
    "sms_max_chars": lambda k, v: _whole_number(k, v, 1),
    "email_max_words": lambda k, v: _whole_number(k, v, 1),
    "banned_phrases": _phrase_list,
    "block_id_numbers": _flag,
    "marketing_opt_out": _opt_outs,
}


def load_guardrails(rules_dir):
    """Read <rules_dir>/guardrails.json. A missing file gives the defaults; a broken one raises ValueError.

    Keys that start with "_" (such as "_about") are ignored; keys left out keep their default; the known keys
    are type-checked. Callers read this on every queue so an edit takes effect on the next call, and treat the
    error as "refuse to queue" (fail closed).
    """
    g = copy.deepcopy(DEFAULT_GUARDRAILS)
    path = Path(rules_dir) / GUARDRAILS_FILE
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return g
    except (OSError, UnicodeDecodeError) as e:
        raise _bad_guardrails(f"the file cannot be read ({type(e).__name__})") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise _bad_guardrails(f"not valid JSON ({e.msg} at line {e.lineno} column {e.colno})") from None
    if not isinstance(data, dict):
        raise _bad_guardrails("the top level must be a JSON object")
    for key, value in data.items():
        if key.startswith("_") or key not in _GUARDRAIL_CHECKS:
            continue
        g[key] = _GUARDRAIL_CHECKS[key](key, value)
    return g


def _phrase_pattern(phrase):
    """A whole-word, any-case pattern for a banned phrase that also catches the usual spellings of it.

    A hyphen or space between the words is optional ("pre-approved", "pre approved", "preapproved"), the phrase may
    end in "s" ("guarantees"), and a short word of letters may have dots between them ("A.S.A.P.").
    A longer word that merely contains the phrase ("asaph", "guaranteeing") does not match."""
    tokens = [t for t in re.split(r"[-\s]+", phrase) if t]
    if not tokens:
        return None
    parts = [r"\.?".join(re.escape(c) for c in t) if t.isalpha() and 2 <= len(t) <= 5 else re.escape(t) for t in tokens]
    return re.compile(r"(?<!\w)" + r"[-\s]*".join(parts) + r"s?(?!\w)", re.IGNORECASE)


def check_guardrails(g, channel, purpose, body):
    """Return one text per broken rule (empty list = the message may be queued). Pure: no database."""
    body = body or ""
    out = []
    for phrase in g["banned_phrases"]:
        pattern = _phrase_pattern(phrase)
        if pattern is not None and pattern.search(body):
            out.append(f"banned phrase '{phrase.strip()}'")
    if channel == "sms" and len(body) > g["sms_max_chars"]:
        out.append(f"SMS is {len(body)} characters; the limit is {g['sms_max_chars']}")
    if channel == "email":
        words = len(body.split())
        if words > g["email_max_words"]:
            out.append(f"email is {words} words; the limit is {g['email_max_words']}")
    if g["sign_off"] and g["sign_off"] not in body:
        out.append(f"missing sign-off '{g['sign_off']}'")
    if g["block_id_numbers"] and _NUMBER_RE.search(body):
        out.append("looks like an account, tax or ID number")
    if purpose == "marketing":
        opt_out = (g["marketing_opt_out"] or {}).get(channel)
        if opt_out and opt_out.casefold() not in body.casefold():
            out.append(f"marketing message without the opt-out text '{opt_out}'")
    return out


def _check_cooldown(conn, deal_id, g):
    days = g["cooldown_days"]
    if not days or days <= 0:
        return
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    # the clock starts when the client was sent it, or when it was drafted if it has not gone yet
    row = conn.execute(
        "SELECT status, COALESCE(sent_at, created_at), decided_at FROM actions WHERE deal_id = ? AND kind = 'message' "
        "AND status IN ('pending', 'approved', 'sent') AND COALESCE(sent_at, created_at) >= ? ORDER BY id DESC LIMIT 1",
        (deal_id, cutoff),
    ).fetchone()
    if row is not None:
        status, when, decided = row[0], str(row[1])[:10], str(row[2] or row[1])[:10]
        state = {"pending": f"pending since {when}", "approved": f"approved on {decided}"}.get(status, f"sent on {when}")
        unit = "day" if days == 1 else "days"
        raise ValueError(f"guardrail: {deal_id} already has a message {state}; one message per deal every {days} {unit}")


# --- demo data ---------------------------------------------------------------

# (id, client, email, stage, lender, amount, docs, last_contact offset, approval_expires offset,
#  settlement_date offset, notes). Offsets are days from today; None = NULL. "{yesterday}" in notes becomes a date.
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
     "Lender C emailed a conditional approval on {yesterday}. CRM stage not updated yet."),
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
    """Wipe every table, insert the 8 fictional demo deals, then delete the outbox *.txt and briefings *.md files.

    Returns 8.
    """
    def iso(offset):
        return None if offset is None else (today + timedelta(days=offset)).isoformat()

    try:
        for t in _TABLES:
            conn.execute(f"DELETE FROM {t}")
        # restart AUTOINCREMENT ids so a fresh demo starts at action #1 again
        marks = ", ".join("?" for _ in _SEQUENCE_TABLES)
        conn.execute(f"DELETE FROM sqlite_sequence WHERE name IN ({marks})", _SEQUENCE_TABLES)
        for (did, client, email, stage, lender, amount, docs, lc, exp, settle, notes) in _DEALS:
            conn.execute(
                "INSERT INTO deals (id, client, contact_email, contact_mobile, broker, stage, lender, loan_amount, "
                "docs_outstanding, last_contact, approval_expires, settlement_date, notes) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (did, client, email, "0400 000 1" + did[-2:], "Demo Broker", stage, lender, amount,
                 docs, iso(lc), iso(exp), iso(settle), notes.replace("{yesterday}", iso(-1))),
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
    bf = _briefings_for(conn)
    if bf is not None and bf.is_dir():
        for f in bf.glob("*.md"):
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
    recent = conn.execute(
        "SELECT id, kind, status, subject, field, new_value, decision_note, created_at, decided_at "
        "FROM actions WHERE deal_id = ? ORDER BY id DESC LIMIT 5", (deal_id,)).fetchall()
    deal["recent_actions"] = [dict(r) for r in recent]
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


def queue_message(conn, run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, check_note="",
                  purpose="service", guardrails=None):
    """Queue a draft as PENDING. Only to the deal's contact on file, after the compliance check and the guardrails.

    guardrails is the dict from load_guardrails; None means DEFAULT_GUARDRAILS (they cannot be skipped).
    """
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
    if purpose not in PURPOSES:
        raise ValueError(f"purpose must be 'service' or 'marketing', not {purpose!r}")
    g = DEFAULT_GUARDRAILS if guardrails is None else guardrails
    violations = check_guardrails(g, channel, purpose, body)
    if violations:
        raise ValueError("guardrail: " + "; ".join(violations))
    _check_cooldown(conn, deal_id, g)
    cur = conn.execute(
        "INSERT INTO actions (run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, "
        "check_note, status, created_at, kind, purpose) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'message', ?)",
        (run_id or "", deal_id, channel, on_file, subject or "", body, drafted_by or "",
         checked_by.strip(), check_note or "", _now(), purpose),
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
    """A person approves or rejects a pending action (message or change). Only pending actions can be decided."""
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
    if row["kind"] == DEV_REQUEST:
        raise ValueError(f"action {action_id} is a dev request; the dashboard creates its Jira ticket")
    if row["kind"] == "change":
        raise ValueError(f"action {action_id} is a CRM change; use apply_change")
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


def list_actions(conn, run_id="", status="", kind=""):
    """Actions newest first. An empty run_id, status or kind means no filter on it."""
    sql, args = "SELECT * FROM actions", []
    where = []
    if run_id:
        where.append("run_id = ?")
        args.append(run_id)
    if status:
        where.append("status = ?")
        args.append(status)
    if kind:
        where.append("kind = ?")
        args.append(kind)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


# --- CRM change proposals ----------------------------------------------------

def _shown(value):
    return value if value else "(empty)"


def propose_change(conn, run_id, deal_id, field, new_value, reason, proposed_by):
    """Queue a change to a deal field as a PENDING action. Nothing changes until a person approves and apply_change runs."""
    deal = _deal_row(conn, deal_id)
    if field not in CHANGE_FIELDS:
        raise ValueError(f"field must be one of: {', '.join(CHANGE_FIELDS)} (not {field!r})")
    new_value = ("" if new_value is None else str(new_value)).strip()
    if field == "stage":
        if new_value not in STAGES:
            raise ValueError(f"stage must be one of: {', '.join(STAGES)}")
    elif field == "settlement_date":
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", new_value):
                raise ValueError
            date.fromisoformat(new_value)
        except ValueError:
            raise ValueError("settlement_date must be a real date written YYYY-MM-DD") from None
    elif len(new_value) > MAX_DOCS:
        raise ValueError(f"docs_outstanding is too long ({len(new_value)} characters, maximum {MAX_DOCS})")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("reason is empty")
    if len(reason) > MAX_BODY:
        raise ValueError(f"reason is too long ({len(reason)} characters, maximum {MAX_BODY})")
    old_value = deal[field] if deal[field] is not None else ""
    if old_value == new_value:
        raise ValueError(f"{deal_id} {field} is already {_shown(new_value)}")
    pending = conn.execute(
        "SELECT id FROM actions WHERE deal_id = ? AND kind = 'change' AND field = ? AND status = 'pending' "
        "ORDER BY id LIMIT 1", (deal_id, field)).fetchone()
    if pending is not None:
        raise ValueError(f"{deal_id} already has a pending change to {field} (action #{pending[0]})")
    cur = conn.execute(
        "INSERT INTO actions (run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, "
        "check_note, status, created_at, kind, purpose, field, old_value, new_value) "
        "VALUES (?, ?, 'crm', '', ?, ?, ?, '', '', 'pending', ?, 'change', 'service', ?, ?, ?)",
        (run_id or "", deal_id, f"Change {field}", reason, proposed_by or "", _now(), field, old_value, new_value),
    )
    aid = cur.lastrowid
    _log(conn, run_id, proposed_by, "change-proposed",
         f"#{aid} {deal_id} {field}: {_shown(old_value)} -> {_shown(new_value)}")
    conn.commit()
    return aid


def apply_change(conn, action_id):
    """Apply an APPROVED change to its deal. Refused unless a person approved it and the field is as it was proposed."""
    row = _action_row(conn, action_id)
    if row["kind"] == DEV_REQUEST:
        raise ValueError(f"action {action_id} is a dev request; the dashboard creates its Jira ticket")
    if row["kind"] != "change":
        raise ValueError(f"action {action_id} is a message; use send_message")
    if row["status"] != "approved":
        raise ValueError(f"action {action_id} has not been approved by a person (status: {row['status']})")
    field = row["field"]
    if field not in CHANGE_FIELDS:  # the name goes into the SQL below, so only the known columns pass
        raise ValueError(f"action {action_id} has an unknown field {field!r}")
    deal_id = row["deal_id"]
    old_value = row["old_value"] or ""
    new_value = row["new_value"] or ""
    # claim the action first so two callers cannot both apply it; undone below if the deal moved on
    cur = conn.execute(
        "UPDATE actions SET status = 'applied', applied_at = ? WHERE id = ? AND status = 'approved'",
        (_now(), action_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        current = _action_row(conn, action_id)["status"]
        raise ValueError(f"action {action_id} has not been approved by a person (status: {current})")
    try:
        cur = conn.execute(
            f"UPDATE deals SET {field} = ? WHERE id = ? AND COALESCE({field}, '') = ?",
            (new_value, deal_id, old_value),
        )
        if cur.rowcount != 1:
            conn.rollback()  # the action goes back to approved
            now = _deal_row(conn, deal_id)[field] or ""
            raise ValueError(f"{deal_id} {field} changed since the proposal (now {now}); propose again")
        _log(conn, row["run_id"], "crm", "change-applied",
             f"#{row['id']} {deal_id} {field}: {_shown(old_value)} -> {_shown(new_value)}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"deal_id": deal_id, "field": field, "old_value": old_value, "new_value": new_value}


# --- dev requests ------------------------------------------------------------

_EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+")
_NUMBER_CHAIN_RE = re.compile(r"\d(?:[\s\-+()./]*\d)*")  # digits with spaces, - + ( ) . / between them
_YMD_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})-(\d{2})-(\d{2})(?!\d)")  # 2026-12-31
_DMY_RE = re.compile(r"(?<!\d)(\d{1,2})([-/.])(\d{1,2})\2((?:19|20)\d{2})(?!\d)")  # 31-12-2026, 31/12/2026, 31.12.2026
_PEOPLE_SPLIT_RE = re.compile(r"\s+and\s+|\s*&\s*|\s*,\s*", re.IGNORECASE)


def _plain(text):
    """Lower-case words only: every run of spaces, punctuation and line breaks becomes one space."""
    return " ".join(re.sub(r"[\W_]+", " ", str(text or "").casefold()).split())


def _mask_date(m, y, mo, d):
    try:
        date(int(y), int(mo), int(d))
    except ValueError:
        return m.group()  # not a real date: it stays, and may be a number
    return "DATE"


def _has_long_number(text):
    """8 or more digits in a row, ignoring spaces, - + ( ) . / between them (a phone or account number).

    A real calendar date from 1900 to 2099 (2026-12-31, 31/12/2026) is not one: a ticket may well talk about dates."""
    text = _YMD_RE.sub(lambda m: _mask_date(m, m.group(1), m.group(2), m.group(3)), text)
    text = _DMY_RE.sub(lambda m: _mask_date(m, m.group(4), m.group(3), m.group(1)), text)
    return any(sum(c.isdigit() for c in m.group()) >= 8 for m in _NUMBER_CHAIN_RE.finditer(text))


def _client_names(client):
    """The names a client field stands for, as plain text: (full names, surnames).

    "Tom and Mia Okafor" is two people. A first name with no surname of its own takes the last person's, so the
    full names are "tom okafor" and "mia okafor" (and the whole field), and the surname is "okafor"."""
    people = [p.split() for p in (_plain(x) for x in _PEOPLE_SPLIT_RE.split(str(client or ""))) if p]
    if len(people) > 1 and len(people[-1]) > 1:
        for p in people[:-1]:
            if len(p) == 1:
                p.append(people[-1][-1])
    names = {" ".join(p) for p in people}
    names.add(_plain(client))
    surnames = {p[-1] for p in people if len(p) > 1 and len(p[-1]) >= 3}
    return {n for n in names if n}, surnames


def _check_dev_privacy(conn, texts):
    """Refuse text that names a client or holds contact details: a dev ticket leaves this PC.

    Checked in each text: an email address, a long number, a contact email or mobile on file, a client's full name
    (also written without spaces, "PriyaNandakumar"), and each client's surname as a whole word or its plural or
    possessive ("Okafor", "Okafors", "Okafor's", "Okafors'"), so "Riverside", "drivers" and "Okaforian" pass."""
    names, surnames, details = set(), set(), set()
    for client, email, mobile in conn.execute("SELECT client, contact_email, contact_mobile FROM deals"):
        n, s = _client_names(client)
        names |= n
        surnames |= s
        details.update(p for p in (_plain(email), _plain(mobile)) if len(p) >= 3)
    starts = sorted({t for t in names if len(t) >= 3})
    word_start = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in starts) + ")") if starts else None
    # in plain text "Okafor's" is "okafor s" and "Okafors'" is "okafors", so a plural needs only "s" or "es" after it
    whole = (re.compile(r"(?<!\w)(?:" + "|".join(re.escape(t) for t in sorted(surnames)) + r")(?:e?s)?(?!\w)")
             if surnames else None)
    squashed = [n.replace(" ", "") for n in names if len(n.replace(" ", "")) >= 6]
    for text in texts:
        if _EMAIL_RE.search(text) or _has_long_number(text):
            raise ValueError(DEV_PRIVACY)
        plain = _plain(text)
        if (any(d in plain for d in details)
                or (word_start is not None and word_start.search(plain))
                or (whole is not None and whole.search(plain))
                or any(n in plain.replace(" ", "") for n in squashed)):
            raise ValueError(DEV_PRIVACY)


def _dev_text(name, value):
    value = ("" if value is None else str(value)).strip()
    if not value:
        raise ValueError(f"{name} is empty")
    if len(value) > MAX_DEV_TEXT:
        raise ValueError(f"{name} is too long ({len(value)} characters, maximum {MAX_DEV_TEXT})")
    return value


def raise_dev_request(conn, run_id, title, problem, suggested_change, acceptance, rule="", deal_ids="",
                      drafted_by="head-of-staff"):
    """Queue a request to the dev team as a PENDING action and return its row.

    Used when a rule needs data or a feature the CRM does not have. Nothing is sent: a person approves it in the
    dashboard, which then creates the Jira ticket (mark_ticket / mark_ticket_error record the outcome). The text
    leaves this PC, so it may name deals by id only: no client names, emails or phone numbers.
    """
    title = _header(title)
    if not MIN_DEV_TITLE <= len(title) <= MAX_DEV_TITLE:
        raise ValueError(f"title must be {MIN_DEV_TITLE} to {MAX_DEV_TITLE} characters on one line (it is {len(title)})")
    problem = _dev_text("problem", problem)
    suggested_change = _dev_text("suggested_change", suggested_change)
    acceptance = _dev_text("acceptance", acceptance)
    rule = _header(rule)
    if len(rule) > MAX_DEV_RULE:
        raise ValueError(f"rule is too long ({len(rule)} characters, maximum {MAX_DEV_RULE})")
    raw = deal_ids if isinstance(deal_ids, str) else " ".join(str(d) for d in (deal_ids or []))
    ids = list(dict.fromkeys(d.upper() for d in re.split(r"[,\s]+", raw) if d))
    if len(ids) > MAX_DEV_DEALS:
        raise ValueError(f"at most {MAX_DEV_DEALS} deal ids (got {len(ids)})")
    for d in ids:
        if conn.execute("SELECT 1 FROM deals WHERE id = ?", (d,)).fetchone() is None:
            raise ValueError(f"unknown deal {d}")
    _check_dev_privacy(conn, (title, problem, suggested_change, acceptance, rule))
    key = title.casefold()
    for oid, subject, status in conn.execute(
            "SELECT id, subject, status FROM actions WHERE kind = ? AND status IN ('pending', 'approved', 'sent') "
            "ORDER BY id", (DEV_REQUEST,)).fetchall():
        if _header(subject).casefold() == key:
            raise ValueError(f"a dev request with this title is already open (#{oid}, {status})")
    made = conn.execute("SELECT COUNT(*) FROM actions WHERE kind = ? AND run_id = ?",
                        (DEV_REQUEST, run_id or "")).fetchone()[0]
    if made >= MAX_DEV_PER_RUN:
        raise ValueError(f"at most {MAX_DEV_PER_RUN} dev requests per run")
    body = f"Problem:\n{problem}\n\nSuggested change:\n{suggested_change}\n\nAcceptance:\n{acceptance}"
    if ids:
        body += "\n\nDeals affected: " + ", ".join(ids)
    cur = conn.execute(
        "INSERT INTO actions (run_id, deal_id, channel, recipient, subject, body, drafted_by, checked_by, "
        "check_note, status, created_at, kind, purpose) "
        "VALUES (?, '', 'dev', 'dev team', ?, ?, ?, '', '', 'pending', ?, ?, ?)",
        (run_id or "", title, body, drafted_by or "", _now(), DEV_REQUEST, rule),
    )
    aid = cur.lastrowid
    _log(conn, run_id, drafted_by, "dev-request", f"#{aid} {title}" + (f" ({rule})" if rule else ""))
    conn.commit()
    return dict(_action_row(conn, aid))


def dev_request_ids(conn, ids):
    """The ids among `ids` that are dev requests (the Head never waits on, sends or applies those)."""
    out = set()
    for i in ids:
        row = conn.execute("SELECT kind FROM actions WHERE id = ?", (i,)).fetchone()
        if row is not None and row["kind"] == DEV_REQUEST:
            out.add(i)
    return out


def _dev_row(conn, action_id):
    row = _action_row(conn, action_id)
    if row["kind"] != DEV_REQUEST:
        raise ValueError(f"action {action_id} is not a dev request")
    return row


def mark_ticket(conn, action_id, key, url):
    """Record the Jira ticket made for an APPROVED dev request that has none yet: the request becomes 'sent'."""
    row = _dev_row(conn, action_id)
    key, url = _header(key), _header(url)
    if not key:
        raise ValueError("ticket key is empty")
    if row["status"] != "approved":
        raise ValueError(f"action {action_id} is not approved (status: {row['status']})")
    if row["ticket_key"]:
        raise ValueError(f"action {action_id} already has ticket {row['ticket_key']}")
    now = _now()
    # claim the row so two callers cannot both record a ticket for it
    cur = conn.execute(
        "UPDATE actions SET ticket_key = ?, ticket_url = ?, ticket_at = ?, sent_at = ?, ticket_error = '', "
        "status = 'sent' WHERE id = ? AND status = 'approved' AND COALESCE(ticket_key, '') = ''",
        (key, url, now, now, action_id),
    )
    if cur.rowcount != 1:
        conn.rollback()
        current = _action_row(conn, action_id)
        raise ValueError(f"action {action_id} is no longer waiting for a ticket (status: {current['status']})")
    _log(conn, row["run_id"], "jira", "ticket-created", f"#{action_id} {key}")
    conn.commit()


def mark_ticket_error(conn, action_id, reason):
    """Record why the Jira ticket could not be made. The request keeps its status, so it can be tried again."""
    row = _dev_row(conn, action_id)
    reason = _header(reason)[:MAX_TICKET_ERROR] or "the ticket was not created"
    conn.execute("UPDATE actions SET ticket_error = ? WHERE id = ?", (reason, action_id))
    _log(conn, row["run_id"], "jira", "ticket-failed", f"#{action_id} {reason[:120]}")
    conn.commit()


# --- escalations -------------------------------------------------------------

def _escalation_row(conn, esc_id):
    row = conn.execute("SELECT * FROM escalations WHERE id = ?", (esc_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown escalation {esc_id}")
    return row


def escalate(conn, run_id, deal_id, raised_by, kind, reason):
    """Hand something to a person. deal_id '' means the whole run. Bots can raise these but cannot resolve them."""
    deal_id = deal_id or ""
    if deal_id:
        _deal_row(conn, deal_id)
    if kind not in ESCALATION_KINDS:
        raise ValueError(f"kind must be one of: {', '.join(ESCALATION_KINDS)} (not {kind!r})")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("reason is empty")
    if len(reason) > MAX_ESCALATION_REASON:
        raise ValueError(f"reason is too long ({len(reason)} characters, maximum {MAX_ESCALATION_REASON})")
    cur = conn.execute(
        "INSERT INTO escalations (run_id, deal_id, raised_by, kind, reason, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (run_id or "", deal_id, raised_by or "", kind, reason, _now()),
    )
    eid = cur.lastrowid
    _log(conn, run_id, raised_by, "escalated", f"#{eid} {deal_id or 'run'} {kind}: {reason[:120]}")
    conn.commit()
    return eid


def resolve_escalation(conn, esc_id, resolved_by, note=""):
    """A person closes an open escalation with a note."""
    row = _escalation_row(conn, esc_id)
    if row["status"] != "open":
        raise ValueError(f"escalation {esc_id} is already resolved")
    cur = conn.execute(
        "UPDATE escalations SET status = 'resolved', resolved_by = ?, resolved_at = ?, resolution_note = ? "
        "WHERE id = ? AND status = 'open'",
        (resolved_by or "", _now(), note or "", esc_id),
    )
    if cur.rowcount != 1:  # someone resolved it between the read and the update
        conn.rollback()
        raise ValueError(f"escalation {esc_id} is already resolved")
    _log(conn, row["run_id"], resolved_by, "escalation-resolved",
         f"#{row['id']} {row['deal_id'] or 'run'}" + (f": {note}" if note else ""))
    conn.commit()


def list_escalations(conn, status="open"):
    """Escalations newest first. status '' means all."""
    if status:
        rows = conn.execute("SELECT * FROM escalations WHERE status = ? ORDER BY id DESC", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM escalations ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


# --- briefings ---------------------------------------------------------------

def save_briefing(conn, run_id, title, body):
    """Save the founder's briefing: a row in the database and a dated .md file in the briefings folder."""
    title = _header(title)
    body = (body or "").strip()
    if not title:
        raise ValueError("title is empty")
    if len(title) > MAX_BRIEFING_TITLE:
        raise ValueError(f"title is too long ({len(title)} characters, maximum {MAX_BRIEFING_TITLE})")
    if not body:
        raise ValueError("body is empty")
    if len(body) > MAX_BRIEFING_BODY:
        raise ValueError(f"body is too long ({len(body)} characters, maximum {MAX_BRIEFING_BODY})")
    created = _now()
    cur = conn.execute(
        "INSERT INTO briefings (run_id, title, body, created_at) VALUES (?, ?, ?, ?)",
        (run_id or "", title, body, created),
    )
    bid = cur.lastrowid
    _log(conn, run_id, "briefing-writer", "briefing-saved", f"#{bid} {title}")
    folder = _briefings_for(conn)
    try:
        if folder is not None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{created[:10]}-{bid}.md").write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return bid


def latest_briefing(conn):
    row = conn.execute("SELECT * FROM briefings ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


# --- call tasks --------------------------------------------------------------

def _call_task_row(conn, task_id):
    row = conn.execute("SELECT * FROM call_tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(f"unknown call task {task_id}")
    return row


def save_call_task(conn, run_id, deal_id, reason, talking_points, priority="normal"):
    """Add a deal to the call list. One open task per deal."""
    _deal_row(conn, deal_id)
    if priority not in PRIORITIES:
        raise ValueError(f"priority must be 'high' or 'normal', not {priority!r}")
    reason = (reason or "").strip()
    talking_points = (talking_points or "").strip()
    if not reason:
        raise ValueError("reason is empty")
    if len(reason) > MAX_BODY or len(talking_points) > MAX_BODY:
        raise ValueError(f"reason and talking points must each be at most {MAX_BODY} characters")
    open_task = conn.execute(
        "SELECT id FROM call_tasks WHERE deal_id = ? AND status = 'open' ORDER BY id LIMIT 1", (deal_id,)).fetchone()
    if open_task is not None:
        raise ValueError(f"{deal_id} already has an open call task #{open_task[0]}")
    cur = conn.execute(
        "INSERT INTO call_tasks (run_id, deal_id, reason, talking_points, priority, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'open', ?)",
        (run_id or "", deal_id, reason, talking_points, priority, _now()),
    )
    tid = cur.lastrowid
    _log(conn, run_id, "call-list-writer", "call-task", f"#{tid} {deal_id} {priority}: {reason[:120]}")
    conn.commit()
    return tid


def mark_call_done(conn, task_id, done_by):
    """A person marks an open call task as done."""
    row = _call_task_row(conn, task_id)
    if row["status"] != "open":
        raise ValueError(f"call task {task_id} is already {row['status']}")
    cur = conn.execute(
        "UPDATE call_tasks SET status = 'done', done_by = ?, done_at = ? WHERE id = ? AND status = 'open'",
        (done_by or "", _now(), task_id),
    )
    if cur.rowcount != 1:  # someone closed it between the read and the update
        conn.rollback()
        raise ValueError(f"call task {task_id} is already done")
    _log(conn, row["run_id"], done_by, "call-done", f"#{row['id']} {row['deal_id']}")
    conn.commit()


def list_call_tasks(conn, status="open"):
    """Call tasks newest first. status '' means all."""
    if status:
        rows = conn.execute("SELECT * FROM call_tasks WHERE status = ? ORDER BY id DESC", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM call_tasks ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


# --- pipeline summary --------------------------------------------------------

def _count(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def pipeline_summary(conn, today=None):
    """Counts and totals for the founder's briefing. today (a date) only moves the 7-day windows."""
    today = today or date.today()
    end = today + timedelta(days=7)
    by_stage = {s: {"count": 0, "loan_amount": 0} for s in STAGES}
    for stage, n, total in conn.execute(
            "SELECT stage, COUNT(*), COALESCE(SUM(loan_amount), 0) FROM deals GROUP BY stage"):
        slot = by_stage.setdefault(stage or "", {"count": 0, "loan_amount": 0})
        slot["count"] += n
        slot["loan_amount"] += total
    settlements = conn.execute(
        "SELECT id, client, settlement_date FROM deals WHERE settlement_date >= ? AND settlement_date <= ? "
        "ORDER BY settlement_date, id", (today.isoformat(), end.isoformat())).fetchall()
    approvals = conn.execute(
        "SELECT id, client, approval_expires FROM deals WHERE approval_expires >= ? AND approval_expires <= ? "
        "ORDER BY approval_expires, id", (today.isoformat(), end.isoformat())).fetchall()
    since = (datetime.now() - timedelta(hours=24)).isoformat(timespec="seconds")
    activity = {
        "queued": _count(conn, "SELECT COUNT(*) FROM actions WHERE kind = 'message' AND created_at >= ?", (since,)),
        # dev requests are left out of these counts: the briefing is about messages and CRM changes, and a ticket
        # also gets a sent_at (mark_ticket) although nothing went out of the outbox
        "approved": _count(conn, "SELECT COUNT(*) FROM actions WHERE status IN ('approved', 'sent', 'applied') "
                                 "AND decided_at >= ? AND kind != 'dev-request'", (since,)),
        "rejected": _count(conn, "SELECT COUNT(*) FROM actions WHERE status = 'rejected' AND decided_at >= ? "
                                 "AND kind != 'dev-request'", (since,)),
        "sent": _count(conn, "SELECT COUNT(*) FROM actions WHERE sent_at >= ? AND kind != 'dev-request'", (since,)),
        "changes_applied": _count(conn, "SELECT COUNT(*) FROM actions WHERE applied_at >= ?", (since,)),
    }
    return {
        "by_stage": by_stage,
        "settlements_next_7_days": [
            {"deal_id": r[0], "client": r[1], "settlement_date": r[2]} for r in settlements],
        "approvals_expiring_next_7_days": [
            {"deal_id": r[0], "client": r[1], "approval_expires": r[2]} for r in approvals],
        "activity_last_24h": activity,
        "open_escalations": _count(conn, "SELECT COUNT(*) FROM escalations WHERE status = 'open'"),
        "open_call_tasks": _count(conn, "SELECT COUNT(*) FROM call_tasks WHERE status = 'open'"),
    }
