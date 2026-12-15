"""Deal board for the bot team view: one card per demo deal, in columns by where the deal ended up in a run.

build() takes what ui_server already has for one run (the deals, the run's actions, open escalations and call tasks,
and the team timeline) and lists on each card every bot's decision on that deal and the rule it used. The decisions
come from two places: the bots' reports (kind "return" items in the timeline; formats in
team/workspace/.claude/agents/*.md) and the demo database rows (queued, approved, sent, escalated, call task).

Pure functions on plain dicts: no database, no network, no file access. Everything here is fictional demo data.
"""
import math
import re
from datetime import datetime

COLUMNS = (
    ("unchecked", "Not checked yet"),
    ("needs", "Needs action"),
    ("drafted", "Drafted"),
    ("checked", "Checked"),
    ("waiting", "Waiting for you"),
    ("sent", "Sent"),
    ("calls", "Call list"),
    ("escalated", "Escalated"),
    ("none", "No action"),
)

PIPELINE, WRITER, COMPLIANCE, CALLER = "pipeline checker", "follow-up writer", "compliance checker", "call-list writer"
HEAD, PERSON, SERVER = "Operations Manager", "you", "server"
TEXT_MAX = 300  # one decision's text, so a long reason does not stretch a card

_ID = r"[A-Za-z][A-Za-z0-9]*-\d+"  # a deal id such as D-101
_ID_FIELD = re.compile(r"\W*(" + _ID + r")\W*")
_RULE = re.compile(r"rule\s*(\d+)", re.I)
_URGENCY = re.compile(r"urgency\b", re.I)
_DRAFT = re.compile(r"\W*DRAFT\s+\W*(" + _ID + r")\b")
_CALL = re.compile(r"CALL\s+\W*(" + _ID + r")\W*\|(.*)$")
_HEADER = re.compile(r"(channel|purpose|recipient|subject|body)\s*:\s*(.*)$", re.I)
_SECTIONS = ("NEEDS ACTION", "NO ACTION", "MISSING DATA", "SYSTEM GAPS")


def _clip(text, limit=TEXT_MAX):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _decision(bot, text, verdict="", rule="", section=""):
    return {"bot": bot, "text": _clip(text), "verdict": verdict, "rule": rule, "section": section}


def _row(r):
    """A row as a dict (rows from the demo database are already dicts); anything odd becomes {}."""
    if isinstance(r, dict):
        return r
    try:
        return dict(r)
    except (TypeError, ValueError):
        return {}


def _deal_key(v):
    return str(v or "").strip().upper()


def _epoch(v):
    """Seconds since the epoch for a number, a datetime or an ISO string (naive = local time, like the demo database
    writes it; a trailing Z or an offset = that zone); None when it is not a time."""
    try:
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v) if math.isfinite(v) else None
        if isinstance(v, datetime):
            return v.timestamp()
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            try:
                n = float(s)
                return n if math.isfinite(n) else None
            except ValueError:
                pass
            if s[-1] in "Zz":
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _lines(text):
    """The non-empty lines of a report with their list bullets and spaces stripped."""
    for raw in text.splitlines():
        line = re.sub(r"^[\s\-*•>]+", "", raw).strip()
        if line:
            yield line


def _deal_in(field):
    m = _ID_FIELD.fullmatch(field.strip())
    return m.group(1).upper() if m else None


def _heading(line):
    words = " ".join(re.sub(r"[^A-Za-z ]", " ", line).split()).upper()
    return words if words in _SECTIONS else None


# --- the bots' reports: each parser returns [(deal id in capitals, decision)], in the order written ----------------

def _parse_pipeline(text):
    """"<deal> | <client> | <stage> | rule <n>: <reason> | urgency <u> | <action>" under NEEDS ACTION; "<deal> | <reason>"
    under NO ACTION and MISSING DATA. SYSTEM GAPS ("rule <n> | needs: ... | why: ... | deals: ...") is about the CRM,
    not about a deal: it is read as a section so that its lines never count as another section's, and gives no
    decisions."""
    out, section = [], None
    for line in _lines(text):
        head = _heading(line)
        if head:
            section = head
            continue
        if section in (None, "SYSTEM GAPS") or "|" not in line:
            continue
        fields = [f.strip() for f in line.split("|")]
        deal = _deal_in(fields[0])
        if not deal:
            continue
        if section == "NEEDS ACTION":
            m = _RULE.match(fields[3]) if len(fields) >= 4 else None
            if not m:
                continue
            action = " | ".join(f for f in fields[4:] if f and not _URGENCY.match(f))
            out.append((deal, _decision(PIPELINE, fields[3] + (" -> " + action if action else ""),
                                        rule=m.group(1), section=section)))
        else:
            what = " | ".join(f for f in fields[1:] if f)
            if not what or (section == "MISSING DATA" and what.strip(". ").lower() in ("none", "n/a")):
                continue
            out.append((deal, _decision(PIPELINE, ("no action: " if section == "NO ACTION" else "missing data: ") + what,
                                        section=section)))
    return out


def _parse_writer(text):
    """"DRAFT <deal>" blocks (channel, purpose, recipient, subject, body): one decision per block."""
    blocks, cur = [], None
    for raw in text.splitlines():
        m = _DRAFT.match(raw)
        if m:
            cur = (m.group(1).upper(), [])
            blocks.append(cur)
        elif cur is not None:
            cur[1].append(raw.strip())
    out = []
    for deal, lines in blocks:
        subject = first = ""
        for line in lines:
            if not line:
                continue
            m = _HEADER.match(line)
            if not m:
                first = first or line
            elif m.group(1).lower() == "subject":
                subject = subject or m.group(2).strip()
            elif m.group(1).lower() == "body":
                first = first or m.group(2).strip()
        shown = subject or first
        out.append((deal, _decision(WRITER, "drafted: " + shown if shown else "drafted")))
    return out


def _parse_compliance(text):
    """"<deal> | PASS|FIX | <reason>"."""
    out = []
    for line in _lines(text):
        parts = [p.strip() for p in line.split("|", 2)]
        deal = _deal_in(parts[0])
        verdict = parts[1].strip("*` ").upper() if len(parts) > 1 else ""
        if deal and verdict in ("PASS", "FIX"):
            out.append((deal, _decision(COMPLIANCE, parts[2] if len(parts) > 2 else "", verdict=verdict)))
    return out


def _parse_calls(text):
    """"CALL <deal> | priority <p> | reason: <r> | talking points: ..."."""
    out = []
    for line in _lines(text):
        m = _CALL.match(line)
        if not m:
            continue
        priority = reason = ""
        for field in (f.strip() for f in m.group(2).split("|")):
            p, r = re.match(r"priority\s+(\w+)", field, re.I), re.match(r"reason\s*:\s*(.*)", field, re.I)
            if p and not priority:
                priority = p.group(1).lower()
            elif r and not reason:
                reason = r.group(1).strip()
        head = f"call, priority {priority}" if priority else "call"
        out.append((m.group(1).upper(), _decision(CALLER, f"{head}: {reason}" if reason else head)))
    return out


_PARSERS = {"pipeline-checker": _parse_pipeline, "followup-writer": _parse_writer, "follow-up-writer": _parse_writer,
            "compliance-checker": _parse_compliance, "call-list-writer": _parse_calls}


def _report_of(item):
    """The bot's report from a timeline item: the whole report ("full", when the timeline was built with detail) or
    else "text", which the dashboard's timeline clips to about 300 characters."""
    for key in ("full", "text"):
        v = item.get(key)
        if isinstance(v, str) and v.strip():
            return v
    return ""


# --- the board -----------------------------------------------------------------------------------------------------

def _column(flags, decisions):
    """Where a deal ended up; the first match wins."""
    if flags["escalated"]:
        return "escalated"
    if flags["sent"]:
        return "sent"
    if flags["pending"]:  # still ahead of a call task: the person has something to approve
        return "waiting"
    if flags["call"]:
        return "calls"
    if flags["rejected"]:  # a person said no and nobody turned it into a call
        return "none"
    if flags["approved"]:  # approved, not sent or applied yet: its check is behind it, whatever the verdicts say
        return "checked"
    verdicts = [d["verdict"] for d in decisions if d["bot"] == COMPLIANCE and d["verdict"]]
    if verdicts and verdicts[-1] == "PASS":  # the latest check decides: a FIX followed by a PASS is checked
        return "checked"
    if verdicts or any(d["bot"] == WRITER for d in decisions):
        return "drafted"
    sections = {d["section"] for d in decisions if d["bot"] == PIPELINE}
    if sections & {"NEEDS ACTION", "MISSING DATA"}:
        return "needs"
    if "NO ACTION" in sections:
        return "none"
    return "unchecked"


def build(deals, actions, escalations, call_tasks, timeline, run_started=None):
    """The deal board for one run: {"columns": [{key, label, cards}], "counts": {key: n}}.

    deals: the deals table rows. actions, escalations, call_tasks: demo database rows. timeline: ui_server.team_timeline
    items (only kind "return" is read). run_started: when the run began (epoch seconds, a datetime or an ISO string);
    rows (by created_at) and items (by ts) before it are another run's and are ignored. None counts everything, and so
    does a row or item whose time cannot be read. A card is {deal, client, stage, column, decisions}; a decision is
    {bot, text, verdict, rule, section} (verdict, rule and section are "" when they do not apply), oldest first."""
    start = _epoch(run_started)
    if start is not None:
        start = math.floor(start)
    # whole seconds: the demo database stamps rows to the second, the timeline has fractions
    in_run = lambda ts: start is None or ts is None or math.floor(ts) >= start

    cards, flags = {}, {}
    for d in deals or []:
        d = _row(d)
        key = _deal_key(d.get("id"))
        if key and key not in cards:
            cards[key] = {"deal": str(d["id"]).strip(), "client": str(d.get("client") or ""),
                          "stage": str(d.get("stage") or ""), "column": "unchecked", "decisions": []}
            flags[key] = {"escalated": False, "sent": False, "call": False, "pending": False, "rejected": False,
                          "approved": False, "called": False}

    events = []  # (whole second, source, order, deal, decision), sorted at the end

    def emit(deal, ts, decision, source):
        """source 0 = a bot's report, 1 = a database row: in the same second the report came first. After that, ties
        keep the order they were found in."""
        events.append((math.inf if ts is None else math.floor(ts), source, len(events), deal, decision))

    checked = set()  # deals the compliance checker's own report covers
    for item in timeline or []:
        item = _row(item)
        parser = _PARSERS.get(re.sub(r"[\s_]+", "-", str(item.get("who") or "").strip().lower()))
        ts = _epoch(item.get("ts"))
        if item.get("kind") != "return" or parser is None or not in_run(ts):
            continue
        for deal, decision in parser(_report_of(item)):
            if deal not in cards:
                continue
            emit(deal, ts, decision, 0)
            if decision["bot"] == COMPLIANCE:
                checked.add(deal)
            elif decision["bot"] == CALLER:
                flags[deal]["called"] = True

    by_id = lambda a: a.get("id") if isinstance(a.get("id"), int) and not isinstance(a.get("id"), bool) else 0
    for a in sorted((_row(x) for x in actions or []), key=by_id):
        deal, created = _deal_key(a.get("deal_id")), _epoch(a.get("created_at"))
        if deal not in cards or not in_run(created):
            continue
        status = str(a.get("status") or "").strip().lower()
        is_change = str(a.get("kind") or "message").strip().lower() == "change"
        by = str(a.get("checked_by") or "").strip()
        if by and not is_change and deal not in checked:  # no report from the checker: the server kept who passed it
            emit(deal, created, _decision(COMPLIANCE if re.sub(r"[\s_]+", "-", by.lower()) == "compliance-checker" else by,
                                          str(a.get("check_note") or "").strip() or "checked before it was queued",
                                          verdict="PASS"), 1)
        if is_change:
            field, new = str(a.get("field") or "").strip(), str(a.get("new_value") or "").strip()
            emit(deal, created, _decision(HEAD, "change proposed" + (f": {field} -> {new}" if field else "")), 1)
        else:
            emit(deal, created, _decision(HEAD, "queued for approval"), 1)
        decided = _epoch(a.get("decided_at"))
        if status in ("approved", "rejected", "sent", "applied"):
            note = str(a.get("decision_note") or "").strip()
            emit(deal, created if decided is None else decided,
                 _decision(PERSON, ("rejected" + (f": {note}" if note else "")) if status == "rejected" else "approved"), 1)
        if status in ("sent", "applied"):
            when = _epoch(a.get("applied_at" if status == "applied" else "sent_at"))
            emit(deal, when if when is not None else (created if decided is None else decided),
                 _decision(SERVER, "change applied" if status == "applied" else "sent"), 1)
        flags[deal]["pending"] |= status == "pending"
        flags[deal]["approved"] |= status == "approved"
        flags[deal]["rejected"] |= status == "rejected"
        flags[deal]["sent"] |= status in ("sent", "applied")

    for e in escalations or []:
        e = _row(e)
        deal, created = _deal_key(e.get("deal_id")), _epoch(e.get("created_at"))
        if deal not in cards or not in_run(created):
            continue
        reason = str(e.get("reason") or "").strip()
        emit(deal, created, _decision(HEAD, f"escalated: {reason}" if reason else "escalated"), 1)
        flags[deal]["escalated"] |= str(e.get("status") or "open").strip().lower() == "open"

    for t in call_tasks or []:
        t = _row(t)
        deal, created = _deal_key(t.get("deal_id")), _epoch(t.get("created_at"))
        if deal not in cards or not in_run(created):
            continue
        emit(deal, created, _decision(CALLER if flags[deal]["called"] else HEAD, "call task saved"), 1)
        flags[deal]["call"] = True

    events.sort(key=lambda e: e[:3])
    for _, _, _, deal, decision in events:
        cards[deal]["decisions"].append(decision)
    columns = [{"key": key, "label": label, "cards": []} for key, label in COLUMNS]
    where = {c["key"]: c["cards"] for c in columns}
    for key, card in cards.items():
        card["column"] = _column(flags[key], card["decisions"])
        where[card["column"]].append(card)
    return {"columns": columns, "counts": {c["key"]: len(c["cards"]) for c in columns}}
