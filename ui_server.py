"""Local dashboard for claude-orchestrator: projects, plans, live agents, usage, headless runs.

Started by `python cco.py ui`. Listens on 127.0.0.1 only; every POST needs the page's token.
"""
import base64
import binascii
import glob
import itertools
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import webbrowser
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import cco
import notify
import run_git
import task_queue
from team import loan_crm, tool_names

sys.path.insert(0, os.path.join(cco.REPO, "hooks"))
os.environ.setdefault("CCO_HOME", cco.ORCH)  # share limits.json and config with the installed hooks, not the repo copy
from cost_guard import last_main_usage, lines_reversed  # noqa: E402
import limits as plan_limits  # noqa: E402

log = logging.getLogger("cco.ui")

PROJECTS = os.path.join(cco.CLAUDE, "projects")
PLANS = os.path.join(cco.ORCH, "plans")
RUNS = os.path.join(cco.ORCH, "runs")
ACTIVE_SECONDS = 120
IMAGE_EXT = {".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
MAX_IMAGES, MAX_IMAGE_BYTES, MAX_BODY_BYTES = 10, 10 * 1024 * 1024, 150 * 1024 * 1024
# Variables that tie a process to the Claude Code session that launched it.
SESSION_ENV = {"CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_EFFORT",
               "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
               "CLAUDE_PID", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_CODE_EXECPATH",
               "CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING", "CLAUDE_CODE_BRIDGE_SESSION_ID"}

PLAN_PROMPT = """Use the orchestrate skill for the task below. This run was started from the orchestrator dashboard; it is headless, so you can't ask me questions while it runs. Leave unrelated notices (such as connector sign-in status) out of your summaries.
Phase 1 only: scope the work with scout and write the plan file. Don't dispatch any coder yet.
Finish with a short summary: the plan file path, the steps, and each decision you need from me with your recommended choice.

Task:
{task}"""
EXECUTE_PROMPT = """The plan is approved.{notes}
Execute it with the orchestrate skill: dispatch the coders, review every step, run the final gate. Keep the plan file's statuses and log current as you go.
For any decision the plan left open, use your recommended choice unless my notes say otherwise, and record it in the plan log. {commit}"""
CONTINUE_PROMPT = {
    "plan": "Continue phase 1 (planning only) from where it stopped. Re-read the plan file if it exists, finish the plan, then stop and summarize it as before. Don't dispatch any coder.",
    "execute": "Continue the task from where it stopped. Re-read the plan file first. If a step was in progress when the run stopped, check git status and git diff for partial changes, then finish or redo that step before moving on. Keep the plan file's statuses and log current. {commit}",
}
RUNNING = ("planning", "executing", "running", "pausing")
PAUSE_DIR = os.path.join(cco.ORCH, "pause")
DESIGNS = os.path.join(cco.ORCH, "designs")
FULL_PROMPT = """Use the orchestrate skill for the task below. This run was started from the orchestrator dashboard; it is headless, so you can't ask me questions while it runs. Leave unrelated notices (such as connector sign-in status) out of your summaries.
Plan it, then execute it without waiting for approval. For decisions that would normally be mine, take the conservative choice, record it in the plan log, and list it in your final summary. {commit}

Task:
{task}"""

# Bot team runs (the demo loan pipeline): a Head of Staff session with only the loan MCP tools and its specialist subagents.
TEAM_JOBS = {"sweep": "Run the morning pipeline sweep.", "briefing": "Run the daily briefing."}  # job -> its task
TEAM_JOB_LABELS = {"sweep": "morning sweep", "briefing": "daily briefing"}
TEAM_TRIGGERS = ("manual", "scheduled", "catch-up", "retry")
TEAM_TASK = TEAM_JOBS["sweep"]
TEAM_SYSTEM_PROMPT = ("You are the Head of Staff for a demo loan pipeline. Use the head-of-staff skill in this workspace "
                      "and follow it exactly. All data is fictional demo data.")
TEAM_CONTINUE_PROMPT = ("Continue the morning pipeline sweep from where it stopped. Follow the head-of-staff skill. Check "
                        "list_actions before you queue or send anything, so nothing is queued or sent twice.")
TEAM_CONTINUE_PROMPTS = {"sweep": TEAM_CONTINUE_PROMPT,
                         "briefing": ("Continue the daily briefing from where it stopped. Follow the head-of-staff skill. "
                                      "If this run already saved the briefing, don't save it again.")}
TEAM_TOOLS = tool_names.TOOLS  # the loan MCP server registers exactly these (a test checks it)
TEAM_ALLOWED = [f"mcp__loan__{t}" for t in TEAM_TOOLS] + ["Agent", "Task", "Skill"]
TEAM_BUILTIN_TOOLS = ["Task", "Skill"]  # --tools: the only built-in tools the session has (Task is what dispatches agents)
# PowerShell and the browser are denied too: the user's global settings turn Claude in Chrome on and pre-approve its tools
TEAM_DISALLOWED = ["Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Read", "Glob", "Grep", "PowerShell",
                   "mcp__claude-in-chrome"]
TEAM_NOTE_MAX = 500
_team_lock = threading.RLock()  # one bot team run at a time: held from the "is one running" check until the launch
TEAM_SCHEDULES = (
    {"id": "daily-briefing", "name": "Founder's daily briefing", "job": "briefing", "days": "mon-fri", "time": "07:45",
     "tz": "Australia/Brisbane", "enabled": False},
    {"id": "morning-sweep", "name": "Morning pipeline sweep", "job": "sweep", "days": "mon-fri", "time": "08:30",
     "tz": "Australia/Brisbane", "enabled": False},
)
TEAM_DEFAULTS = {"workspace": os.path.join(cco.REPO, "team", "workspace"), "db": "", "head_model": "sonnet",
                 "budget_usd": 2.0, "approver_name": "Dashboard user", "daily_budget_usd": 5.0, "grace_minutes": 15,
                 "catchup_hours": 6, "retry_delay_seconds": 120, "max_attempts": 2, "scheduler": True,
                 "schedules": [dict(s) for s in TEAM_SCHEDULES]}

def load_token():
    """One token per install, kept on disk, so open dashboard tabs keep working across restarts."""
    path = os.path.join(cco.ORCH, "ui_token")
    try:
        with open(path, encoding="utf-8") as f:
            token = f.read().strip()
        if len(token) >= 24:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    os.makedirs(cco.ORCH, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(token)
    return token


TOKEN = load_token()
PORT = 8765
_cache, _lock = {}, threading.Lock()
USAGE = {"at": 0, "by_project": {}, "outcomes_by_project": {}, "error": None}
PROCS = {}
_rendered = {}


def cached(key, stamp, fn):
    hit = _cache.get(key)
    if hit and hit[0] == stamp:
        return hit[1]
    value = fn()
    _cache[key] = (stamp, value)
    return value


def norm(path):
    return os.path.normcase(os.path.normpath(path or ""))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- transcripts

def main_transcripts(pdir):
    out = []
    for e in os.scandir(pdir):
        if e.is_file() and e.name.endswith(".jsonl"):
            out.append((e.stat().st_mtime, e.path))
    return sorted(out, reverse=True)


def first_field(path, field, limit=300):
    needle = f'"{field}"'.encode()
    try:
        with open(path, "rb") as f:
            for i, raw in enumerate(f):
                if i >= limit:
                    break
                if needle in raw:
                    try:
                        value = json.loads(raw).get(field)
                    except ValueError:
                        continue
                    if value:
                        return value
    except OSError:
        pass
    return None


def project_cwd(name):
    def find():
        for _, path in main_transcripts(os.path.join(PROJECTS, name))[:5]:
            cwd = first_field(path, "cwd")
            if cwd:
                return cwd
        return None
    return cached(("cwd", name), None, find) or name


def task_text(content):
    """The user's words from a first message: text blocks only, and for dashboard runs the task under our wrapper."""
    if isinstance(content, list):
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    text = (content or "").strip() if isinstance(content, str) else ""
    if text.startswith("Use the orchestrate skill for the task below.") and "\nTask:\n" in text:
        text = text.split("\nTask:\n", 1)[1].strip()
    return text.split("\n", 1)[0].strip()


def session_title(path):
    def find():
        for raw in lines_reversed(path):
            if b'"ai-title"' in raw:
                try:
                    return json.loads(raw).get("aiTitle")
                except ValueError:
                    continue
        try:
            with open(path, "rb") as f:
                for i, raw in enumerate(f):
                    if i > 200:
                        break
                    if b'"type":"user"' in raw:
                        text = task_text((json.loads(raw).get("message") or {}).get("content"))
                        if text and not text.startswith(("<", "[", "Another Claude session")):
                            return text[:90]
        except (OSError, ValueError):
            pass
        return None
    return cached(("title", path), int(time.time() // 60), find) or "(untitled session)"


def subagent_files(pdir, sid):
    base = os.path.join(pdir, sid, "subagents")
    return glob.glob(os.path.join(base, "agent-*.jsonl")) + glob.glob(os.path.join(base, "workflows", "*", "agent-*.jsonl"))


def tool_summary(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    if name in ("Agent", "Task"):
        text = f"{inp.get('subagent_type') or 'agent'}: {inp.get('description') or ''}"
        return text + (f" [{inp['model']}]" if inp.get("model") else "")
    if name in ("Bash", "PowerShell"):
        return (inp.get("command") or "")[:220]
    if name == "SubagentHandback":
        return (inp.get("message") or "").strip().split("\n")[0][:220]
    for key in ("file_path", "notebook_path", "path", "pattern", "skill", "url", "query", "to"):
        if inp.get(key):
            return str(inp[key])[:220]
    return ""


def cost_of(model, u):
    pi, po, pr = next(((a, b, c) for p, a, b, c in cco.PRICES if model.startswith(p)), (0, 0, 0))
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5m = cc.get("ephemeral_5m_input_tokens") or (0 if cc else u.get("cache_creation_input_tokens") or 0)
    return ((u.get("input_tokens") or 0) * pi + (w5m * 1.25 + w1h * 2) * pi
            + (u.get("cache_read_input_tokens") or 0) * pr + (u.get("output_tokens") or 0) * po) / 1e6


def parse_subagent(path):
    meta = cco.read_json(path[:-6] + ".meta.json", {}) or {}
    info = {"id": os.path.basename(path)[6:-6], "type": meta.get("agentType") or "agent",
            "description": meta.get("description") or "", "model": None, "started": None, "last": None,
            "requests": 0, "cost": 0.0, "last_action": "", "finished": False, "outcome": None}
    seen = set()
    with open(path, "rb") as f:
        for raw in f:
            if b'"assistant"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            msg = o.get("message") or {}
            if o.get("type") != "assistant" or msg.get("model") == "<synthetic>":
                continue
            info["started"] = info["started"] or o.get("timestamp")
            info["last"] = o.get("timestamp")
            info["model"] = cco.family(msg.get("model") or "")
            if msg.get("id") not in seen and msg.get("usage"):
                seen.add(msg.get("id"))
                info["requests"] += 1
                info["cost"] += cost_of(msg.get("model") or "", msg["usage"])
            blocks = msg.get("content") or []
            for c in blocks:
                if c.get("type") == "tool_use":
                    info["last_action"] = f"{c.get('name')}: {tool_summary(c.get('name'), c.get('input'))}"
                    m = cco.OUTCOME.search((c.get("input") or {}).get("message") or "") if c.get("name") == "SubagentHandback" else None
                    if m:
                        info["outcome"] = m.group(1)
                elif c.get("type") == "text" and c.get("text", "").strip():
                    info["last_action"] = c["text"].strip()[:220]
            info["finished"] = msg.get("stop_reason") == "end_turn" and not any(c.get("type") == "tool_use" for c in blocks)
    return info


def main_events(path, limit=40):
    events = []
    for raw in lines_reversed(path):
        if len(events) >= limit:
            break
        if b'"assistant"' not in raw and b'"user"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        msg, ts = o.get("message") or {}, o.get("timestamp")
        if o.get("type") == "user" and isinstance(msg.get("content"), str) and not o.get("isMeta"):
            events.append({"ts": ts, "kind": "prompt", "text": msg["content"].strip()[:400]})
        elif o.get("type") == "assistant" and msg.get("model") != "<synthetic>":
            for c in reversed(msg.get("content") or []):
                if c.get("type") == "tool_use":
                    events.append({"ts": ts, "kind": "tool", "name": c.get("name"), "text": tool_summary(c.get("name"), c.get("input"))})
                elif c.get("type") == "text" and c.get("text", "").strip():
                    events.append({"ts": ts, "kind": "text", "text": c["text"].strip()[:600]})
    return list(reversed(events[:limit]))


# ---------------------------------------------------------------- plans

def plan_files(project_name):
    d = os.path.join(PLANS, project_name)
    files = glob.glob(os.path.join(d, "*.md")) if os.path.isdir(d) else []
    return sorted(files, key=os.path.getmtime, reverse=True)


def parse_plan(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    plan = {"file": path, "name": os.path.basename(path), "mtime": os.path.getmtime(path),
            "title": os.path.basename(path)[:-3], "goal": "", "steps": [], "log": []}
    step, in_log = None, False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("# ") and plan["title"] == os.path.basename(path)[:-3]:
            plan["title"] = s[2:].strip()
        elif s.lower().startswith("goal:") and not plan["goal"]:
            plan["goal"] = s[5:].strip()
        elif s.startswith("## "):
            in_log = s.lower().startswith("## log")
            step = None
        elif s.startswith("### "):
            m = re.match(r"###\s+(\S+)\s*(.*)$", s)
            rest = m.group(2) if m else ""
            risk = re.search(r"risk:\s*(\w+)", rest, re.I)
            model = re.search(r"model:\s*(\w+)", rest, re.I)
            step = {"id": m.group(1) if m else "?", "title": re.sub(r"\[[^\]]*\]", "", rest).strip(" -:"),
                    "risk": risk.group(1).lower() if risk else "", "model": model.group(1).lower() if model else "",
                    "status": "todo"}
            plan["steps"].append(step)
            in_log = False
        elif in_log and s:
            plan["log"].append(s.lstrip("-* ").strip())
        elif step and re.match(r"status:\s*", s, re.I):
            step["status"] = s.split(":", 1)[1].strip().split()[0].lower() if s.split(":", 1)[1].strip() else "todo"
    plan["log"] = plan["log"][-20:]
    plan["text"] = text
    return plan


# ---------------------------------------------------------------- usage

REPO_REF = re.compile(rb"repos(?:\\|/)+([A-Za-z0-9_.-]+)")
REPO_REFS = {"by_repo": {}}  # repo name (lower) -> [(transcript path, mentions)]
_repo_cache = {"at": 0, "folders": []}


def repo_folders():
    """Git repos directly under the configured project roots (default ~/source/repos)."""
    if time.time() - _repo_cache["at"] < 60:
        return _repo_cache["folders"]
    roots = cco.installed_config().get("project_roots") or ["~/source/repos"]
    found = []
    for root in roots:
        try:
            entries = list(os.scandir(os.path.normpath(os.path.expanduser(root))))
        except OSError:
            continue
        found += [os.path.normpath(e.path) for e in entries if e.is_dir() and not e.name.startswith((".", "_"))
                  and os.path.isdir(os.path.join(e.path, ".git"))]
    _repo_cache.update(at=time.time(), folders=sorted(found, key=str.lower))
    return _repo_cache["folders"]


def build_repo_refs():
    """Find sessions started outside a repo that worked inside it, by counting path mentions."""
    repos = {os.path.basename(p).lower() for p in repo_folders()}
    by_repo = {}
    for e in os.scandir(PROJECTS):
        if not e.is_dir() or os.path.basename(project_cwd(e.name).rstrip("\\/")).lower() in repos:
            continue  # sessions started inside a repo already belong to it
        for m, path in main_transcripts(e.path):
            if time.time() - m > 30 * 86400:
                continue

            def count(path=path):
                hits = {}
                with open(path, "rb") as f:
                    for line in f:
                        if b"repos" in line:
                            for name in REPO_REF.findall(line):
                                name = name.decode("ascii", "ignore").lower()
                                hits[name] = hits.get(name, 0) + 1
                return hits
            for name, n in cached(("refs", path), m, count).items():
                if name in repos and n >= 20:
                    by_repo.setdefault(name, []).append((path, n))
    REPO_REFS.update(by_repo=by_repo, ready=True)


def usage_loop():
    while True:
        try:
            build_repo_refs()
        except Exception as exc:
            USAGE["error"] = f"repo scan: {exc!r}"
        try:
            rows, _, outcomes = cco.scan(datetime.now(timezone.utc) - timedelta(days=7))
            agg = {}
            for r in rows:
                a = agg.setdefault(r["project"], {"total": 0.0, "agent": {}, "model": {}, "session": {}})
                a["total"] += r["cost"]
                for k in ("agent", "model", "session"):
                    a[k][r[k]] = a[k].get(r[k], 0.0) + r["cost"]
            by_outcome = {}
            for o in outcomes:
                by_outcome.setdefault(o["project"], []).append(o)
            USAGE.update(at=time.time(), by_project=agg, outcomes_by_project=by_outcome, error=None)
        except Exception as exc:  # keep the dashboard up; show the error
            USAGE["error"] = repr(exc)
        time.sleep(300)


REVIEW_AGENTS = ("reviewer",)  # step reviews only: design reviews double-count UI steps, the final gate is per plan


def quality(project_key):
    """Reviewer verdicts and worker outcomes for a project over the last 7 days, for the Quality panel."""
    agents = {}
    for o in USAGE["outcomes_by_project"].get(project_key, []):
        if o["agent"] in cco.GRADED:
            bucket = agents.setdefault(o["agent"], {})
            bucket[o["outcome"]] = bucket.get(o["outcome"], 0) + 1
    reviews = sum(sum(agents.get(a, {}).values()) for a in REVIEW_AGENTS)
    fixes = sum(c for a in REVIEW_AGENTS for verdict, c in agents.get(a, {}).items() if verdict != "PASS")
    fix_rate = round(fixes / reviews, 4) if reviews >= 5 else None
    coder_model = ((cco.installed_config().get("roles") or {}).get("coder") or {}).get("model")
    hint = None
    if reviews >= 8 and fix_rate is not None and fix_rate >= 0.4 and "opus" not in (coder_model or ""):
        hint = (f"Reviewers sent back {round(fix_rate * 100)}% of steps this week. If the fixes are about logic "
                "rather than small slips, try Opus for the coder role (Models).")
    else:
        senior = sum(agents.get("senior-coder", {}).values())
        if senior >= 3:
            hint = f"{senior} steps went to the senior coder this week (high risk or escalated)."
    return {"days": 7, "agents": agents, "reviews": reviews, "fix_rate": fix_rate, "hint": hint}


# ---------------------------------------------------------------- API views

def queue_counts():
    counts = {}
    for it in task_queue.items():
        key = norm(it["project_path"])
        counts[key] = counts.get(key, 0) + 1
    return counts


def list_projects():
    counts = queue_counts()
    out = []
    for e in os.scandir(PROJECTS):
        if not e.is_dir() or e.name == "memory":
            continue
        ts = main_transcripts(e.path)
        if not ts:
            continue
        newest_m, newest = ts[0]
        sid = os.path.basename(newest)[:-6]
        sub_m = max((os.path.getmtime(p) for p in subagent_files(e.path, sid)), default=0)
        cwd = project_cwd(e.name)
        out.append({
            "name": e.name, "label": os.path.basename(cwd.rstrip("\\/")) or e.name, "path": cwd,
            "last_active": iso(max(newest_m, sub_m)), "active": time.time() - max(newest_m, sub_m) < ACTIVE_SECONDS,
            "sessions": len(ts), "plans": len(plan_files(os.path.basename(cwd.rstrip("\\/")))),
            "cost_7d": USAGE["by_project"].get(e.name, {}).get("total"), "queue_count": counts.get(norm(cwd), 0),
        })
    seen = {norm(p["path"]) for p in out}
    for path in repo_folders():  # repos with no session of their own still get listed
        if norm(path) in seen:
            continue
        label = os.path.basename(path)
        ref_times = [os.path.getmtime(p) for p, _ in REPO_REFS["by_repo"].get(label.lower(), []) if os.path.exists(p)]
        try:
            git_times = [os.path.getmtime(os.path.join(path, ".git", "index"))]
        except OSError:
            git_times = []
        times = ref_times + git_times
        out.append({"name": "repo:" + path, "label": label, "path": path, "repo_only": True,
                    "last_active": iso(max(times)) if times else "", "sessions": len(ref_times),
                    "active": any(time.time() - t < ACTIVE_SECONDS for t in ref_times),
                    "plans": len(plan_files(label)), "cost_7d": None, "queue_count": counts.get(norm(path), 0)})
    out.sort(key=lambda p: p["last_active"] or "", reverse=True)
    return {"projects": out, "usage_ready": bool(USAGE["at"]), "usage_error": USAGE["error"],
            "refs_ready": REPO_REFS.get("ready", False), "limits": plan_limits.current(), "wrapup_at": plan_limits.threshold()}


def session_entry(path, m, cost_by_session, elsewhere=None):
    pdir, sid = os.path.dirname(path), os.path.basename(path)[:-6]
    last = cached(("last", path), m, lambda: last_main_usage(path))
    subs = subagent_files(pdir, sid)
    newest = max([m] + [os.path.getmtime(p) for p in subs])
    idle = (time.time() - (last[1] if last else m)) / 60
    return {"id": sid, "title": session_title(path), "last_active": iso(newest), "active": time.time() - newest < ACTIVE_SECONDS,
            "ctx": last[0] if last else None, "model": cco.family(last[2]) if last else None,
            "idle_min": round(idle), "cache_warm": idle < 60, "subagents": len(subs),
            "subagents_running": sum(1 for p in subs if time.time() - os.path.getmtime(p) < ACTIVE_SECONDS),
            "cost_7d": cost_by_session.get(sid), "paused": is_paused(sid), "elsewhere": elsewhere}


def project_detail(name):
    if name.startswith("repo:"):
        cwd, pdir = name[5:], None
        if norm(cwd) not in {norm(p) for p in repo_folders()}:
            raise KeyError(name)
    else:
        pdir = os.path.join(PROJECTS, name)
        if not os.path.isdir(pdir) or os.path.dirname(os.path.abspath(pdir)) != os.path.abspath(PROJECTS):
            raise KeyError(name)
        cwd = project_cwd(name)
    usage = (USAGE["by_project"].get(name) if pdir else None) or {"total": None, "agent": {}, "model": {}, "session": {}}
    sessions = [session_entry(path, m, usage["session"]) for m, path in main_transcripts(pdir)[:10]] if pdir else []
    label = os.path.basename(cwd.rstrip("\\/"))
    for path, _ in REPO_REFS["by_repo"].get(label.lower(), []):  # sessions started elsewhere that worked here
        if os.path.exists(path):
            home = os.path.basename(os.path.dirname(path))
            sessions.append(session_entry(path, os.path.getmtime(path), USAGE["by_project"].get(home, {}).get("session", {}),
                                          elsewhere=project_cwd(home)))
    sessions.sort(key=lambda s: s["last_active"], reverse=True)
    plans = [parse_plan(p) for p in plan_files(label)[:10]]
    runs = [r for r in all_runs() if norm(r.get("project_path")) == norm(cwd)]
    queue = [q for q in queue_state() if norm(q["project_path"]) == norm(cwd)]
    ddir = design_dir(cwd)
    design = {"path": ddir, "artboards": len(glob.glob(os.path.join(ddir, "*.html")))} if ddir else None
    return {"name": name, "label": label, "path": cwd, "sessions": sessions, "plans": plans, "runs": runs,
            "queue": queue, "usage": {k: usage[k] for k in ("total", "agent", "model")}, "usage_ready": bool(USAGE["at"]),
            "quality": quality(name) if USAGE["at"] else None, "design": design}


def session_detail(name, sid):
    pdir = os.path.join(PROJECTS, name)
    path = os.path.join(pdir, f"{sid}.jsonl")
    if not re.fullmatch(r"[0-9a-f-]{36}", sid) or not os.path.isfile(path):
        raise KeyError(sid)
    agents = []
    files = sorted(subagent_files(pdir, sid), key=os.path.getmtime, reverse=True)
    for p in files[:40]:
        st = os.stat(p)
        info = dict(cached(("sub", p), (st.st_mtime, st.st_size), lambda: parse_subagent(p)))
        recent = time.time() - st.st_mtime < ACTIVE_SECONDS
        info["status"] = "done" if info["finished"] else ("running" if recent else "stopped")
        agents.append(info)
    agents.sort(key=lambda a: a.get("started") or "", reverse=True)
    return {"events": main_events(path), "agents": agents, "agents_total": len(files)}


# ---------------------------------------------------------------- live activity (visualizer)

READ_TOOLS = {"Read", "Glob", "Grep", "LSP", "WebFetch", "WebSearch", "ToolSearch"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
RUN_TOOLS = {"Bash", "PowerShell"}
AGENT_TOOLS = {"Agent", "Task", "SendMessage"}
TAIL_START = 8 * 1024 * 1024
SEQ = itertools.count(1)  # every parsed event (and every later update) gets the next number; clients poll by it
_tracks = {}
_git_cache = {}


def find_session(sid):
    if not re.fullmatch(r"[0-9a-f-]{36}", sid or ""):
        raise KeyError(sid)
    hit = _cache.get(("session", sid))
    if hit and os.path.exists(hit[1]):
        return hit[1]
    found = glob.glob(os.path.join(PROJECTS, "*", f"{sid}.jsonl"))
    if not found:
        raise KeyError(sid)
    _cache[("session", sid)] = (None, found[0])
    return found[0]


def clip(text, limit):
    text = text if isinstance(text, str) else json.dumps(text)
    return text if len(text) <= limit else text[:limit] + f"\n... ({len(text) - limit} more characters)"


def tool_event(c, ts, agent_id):
    name, inp = c.get("name"), c.get("input") if isinstance(c.get("input"), dict) else {}
    kind = ("read" if name in READ_TOOLS else "edit" if name in EDIT_TOOLS else "run" if name in RUN_TOOLS
            else "agent" if name in AGENT_TOOLS else "report" if name == "SubagentHandback" else "other")
    ev = {"id": c.get("id"), "ts": ts, "agent": agent_id, "kind": kind, "tool": name, "text": tool_summary(name, inp)}
    if name == "Edit":
        ev.update(file=inp.get("file_path"), diff=[{"old": clip(inp.get("old_string") or "", 6000),
                                                     "new": clip(inp.get("new_string") or "", 6000)}],
                  replace_all=bool(inp.get("replace_all")))
    elif name == "MultiEdit":
        ev.update(file=inp.get("file_path"), diff=[{"old": clip(e.get("old_string") or "", 3000),
                                                     "new": clip(e.get("new_string") or "", 3000)}
                                                    for e in (inp.get("edits") or [])[:20]])
    elif name == "Write":
        content = inp.get("content") or ""
        ev.update(file=inp.get("file_path"), diff=[{"old": "", "new": clip(content, 8000)}], write=True,
                  lines=content.count("\n") + 1)
    elif name == "NotebookEdit":
        ev.update(file=inp.get("notebook_path"), diff=[{"old": "", "new": clip(inp.get("new_source") or "", 4000)}])
    return ev


def update_track(path, agent_id):
    """Parse only the bytes added to a transcript since the last poll."""
    st = _tracks.setdefault(path, {"offset": 0, "events": [], "by_id": {}, "model": None, "model_id": "", "first": None,
                                   "last": None, "finished": False, "outcome": None, "calls": 0, "cost": 0.0, "seen": set(),
                                   "tok": {"in": 0, "write5m": 0, "write1h": 0, "read": 0, "out": 0}})
    try:
        size = os.path.getsize(path)
    except OSError:
        return st
    if size < st["offset"]:
        st.update(offset=0, events=[], by_id={})
    if size == st["offset"]:
        return st
    start = st["offset"] or max(0, size - TAIL_START)
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(size - start)
    end = data.rfind(b"\n") + 1
    chunk = data[:end]
    if start and not st["offset"]:
        chunk = chunk[chunk.find(b"\n") + 1:]  # began mid-file: drop the partial line
        st["partial"] = True  # totals cover only the recent part of a very long transcript
    st["offset"] = start + end
    for raw in chunk.splitlines():
        if b'"assistant"' in raw:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            msg = o.get("message") or {}
            if o.get("type") != "assistant" or msg.get("model") == "<synthetic>":
                continue
            ts = o.get("timestamp")
            st["first"] = st["first"] or ts
            st["last"] = ts
            st["model"], st["model_id"] = cco.family(msg.get("model") or ""), msg.get("model") or ""
            if msg.get("id") not in st["seen"] and msg.get("usage"):
                u = msg["usage"]
                st["seen"].add(msg.get("id"))
                st["calls"] += 1
                st["cost"] += cost_of(msg.get("model") or "", u)
                cc = u.get("cache_creation") or {}
                tok = st["tok"]
                tok["in"] += u.get("input_tokens") or 0
                tok["read"] += u.get("cache_read_input_tokens") or 0
                tok["out"] += u.get("output_tokens") or 0
                tok["write1h"] += cc.get("ephemeral_1h_input_tokens") or 0
                tok["write5m"] += cc.get("ephemeral_5m_input_tokens") or (0 if cc else u.get("cache_creation_input_tokens") or 0)
            blocks = msg.get("content") or []
            for i, c in enumerate(blocks):
                if c.get("type") == "tool_use":
                    ev = tool_event(c, ts, agent_id)
                    ev["seq"] = next(SEQ)
                    st["events"].append(ev)
                    st["by_id"][ev["id"]] = ev
                    if c.get("name") == "SubagentHandback":
                        m = cco.OUTCOME.search((c.get("input") or {}).get("message") or "")
                        st["outcome"] = m.group(1) if m else st["outcome"]
                        st["finished"] = True
                elif c.get("type") == "text" and c.get("text", "").strip():
                    st["events"].append({"id": f"{agent_id}:{msg.get('id')}:{i}", "ts": ts, "agent": agent_id,
                                         "kind": "text", "text": c["text"].strip()[:400], "seq": next(SEQ)})
            if msg.get("stop_reason") == "end_turn" and not any(c.get("type") == "tool_use" for c in blocks):
                st["finished"] = True
        elif (b'"is_error":true' in raw or b'"is_error": true' in raw) and b'"tool_result"' in raw:
            try:
                content = (json.loads(raw).get("message") or {}).get("content")
            except ValueError:
                continue
            for c in content if isinstance(content, list) else []:
                ev = st["by_id"].get(c.get("tool_use_id")) if c.get("is_error") else None
                if ev:
                    ev["error"] = clip(c.get("content") if isinstance(c.get("content"), str) else json.dumps(c.get("content")), 400)
                    ev["seq_updated"] = next(SEQ)
    if len(st["events"]) > 600:
        st["events"] = st["events"][-600:]
        st["by_id"] = {e["id"]: e for e in st["events"] if e.get("id")}
    return st


def activity(sid, since):
    path = find_session(sid)
    pdir = os.path.dirname(path)
    files = sorted(subagent_files(pdir, sid), key=os.path.getmtime, reverse=True)
    recent = files[:40]  # the 40 most recent agents; very long sessions keep older ones out of view
    agents, events = [], []
    tracks = [(path, "main")] + [(p, os.path.basename(p)[6:-6]) for p in recent]
    for p, agent_id in tracks:
        st = update_track(p, agent_id)
        mtime = os.path.getmtime(p)
        if agent_id == "main":
            kind, desc = "planner", session_title(path)
        else:
            meta = cco.read_json(p[:-6] + ".meta.json", {}) or {}
            kind, desc = meta.get("agentType") or "agent", meta.get("description") or ""
        live = time.time() - mtime < ACTIVE_SECONDS
        status = "done" if st["finished"] and not live else "running" if live else "idle" if agent_id == "main" else "stopped"
        last = next((e for e in reversed(st["events"]) if e["kind"] != "text"), None)
        pi, po, pr = next(((a, b, c) for p, a, b, c in cco.PRICES if st["model_id"].startswith(p)), (0, 0, 0))
        agents.append({"id": agent_id, "type": kind, "description": desc, "model": st["model"], "status": status,
                       "first": st["first"], "last": st["last"], "calls": st["calls"], "cost": round(st["cost"], 4),
                       "outcome": st["outcome"], "doing": f"{last['tool']}: {last['text']}" if last else "",
                       "tokens": dict(st["tok"]), "partial": st.get("partial", False),
                       "rates": {"in": pi, "out": po, "read": pr, "write5m": pi * 1.25, "write1h": pi * 2}})
        events.extend(e for e in st["events"] if e.get("seq", 0) > since or e.get("seq_updated", 0) > since)
    # The cursor is a sequence number, not a timestamp, so an event written late by a parallel agent is never skipped.
    cursor = max([since] + [max(e.get("seq", 0), e.get("seq_updated", 0)) for e in events])
    events.sort(key=lambda e: e["ts"] or "")
    cwd = first_field(path, "cwd")
    return {"agents": agents, "events": events[-400:] if not since else events, "cursor": cursor,
            "now": iso(time.time()), "cwd": cwd, "paused": is_paused(sid), "title": session_title(path)}


def git(cwd, *args, limit=400000):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", cwd, *args], capture_output=True, timeout=15,
                       creationflags=flags)
    out = p.stdout.decode("utf-8", "replace")
    return p.returncode, (out if len(out) <= limit else out[:limit] + "\n... (diff truncated)")


def git_tree(sid):
    """Working-tree changes for a session's project folder (git status + diff), cached briefly."""
    cwd = first_field(find_session(sid), "cwd")
    if not cwd or not os.path.isdir(cwd):
        raise KeyError("project folder not found")
    hit = _git_cache.get(cwd)
    if hit and time.time() - hit[0] < 3:
        return hit[1]
    code, _ = git(cwd, "rev-parse", "--is-inside-work-tree")
    if code != 0:
        result = {"git": False, "cwd": cwd}
    else:
        _, branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
        _, status = git(cwd, "status", "--porcelain=v1", "-uall")
        _, stat = git(cwd, "diff", "--no-color", "--stat", "HEAD")
        _, diff = git(cwd, "diff", "--no-color", "HEAD")
        result = {"git": True, "cwd": cwd, "branch": branch.strip(), "status": status.splitlines()[:300],
                  "stat": stat.strip().splitlines()[-1] if stat.strip() else "", "diff": diff}
    _git_cache[cwd] = (time.time(), result)
    return result


# ---------------------------------------------------------------- headless runs

def claude_binary():
    found = glob.glob(os.path.join(os.path.expanduser("~"), ".vscode", "extensions", "anthropic.claude-code-*",
                                   "resources", "native-binary", "claude*"))
    found = [p for p in found if os.path.basename(p) in ("claude.exe", "claude")]
    if found:
        version = lambda p: tuple(int(x) for x in re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", p).groups())
        return max(found, key=version)
    return shutil.which("claude")


def run_dir(run_id):
    if not re.fullmatch(r"[0-9a-f]{12}", run_id or ""):
        raise KeyError(run_id)
    return os.path.join(RUNS, run_id)


def load_meta(run_id):
    return cco.read_json(os.path.join(run_dir(run_id), "meta.json"), None)


def save_meta(meta):
    with _lock:
        cco.write_json_atomic(os.path.join(run_dir(meta["id"]), "meta.json"), meta)


def all_runs():
    out = []
    for meta_path in glob.glob(os.path.join(RUNS, "*", "meta.json")):
        meta = cco.read_json(meta_path, None)
        if not meta:
            continue
        if meta.get("status") in RUNNING and meta["id"] not in PROCS:
            meta["status"] = "interrupted"  # dashboard restarted while it ran
        out.append(meta)
    return sorted(out, key=lambda m: m.get("created", ""), reverse=True)


def image_ext(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def decode_images(images):
    """Validate images sent by the browser as data URLs; returns (stem, ext, bytes) tuples."""
    images = images or []
    if len(images) > MAX_IMAGES:
        raise ValueError(f"attach at most {MAX_IMAGES} images")
    out = []
    for img in images:
        name = str(img.get("name") or "image")
        raw = str(img.get("data") or "")
        try:
            data = base64.b64decode(raw.split(",", 1)[1] if raw.startswith("data:") else raw, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"{name} couldn't be read")
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"{name} is larger than 10 MB")
        ext = image_ext(data)
        if not ext:
            raise ValueError(f"{name} isn't a PNG, JPEG, GIF or WebP image")
        stem = re.sub(r"[^A-Za-z0-9_-]+", "-", os.path.splitext(name)[0]).strip("-")[:40] or "image"
        out.append((stem, ext, data))
    return out


def write_images(run_id, decoded):
    d = os.path.join(run_dir(run_id), "attachments")
    if not decoded:
        return []
    os.makedirs(d, exist_ok=True)
    start = len(os.listdir(d)) + 1
    paths = []
    for i, (stem, ext, data) in enumerate(decoded, start=start):
        path = os.path.join(d, f"{i}-{stem}{ext}")
        with open(path, "wb") as f:
            f.write(data)
        paths.append(path)
    return paths


def with_images(prompt, paths):
    if not paths:
        return prompt
    listing = "\n".join(f"- {p}" for p in paths)
    return (f"{prompt}\n\nAttached images. Open each one with the Read tool before you plan or answer. Agents can't see "
            f"images from this conversation, so pass these paths in the brief of any agent that needs them, and describe "
            f"what matters in them (layout, text, sizes, colors) in words:\n{listing}")


def design_dir(project_path):
    """A project's reference design: ~/.claude/orchestrator/designs/<project folder name>/, if it exists."""
    if not project_path:
        return None
    d = os.path.join(DESIGNS, os.path.basename(os.path.normpath(project_path)))
    return d if os.path.isdir(d) else None


def with_design(prompt, meta):
    if meta.get("kind") == "team":
        return prompt
    d = design_dir(meta.get("project_path"))
    if not d:
        return prompt
    return (f"{prompt}\n\nThis project has a reference design in {d}. Start with INDEX.md there. Follow it strictly: "
            "layout, spacing, colors, typography, components and states. Give every coder the paths of the artboard "
            "files for its screens, and have reviewers check the result against them.")


def build_cmd(meta, prompt, resume=None):
    binary = claude_binary()
    if not binary:
        raise RuntimeError("claude binary not found")
    cmd = [binary, "-p", prompt, "--output-format", "stream-json", "--verbose", "--permission-mode", meta["permission_mode"]]
    if meta.get("kind") == "team":
        team = meta.get("team") or {}
        cmd += ["--mcp-config", os.path.join(run_dir(meta["id"]), "mcp.json"), "--strict-mcp-config", "--no-chrome",
                "--tools", ",".join(TEAM_BUILTIN_TOOLS),
                "--model", team.get("head_model") or team_config()["head_model"],
                "--max-budget-usd", str(team_budget(meta, resume)),
                "--append-system-prompt", TEAM_SYSTEM_PROMPT,
                "--allowedTools", ",".join(TEAM_ALLOWED), "--disallowedTools", ",".join(TEAM_DISALLOWED)]
        if resume:
            cmd += ["--resume", resume]
        return cmd
    planner = meta.get("planner") or {}
    if planner.get("model") and planner["model"] != "inherit":
        cmd += ["--model", planner["model"]]
    if planner.get("effort") and planner.get("model") != "haiku":
        cmd += ["--effort", planner["effort"]]
    # Folders outside the project the run (and its agents) may read: attached images, the project's design.
    extra = [d for d in (os.path.join(run_dir(meta["id"]), "attachments"), design_dir(meta.get("project_path")))
             if d and os.path.isdir(d)]
    if extra:
        cmd += ["--add-dir", *extra]
    if resume:
        cmd += ["--resume", resume]
    return cmd


BG_WAIT_ENV = "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"
BG_WAIT_MS = str(3 * 3600 * 1000)  # headless claude ends a run 600 s after the planner's turn ends, killing busy agents
CUT_OFF = "Background tasks still running after"


def launch(meta, prompt, resume=None):
    cmd = build_cmd(meta, with_design(prompt, meta), resume)
    binary = cmd[0]
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV}
    env["CCO_GUARD"] = "off"
    env.setdefault(BG_WAIT_ENV, BG_WAIT_MS)
    d = run_dir(meta["id"])
    meta["stderr_from"] = os.path.getsize(os.path.join(d, "stderr.log")) if os.path.exists(os.path.join(d, "stderr.log")) else 0
    meta.pop("ended_reason", None)
    out = open(os.path.join(d, "events.jsonl"), "ab")
    err = open(os.path.join(d, "stderr.log"), "ab")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.Popen(cmd, cwd=meta["project_path"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=err, env=env, creationflags=flags)
    PROCS[meta["id"]] = proc
    meta.update(pid=proc.pid, binary=binary)
    meta.pop("stopping", None)
    save_meta(meta)
    threading.Thread(target=pump, args=(meta["id"], proc, out, err), daemon=True).start()


def note_usage(line):
    """A run reported plan usage: record it for every hook, and wrap runs up at the threshold."""
    try:
        reading = plan_limits.from_event(json.loads(line).get("rate_limit_info") or {}, time.time())
    except ValueError:
        return
    if reading["windows"]:
        plan_limits.write(reading["windows"], "run")
    hit = plan_limits.over(reading)
    if hit:
        wrap_up_runs(hit)


def wrap_up_runs(hit):
    """Usage is at the wrap-up threshold: pause every running dashboard run after its current step."""
    for run_id in list(PROCS):
        meta = load_meta(run_id)
        sid = (meta or {}).get("session_id")
        if not sid or is_paused(sid):
            continue
        os.makedirs(PAUSE_DIR, exist_ok=True)
        with open(pause_path(sid), "w", encoding="utf-8") as f:
            f.write(iso(time.time()))
        meta["paused_reason"] = plan_limits.describe(hit)
        if meta.get("status") != "pausing":
            meta["status_before_pause"], meta["status"] = meta.get("status"), "pausing"
        save_meta(meta)


def stamp(line):
    """An event line (a JSON object) with the time it arrived added as "_ts"; any other line comes back unchanged."""
    try:
        text = line.rstrip(b"\r\n")
        if not text.startswith(b"{") or not isinstance(json.loads(text), dict):
            return line
        head = text.rstrip()[:-1].rstrip()  # everything before the closing brace
        sep = b"" if head == b"{" else b","
        return head + sep + f'"_ts":{time.time()!r}}}'.encode() + line[len(text):]
    except Exception:  # e.g. RecursionError on a deeply nested line: the pump thread must never die here
        return line


def pump(run_id, proc, out, err):
    for line in proc.stdout:
        out.write(stamp(line))
        out.flush()
        if b"rate_limit_event" in line:
            note_usage(line)
        if b'"session_id"' in line or b'"type":"result"' in line:
            try:
                o = json.loads(line)
            except (ValueError, RecursionError):
                continue
            meta = load_meta(run_id)
            if o.get("session_id") and not meta.get("session_id"):
                meta["session_id"] = o["session_id"]
                save_meta(meta)
            if o.get("type") == "result":
                meta["result"] = {"text": (o.get("result") or "")[:6000], "cost": o.get("total_cost_usd"),
                                  "turns": o.get("num_turns"), "seconds": round((o.get("duration_ms") or 0) / 1000),
                                  "error": bool(o.get("is_error"))}
                # total_cost_usd is cumulative when a session is resumed, so keep the largest, don't add
                meta["cost_total"] = round(max(meta.get("cost_total") or 0, o.get("total_cost_usd") or 0), 4)
                save_meta(meta)
    proc.wait()
    out.close()
    err.close()
    try:  # the run leaves PROCS only once its final status is on disk, so no reader sees it as "interrupted" meanwhile
        meta = load_meta(run_id)
        failed = proc.returncode != 0 or (meta.get("result") or {}).get("error")
        if meta.get("stopping"):
            meta["status"] = "stopped"
        elif is_paused(meta.get("session_id")):
            meta["status"] = "paused"
        elif cut_off(run_id, meta.get("stderr_from") or 0):
            meta["status"] = "interrupted"
            meta["ended_reason"] = ("Claude Code ended the run while agents were still working (it stops waiting for "
                                    "background agents after a time limit). Click Continue to resume from the plan file.")
        elif failed:
            meta["status"] = "failed"
        elif meta.get("phase") == "plan":
            meta["status"] = "awaiting-approval"
        else:
            meta["status"] = "done"
        meta["finished"] = iso(time.time())
        save_meta(meta)
    finally:
        PROCS.pop(run_id, None)
    if meta["status"] in ("awaiting-approval", "done", "failed", "interrupted") or (meta["status"] == "paused" and meta.get("paused_reason")):
        notify_run(meta, meta["status"])


def cut_off(run_id, start):
    """True when this launch's stderr says claude gave up waiting for background agents."""
    try:
        with open(os.path.join(run_dir(run_id), "stderr.log"), "rb") as f:
            f.seek(start)
            return CUT_OFF.encode() in f.read()
    except OSError:
        return False


def commit_rule(meta):
    """The prompt's git rule: no commits, or commit each reviewed step on the run's own branch."""
    g = meta.get("git") or {}
    if not g.get("enabled"):
        return "Don't commit or push."
    dirty = g.get("dirty_at_start") or []
    # a long list could push the prompt past the Windows command-line limit; start_run wrote it to a file
    listed = f"the {len(dirty)} files listed in {dirty_list_path(meta)}" if len(dirty) > 50 else ", ".join(dirty) or "none"
    return (f"This run works on git branch {g['branch']}, created from {g['from_branch']} at {g['base']}. After a step "
            "passes review, commit that step's files on this branch: `git add -- <the step's files>` then "
            "`git commit -m \"<step id>: <step title>\" -- <the step's files>`. Stage only files that step changed; "
            "never `git add -A` or `git add .`. Don't stage these files, which had uncommitted changes before the run "
            f"started: {listed}. If a step has to change a file that already had uncommitted changes before the run, "
            "don't commit that file; note it in the plan log. Never push, merge, rebase, amend, reset or switch "
            f"branches. Use {g['base']} as the plan's Base and the review base.")


def dirty_list_path(meta):
    return os.path.join(run_dir(meta["id"]), "attachments", "dirty_at_start.txt")  # attachments is an --add-dir


def undo_branch(meta):
    """launch failed after prepare_branch: put the project back where it was and record why."""
    g = meta.get("git") or {}
    if g.get("enabled") and meta["id"] not in PROCS:
        err = run_git.switch_back(meta["project_path"], g)
        reason = (f"the run couldn't start, and switching back to {g['from_branch']} failed: {err}" if err else
                  f"the run couldn't start, so the project went back to {g['from_branch']} (the empty branch "
                  f"{g['branch']} was left in place)")
        meta["git"] = {"enabled": False, "reason": reason}
        save_meta(meta)


def check_branch(meta):
    """Before a relaunch: never switch the tree under another live run, then put the project on the run's branch."""
    if not (meta.get("git") or {}).get("enabled"):
        return
    proj = norm(meta["project_path"])
    other = next((rid for rid in list(PROCS)
                  if rid != meta["id"] and norm((load_meta(rid) or {}).get("project_path")) == proj), None)
    if other:
        raise ValueError(f"Run {other} is still working in this project. Wait for it to finish or stop it, then try again.")
    run_git.ensure_branch(meta["project_path"], meta["git"])


def start_run(body):
    if body.get("kind") == "team":
        return start_team_run(body)
    path, task = body.get("project_path") or "", (body.get("task") or "").strip()
    home = norm(os.path.expanduser("~"))
    if not task or not os.path.isdir(path) or not norm(path).startswith(home):
        raise ValueError("pick a project folder inside your user folder and describe the task")
    mode = "full" if body.get("mode") == "full" else "plan"
    pm = body.get("permission_mode") if body.get("permission_mode") in ("auto", "acceptEdits", "default") else "auto"
    commit_steps = body["commit_steps"] if isinstance(body.get("commit_steps"), bool) else settings()["commit_steps"]
    planner = cco.get_roles(cco.installed_config())["planner"]
    if body.get("planner_model"):
        planner = {"model": body["planner_model"], "effort": body.get("planner_effort") or planner["effort"]}
        cco.check_role(planner["model"], planner["effort"])
    decoded = decode_images(body.get("images"))
    run_id = uuid.uuid4().hex[:12]
    os.makedirs(run_dir(run_id))
    paths = write_images(run_id, decoded)
    meta = {"id": run_id, "project_path": os.path.abspath(path), "task": task, "mode": mode, "permission_mode": pm,
            "planner": planner, "created": iso(time.time()), "status": "planning" if mode == "plan" else "executing",
            "phase": "plan" if mode == "plan" else "execute", "messages": [],
            "attachments": [os.path.basename(p) for p in paths]}
    if not commit_steps:
        meta["git"] = {"enabled": False, "reason": "turned off for this task"}
    elif blocker := queue_blocker(norm(meta["project_path"]), all_runs()):  # don't switch the tree under another run
        meta["git"] = {"enabled": False, "reason": f"another run is active in this project ({blocker['id']}, {blocker['status']})"}
    else:
        meta["git"] = run_git.prepare_branch(meta["project_path"], run_id, task)
    dirty = meta["git"].get("dirty_at_start") or []
    if len(dirty) > 50:
        os.makedirs(os.path.dirname(dirty_list_path(meta)), exist_ok=True)
        with open(dirty_list_path(meta), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(dirty) + "\n")
    save_meta(meta)
    prompt = (PLAN_PROMPT if mode == "plan" else FULL_PROMPT).format(task=task, commit=commit_rule(meta))
    try:
        launch(meta, with_images(prompt, paths))
    except Exception:
        undo_branch(meta)
        raise
    return meta


def message_run(body):
    meta = load_meta(body.get("id"))
    with team_slot(meta):  # a no-op for runs that are not bot team runs
        return _message_run(body, meta)


def _message_run(body, meta):
    if not meta or meta["id"] in PROCS:
        raise ValueError("run not found or still running")
    if not meta.get("session_id"):
        raise ValueError("this run has no session to continue")
    text = (body.get("text") or "").strip()
    decoded = decode_images(body.get("images"))
    if body.get("kind") == "approve":
        prompt = EXECUTE_PROMPT.format(notes=f" My notes: {text}" if text else "", commit=commit_rule(meta))
        meta["status"], meta["phase"] = "executing", "execute"
    elif text or decoded:
        prompt = text or "Please look at the attached images."
        meta["status"], meta["phase"] = "running", "chat"
    else:
        raise ValueError("empty message")
    check_branch(meta)  # refuses before anything is saved or cleared
    clear_pause(meta["session_id"])  # sending a message means: go on
    meta.pop("paused_reason", None)
    paths = write_images(meta["id"], decoded)
    names = [os.path.basename(p) for p in paths]
    meta.setdefault("attachments", []).extend(names)
    meta["messages"].append({"at": iso(time.time()), "kind": body.get("kind") or "message", "text": text, "images": names})
    meta.pop("result", None)
    save_meta(meta)
    launch(meta, with_images(prompt, paths), resume=meta["session_id"])
    return meta


def pause_path(session_id):
    if not re.fullmatch(r"[0-9a-f-]{36}", session_id or ""):
        raise ValueError("this run has no session yet; wait a moment and try again")
    return os.path.join(PAUSE_DIR, session_id)


def is_paused(session_id):
    try:
        return os.path.exists(pause_path(session_id))
    except ValueError:
        return False


def clear_pause(session_id):
    try:
        os.remove(pause_path(session_id))
    except (ValueError, FileNotFoundError):
        pass


def pause(body):
    """Pause after the current step: the pause_gate hook blocks the planner's next agent dispatch."""
    run = load_meta(body["run_id"]) if body.get("run_id") else None
    sid = body.get("session_id") or (run or {}).get("session_id")
    path = pause_path(sid)
    os.makedirs(PAUSE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(iso(time.time()))
    if run and run["id"] in PROCS and run["status"] != "pausing":
        run["status_before_pause"], run["status"] = run["status"], "pausing"
        save_meta(run)
    return {"paused": True, "session_id": sid}


def resume(body):
    run = load_meta(body["run_id"]) if body.get("run_id") else None
    with team_slot(run):  # a no-op for runs that are not bot team runs
        return _resume(body, run)


def _resume(body, run):
    """Clear the pause; a dashboard run that already stopped is resumed in its session."""
    sid = body.get("session_id") or (run or {}).get("session_id")
    if run and run["id"] not in PROCS and run.get("session_id"):
        check_branch(run)  # refuses before the pause is cleared
    clear_pause(sid)
    if run:
        run.pop("paused_reason", None)
    if run and run["id"] in PROCS:
        if run["status"] == "pausing":
            run["status"] = run.pop("status_before_pause", "executing")
            save_meta(run)
    elif run and run.get("session_id"):
        phase = "plan" if run.get("phase") == "plan" else "execute"
        run.update(status="planning" if phase == "plan" else "executing", phase=phase)
        run["messages"].append({"at": iso(time.time()), "kind": "continue", "text": ""})
        run.pop("result", None)
        save_meta(run)
        prompt = (TEAM_CONTINUE_PROMPTS.get((run.get("team") or {}).get("job"), TEAM_CONTINUE_PROMPT)
                  if run.get("kind") == "team" else CONTINUE_PROMPT[phase].format(commit=commit_rule(run)))
        launch(run, prompt, resume=run["session_id"])
    return {"paused": False, "session_id": sid}


def stop_run(body):
    meta = load_meta(body.get("id"))
    if not meta:
        raise ValueError("run is not running")
    proc = PROCS.get(meta["id"])
    if not proc:  # e.g. interrupted after a dashboard restart: nothing to kill, just clear the status
        meta["status"] = "stopped"
        save_meta(meta)
        return meta
    meta["stopping"] = True
    save_meta(meta)
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()
    return meta


def render(o, agents):
    kind = o.get("type")
    if kind == "system" and o.get("subtype") == "init":
        return [{"kind": "system", "who": "main", "text": f"session started, model {o.get('model')}"}]
    msg = o.get("message") or {}
    parent = o.get("parent_tool_use_id")
    who = agents.get(parent, "subagent") if parent else "main"
    items = []
    if kind == "assistant":
        for c in msg.get("content") or []:
            if c.get("type") == "text" and c.get("text", "").strip():
                items.append({"kind": "text", "who": who, "text": c["text"].strip()[:2000]})
            elif c.get("type") == "tool_use":
                if c.get("name") in ("Agent", "Task"):
                    agents[c.get("id")] = (c.get("input") or {}).get("subagent_type") or "agent"
                items.append({"kind": "tool", "who": who, "name": c.get("name"), "text": tool_summary(c.get("name"), c.get("input"))})
    elif kind == "user":
        for c in msg.get("content") or [] if isinstance(msg.get("content"), list) else []:
            if c.get("type") == "tool_result" and c.get("is_error"):
                body = c.get("content")
                text = body if isinstance(body, str) else json.dumps(body)
                items.append({"kind": "error", "who": who, "text": text[:400]})
    elif kind == "result":
        items.append({"kind": "result", "who": "main", "text": (o.get("result") or "")[:6000],
                      "cost": o.get("total_cost_usd"), "error": bool(o.get("is_error"))})
    return items


def run_detail(run_id, since):
    meta = load_meta(run_id)
    if not meta:
        raise KeyError(run_id)
    if meta.get("status") in RUNNING and run_id not in PROCS:
        meta["status"] = "interrupted"
    path = os.path.join(run_dir(run_id), "events.jsonl")
    state = _rendered.setdefault(run_id, {"offset": 0, "agents": {}, "items": []})
    try:
        with open(path, "rb") as f:
            f.seek(state["offset"])
            data = f.read()
        end = data.rfind(b"\n") + 1
        for line in data[:end].splitlines():
            try:
                state["items"].extend(render(json.loads(line), state["agents"]))
            except ValueError:
                continue
        state["offset"] += end
    except FileNotFoundError:
        pass
    stderr = ""
    try:
        with open(os.path.join(run_dir(run_id), "stderr.log"), encoding="utf-8", errors="replace") as f:
            stderr = f.read()[-2000:]
    except OSError:
        pass
    out = {"meta": meta, "items": state["items"][since:], "next": len(state["items"]), "stderr": stderr}
    if (meta.get("git") or {}).get("enabled"):
        out["commits"] = cached(("commits", run_id), int(time.time() // 10),  # the drawer polls; git log at most every 10 s
                                lambda: run_git.branch_commits(meta["project_path"], meta["git"]))
    return out


def attachment(run_id, name):
    m = re.fullmatch(r"\d+-[A-Za-z0-9_-]+(\.(?:png|jpg|gif|webp))", name or "")
    if not m:
        raise KeyError(name)
    with open(os.path.join(run_dir(run_id), "attachments", name), "rb") as f:
        return f.read(), IMAGE_EXT[m.group(1)]


def roles_state():
    cfg = cco.installed_config()
    return {"roles": cco.get_roles(cfg), "labels": {k: v[0] for k, v in cco.ROLE_INFO.items()},
            "info": {k: v[1] for k, v in cco.ROLE_INFO.items()}, "models": cco.MODELS, "efforts": cco.EFFORTS,
            "vscode_model": cco.read_json(cco.SETTINGS, {}).get("model"), "vscode_models": cco.VSCODE_MODELS,
            "installed": os.path.exists(cco.MANIFEST)}


_config_lock = threading.Lock()  # guards read-modify-write of the one shared config.json (save_roles, save_settings)


def save_roles(body):
    with _config_lock:
        cco.set_roles(body.get("roles") or {}, body.get("vscode_model"))
    return roles_state()


def settings():
    cfg = cco.installed_config()
    return {"notifications": bool(cfg.get("notifications", True)), "commit_steps": bool(cfg.get("commit_steps", True)),
            "queue_max_runs": int(cfg.get("queue_max_runs", 1))}


def save_settings(body):
    with _config_lock:
        cfg = cco.installed_config()
        for key in ("notifications", "commit_steps"):
            if key in body:
                if not isinstance(body[key], bool):
                    raise ValueError(f"{key} must be true or false")
                cfg[key] = body[key]
        if "queue_max_runs" in body:
            n = body["queue_max_runs"]
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 3:
                raise ValueError("queue_max_runs must be 1, 2 or 3")
            cfg["queue_max_runs"] = n
        cco.save_config(cfg)
    return settings()


NOTIFY_LABELS = {
    "awaiting-approval": lambda meta: "Plan ready for approval",
    "paused": lambda meta: f"Paused: {meta.get('paused_reason')}",
    "done": lambda meta: "Finished" + (f" (${meta['cost_total']:.2f})" if meta.get("cost_total") is not None else ""),
    "failed": lambda meta: "Failed",
    "interrupted": lambda meta: "Stopped early; click Continue",
    "queued-start": lambda meta: "Started a queued task",
    "queued-failed": lambda meta: f"Couldn't start a queued task: {meta.get('error')}",
}


def notify_run(meta, event):
    """Best-effort toast for a run or queue event. Never raises, never breaks the caller."""
    try:
        if not settings()["notifications"]:
            return
        title = f"{os.path.basename(os.path.normpath(meta.get('project_path') or ''))}: {NOTIFY_LABELS[event](meta)}"
        body = (meta.get("task") or "").strip().split("\n", 1)[0].strip()
        url = f"http://127.0.0.1:{PORT}/" + ("" if event == "queued-failed" else f"#r={meta.get('id')}")  # a failed item has no run
        notify.toast(title, body, url)
    except Exception:
        pass


# ---------------------------------------------------------------- task queue

def queue_blocker(proj, runs):
    return next((r for r in runs if norm(r.get("project_path")) == proj
                and r.get("status") in RUNNING + ("paused", "awaiting-approval", "interrupted")), None)


def queue_reason(item, runs, seen, running, max_runs, hit):
    """None when the item is free to start now."""
    if item["status"] == "failed":
        return item.get("error") or "failed"
    proj = norm(item["project_path"])
    if proj in seen:
        return "Behind an earlier task for this project"
    seen.add(proj)
    blocker = queue_blocker(proj, runs)
    if blocker:
        return f"Waiting for run {blocker['id']} ({blocker['status']})"
    if hit:
        return plan_limits.describe(hit)
    if running >= max_runs:
        return f"{running} run(s) already running (limit {max_runs})"
    return None


def queue_state():
    runs, seen, out, next_marked = all_runs(), set(), [], False
    running = sum(1 for r in runs if r.get("status") in RUNNING)
    hit, max_runs = plan_limits.over(), settings()["queue_max_runs"]
    for item in task_queue.items():
        reason = queue_reason(item, runs, seen, running, max_runs, hit)
        if reason is None:
            running += 1  # the next item in the scan sees it as if it had already started
            if next_marked:  # a later tick starts this one too, but only one item is "next" at a time
                reason = "Starts after the next one"
            else:
                next_marked = True
        out.append({**item, "waiting": reason or ""})
    return out


def start_queued_item(item):
    try:
        item, idx = task_queue.take(item["id"])
    except KeyError:
        return  # removed (or already claimed) between the scan and here
    try:
        body = {"project_path": item["project_path"], "task": item["task"], "mode": item.get("mode"),
                "permission_mode": item.get("permission_mode"), "planner_model": item.get("planner_model"),
                "planner_effort": item.get("planner_effort"), "commit_steps": item.get("commit_steps"),
                "images": task_queue.images_for(item)}
        meta = start_run(body)
    except Exception as exc:
        task_queue.put_back(item, idx, str(exc))
        notify_run({"project_path": item["project_path"], "task": item["task"], "id": item["id"], "error": str(exc)},
                   "queued-failed")
        return
    task_queue.drop_files(item["id"])
    notify_run(meta, "queued-start")


def queue_tick():
    """Start at most one eligible item; called every 20s from queue_loop and once per test."""
    runs, seen = all_runs(), set()
    running = sum(1 for r in runs if r.get("status") in RUNNING)
    hit, max_runs = plan_limits.over(), settings()["queue_max_runs"]
    for item in task_queue.items():
        if queue_reason(item, runs, seen, running, max_runs, hit) is None:
            start_queued_item(item)
            return


def queue_loop():
    while True:
        try:
            queue_tick()
        except Exception:
            pass
        time.sleep(20)


def queue_add(body):
    return task_queue.add(body)


def queue_remove(body):
    task_queue.remove(body.get("id"))
    return {"ok": True}


def queue_move(body):
    task_queue.move(body.get("id"), body.get("by"))
    return {"ok": True}


def open_in_vscode(body):
    path = body.get("path") or ""
    if not os.path.isdir(path):
        raise ValueError("folder not found")
    subprocess.Popen(["code", path], shell=(os.name == "nt"))
    return {"ok": True}


# ---------------------------------------------------------------- bot team

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SCHEDULE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
SCHEDULE_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_schedule_warned = set()  # config warnings already logged: team_config runs on every poll, so each is logged once


def _warn_once(text):
    if text not in _schedule_warned:
        _schedule_warned.add(text)
        log.warning(text)


def schedule_days(days):
    """The weekdays (0 = Monday) of a schedule's "days": "mon-fri", or a comma list of mon..sun such as "mon,wed"."""
    text = str(days or "").strip().lower().replace(" ", "")
    if text == "mon-fri":
        return frozenset(range(5))
    parts = text.split(",")
    if not text or any(p not in WEEKDAYS for p in parts):
        raise ValueError(f'days must be "mon-fri" or a comma list of mon..sun, not {days!r}')
    return frozenset(WEEKDAYS.index(p) for p in parts)


def _schedule_entry(entry):
    """One schedule from config.json, checked and tidied; ValueError says what is wrong with it."""
    if not isinstance(entry, dict):
        raise ValueError("it is not an object")
    sid = entry.get("id")
    if not isinstance(sid, str) or not SCHEDULE_ID.fullmatch(sid):
        raise ValueError("id must be 1-40 letters, digits, - or _")
    job = entry.get("job")
    if not isinstance(job, str) or job not in TEAM_JOBS:
        raise ValueError(f"job must be one of: {', '.join(TEAM_JOBS)}")
    schedule_days(entry.get("days"))
    if not isinstance(entry.get("time"), str) or not SCHEDULE_TIME.fullmatch(entry["time"]):
        raise ValueError("time must be HH:MM, 24-hour")
    try:
        ZoneInfo(entry.get("tz"))
    except Exception:
        raise ValueError(f"tz {entry.get('tz')!r} is not a known time zone")
    enabled = entry.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    name = entry.get("name")
    return {"id": sid, "name": name.strip()[:80] if isinstance(name, str) and name.strip() else sid, "job": job,
            "days": str(entry["days"]).strip().lower().replace(" ", ""), "time": entry["time"], "tz": entry["tz"],
            "enabled": enabled}


def _team_schedules(raw):
    """team.schedules from config.json: bad entries are skipped with a logged warning, never a crash."""
    if not isinstance(raw, list):
        _warn_once("team.schedules in config.json is not a list; using the default schedules")
        return [dict(s) for s in TEAM_DEFAULTS["schedules"]]
    out, seen = [], set()
    for i, entry in enumerate(raw):
        try:
            s = _schedule_entry(entry)
            if s["id"] in seen:
                raise ValueError(f"the id {s['id']!r} is used twice")
        except ValueError as exc:
            _warn_once(f"team.schedules[{i}] in config.json was skipped: {exc}")
            continue
        seen.add(s["id"])
        out.append(s)
    return out


def team_config():
    """The "team" block of config.json over TEAM_DEFAULTS; a missing, empty or invalid value keeps the default."""
    block = cco.installed_config().get("team")
    block = block if isinstance(block, dict) else {}
    cfg = dict(TEAM_DEFAULTS, schedules=[dict(s) for s in TEAM_DEFAULTS["schedules"]])
    # (key, lowest, highest, what to say): the caps keep every timedelta built from these far from an OverflowError
    for key, low, high, rule in (("daily_budget_usd", 0, math.inf, "a number above 0"),
                                 ("grace_minutes", 0, 1440, "a number from 0 to 1440"),
                                 ("catchup_hours", 0, 168, "a number from 0 to 168"),
                                 ("retry_delay_seconds", 0, 86400, "a number from 0 to 86400"),
                                 ("max_attempts", 1, 5, "a whole number from 1 to 5")):
        if key not in block:
            continue
        v = block[key]
        ok = (isinstance(v, int) if key == "max_attempts" else isinstance(v, (int, float))) and not isinstance(v, bool)
        if ok and math.isfinite(v) and low <= v <= high and not (key == "daily_budget_usd" and v <= 0):
            cfg[key] = float(v) if key == "daily_budget_usd" else v
        else:
            _warn_once(f"team.{key} in config.json must be {rule}; using {TEAM_DEFAULTS[key]}")
    if isinstance(block.get("scheduler"), bool):
        cfg["scheduler"] = block["scheduler"]
    if "schedules" in block:
        cfg["schedules"] = _team_schedules(block["schedules"])
    for key in ("head_model", "approver_name"):
        if isinstance(block.get(key), str) and block[key].strip():
            cfg[key] = block[key].strip()
    if isinstance(block.get("workspace"), str) and block["workspace"].strip():
        cfg["workspace"] = os.path.abspath(os.path.expanduser(block["workspace"].strip()))
    if isinstance(block.get("db"), str):
        cfg["db"] = block["db"].strip()
    budget = block.get("budget_usd")
    if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0:
        cfg["budget_usd"] = float(budget)
    return cfg


def team_db(cfg=None):
    """The demo database file: the configured one, else CCO_TEAM_DB, else loan_crm.DEFAULT_DB."""
    configured = (cfg or team_config())["db"]
    return str(os.path.expanduser(configured)) if configured else str(loan_crm.db_path())


def team_budget(meta, resume=None):
    """--max-budget-usd for one launch: always the whole budget. On a resume the CLI's check (and total_cost_usd) already
    include the session's earlier spend, so subtracting it here would count it twice; a used-up budget is refused."""
    budget = float((meta.get("team") or {}).get("budget_usd") or team_config()["budget_usd"])
    if resume and float(meta.get("cost_total") or 0) >= budget:
        raise ValueError("The budget for this run is used up")
    return budget


@contextmanager
def team_slot(meta):
    """Around anything that (re)launches a bot team run. The demo shares one database, so two sweeps at once would mix
    up the approval queue: refuse while another team run is running, and refuse a resume with no budget left. The lock
    is held until the caller has launched, so a double click can't start two. Other runs pass straight through."""
    if (meta or {}).get("kind") != "team":
        yield
        return
    with _team_lock:
        busy = next((m for m in team_runs() if m["id"] != meta.get("id") and m.get("status") in RUNNING), None)
        if busy:
            raise ValueError(f"A bot team run is already running: {busy['id']}")
        if meta.get("session_id") and meta.get("id") not in PROCS:  # Continue or a message relaunches a finished run
            team_budget(meta, resume=True)
            check_daily_cap()  # un-pausing a live run doesn't come here: it starts nothing new
        yield


def check_daily_cap(cfg=None):
    """Refuse a bot team start, Continue or message once today's team spend reaches team.daily_budget_usd. Spend is
    counted by the day each run was created, so a run continued today still adds its spend to the day it started."""
    cfg = cfg or team_config()
    spent, cap = daily_team_spend(), cfg["daily_budget_usd"]
    if spent >= cap:
        raise ValueError(f"Daily bot team budget used: US${spent:.2f} of US${cap:.2f} today. Raise "
                         "team.daily_budget_usd or wait until tomorrow.")


def write_team_mcp(run_id, db, workspace):
    """<run>/mcp.json: the loan MCP server for this run, pointed at the demo database and the workspace's rules folder."""
    cco.write_json_atomic(os.path.join(run_dir(run_id), "mcp.json"), {"mcpServers": {"loan": {
        "command": sys.executable, "args": [os.path.join(cco.REPO, "team", "mcp_server.py")],
        "env": {"CCO_TEAM_DB": db, "CCO_TEAM_RUN": run_id, "CCO_TEAM_RULES": os.path.join(os.path.abspath(workspace), "rules")}}}})


def start_team_run(body, trigger="manual", schedule_id=None):
    """A bot team run: headless Head of Staff in the team workspace, no git branch, seeded demo data if there is none.
    body "job" picks the job (sweep, the default, or briefing). trigger and schedule_id are only ever set by the
    scheduler and "Fire now", never from a request body. Refused once today's team spend reaches the daily cap."""
    job = body.get("job") or "sweep"
    if not isinstance(job, str) or job not in TEAM_JOBS:
        raise ValueError(f"job must be one of: {', '.join(TEAM_JOBS)}")
    if trigger not in TEAM_TRIGGERS:
        raise ValueError(f"trigger must be one of: {', '.join(TEAM_TRIGGERS)}")
    with team_slot({"kind": "team"}):  # refuses while another team run is running; held until this one is launched
        cfg = team_config()
        check_daily_cap(cfg)
        workspace = cfg["workspace"]
        if not os.path.isdir(workspace):
            raise ValueError(f"the team workspace folder was not found: {workspace}")
        db = team_db(cfg)
        with closing(loan_crm.connect(db)) as conn:  # creates the file if it is missing
            if not loan_crm.list_deals(conn):
                loan_crm.seed(conn, date.today())
        task = str(body.get("task") or "").strip() or TEAM_JOBS[job]
        run_id = uuid.uuid4().hex[:12]
        os.makedirs(run_dir(run_id))
        write_team_mcp(run_id, db, workspace)
        team = {"budget_usd": cfg["budget_usd"], "db": db, "head_model": cfg["head_model"], "job": job, "trigger": trigger}
        if schedule_id:
            team["schedule_id"] = schedule_id
        meta = {"id": run_id, "project_path": os.path.abspath(workspace), "task": task, "mode": "full",
                "permission_mode": "default", "planner": {"model": cfg["head_model"], "effort": "inherit"},
                "created": iso(time.time()), "status": "executing", "phase": "execute", "messages": [], "attachments": [],
                "git": {"enabled": False, "reason": "demo team run"}, "kind": "team", "team": team}
        save_meta(meta)
        launch(meta, task)
        return meta


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text") or "" for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


ASYNC_LAUNCHED = "Async agent launched successfully"
# Claude Code wraps a subagent's report in a <tools-used-before-summary> tag and a "[Subagent hand-back]" notice, and indents it.
_HAND_BACK = re.compile(r"\s*(?:<tools-used-before-summary>.*?</tools-used-before-summary>\s*)?"
                        r"(?:\[Subagent hand-back\].*?The report follows:\s*)?", re.S)


def _report_text(text):
    """A subagent's report without the wrapper around it, so the timeline shows what the bot said."""
    m = _HAND_BACK.match(text)
    if not m or not m.group(0).strip():
        return text.strip()
    return "\n".join(line.strip() for line in text[m.end():].splitlines()).strip()


def _merge_results(a, b):
    """Two consecutive result events as one: b's fields, turns and duration summed, the larger total cost."""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    out = dict(b)
    for key, combine in (("num_turns", sum), ("duration_ms", sum), ("total_cost_usd", max)):
        vals = [e[key] for e in (a, b) if num(e.get(key))]
        if vals:
            out[key] = combine(vals)
    return out


def _ts_of(o):
    v = o.get("_ts")
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def team_timeline(run_id, db=None, detail=False):
    """The handoffs, queued messages, decisions and result of a team run, oldest first, with time since its first event.

    db: read the decisions from this demo database instead of the run's own. detail: handoff, return and decision items
    also carry what the trace export needs ("call" = the dispatch's tool_use id, "desc", "full" = the whole brief or report,
    "action" = the queued message's id); the default items are exactly what the dashboard shows."""
    meta = load_meta(run_id)
    if not meta:
        raise KeyError(run_id)
    team = meta.get("team") or {}
    budget = team.get("budget_usd") or team_config()["budget_usd"]
    events = []
    try:
        with open(os.path.join(run_dir(run_id), "events.jsonl"), "rb") as f:
            for raw in f:
                try:
                    o = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(o, dict):
                    events.append(o)
    except FileNotFoundError:
        pass
    base = next((ts for ts in map(_ts_of, events) if ts is not None), None)
    rows, dispatched, state = [], {}, {"wait": None}  # rows: [ts, item]; state["wait"]: the last item, if it is a wait
    async_ids = set()  # dispatches that Claude Code ran in the background

    def add(ts, kind, who, to, text, **more):
        item = {"ts": ts, "clock": time.strftime("%H:%M:%S", time.localtime(ts)) if ts is not None else "",
                "elapsed": "", "kind": kind, "who": who, "to": to, "text": text}
        if detail:
            item.update(more)
        rows.append((ts, item))
        state["wait"] = None
        return item

    def handle(o):
        ts, parent = _ts_of(o), o.get("parent_tool_use_id")
        msg = o.get("message") if isinstance(o.get("message"), dict) else {}
        content = [c for c in msg.get("content") or [] if isinstance(c, dict)] if isinstance(msg.get("content"), list) else []
        issuer = dispatched.get(parent, "subagent") if isinstance(parent, str) and parent else "Head of Staff"
        if o.get("type") == "assistant":
            for c in content:
                if c.get("type") != "tool_use":
                    continue
                name, inp = c.get("name") or "", c.get("input") if isinstance(c.get("input"), dict) else {}
                if name in ("Agent", "Task"):
                    to = str(inp.get("subagent_type") or "agent")
                    dispatched[c.get("id")] = to
                    desc, brief = str(inp.get("description") or "").strip(), str(inp.get("prompt") or "")
                    prompt = brief[:300]
                    add(ts, "handoff", "Head of Staff", to, f"{desc}: {prompt}" if desc else prompt, call=c.get("id"), desc=desc, full=brief)
                elif name == "mcp__loan__queue_message":
                    add(ts, "queued", issuer, "approval queue", f"{inp.get('deal_id') or '?'} to {inp.get('recipient') or '?'}: {inp.get('subject') or ''}")
                elif name == "mcp__loan__send_message":
                    add(ts, "sent", issuer, "outbox", f"Sent #{inp.get('action_id')} to the outbox folder")
                elif name == "mcp__loan__propose_change":
                    add(ts, "change proposed", issuer, "approval queue", f"{inp.get('deal_id') or '?'} {inp.get('field') or '?'} "
                        f"-> {inp.get('new_value') or ''}: {str(inp.get('reason') or '')[:300]}")
                elif name == "mcp__loan__apply_change":
                    add(ts, "change applied", issuer, "CRM", f"Applied change #{inp.get('action_id')}")
                elif name == "mcp__loan__escalate":
                    add(ts, "escalated", issuer, "a person", f"{inp.get('deal_id') or 'whole run'} ({inp.get('kind') or '?'}): "
                        f"{str(inp.get('reason') or '')[:300]}")
                elif name == "mcp__loan__save_call_task":
                    add(ts, "call task", issuer, "call list", f"{inp.get('deal_id') or '?'} ({inp.get('priority') or 'normal'}): "
                        f"{str(inp.get('reason') or '')[:300]}")
                elif name == "mcp__loan__save_briefing":
                    add(ts, "briefing saved", issuer, "founder", str(inp.get("title") or "")[:120])
                elif name == "mcp__loan__wait_for_decision":
                    raw = inp.get("action_ids")
                    ids = {i for i in (raw if isinstance(raw, list) else [raw]) if isinstance(i, int) and not isinstance(i, bool)}
                    if state["wait"] is None:
                        item = add(ts, "waiting", issuer, "a person", "")
                        state["wait"] = (item, ids)
                    else:
                        state["wait"][1].update(ids)
                    item, ids = state["wait"]
                    listed = ", ".join(f"#{i}" for i in sorted(ids))
                    item["text"] = "Waiting for a person to approve or reject " + (listed or "the queued messages")
        elif o.get("type") == "user":
            for c in content:
                if c.get("type") == "tool_result" and c.get("tool_use_id") in dispatched:
                    text = _text_of(c.get("content"))
                    if text.startswith(ASYNC_LAUNCHED):  # a background agent: its report arrives later, in a task_notification
                        async_ids.add(c["tool_use_id"])
                        continue
                    report = _report_text(text)
                    usage = o.get("toolUseResult") or o.get("tool_use_result")
                    tokens = usage.get("totalTokens") if isinstance(usage, dict) else None
                    shown = report[:300] + (f" ({tokens} tokens)" if isinstance(tokens, int) and not isinstance(tokens, bool) else "")
                    add(ts, "return", dispatched[c["tool_use_id"]], "Head of Staff", shown, call=c["tool_use_id"], full=report)
        elif o.get("type") == "system" and o.get("subtype") == "task_notification" and o.get("tool_use_id") in async_ids:
            report = _report_text(str(o.get("summary") or ""))
            add(ts, "return", dispatched[o["tool_use_id"]], "Head of Staff", report[:300], call=o["tool_use_id"], full=report)
        elif o.get("type") == "result":
            cost, turns, ms, sub = o.get("total_cost_usd"), o.get("num_turns"), o.get("duration_ms"), o.get("subtype")
            num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
            parts = [f"${cost:.2f} of ${budget:.2f} budget" if num(cost) else "cost not reported"]
            if num(turns):
                parts.append(f"{turns} turn{'' if turns == 1 else 's'}")
            parts.append(f"{round(ms / 1000) if num(ms) else 0} s")
            add(ts, "result", "Head of Staff", "", ", ".join(parts) + (f" ({sub})" if isinstance(sub, str) and sub not in ("", "success") else ""))

    # When agents run in the background, the Head of Staff's session ends in several "result" events in a row, one per
    # loop segment. Show them as one: turns and time add up; the cost is the same cumulative total in each, so keep the largest.
    kept = []
    for o in events:
        if o.get("type") == "result" and kept and kept[-1].get("type") == "result":
            kept[-1] = _merge_results(kept[-1], o)
        else:
            kept.append(o)
    for o in kept:
        try:
            handle(o)
        except Exception:  # odd model output in one event must not take the whole timeline (and the dashboard poll) down
            continue
    db = db or team.get("db") or team_db()
    if os.path.exists(db):
        with closing(loan_crm.connect(db)) as conn:
            actions = loan_crm.list_actions(conn, run_id)
        for a in sorted(actions, key=lambda a: a["id"]):
            if not a.get("decided_at"):
                continue
            try:
                ts = datetime.fromisoformat(a["decided_at"]).timestamp()
            except ValueError:
                continue
            word = "Rejected" if a["status"] == "rejected" else "Approved"
            note = (a.get("decision_note") or "").strip()
            what = (f"change #{a['id']} ({a['deal_id']} {a.get('field')} -> {a.get('new_value') or ''})"
                    if a.get("kind") == "change" else f"#{a['id']} ({a['deal_id']})")
            add(ts, "decision", a.get("decided_by") or "", "", f"{word} {what}" + (f": {note}" if note else ""), action=a["id"])
    order = sorted(range(len(rows)), key=lambda i: (rows[i][0] is not None, rows[i][0] or 0.0, i))
    out = []
    for i in order:
        ts, item = rows[i]
        if ts is not None and base is not None:
            secs = max(0, int(ts - base))
            item["elapsed"] = f"{secs // 60:02d}:{secs % 60:02d}"
        out.append(item)
    return out


def team_runs():
    return [m for m in all_runs() if m.get("kind") == "team"]


def team_rules(workspace):
    """The files that make up the team, as they are on disk: the skill, every agent, every rules page, guardrails.json."""
    ws = os.path.abspath(workspace)
    skill, guard = os.path.join(ws, ".claude", "skills", "head-of-staff", "SKILL.md"), os.path.join(ws, "rules", "guardrails.json")
    md = lambda *parts: sorted(p for p in glob.glob(os.path.join(ws, *parts, "*.md")) if os.path.isfile(p))
    return [p for p in (skill,) if os.path.isfile(p)] + md(".claude", "agents") + md("rules") + [
        p for p in (guard,) if os.path.isfile(p)]


def team_state(run_id=None):
    """Everything the Bot team view shows: the run, its actions (plus anything still pending), the timeline and rule files."""
    runs, cfg = team_runs(), team_config()
    if run_id:
        meta = next((m for m in runs if m["id"] == run_id), None)
        if not meta:
            raise KeyError(run_id)
    else:
        meta = runs[0] if runs else None  # all_runs is newest first
    team = (meta or {}).get("team") or {}
    db = team.get("db") or team_db(cfg)
    actions, escalations, call_tasks, briefing = [], [], [], None
    if os.path.exists(db):  # reading never creates the demo database
        with closing(loan_crm.connect(db)) as conn:
            mine = loan_crm.list_actions(conn, meta["id"]) if meta else []
            pending = loan_crm.list_actions(conn, status="pending")
            clients = {d["id"]: d["client"] for d in loan_crm.list_deals(conn)}
            escalations, call_tasks = loan_crm.list_escalations(conn, "open"), loan_crm.list_call_tasks(conn, "open")
            briefing = loan_crm.latest_briefing(conn)
        have = {a["id"] for a in mine}
        actions = sorted(mine + [a for a in pending if a["id"] not in have], key=lambda a: a["id"], reverse=True)
        for row in actions + escalations + call_tasks:
            row["client"] = clients.get(row["deal_id"]) or ""
    run = None
    if meta:
        run = {"id": meta["id"], "status": meta.get("status"), "cost": meta.get("cost_total"),
               "budget": team.get("budget_usd") or cfg["budget_usd"]}
    now = datetime.now(timezone.utc)
    with _schedule_lock:
        try:  # reading never creates the state file; only a corrupt one is reset (and alerted)
            sched, _, new_alerts = _open_schedule_state(now, cfg)
        except OSError:
            sched, new_alerts = _fresh_schedule_state(), []
    for alert in new_alerts:
        _toast_alert(alert)
    return {"demo": True, "run": run, "actions": actions, "timeline": team_timeline(meta["id"]) if meta else [],
            "rules": team_rules(cfg["workspace"]), "outbox": str(loan_crm.outbox_dir(db)), "approver": cfg["approver_name"],
            "schedules": team_schedules_view(cfg, sched, {m["id"]: m for m in runs}, now),
            "alerts": [a for a in reversed(sched["alerts"]) if not a["acked"]],
            "spend_today": daily_team_spend(runs=runs), "daily_budget": cfg["daily_budget_usd"],
            "job": (team.get("job") or "sweep") if meta else None,  # runs from before jobs existed were sweeps
            "escalations": escalations, "call_tasks": call_tasks, "briefing": briefing}


def _row_id(body, what):
    """The "id" of a POST body as an int; ValueError names what it should have been."""
    rid = body.get("id")
    if isinstance(rid, bool) or not isinstance(rid, (int, str)) or not str(rid).strip().isdigit():
        raise ValueError(f"id must be the number of {what}")
    return int(rid)


def team_resolve_escalation(body):
    """A person closes an open escalation with a note; stamped with the configured approver name."""
    eid = _row_id(body, "an escalation")
    note = str(body.get("note") or "").strip()
    if not note:
        raise ValueError("write a short note on what was done")
    if len(note) > TEAM_NOTE_MAX:
        raise ValueError(f"the note can be at most {TEAM_NOTE_MAX} characters")
    cfg = team_config()
    db = team_db(cfg)
    if not os.path.exists(db):
        raise KeyError("no demo data yet")
    with closing(loan_crm.connect(db)) as conn:
        loan_crm.resolve_escalation(conn, eid, cfg["approver_name"], note)
        return dict(conn.execute("SELECT * FROM escalations WHERE id = ?", (eid,)).fetchone())


def team_call_done(body):
    """A person marks a call task done; stamped with the configured approver name."""
    tid = _row_id(body, "a call task")
    cfg = team_config()
    db = team_db(cfg)
    if not os.path.exists(db):
        raise KeyError("no demo data yet")
    with closing(loan_crm.connect(db)) as conn:
        loan_crm.mark_call_done(conn, tid, cfg["approver_name"])
        return dict(conn.execute("SELECT * FROM call_tasks WHERE id = ?", (tid,)).fetchone())


def team_decide(body):
    """A person approves or rejects a pending message; the decision is stamped with the configured approver name."""
    aid = body.get("id")
    if isinstance(aid, bool) or not isinstance(aid, (int, str)) or not str(aid).strip().isdigit():
        raise ValueError("id must be the number of a queued message")
    note = str(body.get("note") or "").strip()
    if len(note) > TEAM_NOTE_MAX:
        raise ValueError(f"the note can be at most {TEAM_NOTE_MAX} characters")
    aid, cfg = int(aid), team_config()
    db = team_db(cfg)
    if not os.path.exists(db):  # nothing was ever queued: don't create an empty database just to say so
        raise KeyError("no demo data yet")
    with closing(loan_crm.connect(db)) as conn:
        loan_crm.decide(conn, aid, body.get("decision"), cfg["approver_name"], note)
        return dict(conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone())


def team_reseed(body):
    """Reset the demo data (8 fictional deals, no messages, empty outbox), unless a team run is working on it."""
    with _team_lock:  # a run that is being started holds the lock until it is launched
        if any(m.get("status") in RUNNING for m in team_runs()):
            raise ValueError("A team run is still running. Wait for it to finish or stop it, then reset the demo data.")
        db = team_db()
        with closing(loan_crm.connect(db)) as conn:
            return {"deals": loan_crm.seed(conn, date.today()), "db": db}


# ---------------------------------------------------------------- bot team schedules, retries, alerts, daily cap

SCHEDULE_HISTORY_MAX, SCHEDULE_ALERTS_MAX = 20, 50
SCHEDULER_SECONDS = 30
SLOT_MAX_DAYS = 400  # a last_slot older than this counts from here (a dashboard that was off for a year)
_schedule_lock = threading.RLock()  # the state file's read-modify-write; taken after _team_lock, never before it


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _events_cost(run_id):
    """The largest total_cost_usd of a run's result events (the CLI reports it cumulatively over resumes), or 0."""
    best = 0.0
    try:
        with open(os.path.join(run_dir(run_id), "events.jsonl"), "rb") as f:
            for line in f:
                if b'"total_cost_usd"' not in line:
                    continue
                try:
                    o = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(o, dict) and o.get("type") == "result" and (_number(o.get("total_cost_usd")) or 0) > best:
                    best = o["total_cost_usd"]
    except (OSError, KeyError):
        pass
    return best


def daily_team_spend(day=None, runs=None):
    """US$ spent by bot team runs that started on `day` (default today), by the PC's local date of each run's start.
    A finished run with no cost recorded (e.g. the dashboard stopped before pump saw its result) is read from its events."""
    day = day or date.today()
    total = 0.0
    for m in team_runs() if runs is None else runs:
        try:
            started = datetime.strptime(m.get("created") or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if started.astimezone().date() != day:
            continue
        cost = _number(m.get("cost_total")) or 0
        if cost <= 0 and m.get("status") not in RUNNING:
            cost = _events_cost(m["id"])
        total += max(cost, 0)
    return round(total, 4)


def _aware(dt, what):
    if not isinstance(dt, datetime) or dt.utcoffset() is None:
        raise ValueError(f"{what} must be a timezone-aware datetime")
    return dt


def _now_utc(now=None):
    return datetime.now(timezone.utc) if now is None else _aware(now, "now").astimezone(timezone.utc)


def _utc_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(text):
    """An ISO time from the state file as an aware UTC datetime, or None."""
    if not isinstance(text, str):
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def slots_between(schedule, after_utc, until_utc):
    """The schedule's due times S with after_utc < S <= until_utc, oldest first, as aware UTC datetimes. Days and time
    are read in the schedule's own time zone, so 08:30 Brisbane stays 08:30 Brisbane on both sides of a DST change."""
    _aware(after_utc, "after_utc")
    _aware(until_utc, "until_utc")
    tz = ZoneInfo(schedule["tz"])
    hour, minute = (int(x) for x in schedule["time"].split(":"))
    days = schedule_days(schedule["days"])
    out, day, last = [], after_utc.astimezone(tz).date(), until_utc.astimezone(tz).date()
    while day <= last:
        if day.weekday() in days:
            slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz).astimezone(timezone.utc)
            if after_utc < slot <= until_utc:
                out.append(slot)
        day += timedelta(days=1)
    return out


def latest_slot(schedule, now):
    """The newest due time <= now (None only for a schedule with no days, which config never lets through)."""
    found = slots_between(schedule, now - timedelta(days=8), now)
    return found[-1] if found else None


def next_slot(schedule, now):
    found = slots_between(schedule, now, now + timedelta(days=8))
    return found[0] if found else None


def _tz_label(tz):
    return tz.rsplit("/", 1)[-1].replace("_", " ")


def _slot_label(schedule, slot):
    """e.g. "08:30 Brisbane Tue 15 Dec", in the schedule's time zone."""
    there = slot.astimezone(ZoneInfo(schedule["tz"]))
    return f"{there:%H:%M} {_tz_label(schedule['tz'])} {there:%a} {there.day} {there:%b}"


def _due_label(schedule, slot, local_tz=None):
    """e.g. "Tue 08:30 Brisbane (06:30 your time)"; the part in brackets only when the PC's clock differs."""
    there, here = slot.astimezone(ZoneInfo(schedule["tz"])), slot.astimezone(local_tz)
    label = f"{there:%a %H:%M} {_tz_label(schedule['tz'])}"
    if here.utcoffset() != there.utcoffset():
        label += f" ({here:%a %H:%M} your time)" if here.date() != there.date() else f" ({here:%H:%M} your time)"
    return label


def schedule_state_path(cfg=None):
    """schedule_state.json beside the demo database, never in the repo."""
    return os.path.join(os.path.dirname(os.path.abspath(team_db(cfg))), "schedule_state.json")


def _fresh_schedule_state():
    # alerted_runs None = not yet baselined: the first tick records the failures that already exist without alerting them
    return {"schedules": {}, "alerts": [], "alerted_runs": None}


def _clean_schedule_state(raw):
    """One schedule's entry in the state file, with anything of the wrong type reset."""
    raw = raw if isinstance(raw, dict) else {}
    run_id = lambda v: v if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{12}", v) else None
    when = lambda v: v if _parse_utc(v) else None
    attempt = raw.get("attempt")
    history = raw.get("history") if isinstance(raw.get("history"), list) else []
    return {"enabled": raw["enabled"] if isinstance(raw.get("enabled"), bool) else None,
            "last_slot": when(raw.get("last_slot")), "last_run": run_id(raw.get("last_run")),
            "attempt": attempt if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 0 else 0,
            "finished_seen_at": when(raw.get("finished_seen_at")), "gave_up_run": run_id(raw.get("gave_up_run")),
            "history": [h for h in history if isinstance(h, dict)][-SCHEDULE_HISTORY_MAX:]}


def _clean_alert(a):
    if not isinstance(a, dict) or not isinstance(a.get("id"), int) or isinstance(a.get("id"), bool):
        return None
    return {"id": a["id"], "ts": str(a.get("ts") or ""),
            "level": a["level"] if a.get("level") in ("info", "warning", "error") else "error",
            "text": str(a.get("text") or ""), "acked": a.get("acked") is True}


def load_schedule_state(path):
    """(state, problem). A missing file is a fresh state; an unreadable or wrongly shaped one is a fresh state plus a
    description of what was wrong. OSError other than a missing file propagates: a locked file is not a corrupt one."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return _fresh_schedule_state(), None
    except (ValueError, RecursionError) as exc:
        return _fresh_schedule_state(), f"not valid JSON: {exc}"
    if (not isinstance(raw, dict) or not isinstance(raw.get("schedules", {}), dict)
            or not isinstance(raw.get("alerts", []), list) or not isinstance(raw.get("alerted_runs"), (list, type(None)))):
        return _fresh_schedule_state(), "it does not have the expected layout"
    alerts = [c for c in map(_clean_alert, raw.get("alerts", [])) if c]
    alerted = raw.get("alerted_runs")
    return {"schedules": {k: _clean_schedule_state(v) for k, v in raw.get("schedules", {}).items()},
            "alerts": alerts[-SCHEDULE_ALERTS_MAX:],
            "alerted_runs": None if alerted is None else [r for r in alerted if isinstance(r, str)]}, None


def _save_schedule_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cco.write_json_atomic(path, state)  # temp file + os.replace


def _add_alert(state, now, level, text):
    alerts = state["alerts"]
    alert = {"id": max((a["id"] for a in alerts), default=0) + 1, "ts": _utc_iso(now), "level": level, "text": text,
             "acked": False}
    alerts.append(alert)
    del alerts[:-SCHEDULE_ALERTS_MAX]
    return alert


def _toast_alert(alert):
    """Best effort, behind the same notifications setting as run toasts; never raises."""
    try:
        if settings()["notifications"]:
            notify.toast("Bot team alert", alert["text"], f"http://127.0.0.1:{PORT}/#team")
    except Exception:
        pass


def _open_schedule_state(now, cfg=None):
    """Under _schedule_lock: (state, path, new alerts). A corrupt file is kept as .corrupt and replaced by a fresh state
    with one alert; a missing file is not created here."""
    path = schedule_state_path(cfg)
    state, problem = load_schedule_state(path)
    if not problem:
        return state, path, []
    try:
        os.replace(path, path + ".corrupt")
    except OSError:
        pass
    alert = _add_alert(state, now, "error", f"The scheduler's state file could not be read ({problem}), so it was started "
                       f"fresh and the old file was kept as {os.path.basename(path)}.corrupt. Schedules carry on from "
                       "their next due time; any schedule switched on or off in the dashboard is back to its config.json "
                       "setting.")
    _save_schedule_state(path, state)
    return state, path, [alert]


def _add_history(st, slot, run_id, trigger, status, now, note=""):
    st["history"].append({"slot": _utc_iso(slot) if slot else None, "run_id": run_id, "trigger": trigger,
                          "status": status, "at": _utc_iso(now), "note": note})
    del st["history"][:-SCHEDULE_HISTORY_MAX]


def _ended(status):
    return "failed" if status == "failed" else "was interrupted"


def _start_job(schedule, trigger, start, busy, save):
    """(run id, "") or (None, why it did not start). The decision is saved before the run starts, so a state file that
    can't be written never starts the same slot twice."""
    if busy["run"]:
        return None, f"A bot team run is already running: {busy['run']}"
    try:
        save()
    except OSError as exc:
        return None, f"the schedule state could not be saved ({exc})"
    try:
        meta = start({"job": schedule["job"]}, trigger=trigger, schedule_id=schedule["id"])
    except Exception as exc:
        if not isinstance(exc, ValueError):  # a refusal is expected; anything else is worth a traceback in the console
            log.exception("bot team scheduler: %s could not start", schedule["id"])
        return None, str(exc) or type(exc).__name__
    busy["run"] = meta["id"]
    return meta["id"], ""


def _tick_schedule(schedule, cfg, state, runs, busy, now, start, save):
    """One schedule's part of a tick; returns the alerts it raised."""
    sid, name = schedule["id"], schedule["name"]
    st = state["schedules"].setdefault(sid, _clean_schedule_state({}))
    if not (schedule["enabled"] if st["enabled"] is None else st["enabled"]):
        return []
    if not st["last_slot"]:  # new, or its state was lost: count from the latest past slot, never fire it
        st["last_slot"] = _utc_iso(latest_slot(schedule, now) or now)
        return []
    if _parse_utc(st["last_slot"]) > now:  # the clock went back, or the state file came from elsewhere: never fire it
        was, slot = st["last_slot"], latest_slot(schedule, now)
        st["last_slot"] = _utc_iso(slot or now)
        _add_history(st, slot, None, "scheduled", "reset", now,
                     f"the saved last slot ({was}) was later than now, so the schedule counts from here")
        return []
    due = slots_between(schedule, max(_parse_utc(st["last_slot"]), now - timedelta(days=SLOT_MAX_DAYS)), now)
    if not due:
        return _retry_schedule(schedule, cfg, state, st, runs, busy, now, start, save)
    slot, age = due[-1], now - due[-1]
    grace, catchup = timedelta(minutes=cfg["grace_minutes"]), timedelta(hours=cfg["catchup_hours"])
    if busy["run"] and age <= grace:
        return []  # wait for the running one; a later tick decides
    too_late = age > grace and age > catchup
    missed = due[:-1] + ([slot] if too_late else [])
    alerts = []
    st.update(last_slot=_utc_iso(slot), attempt=1, last_run=None, finished_seen_at=None, gave_up_run=None)
    if missed:
        alerts.append(_add_alert(state, now, "warning", f"Missed {len(missed)} run(s) of {name} (last due "
                                 f"{_slot_label(schedule, missed[-1])}); the dashboard was not running."))
        _add_history(st, missed[-1], None, "scheduled", "missed", now, f"{len(missed)} run(s) missed")
    if too_late:
        return alerts
    trigger = "scheduled" if age <= grace else "catch-up"
    run_id, reason = _start_job(schedule, trigger, start, busy, save)
    if not run_id:
        _add_history(st, slot, None, trigger, "refused: " + reason, now)
        alerts.append(_add_alert(state, now, "error", f"{name} did not run (due {_slot_label(schedule, slot)}): {reason}"))
        return alerts
    st["last_run"] = run_id
    _add_history(st, slot, run_id, trigger, "started", now)
    if trigger == "catch-up":
        here = now.astimezone(ZoneInfo(schedule["tz"]))
        alerts.append(_add_alert(state, now, "warning", f"Ran late: {name} was due at {_slot_label(schedule, slot)}, "
                                 f"started at {here:%H:%M} {_tz_label(schedule['tz'])}."))
    return alerts


def _retry_schedule(schedule, cfg, state, st, runs, busy, now, start, save):
    """A failed or interrupted scheduled run is started again once after retry_delay_seconds; after max_attempts a
    person is alerted, once. Stopped, done and awaiting-approval runs are left alone."""
    rid = st["last_run"]
    if not rid or rid == st["gave_up_run"] or rid not in runs:
        return []
    status = runs[rid].get("status")
    if status in RUNNING:  # continued by hand: the delay starts again if it fails again
        st["finished_seen_at"] = None
        return []
    if status not in ("failed", "interrupted"):
        return []
    seen = _parse_utc(st["finished_seen_at"])
    if not seen:
        seen, st["finished_seen_at"] = now, _utc_iso(now)
    name = schedule["name"]
    if st["attempt"] >= cfg["max_attempts"]:
        st["gave_up_run"] = rid
        times = {1: "once", 2: "twice"}.get(st["attempt"], f"{st['attempt']} times")
        return [_add_alert(state, now, "error", f"{name} failed {times} ({status}). A person needs to look at run {rid}.")]
    if now < seen + timedelta(seconds=cfg["retry_delay_seconds"]) or busy["run"]:
        return []
    st.update(last_run=None, attempt=st["attempt"] + 1, finished_seen_at=None)
    new_id, reason = _start_job(schedule, "retry", start, busy, save)
    slot = _parse_utc(st["last_slot"])
    if new_id:
        st["last_run"] = new_id
        _add_history(st, slot, new_id, "retry", "started", now, f"attempt {st['attempt']} after run {rid} {status}")
        return []
    _add_history(st, slot, None, "retry", "refused: " + reason, now, f"after run {rid} {status}")
    return [_add_alert(state, now, "error", f"{name} could not be retried after run {rid} {_ended(status)}: {reason}")]


def _alert_failed_runs(state, runs, now):
    """One alert per team run (manual ones too) that ended failed or interrupted. Returns the alerts to toast: a run
    that ended on its own was already toasted by pump, so only the others (e.g. cut off by a restart) are."""
    failed = {rid: m for rid, m in runs.items() if m.get("status") in ("failed", "interrupted")}
    if state["alerted_runs"] is None:  # a new state file: failures from before it existed are history, not news
        state["alerted_runs"] = sorted(failed)
        return []
    known, toast = set(state["alerted_runs"]), []
    for rid, m in sorted(failed.items(), key=lambda kv: kv[1].get("created") or ""):
        if rid in known:
            continue
        team = m.get("team") or {}
        job = team.get("job") if team.get("job") in TEAM_JOBS else "sweep"
        what = ", ".join([TEAM_JOB_LABELS[job]] + ([team["trigger"]] if team.get("trigger") in TEAM_TRIGGERS else []))
        alert = _add_alert(state, now, "error", f"Bot team run {rid} ({what}) {_ended(m['status'])}.")
        told = (m["status"] == "failed" and m.get("finished")) or (m["status"] == "interrupted" and m.get("ended_reason"))
        if not told:
            toast.append(alert)
    state["alerted_runs"] = sorted(failed)  # a run that is continued and then fails again is alerted again
    return toast


def scheduler_tick(now=None, start=None):
    """One pass of the bot team scheduler: every 30 s from scheduler_loop; tests pass a fixed `now` and a fake `start`
    (called like start_team_run(body, trigger=..., schedule_id=...)). Starts each enabled schedule's due job once,
    retries a failed scheduled run once, and raises alerts for missed, late, refused and failed runs."""
    now = _now_utc(now)
    start = start or start_team_run
    cfg = team_config()
    with _team_lock, _schedule_lock:  # team starts hold _team_lock until launched, so the run list can't change under us
        state, path, alerts = _open_schedule_state(now, cfg)
        runs = {m["id"]: m for m in team_runs()}
        busy = {"run": next((rid for rid, m in runs.items() if m.get("status") in RUNNING), None)}
        save = lambda: _save_schedule_state(path, state)
        for schedule in cfg["schedules"]:
            try:
                alerts += _tick_schedule(schedule, cfg, state, runs, busy, now, start, save)
            except Exception:
                log.exception("bot team scheduler: schedule %s was skipped this time", schedule["id"])
        alerts += _alert_failed_runs(state, runs, now)
        save()
    for alert in alerts:
        _toast_alert(alert)


def scheduler_lock_path(cfg=None):
    return os.path.join(os.path.dirname(schedule_state_path(cfg)), "scheduler.lock")


def acquire_scheduler_lock(path):
    """A non-blocking exclusive OS lock on `path`: the open file descriptor, or None if another holder has it. Two
    dashboards share the runs folder, the demo database and the state file; only the holder may run the schedules."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # the first byte; position 0, as the file was just opened
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def release_scheduler_lock(fd):
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def scheduler_loop():
    """Started by serve() only, when team.scheduler is true; never on import or by tests. Ticks only while this process
    holds scheduler.lock (kept for the life of the process); a second dashboard waits and takes over if the first exits."""
    held, told = None, False
    try:
        while True:
            try:
                if held is None:
                    path = scheduler_lock_path()
                    held = acquire_scheduler_lock(path)
                    if held is None and not told:
                        log.warning("bot team scheduler: another dashboard holds %s, so this one won't run schedules",
                                    path)
                        told = True
                if held is not None:
                    scheduler_tick()
            except Exception:
                log.exception("bot team scheduler tick failed")
            time.sleep(SCHEDULER_SECONDS)
    finally:
        if held is not None:
            release_scheduler_lock(held)


def _history_view(h, runs):
    """A history entry with the run's current status in place of "started"."""
    out = {k: h.get(k) for k in ("slot", "run_id", "trigger", "status", "at", "note")}
    rid = out["run_id"]
    if out["status"] == "started" and isinstance(rid, str) and rid in runs:
        out["status"] = runs[rid].get("status")
    return out


def team_schedules_view(cfg, state, runs, now, local_tz=None):
    """The schedules as the Bot team view shows them; next_due is in the PC's local time (or local_tz, for tests)."""
    out = []
    for s in cfg["schedules"]:
        st = state["schedules"].get(s["id"]) or _clean_schedule_state({})
        due = next_slot(s, now)
        history = [_history_view(h, runs) for h in reversed(st["history"])]
        out.append({"id": s["id"], "name": s["name"], "job": s["job"],
                    "enabled": s["enabled"] if st["enabled"] is None else st["enabled"],
                    "days": s["days"], "time": s["time"], "tz": s["tz"],
                    "next_due": due.astimezone(local_tz).isoformat(timespec="seconds") if due else None,
                    "next_due_label": _due_label(s, due, local_tz) if due else "",
                    "last": {k: history[0][k] for k in ("slot", "run_id", "trigger", "status", "at")} if history else None,
                    "history": history[:10]})
    return out


def _find_schedule(cfg, sid):
    if not isinstance(sid, str) or not sid:
        raise ValueError("id must be the id of a schedule")
    found = next((s for s in cfg["schedules"] if s["id"] == sid), None)
    if not found:
        raise KeyError(f"schedule {sid}")
    return found


def team_schedule_set(body, now=None):
    """Switch a schedule on or off from the dashboard (kept in the state file, over config.json). Switching it on counts
    from the latest slot that has already passed and drops any pending retry, so it never fires a past slot."""
    enabled = body.get("enabled")
    if not isinstance(body.get("id"), str) or not body["id"]:
        raise ValueError("id must be the id of a schedule")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    cfg = team_config()
    schedule = _find_schedule(cfg, body["id"])
    now = _now_utc(now)
    with _schedule_lock:
        state, path, alerts = _open_schedule_state(now, cfg)
        st = state["schedules"].setdefault(schedule["id"], _clean_schedule_state({}))
        st["enabled"] = enabled
        if enabled:
            st.update(last_slot=_utc_iso(latest_slot(schedule, now) or now), last_run=None, finished_seen_at=None,
                      gave_up_run=None)
        _save_schedule_state(path, state)
    for alert in alerts:
        _toast_alert(alert)
    return {"schedules": team_schedules_view(cfg, state, {m["id"]: m for m in team_runs()}, now)}


def team_schedule_fire(body, now=None):
    """"Fire now": start a schedule's job straight away (trigger manual) and record it in that schedule's history."""
    cfg = team_config()
    schedule = _find_schedule(cfg, body.get("id"))
    alerts = []
    with _team_lock:  # the same lock order as scheduler_tick: _team_lock, then _schedule_lock
        meta = start_team_run({"job": schedule["job"]}, trigger="manual", schedule_id=schedule["id"])
        now = _now_utc(now)
        try:
            with _schedule_lock:
                state, path, alerts = _open_schedule_state(now, cfg)
                st = state["schedules"].setdefault(schedule["id"], _clean_schedule_state({}))
                _add_history(st, None, meta["id"], "manual", "started", now, "started from the dashboard")
                _save_schedule_state(path, state)
        except OSError:  # the run has started; a history line that couldn't be saved must not hide that
            log.exception("bot team: run %s started, but its schedule history could not be saved", meta["id"])
    for alert in alerts:
        _toast_alert(alert)
    return meta


def team_alerts_ack(body):
    """Dismiss one alert ({"id": 3}) or all of them ({"id": "all"}); returns the alerts still showing."""
    target = body.get("id")
    if target != "all":
        if isinstance(target, bool) or not isinstance(target, (int, str)) or not str(target).strip().isdigit():
            raise ValueError('id must be the number of an alert, or "all"')
        target = int(target)
    now = datetime.now(timezone.utc)
    with _schedule_lock:
        state, path, alerts = _open_schedule_state(now)
        hits = [a for a in state["alerts"] if target == "all" or a["id"] == target]
        if target != "all" and not hits:
            raise KeyError(f"alert {target}")
        for a in hits:
            a["acked"] = True
        _save_schedule_state(path, state)
    for alert in alerts:
        _toast_alert(alert)
    return {"alerts": [a for a in reversed(state["alerts"]) if not a["acked"]]}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def allowed_host(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def handle_api(self, fn):
        try:
            self.reply(200, fn())
        except (KeyError, FileNotFoundError) as exc:
            self.reply(404, {"error": f"not found: {exc}"})
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        except Exception as exc:
            self.reply(500, {"error": repr(exc)})

    def do_GET(self):
        if not self.allowed_host():
            return self.reply(403, {"error": "bad host"})
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            with open(os.path.join(cco.REPO, "ui", "index.html"), "rb") as f:
                return self.reply(200, f.read().replace(b"__TOKEN__", TOKEN.encode()), "text/html; charset=utf-8")
        if u.path == "/api/attachment":
            try:
                data, ctype = attachment(q.get("id"), q.get("name"))
            except (KeyError, OSError):
                return self.reply(404, {"error": "not found"})
            return self.reply(200, data, ctype)
        routes = {
            "/api/projects": list_projects,
            "/api/project": lambda: project_detail(q["name"]),
            "/api/session": lambda: session_detail(q["name"], q["id"]),
            "/api/run": lambda: run_detail(q["id"], int(q.get("since", 0))),
            "/api/roles": roles_state,
            "/api/settings": settings,
            "/api/activity": lambda: activity(q["session"], int(q["since"]) if q.get("since", "").isdigit() else 0),
            "/api/git": lambda: git_tree(q["session"]),
            "/api/team": lambda: team_state(q.get("run")),
        }
        if u.path not in routes:
            return self.reply(404, {"error": "no such route"})
        self.handle_api(routes[u.path])

    def do_POST(self):
        if not self.allowed_host():
            return self.reply(403, {"error": "forbidden"})
        if self.headers.get("X-CCO-Token") != TOKEN:
            return self.reply(403, {"error": "This page is out of date because the dashboard was restarted. Press F5 to refresh, then try again."})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            return self.reply(413, {"error": "request too large; attach fewer or smaller images"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "bad json"})
        routes = {"/api/run/start": start_run, "/api/run/message": message_run, "/api/run/stop": stop_run,
                  "/api/pause": pause, "/api/continue": resume, "/api/open": open_in_vscode, "/api/roles": save_roles,
                  "/api/settings": save_settings, "/api/queue/add": queue_add, "/api/queue/remove": queue_remove,
                  "/api/queue/move": queue_move, "/api/team/decide": team_decide, "/api/team/reseed": team_reseed,
                  "/api/team/schedule": team_schedule_set, "/api/team/schedule/fire": team_schedule_fire,
                  "/api/team/alerts/ack": team_alerts_ack, "/api/team/escalations/resolve": team_resolve_escalation,
                  "/api/team/calls/done": team_call_done}
        path = urlparse(self.path).path
        if path not in routes:
            return self.reply(404, {"error": "no such route"})
        self.handle_api(lambda: routes[path](body))


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows SO_REUSEADDR would let two servers share the port
    daemon_threads = True


def already_running(url):
    try:
        with urllib.request.urlopen(url + "api/roles", timeout=2) as r:
            return "roles" in json.load(r)
    except Exception:
        return False


def serve(port=8765, open_browser=True):
    global PORT
    PORT = port
    url = f"http://127.0.0.1:{port}/"
    if already_running(url):
        print(f"The dashboard is already running at {url}")
        if open_browser:
            webbrowser.open(url)
        return
    try:
        server = Server(("127.0.0.1", port), Handler)
    except OSError:
        raise SystemExit(f"Port {port} is used by another program. Try: python cco.py ui --port 8766")
    os.makedirs(RUNS, exist_ok=True)
    threading.Thread(target=usage_loop, daemon=True).start()
    threading.Thread(target=queue_loop, daemon=True).start()
    if team_config()["scheduler"]:  # bot team schedules: started here only, never on import
        threading.Thread(target=scheduler_loop, daemon=True).start()
    print(f"Orchestrator dashboard on {url}  (close this window or press Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
