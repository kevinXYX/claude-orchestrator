"""Plan text -> kanban data: one card per plan step, in columns by status, with each agent's decisions from the plan Log.

`build_board(text)` takes a plan file's full text and returns {title, progress, columns}. Step headers and Status lines
follow the same rules as ui_server.parse_plan; this module stands alone (stdlib only, no file or network access).
"""
import re

COLUMNS = (("todo", "To do"), ("coding", "Coding"), ("review", "Review"),
           ("fixing", "Fixing"), ("done", "Done"), ("blocked", "Blocked"))
COLUMN_KEYS = tuple(k for k, _ in COLUMNS)
MAX_DECISIONS = 8
MAX_TEXT = 200
MAX_RANGE = 100  # "S1-S3" expands to at most this many ids

# Role and verdict words match as whole hyphenated words: "senior-coder" is not "coder", "final-reviewer" is not
# "reviewer", "design-review" is not "review". An arrow ("->") after a word does not glue to it.
_L, _R = r"(?<!\w)(?<!\w-)", r"(?!\w)(?!-\w)"
ROLE_RE = re.compile(_L + r"(final-reviewer|design-reviewer|senior-coder|reviewer|coder|scout|planner)" + _R, re.I)
UPPER_RE = re.compile(_L + r"(PASS|FIX|ESCALATE|DONE|PARTIAL|BLOCKED)" + _R)
LOWER_RE = re.compile(_L + r"(dispatched|decision|blocked|coding|review|done)" + _R)
# One id, a range "S1-S3", or a slash list "S12/13/16" (a bare "S5+S6" / "S2 and S3" is just two ids found one after
# the other). A suffix may be lowercase (a real step id such as S8b) or uppercase (see resolve_ids).
ID_RE = re.compile(r"\bS(\d+)([a-zA-Z]?)(?:\s*[-–—]\s*S(\d+)([a-zA-Z]?)|((?:/\d+[a-zA-Z]?)+))?\b")
SLASH_ITEM_RE = re.compile(r"/(\d+)([a-zA-Z]?)")
# Everything that names ids in a clause, with the joiners between them, so the fallback text can drop it all.
_ITEM = r"S\d+[a-zA-Z]?(?:/\d+[a-zA-Z]?)*"
ID_RUN = r"\b" + _ITEM + r"\b(?:\s*(?:[-–—+/,&]|\band\b)\s*" + _ITEM + r"\b)*"
ID_RUN_RE = re.compile(ID_RUN)
UPPER_SUFFIX_RE = re.compile(r"(S\d+)[A-Z]$")
# HH:MM, or a fuzzy HH:Mx / HH:xx-style time such as "10:1x" (a minute digit may be written x).
TIME_RE = re.compile(r"^(\d{1,2}:\d[\dx])(?!\d)\s*[-:–—]?\s*")
HEADER_RE = re.compile(r"###\s+(\S+)\s*(.*)$")
SEPARATORS = " \t,;:/&+-–—>|"


def _holder(status, agent):
    if status in ("coding", "fixing"):
        return agent
    return "reviewer" if status == "review" else None


def parse_steps_and_log(text):
    """-> (title, steps, log_lines). Same header and Status rules as ui_server.parse_plan; the Log is read in full."""
    title, steps, log, step, in_log = "", [], [], None, False
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("# ") and not title:
            title = s[2:].strip()
        elif s.startswith("## "):
            in_log = s.lower().startswith("## log")
            step = None
        elif s.startswith("### "):
            m = HEADER_RE.match(s)
            rest = m.group(2) if m else ""
            risk = re.search(r"risk:\s*(\w+)", rest, re.I)
            agent = re.search(r"agent:\s*([\w-]+)", rest, re.I)
            step = {"id": m.group(1) if m else "?", "title": re.sub(r"\[[^\]]*\]", "", rest).strip(" -:"),
                    "risk": risk.group(1).lower() if risk else "",
                    "agent": agent.group(1).lower() if agent else "coder", "raw_status": "todo"}
            steps.append(step)
            in_log = False
        elif in_log and s:
            log.append(s.lstrip("-* ").strip())
        elif step is not None and re.match(r"status:\s*", s, re.I):
            value = s.split(":", 1)[1].strip()
            step["raw_status"] = value.split()[0].lower() if value else "todo"
    return title, steps, log


def split_clauses(rest):
    """Split on ";" and on "." followed by whitespace, but not inside (...), so "FIX (a; b)" stays one clause and
    file-like dots ("run_git.py", "ok.") never split. Unbalanced parentheses: split everywhere, ignoring them."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(rest):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(depth - 1, 0)
        elif depth == 0 and (ch == ";" or (ch == "." and rest[i + 1:i + 2].isspace())):
            parts.append(rest[start:i])
            start = i + 1
    parts.append(rest[start:])
    return parts if depth == 0 else re.split(r";|\.(?=\s)", rest)


def step_ids(clause):
    """Step-id tokens in a clause, in order, ranges and slash lists expanded, deduped. Not yet filtered to a plan."""
    found = []
    for m in ID_RE.finditer(clause):
        n1, s1, n2, s2, slashes = m.groups()
        found.append(f"S{n1}{s1}")
        if n2:
            lo, hi = int(n1), int(n2)
            if lo < hi <= lo + MAX_RANGE:
                found += [f"S{n}" for n in range(lo + 1, hi)]
            found.append(f"S{n2}{s2}")
        for n, suffix in SLASH_ITEM_RE.findall(slashes or ""):
            found.append(f"S{n}{suffix}")
    return list(dict.fromkeys(found))


def resolve_ids(ids, known):
    """Keep ids that are steps of the plan. An uppercase suffix that is not itself a step ("S14A") maps to its base
    step ("S14") when that exists; lowercase suffixes (S8b) are real step ids and stay as written."""
    out = []
    for i in ids:
        if i not in known:
            base = UPPER_SUFFIX_RE.match(i)
            i = base.group(1) if base and base.group(1) in known else None
        if i and i not in out:
            out.append(i)
    return out


def _squash(text):
    return " ".join(text.split())


def _clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 3] + "..."


def _paren_after(clause, pos):
    """Contents of the first (...) at or after pos, nesting respected; None when there is none."""
    start = clause.find("(", pos)
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(clause)):
        if clause[i] == "(":
            depth += 1
        elif clause[i] == ")":
            depth -= 1
            if depth == 0:
                return clause[start + 1:i]
    return clause[start + 1:]  # never closed: take the rest


def _fallback_text(clause):
    """The clause with its ids removed, then the leftovers tidied: parentheses that held only ids (or nothing),
    a space before , ; : and separators dangling at either end. A real "()" glued to a word ("resolve()") stays."""
    t = re.sub(r"\(\s*" + ID_RUN + r"\s*\)", " ", clause)
    t = ID_RUN_RE.sub(" ", t)
    t = re.sub(r"(?<!\w)\(\s*\)", " ", t)
    t = re.sub(r"\s+([,;:).])", r"\1", _squash(t))  # "(a with )" -> "(a with)", "after ." -> "after."
    t = re.sub(r"[,;:]+(?=[.)]|$)", "", t)  # "(notes for:)" -> "(notes for)"
    return t.strip(SEPARATORS)


def _outside_parens(clause):
    """The clause with every balanced (...) group blanked out (same length); an unclosed "(" blanks nothing."""
    chars, opens = list(clause), []
    for i, ch in enumerate(clause):
        if ch == "(":
            opens.append(i)
        elif ch == ")" and opens:
            for j in range(opens.pop(), i + 1):
                chars[j] = " "
    return "".join(chars)


def make_decision(clause, time):
    """{time, who, verdict, text} for one clause (its step ids are found separately).

    who comes from the words outside parentheses only: a role named inside the note ("the senior-coder's files")
    is something the note talks about, not the speaker."""
    role = ROLE_RE.search(_outside_parens(clause))
    verdict_m = UPPER_RE.search(clause) or LOWER_RE.search(clause)
    inner = _paren_after(clause, verdict_m.end()) if verdict_m else None
    if inner is None:
        inner = _fallback_text(clause)
    return {"time": time, "who": role.group(1).lower() if role else "planner",
            "verdict": verdict_m.group(1) if verdict_m else "note", "text": _clip(_squash(inner))}


def build_board(text, hide_text=False):
    """Kanban data for one plan: {title, progress: {done, total}, columns: [{key, label, cards}]}.

    hide_text blanks the plan title, every card title and every decision text; who, verdict, time and ids stay.
    """
    title, steps, log = parse_steps_and_log(text)
    cards, by_id = [], {}
    for st in steps:
        status = st["raw_status"] if st["raw_status"] in COLUMN_KEYS else "todo"
        card = {"id": st["id"], "title": "" if hide_text else st["title"], "risk": st["risk"], "agent": st["agent"],
                "status": status, "raw_status": st["raw_status"], "holder": _holder(status, st["agent"]),
                "decisions": [], "latest": None}
        cards.append(card)
        by_id.setdefault(card["id"], []).append(card)

    for line in log:
        m = TIME_RE.match(line)
        time, rest = (m.group(1), line[m.end():]) if m else ("", line)
        for clause in split_clauses(rest):
            ids = resolve_ids(step_ids(clause), by_id)
            if not ids:
                continue
            decision = make_decision(clause, time)
            if hide_text:
                decision["text"] = ""
            for i in ids:
                for card in by_id[i]:
                    card["decisions"].append(dict(decision))

    for card in cards:
        card["decisions"] = card["decisions"][-MAX_DECISIONS:]
        card["latest"] = card["decisions"][-1]["verdict"] if card["decisions"] else None
    return {"title": "" if hide_text else title,
            "progress": {"done": sum(1 for c in cards if c["status"] == "done"), "total": len(cards)},
            "columns": [{"key": key, "label": label, "cards": [c for c in cards if c["status"] == key]}
                        for key, label in COLUMNS]}
