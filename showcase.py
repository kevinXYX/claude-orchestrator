"""The real-work showcase page: what the orchestrator dev team did, per project, with client work masked.

`python cco.py showcase` reads <orchestrator home>/showcase.json, counts plans and subagent runs per project and writes
one self-contained HTML page outside the repo. Client projects show an alias and counts only. A leak guard checks the
finished page and refuses to write it if anything identifying slipped through. Stdlib only.
"""
import html
import json
import os
import re
import sys
import tempfile
from collections import Counter
from datetime import date, datetime, timedelta, timezone

ROLES = ("scout", "coder", "senior-coder", "reviewer", "design-reviewer", "final-reviewer")
VERDICTS = ("PASS", "FIX", "ESCALATE")
STATUSES = ("DONE", "PARTIAL", "BLOCKED")
OUTCOMES = {"reviewer": VERDICTS, "design-reviewer": VERDICTS, "final-reviewer": VERDICTS,
            "coder": STATUSES, "senior-coder": STATUSES}
HIDDEN = "(title hidden)"
DEFAULT_RECENT = 5
STEP_HEADER = re.compile(r"^###[ \t]+S\d+")
STATUS_LINE = re.compile(r"^\s*\**status\**\s*:\s*\**\s*([A-Za-z]+)", re.I)
DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/]")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
BRIEF_SCAN_LINES = 20  # a subagent's brief is its first user record; look no further than this for it


class ShowcaseError(Exception):
    """Something that stops the page; the message is safe to print (it never echoes configured names)."""


class ConfigError(ShowcaseError):
    pass


# ---------------------------------------------------------------- config

def _text(value):
    return value.strip() if isinstance(value, str) else ""


def load_config(path):
    """Read and validate showcase.json; returns {"title", "recent", "projects": [{alias, show_titles, plans}], "never_show"}."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"{path} does not exist")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{path} could not be read as JSON ({exc})")
    if not isinstance(data, dict):
        raise ConfigError("the config must be a JSON object with title, projects and never_show")
    title = _text(data.get("title"))
    if not title or len(title) > 120:
        raise ConfigError('"title" must be a text of 1 to 120 characters')
    recent = data.get("recent", DEFAULT_RECENT)
    if isinstance(recent, bool) or not isinstance(recent, int) or not 1 <= recent <= 100:
        raise ConfigError('"recent" must be a whole number from 1 to 100')
    raw_projects = data.get("projects")
    if not isinstance(raw_projects, list) or not raw_projects:
        raise ConfigError('"projects" must be a list with at least one project')
    projects, aliases, folders = [], set(), set()
    for n, item in enumerate(raw_projects, 1):
        if not isinstance(item, dict):
            raise ConfigError(f"projects[{n}] must be an object")
        alias = _text(item.get("alias"))
        if not alias or len(alias) > 60:
            raise ConfigError(f'projects[{n}]."alias" must be a text of 1 to 60 characters')
        if alias.lower() in aliases:
            raise ConfigError(f"projects[{n}]: two projects share an alias")
        aliases.add(alias.lower())
        show = item.get("show_titles", False)
        if not isinstance(show, bool):
            raise ConfigError(f'projects[{n}]."show_titles" must be true or false')
        plans = item.get("plans")
        if not isinstance(plans, list) or not plans:
            raise ConfigError(f'projects[{n}]."plans" must be a list of plan folder names')
        clean = []
        for folder in plans:
            name = _text(folder)
            if not name or name in (".", "..") or re.search(r'[\\/:*?"<>|]', name):
                raise ConfigError(f'projects[{n}]."plans" entries must be plain folder names under the orchestrator plans folder')
            if name.lower() in folders:
                raise ConfigError(f"projects[{n}]: a plan folder is listed twice")
            folders.add(name.lower())
            clean.append(name)
        projects.append({"alias": alias, "show_titles": show, "plans": clean})
    never = data.get("never_show", [])
    if not isinstance(never, list) or any(not _text(x) for x in never) or len(never) > 200:
        raise ConfigError('"never_show" must be a list of non-empty texts')
    return {"title": title, "recent": recent, "projects": projects, "never_show": [_text(x) for x in never]}


# ---------------------------------------------------------------- leak guard

def _entry_re(entry):
    """Case-insensitive pattern for one deny entry; entries of 4 characters or fewer match whole words only.

    The words of a multi-word entry may be separated by any whitespace (several spaces, a non-breaking space, a line break).
    """
    word = r"A-Za-z0-9_"
    body = r"\s+".join(re.escape(w) for w in entry.split()) or re.escape(entry)
    if len(entry) <= 4:
        return re.compile(rf"(?<![{word}]){body}(?![{word}])", re.I)
    return re.compile(body, re.I)


def build_deny_list(cfg, home):
    """[(reason, pattern)]: what must never appear in the page. Reasons name the kind, never the matched text."""
    deny = []
    for n, entry in enumerate(cfg.get("never_show") or [], 1):
        if entry.strip():
            deny.append((f"never_show entry {n} appears in the page", _entry_re(entry.strip())))
    for n, proj in enumerate(cfg["projects"], 1):
        if not proj["show_titles"]:
            for folder in proj["plans"]:
                deny.append((f"the plan folder name of client project {n} appears in the page", _entry_re(folder)))
    path = (home or "").strip().rstrip("\\/")
    if path:
        for variant in dict.fromkeys((path.replace("/", "\\"), path.replace("\\", "/"))):
            deny.append(("the home folder path appears in the page", _entry_re(variant)))
        user = re.split(r"[\\/]", path)[-1].strip()
        if user:
            deny.append(("the user name from the home path appears in the page", _entry_re(user)))
    deny.append(("a file path with a drive letter appears in the page", DRIVE_PATH))
    deny.append(("an e-mail address appears in the page", EMAIL))
    return deny


def leak_check(text, deny):
    """The reason of the first deny-list hit in `text` (raw or HTML-unescaped), else None."""
    for variant in dict.fromkeys((text, html.unescape(text))):
        for reason, pattern in deny:
            if pattern.search(variant):
                return reason
    return None


def visible_title(title, deny):
    """The title as shown: "(title hidden)" when it hits the deny list, clipped when long."""
    if leak_check(title, deny):
        return HIDDEN
    return title if len(title) <= 120 else title[:117] + "..."


def inside(path, folder):
    a, b = (os.path.normcase(os.path.realpath(p)) for p in (path, folder))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:  # another drive
        return False


# ---------------------------------------------------------------- plans

def parse_plan(path):
    """Title, date (from the file-name prefix), step count and steps done of one plan file."""
    name = os.path.basename(path)
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    title, steps, cur, fenced = "", [], None, False
    for line in lines:
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if not title and line.startswith("# "):
            title = line[2:].strip()
        elif STEP_HEADER.match(line):
            cur = {"done": False, "seen": False}
            steps.append(cur)
        elif line.startswith("## ") or line.startswith("### "):
            cur = None
        elif cur is not None and not cur["seen"]:
            m = STATUS_LINE.match(line)
            if m:
                cur["seen"] = True
                cur["done"] = m.group(1).lower() == "done"
    day = None
    m = re.match(r"(\d{4}-\d{2}-\d{2})", name)
    if m:
        try:
            day = date.fromisoformat(m.group(1)).isoformat()
        except ValueError:
            pass
    return {"name": name, "date": day, "title": title or "(untitled)",  # never the file name
            "steps": len(steps), "done": sum(1 for s in steps if s["done"])}


def project_tasks(orch, folders):
    """(tasks, missing folders): plan files with step headers; briefs, handoffs, .bak files and non-.md files are skipped."""
    tasks, missing = [], 0
    for folder in folders:
        d = os.path.join(orch, "plans", folder)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            missing += 1
            continue
        for name in names:
            low = name.lower()
            path = os.path.join(d, name)
            if not low.endswith(".md") or ".bak" in low or not os.path.isfile(path):
                continue
            try:
                info = parse_plan(path)
            except OSError:
                continue
            if info["steps"]:
                tasks.append({**info, "folder": folder, "runs": Counter(), "reviews": Counter(), "final": None,
                              "_final_key": None})
    return tasks, missing


# ---------------------------------------------------------------- transcripts

def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def read_brief(path):
    """(timestamp, text) of a subagent's brief: its first user record. Reads only the first few lines."""
    with open(path, "rb") as fh:
        for n, raw in enumerate(fh):
            if n >= BRIEF_SCAN_LINES:
                break
            if b'"user"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("type") == "user":
                return o.get("timestamp"), _content_text((o.get("message") or {}).get("content"))
    return None, ""


def read_outcome(path, outcome_of):
    """The outcome a graded agent handed back: the SubagentHandback message, else the last plain-text verdict."""
    handbacks, last_text, seen = [], None, set()
    with open(path, "rb") as fh:
        for raw in fh:
            if b'"assistant"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict) or o.get("type") != "assistant":
                continue
            content = (o.get("message") or {}).get("content")
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                handback, found = outcome_of(c)
                if found and handback and c.get("id") not in seen:
                    seen.add(c.get("id"))
                    handbacks.append(found)
                elif found and not handback:
                    last_text = found
    return handbacks[-1] if handbacks else last_text


def parse_ts(ts):
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _read_agent_type(path):
    try:
        with open(path[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return meta.get("agentType") if isinstance(meta, dict) else None


def _plan_path_re(folder, filename=None):
    """orchestrator/plans/<folder>/ (or ...<folder>/<file>), either slash style, doubled backslashes allowed.

    The file name must end there: not followed by a letter, digit, _ or -, nor by a period that starts more name
    (x.md.bak, x.md-old are other files; "x.md." closing a sentence is still x.md).
    """
    sep = r"[\\/]+"
    tail = re.escape(filename) + r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_])" if filename else r"[\\/]"
    return re.compile(rf"(?<![\w-])orchestrator{sep}plans{sep}{re.escape(folder)}{sep if filename else ''}{tail}", re.I)


def collect(cfg, orch, claude, days=None, outcome_of=None):
    """Per-project plan and agent-run counts. `days` keeps only runs from the last N days (by transcript timestamp)."""
    if outcome_of is None:
        import cco
        outcome_of = cco.block_outcome
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None
    projects, folder_res = [], []
    for pi, item in enumerate(cfg["projects"]):
        tasks, missing = project_tasks(orch, item["plans"])
        tasks.sort(key=lambda t: (t["date"] or "", t["name"].lower(), t["folder"].lower()))
        for n, task in enumerate(tasks, 1):
            task["n"] = n
        projects.append({
            "alias": item["alias"], "own": item["show_titles"], "tasks": len(tasks),
            "steps": sum(t["steps"] for t in tasks), "done": sum(t["done"] for t in tasks),
            "first_task": min((t["date"] for t in tasks if t["date"]), default=None),
            "last_task": max((t["date"] for t in tasks if t["date"]), default=None),
            "missing_folders": missing, "task_list": tasks[::-1],
            "runs": Counter(), "agent_runs": 0, "outcomes": {role: Counter() for role in OUTCOMES},
            "first_run": None, "last_run": None,
            "_task_res": [(t, _plan_path_re(t["folder"], t["name"])) for t in tasks],
        })
        folder_res += [(pi, _plan_path_re(folder)) for folder in item["plans"]]

    root = os.path.join(claude, "projects")
    for dirpath, _, files in os.walk(root):
        if "subagents" not in os.path.relpath(dirpath, root).split(os.sep):
            continue
        for fn in sorted(files):
            if not fn.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                mtime = os.path.getmtime(path)
                if cutoff and mtime < cutoff.timestamp():
                    continue
                ts, brief = read_brief(path)
                hit = None  # (position in the brief, project index): the folder named first wins
                for pi, rx in folder_res:
                    m = rx.search(brief)
                    if m and (hit is None or m.start() < hit[0]):
                        hit = (m.start(), pi)
                if hit is None:
                    continue  # not one of the configured projects: nothing else is read, counted or shown
                run_dt = parse_ts(ts) or datetime.fromtimestamp(mtime, timezone.utc)
                if cutoff and run_dt < cutoff:
                    continue
                agent = _read_agent_type(path)
                role = agent if agent in ROLES else "other"
                outcome = read_outcome(path, outcome_of) if role in OUTCOMES else None
            except OSError:
                continue
            proj = projects[hit[1]]
            if outcome not in OUTCOMES.get(role, ()):
                outcome = None
            day = run_dt.astimezone(timezone.utc).date().isoformat()
            proj["runs"][role] += 1
            proj["agent_runs"] += 1
            if outcome:
                proj["outcomes"][role][outcome] += 1
            proj["first_run"] = min(proj["first_run"] or day, day)
            proj["last_run"] = max(proj["last_run"] or day, day)
            task = None  # the task whose plan file the brief names, the first one named
            for candidate, rx in proj["_task_res"]:
                m = rx.search(brief)
                if m and (task is None or m.start() < task[0]):
                    task = (m.start(), candidate)
            if task:
                row = task[1]
                row["runs"][role] += 1
                if role == "reviewer" and outcome:
                    row["reviews"][outcome] += 1
                if role == "final-reviewer" and outcome and (row["_final_key"] is None or (run_dt, path) >= row["_final_key"]):
                    row["_final_key"] = (run_dt, path)
                    row["final"] = outcome

    for proj in projects:
        del proj["_task_res"]
        proj["recent"] = proj["task_list"][:cfg["recent"]]
    runs = [p for p in projects if p["first_run"]]
    reviews = Counter()
    for p in projects:
        reviews.update(p["outcomes"]["reviewer"])
    return {"projects": projects, "totals": {
        "projects": len(projects), "tasks": sum(p["tasks"] for p in projects), "steps": sum(p["steps"] for p in projects),
        "done": sum(p["done"] for p in projects), "agent_runs": sum(p["agent_runs"] for p in projects),
        "reviews": reviews, "first_run": min((p["first_run"] for p in runs), default=None),
        "last_run": max((p["last_run"] for p in runs), default=None)}}


# ---------------------------------------------------------------- page

CSS = """
*{box-sizing:border-box}
:root{color-scheme:light dark;--bg:#f5f6f8;--fg:#1c2128;--muted:#59636e;--card:#ffffff;--line:#d8dde3;--chip:#eef1f5;--ok:#1a7f37;--bad:#b42318;--warn:#8a5a00}
@media (prefers-color-scheme:dark){:root{--bg:#0e1116;--fg:#e6e9ee;--muted:#9aa4af;--card:#161b22;--line:#2b323b;--chip:#202730;--ok:#4ac26b;--bad:#ff7b72;--warn:#e3b341}}
body{margin:0;background:var(--bg);color:var(--fg);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-size:16px;line-height:1.5}
main{max-width:1120px;margin:0 auto;padding:28px 20px 48px}
h1{font-size:2rem;line-height:1.2;margin:0 0 8px;overflow-wrap:anywhere}
.intro{color:var(--muted);margin:0 0 20px;max-width:72ch}
.legend{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:8px 22px;margin:0 0 20px;padding:14px 16px;background:var(--card);border:1px solid var(--line);border-radius:12px;font-size:.92rem}
.legend b{display:block}
.totals{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:0 0 24px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px;min-width:0}
.tile b{display:block;font-size:1.6rem;line-height:1.2}
.tile span{color:var(--muted);font-size:.85rem}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,430px),1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;min-width:0}
.head{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;margin-bottom:12px}
.head h2{font-size:1.25rem;margin:0;overflow-wrap:anywhere}
.badge{font-size:.75rem;padding:2px 10px;border-radius:999px;border:1px solid var(--line);background:var(--chip);color:var(--muted)}
.badge.own{color:var(--ok);border-color:var(--ok)}
.badge.client{color:var(--warn);border-color:var(--warn)}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}
.stats .tile{padding:8px 10px}
.stats .tile b{font-size:1.35rem}
dl.kv{display:grid;grid-template-columns:max-content 1fr;gap:3px 14px;margin:0 0 6px;font-size:.92rem}
dl.kv dt{color:var(--muted)}
dl.kv dd{margin:0}
h3{font-size:.78rem;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:16px 0 6px}
table{width:100%;border-collapse:collapse;font-size:.9rem}
th,td{text-align:left;padding:5px 6px 5px 0;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th{color:var(--muted);font-weight:600}
td.n{width:3.5em}
.note{color:var(--muted);font-size:.88rem;margin:8px 0 0}
ul.tasks{list-style:none;margin:0;padding:0}
li.task{padding:8px 0;border-top:1px solid var(--line)}
li.task:first-child{border-top:0}
.row1{display:flex;flex-wrap:wrap;gap:2px 10px}
.date{color:var(--muted);font-variant-numeric:tabular-nums}
.label{font-weight:600;overflow-wrap:anywhere;min-width:0}
.steps{margin-left:auto;color:var(--muted);font-size:.9rem}
.meta{color:var(--muted);font-size:.85rem}
.meta b{font-weight:700}
.pass{color:var(--ok)}
.fix{color:var(--bad)}
.esc{color:var(--warn)}
footer{margin-top:28px;color:var(--muted);font-size:.85rem;max-width:84ch}
footer p{margin:0 0 8px}
@media (max-width:480px){main{padding:18px 12px 36px}h1{font-size:1.5rem}.card{padding:14px}.steps{margin-left:0}.stats{gap:6px}}
"""

LEGEND = (("planner", "the main session; plans and assigns the steps"), ("scout", "finds the code to change"),
          ("coder", "routine steps, tests first"), ("senior-coder", "high-risk steps"),
          ("reviewer", "checks every step"), ("design-reviewer", "checks screens"),
          ("final-reviewer", "the final gate over the whole change"))


def _span(a, b):
    if a and b and a != b:
        return f"{a} to {b}"
    return a or b or "-"


def _verdict_class(word):
    return {"PASS": "pass", "DONE": "pass", "FIX": "fix", "BLOCKED": "fix", "ESCALATE": "esc", "PARTIAL": "esc"}.get(word, "")


def _role_cell(role, counts):
    keys = OUTCOMES.get(role)
    if not keys:
        return "-"
    return " &middot; ".join(f"{k} {counts[k]}" for k in keys)


def _percent(part, whole):
    return f"{100 * part / whole:.0f}%" if whole else "-"


def _task_row(task, own, deny):
    e = html.escape
    label = visible_title(task["title"], deny) if own else f"Task {task['n']}"
    meta = []
    if task["runs"]:
        order = [r for r in ROLES if task["runs"][r]] + (["other"] if task["runs"]["other"] else [])
        meta.append("agent runs " + e(", ".join(f"{r} {task['runs'][r]}" for r in order)))
    if sum(task["reviews"].values()):
        meta.append("reviews " + " &middot; ".join(f"{k} {task['reviews'][k]}" for k in VERDICTS))
    if task["final"]:
        meta.append(f'final gate <b class="{_verdict_class(task["final"])}">{e(task["final"])}</b>')
    lines = "".join(f'<div class="meta">{m}</div>' for m in meta)
    return (f'<li class="task"><div class="row1"><span class="date">{e(task["date"] or "undated")}</span>'
            f'<span class="label">{e(label)}</span>'
            f'<span class="steps">{task["done"]}/{task["steps"]} steps done</span></div>{lines}</li>')


def _card(proj, deny):
    e = html.escape
    badge = '<span class="badge own">own product</span>' if proj["own"] else '<span class="badge client">client, masked</span>'
    out = [f'<section class="card"><div class="head"><h2>{e(proj["alias"])}</h2>{badge}</div>',
           '<div class="stats">'
           f'<div class="tile"><b>{proj["tasks"]}</b><span>tasks</span></div>'
           f'<div class="tile"><b>{proj["steps"]}</b><span>steps</span></div>'
           f'<div class="tile"><b>{proj["done"]}</b><span>steps done</span></div></div>',
           '<dl class="kv">'
           f'<dt>Plans dated</dt><dd>{e(_span(proj["first_task"], proj["last_task"]))}</dd>'
           f'<dt>Agent runs</dt><dd>{proj["agent_runs"]}'
           + (f' ({e(_span(proj["first_run"], proj["last_run"]))})' if proj["agent_runs"] else "")
           + "</dd></dl>"]
    if proj["agent_runs"]:
        rows = []
        for role in ROLES + ("other",):
            if proj["runs"][role]:
                cell = _role_cell(role, proj["outcomes"].get(role, Counter()))
                rows.append(f"<tr><td>{role}</td><td class=\"n\">{proj['runs'][role]}</td><td>{cell}</td></tr>")
        out.append("<h3>Agent runs by role</h3><table><tr><th>Role</th><th>Runs</th><th>Outcomes</th></tr>"
                   + "".join(rows) + "</table>")
        rev = proj["outcomes"]["reviewer"]
        reviewed = sum(rev.values())
        if reviewed:
            out.append(f'<p class="note">Step reviews: {rev["FIX"]} of {reviewed} sent work back for a fix '
                       f'({_percent(rev["FIX"], reviewed)}).</p>')
    else:
        out.append('<p class="note">No agent transcripts matched this project.</p>')
    if proj["recent"]:
        out.append('<h3>Recent tasks</h3><ul class="tasks">'
                   + "".join(_task_row(t, proj["own"], deny) for t in proj["recent"]) + "</ul>")
    out.append("</section>")
    return "".join(out)


def render(cfg, data, deny, generated=None, days=None):
    """The whole page as one HTML string. Every dynamic text goes through html.escape."""
    e = html.escape
    tot = data["totals"]
    generated = generated or date.today().isoformat()
    reviews = sum(tot["reviews"].values())
    tiles = ((tot["projects"], "projects"), (tot["tasks"], "tasks"), (f"{tot['done']} of {tot['steps']}", "steps done"),
             (tot["agent_runs"], "agent runs"),
             (_percent(tot["reviews"]["FIX"], reviews), f"step reviews sent back ({tot['reviews']['FIX']} of {reviews})"))
    strip = "".join(f'<div class="tile"><b>{e(str(b))}</b><span>{e(s)}</span></div>' for b, s in tiles)
    legend = "".join(f"<div><b>{e(role)}</b>{e(text)}</div>" for role, text in LEGEND)
    covers = (f"run counts cover {tot['first_run']} to {tot['last_run']}" if tot["first_run"]
              else "no agent runs were found")
    window = f" Only runs from the last {days} days are counted." if days else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(cfg["title"])}</title><style>{CSS}</style></head>
<body><main>
<h1>{e(cfg["title"])}</h1>
<p class="intro">Planner, coders and reviewers from my Claude orchestrator, on real projects. Client projects are masked: no names, titles, files or code.</p>
<div class="legend">{legend}</div>
<div class="totals">{strip}</div>
<div class="cards">{"".join(_card(p, deny) for p in data["projects"])}</div>
<footer>
<p>How this was counted. A task is a plan file with step headings; briefs and handoffs without steps are not counted. An agent run is a subagent transcript whose brief names the project's plan; runs that name no listed project are ignored. A task row counts the runs whose brief names that plan file. The planner is the main session and has no run count.</p>
<p>Transcripts older than Claude Code's retention are gone, so {e(covers)}.{e(window)} Generated {e(generated)}.</p>
</footer>
</main></body></html>
"""


# ---------------------------------------------------------------- command

def _fail(message, example=None):
    print(f"showcase not written: {message}", file=sys.stderr)
    if example:
        print(f"Example config: {example}", file=sys.stderr)
    return 2


def run(orch, claude, repo, days=None, out=None, outcome_of=None):
    """Write the page; returns the exit code (0 written, 2 refused). `orch`, `claude` and `repo` are explicit so tests use temp homes."""
    example = os.path.join(repo, "docs", "showcase.example.json")
    if days is not None and days < 1:
        return _fail("--days must be 1 or more")
    out_path = os.path.abspath(out) if out else os.path.join(orch, "showcase", "index.html")
    if inside(out_path, repo):
        return _fail("--out is inside the repo folder; write the page somewhere outside it")
    try:
        cfg = load_config(os.path.join(orch, "showcase.json"))
    except ConfigError as exc:
        return _fail(str(exc), example)
    data = collect(cfg, orch, claude, days, outcome_of)
    deny = build_deny_list(cfg, os.path.dirname(os.path.abspath(claude)))
    page = render(cfg, data, deny, days=days)
    reason = leak_check(page, deny)
    if reason:
        return _fail(reason)
    folder = os.path.dirname(out_path)
    tmp = None
    try:
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".showcase-", suffix=".tmp", dir=folder)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(page)
        os.replace(tmp, out_path)
    except OSError as exc:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
        return _fail(f"could not write the page ({exc.strerror or 'file error'})")
    print(f"showcase: {out_path}")
    for proj in data["projects"]:
        kind = "own product" if proj["own"] else "client, masked"
        print(f"  {proj['alias']} ({kind}): {proj['tasks']} tasks, {proj['steps']} steps ({proj['done']} done), "
              f"{proj['agent_runs']} agent runs")
        if proj["missing_folders"]:
            print(f"warning: {proj['alias']}: {proj['missing_folders']} plan folder(s) not found under {orch}", file=sys.stderr)
    return 0
