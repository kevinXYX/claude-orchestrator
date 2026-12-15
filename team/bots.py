"""The bots of the bot team page: who they are, what they run on, where they are in the run being shown, what they
decided, and where their instructions and rules live.

build() is a pure function on plain values (the agent specs, the run, the team timeline, the deal board and the run's
database rows): no database, no network. read_agents() is the one file reader: it reads the workspace's agent files (the
Operations Manager's skill file too) so the page shows the model, tools and rule pages as they are on disk.
Everything here is fictional demo data.
"""
import os
import re
from collections import Counter

from . import deal_board

HEAD = "head-of-staff"
BOTS = (  # (id, name, jobs it takes part in); this is the order on the page
    (HEAD, "Operations Manager", ("sweep", "briefing")),
    ("pipeline-checker", "Pipeline checker", ("sweep",)),
    ("followup-writer", "Follow-up writer", ("sweep",)),
    ("call-list-writer", "Call-list writer", ("sweep",)),
    ("compliance-checker", "Compliance checker", ("sweep",)),
    ("briefing-writer", "Briefing writer", ("briefing",)),
)
ORDER = tuple(b[0] for b in BOTS)
ALIASES = {"follow-up-writer": "followup-writer"}
HEAD_JOB = ("Runs the job: briefs each bot, checks their work, queues drafts for a person and sends only what a person "
            "approved.")
PROMPT_FILES = {HEAD: ".claude/skills/head-of-staff/SKILL.md",
                **{b: f".claude/agents/{b}.md" for b in ORDER[1:]}}  # relative to the team workspace
GUARDRAILS = "rules/guardrails.json (checked by the server)"
# deal_board names a decision's bot in words; the page's bot ids are the agent names
DECISION_BOT = {deal_board.PIPELINE: "pipeline-checker", deal_board.WRITER: "followup-writer",
                deal_board.COMPLIANCE: "compliance-checker", deal_board.CALLER: "call-list-writer", deal_board.HEAD: HEAD}
MAX_DECISIONS = 20
LOAN_PREFIX = "mcp__loan__"
DEV_REQUEST = "dev-request"  # the action kind (loan_crm.DEV_REQUEST); this module reads no database, so it is spelled here

_KEY = re.compile(r"([A-Za-z_-]+)\s*:\s*(.*)$")
_DEMO_PREFIX = re.compile(r"^\s*Demo loan pipeline bot\b[^.]*\.\s*", re.I)  # only at the start of a description
_GET_RULES = re.compile(r"get_rules\b([^\n]*)")
_RULE_NAME = re.compile(r"""\bname\s*[:=]?\s*["'`“‘]([\w-]+)["'`”’]""")


# --- the agent files -----------------------------------------------------------------------------------------------

def parse_frontmatter(text):
    """The "key: value" lines between the opening and closing "---" lines of a file, as a dict; {} when there is no
    complete block. Values lose their spaces and quotes; keys are lowercase."""
    lines = str(text).lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return out
        m = _KEY.match(line)
        if m:
            out[m.group(1).lower()] = m.group(2).strip().strip("\"'")
    return {}


def _short_tools(value):
    """"mcp__loan__get_deal, mcp__loan__get_rules" -> ["get_deal", "get_rules"]."""
    tools = [t.strip().strip("[]\"' ") for t in str(value).split(",")]
    return [t[len(LOAN_PREFIX):] if t.startswith(LOAN_PREFIX) else t for t in tools if t]


def rule_files(text):
    """The rule pages a bot's instructions read: the names in its get_rules calls (name "sweep-rules" -> "rules/sweep-rules.md"),
    each once, in the order written; then the guardrails file when the text mentions guardrails (the get_rules name
    "guardrails" is that file, not a page)."""
    out, guard = [], "guardrail" in str(text).lower()
    for call in _GET_RULES.finditer(str(text)):
        for name in _RULE_NAME.findall(call.group(1)):
            if name.lower() == "guardrails":
                guard = True
                continue
            page = f"rules/{name}.md"
            if page not in out:
                out.append(page)
    return out + ([GUARDRAILS] if guard else [])


def read_agents(workspace):
    """{bot id: {description, model, tools (short names), text}} from the workspace's files: .claude/agents/<id>.md for
    the bots and the head-of-staff skill file for the Operations Manager. A missing or unreadable file has no entry; a file
    with no "model" line inherits ("inherit", what Claude Code does)."""
    out = {}
    if not workspace:
        return out
    for bot, rel in PROMPT_FILES.items():
        try:
            with open(os.path.join(os.path.abspath(workspace), *rel.split("/")), encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        meta = parse_frontmatter(text)
        out[bot] = {"description": meta.get("description", ""), "model": meta.get("model") or "inherit",
                    "tools": _short_tools(meta.get("tools", "")), "text": text}
    return out


# --- the run being shown -------------------------------------------------------------------------------------------

def _list(v):
    return v if isinstance(v, list) else []


def _n(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _bot_id(name):
    key = re.sub(r"[\s_]+", "-", str(name or "").strip().lower())
    key = ALIASES.get(key, key)
    return key if key in ORDER[1:] else None


def _flow(timeline):
    """({bot id: "working" (briefed, no report yet) or "done" (its report came back)}, bot ids in the order they were
    briefed). The last handoff or return of a bot decides, so a second brief after a return is "working" again."""
    state, briefed = {}, []
    for item in timeline:
        kind = item.get("kind")
        if kind == "handoff":
            bot = _bot_id(item.get("to"))
            if bot:
                state[bot] = "working"
                if bot not in briefed:
                    briefed.append(bot)
        elif kind == "return":
            bot = _bot_id(item.get("who"))
            if bot:
                state[bot] = "done"
    return state, briefed


def _deal_order(deal):
    m = re.match(r"(\D*)(\d+)", str(deal or ""))  # "D-9" before "D-110"
    return (m.group(1).upper(), int(m.group(2))) if m else (str(deal or "").upper(), 0)


def _decisions(board):
    """{bot id: [(deal id, decision dict)]} from the board: deals in id order, each deal's decisions as the board has
    them (oldest first). The board carries no clock, so the order across deals is the deal order."""
    out = {bot: [] for bot in ORDER}
    cards = []
    for col in _list(board.get("columns") if isinstance(board, dict) else None):
        if isinstance(col, dict):
            cards += [c for c in _list(col.get("cards")) if isinstance(c, dict)]
    for card in sorted(cards, key=lambda c: _deal_order(c.get("deal"))):
        for d in _list(card.get("decisions")):
            bot = DECISION_BOT.get(d.get("bot")) if isinstance(d, dict) else None
            if bot:
                out[bot].append((str(card.get("deal") or ""), d))
    return out


def _public(pairs):
    return [{"deal": deal, "text": str(d.get("text") or ""), "verdict": str(d.get("verdict") or ""),
             "rule": str(d.get("rule") or "")} for deal, d in pairs[-MAX_DECISIONS:]]


def _status(bot, jobs, run, flow, waiting):
    if run is None:
        return "no-run"
    if run.get("job") not in jobs:
        return "not-in-job"
    if bot == HEAD:
        if waiting:
            return "waiting"
        return "working" if run.get("running") else "done"
    state = flow.get(bot, "idle")
    # briefed, no report, and the run is over (failed, stopped): nothing more will come from it
    return "done" if state == "working" and not run.get("running") else state


def _head_summary(briefed, queued, escalated, raised=0):
    parts = ([f"briefed {_n(len(briefed), 'bot')}"] if briefed else []) + (
        [f"queued {queued} for approval"] if queued else []) + ([f"escalated {escalated}"] if escalated else []) + (
        [f"raised {_n(raised, 'dev request')}"] if raised else [])
    return ", ".join(parts) or "not started"


def _pipeline_summary(pairs):
    flagged = {}  # deal -> the rule it was flagged under (the latest report wins)
    for deal, d in pairs:
        if d.get("bot") == deal_board.PIPELINE and d.get("section") == "NEEDS ACTION":
            flagged[deal] = str(d.get("rule") or "")
    if not flagged:
        return None
    rules = Counter(r for r in flagged.values() if r)
    parts = [f"rule {r}" + (f" x{k}" if k > 1 else "")
             for r, k in sorted(rules.items(), key=lambda kv: (int(kv[0]) if kv[0].isdigit() else 10 ** 9, kv[0]))]
    return f"flagged {_n(len(flagged), 'deal')}" + (f" ({', '.join(parts)})" if parts else "")


def _bot_summary(bot, status, run, pairs, saved_briefing, reported):
    """One line on what the bot did, from its decisions on the board (and, for the briefing writer, the saved
    briefing); before it has anything to show, where it is in the run. reported: its report came back (a "done" bot
    that did not report is one whose run ended while it was briefed). Drafts are counted one per draft decision, so a
    redraft counts, and so does each check of it."""
    if bot == "pipeline-checker":
        said = _pipeline_summary(pairs)
        empty = "no deals need action"
    elif bot == "followup-writer":
        said = f"drafted {_n(len(pairs), 'message')}" if pairs else None
        empty = "drafted no messages"
    elif bot == "call-list-writer":
        deals = {deal for deal, _ in pairs}
        said = f"prepared {_n(len(deals), 'call')}" if deals else None
        empty = "prepared no calls"
    elif bot == "compliance-checker":
        verdicts = [d.get("verdict") for _, d in pairs if d.get("verdict") in ("PASS", "FIX")]
        said = (f"checked {_n(len(verdicts), 'draft')}: {verdicts.count('PASS')} PASS, {verdicts.count('FIX')} FIX"
                if verdicts else None)
        empty = "checked no drafts"
    else:  # briefing-writer
        said = "wrote the founder's briefing" if saved_briefing or reported else None
        empty = ""
    if said:
        return said
    if status == "done":
        return empty if reported else "no report (run ended)"
    if status == "idle":
        return "not started" if run.get("running") else "not used in this run"
    return "working on it"


def build(specs, head_model, head_tools, run, timeline, board, actions=(), escalations=(), briefing=None):
    """The bots of the page, in order, for the run being shown.

    specs: read_agents() output. head_model, head_tools: what the Operations Manager's run is launched with (its model, and
    the short names of the loan tools it may use). run: None (no run at all) or {"id", "job", "running"}. timeline: the
    run's team timeline items (kind "handoff" / "return" / "queued" ...). board: the run's deal board (deal_board.build),
    or None when the run has none. actions, escalations: the run's own database rows, closed ones too (dev-request rows
    are only counted: "raised N dev requests"; they never put the Operations Manager in "waiting"). briefing: the
    latest briefing row, which counts as this run's when its run_id matches.

    Each bot is {id, name, job, model, tools, jobs, status, summary, decisions, prompt_file, rule_files}. status:
    "working" = briefed and no report back yet, "done" = reported (the Operations Manager: its run ended), "waiting" = the
    Operations Manager while a queued action waits for a person, "idle" = in this job but not reached yet, "not-in-job",
    "no-run". decisions: [{deal, text, verdict, rule}], at most the last 20."""
    specs = specs if isinstance(specs, dict) else {}
    timeline = [i for i in _list(timeline) if isinstance(i, dict)]
    every = [a for a in actions or () if isinstance(a, dict)]
    # a dev request is raised, never queued: the Operations Manager does not wait on it or send it (the dashboard does)
    dev = [a for a in every if a.get("kind") == DEV_REQUEST]
    rows = [a for a in every if a.get("kind") != DEV_REQUEST]
    flow, briefed = _flow(timeline)
    decisions = _decisions(board)
    waiting = any(str(a.get("status") or "").strip().lower() == "pending" for a in rows)
    count = lambda kinds: sum(1 for i in timeline if i.get("kind") in kinds)
    queued = len(rows) or count(("queued", "change proposed"))  # a refused queue call has no row: rows win
    escalated = len([e for e in escalations or () if isinstance(e, dict)]) or count(("escalated",))
    saved = next((str(i.get("text") or "") for i in reversed(timeline) if i.get("kind") == "briefing saved"), "")
    if not saved and run and isinstance(briefing, dict) and briefing.get("run_id") == run.get("id"):
        saved = str(briefing.get("title") or "")
    out = []
    for bot, name, jobs in BOTS:
        spec = specs.get(bot) if isinstance(specs.get(bot), dict) else {}
        status = _status(bot, jobs, run, flow, waiting)
        listed = status not in ("no-run", "not-in-job")
        pairs = decisions[bot] if listed else []
        if not listed:
            summary = ""
        elif bot == HEAD:
            summary = _head_summary(briefed, queued, escalated, len(dev))
        else:
            summary = _bot_summary(bot, status, run, pairs, saved, flow.get(bot) == "done")
        shown = _public(pairs)
        if bot == "briefing-writer" and listed and saved:
            shown = [{"deal": "", "text": saved, "verdict": "", "rule": ""}]
        job = HEAD_JOB if bot == HEAD else _DEMO_PREFIX.sub("", " ".join(str(spec.get("description") or "").split()), 1).strip()
        out.append({"id": bot, "name": name, "job": job,
                    "model": head_model if bot == HEAD else str(spec.get("model") or ""),
                    "tools": list(head_tools) if bot == HEAD else list(spec.get("tools") or []),
                    "jobs": list(jobs), "status": status, "summary": summary, "decisions": shown,
                    "prompt_file": PROMPT_FILES[bot], "rule_files": rule_files(spec.get("text") or "")})
    return out
