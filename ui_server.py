"""Local dashboard for claude-orchestrator: projects, plans, live agents, usage, headless runs.

Started by `python cco.py ui`. Listens on 127.0.0.1 only; every POST needs the page's token.
"""
import base64
import binascii
import glob
import hashlib
import itertools
import json
import logging
import math
import os
import random
import re
import secrets
import shutil
import sqlite3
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

import board
import cco
import jira_client
import notify
import present
import run_git
import showcase
import task_queue
import ticket_watch
from team import bots, deal_board, loan_crm, tool_names

sys.path.insert(0, os.path.join(cco.REPO, "hooks"))
os.environ.setdefault("CCO_HOME", cco.ORCH)  # share limits.json and config with the installed hooks, not the repo copy
from cost_guard import last_main_usage, lines_reversed  # noqa: E402
import limits as plan_limits  # noqa: E402

log = logging.getLogger("cco.ui")

PROJECTS = os.path.join(cco.CLAUDE, "projects")
PLANS = os.path.join(cco.ORCH, "plans")
RUNS = os.path.join(cco.ORCH, "runs")
HOME = os.path.expanduser("~")  # presentation mode hides this folder and the user name in it
DETAIL_PLANS = 10  # plans per project in /api/project, newest first (presentation mode's "task-<n>" counts these)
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

# Bot team runs (the demo loan pipeline): an Operations Manager session with only the loan MCP tools and its specialist subagents.
TEAM_JOBS = {"sweep": "Run the morning pipeline sweep.", "briefing": "Run the daily briefing."}  # job -> its task
TEAM_JOB_LABELS = {"sweep": "morning sweep", "briefing": "daily briefing"}
TEAM_TRIGGERS = ("manual", "scheduled", "catch-up", "retry")
TEAM_TASK = TEAM_JOBS["sweep"]
TEAM_SYSTEM_PROMPT = ("You are the Operations Manager for a demo loan pipeline. Use the head-of-staff skill in this workspace "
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


def project_home(name):
    """(cwd, transcript folder or None for a repo-only project) of a dashboard project name; KeyError if there is none."""
    if name.startswith("repo:"):
        cwd = name[5:]
        if norm(cwd) not in {norm(p) for p in repo_folders()}:
            raise KeyError(name)
        return cwd, None
    pdir = os.path.join(PROJECTS, name)
    if not os.path.isdir(pdir) or os.path.dirname(os.path.abspath(pdir)) != os.path.abspath(PROJECTS):
        raise KeyError(name)
    return project_cwd(name), pdir


def project_detail(name):
    cwd, pdir = project_home(name)
    usage = (USAGE["by_project"].get(name) if pdir else None) or {"total": None, "agent": {}, "model": {}, "session": {}}
    sessions = [session_entry(path, m, usage["session"]) for m, path in main_transcripts(pdir)[:10]] if pdir else []
    label = os.path.basename(cwd.rstrip("\\/"))
    for path, _ in REPO_REFS["by_repo"].get(label.lower(), []):  # sessions started elsewhere that worked here
        if os.path.exists(path):
            home = os.path.basename(os.path.dirname(path))
            sessions.append(session_entry(path, os.path.getmtime(path), USAGE["by_project"].get(home, {}).get("session", {}),
                                          elsewhere=project_cwd(home)))
    sessions.sort(key=lambda s: s["last_active"], reverse=True)
    plans = [parse_plan(p) for p in plan_files(label)[:DETAIL_PLANS]]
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


# ---------------------------------------------------------------- plan board (kanban)

BAD_PLAN_NAME = re.compile(r"[\\/]|\.\.")  # a plan is asked for by its bare file name only


def checked_plan(path):
    """`path` when it is a file directly in a project's folder under PLANS; KeyError otherwise (or when it is None)."""
    if path is None or norm(os.path.dirname(os.path.dirname(os.path.abspath(path)))) != norm(PLANS):
        raise KeyError("plan")
    return path


def pick_plan(files, plan=None):
    """The file of `files` (plan_files order) whose name is `plan`, else the newest when plan is empty; KeyError when
    there is none or the name has "/", "\\" or ".." in it."""
    if plan:
        if BAD_PLAN_NAME.search(plan):
            raise KeyError("plan")
        return checked_plan(next((f for f in files if os.path.basename(f) == plan), None))
    return checked_plan(files[0] if files else None)


def read_board(path, hide_text=False):
    with open(path, encoding="utf-8", errors="replace") as f:
        return board.build_board(f.read(), hide_text=hide_text)


def plan_board(name, plan=None):
    """GET /api/board: the kanban (board.build_board) of one plan of a project, the newest unless `plan` names another."""
    cwd, _ = project_home(name)
    return read_board(pick_plan(plan_files(os.path.basename(cwd.rstrip("\\/"))), plan))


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
    return sorted(out, key=lambda m: str(m.get("created") or ""), reverse=True)  # a null "created" sorts as the oldest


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
    if meta.get("budget_usd") is not None:  # ticket runs (and any run started with a budget)
        cmd += ["--max-budget-usd", str(run_budget(meta, resume))]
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
    budget, source = run_budget_value(body.get("budget_usd")), run_source(body.get("source"))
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
    if budget is not None:
        meta["budget_usd"] = budget
    if source:
        meta["source"] = source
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
    except Exception as exc:
        undo_branch(meta)
        if meta["id"] not in PROCS:  # never launched: the saved record must not read as a run that went on
            meta.update(status="failed", finished=iso(time.time()),
                        ended_reason=f"Could not start: {(str(exc) or type(exc).__name__)[:200]}")
            try:
                save_meta(meta)
            except OSError:
                log.exception("run %s could not start, and its record could not be marked failed", meta["id"])
        raise
    return meta


RUN_BUDGET_RANGE = (0.5, 50.0)
TICKET_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,19}-\d{1,9}")


def run_budget_value(value):
    """A start body's "budget_usd": None (no budget) or a number from 0.5 to 50 as a float; ValueError otherwise."""
    if value is None:
        return None
    low, high = RUN_BUDGET_RANGE
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not low <= value <= high):
        raise ValueError("budget_usd must be between 0.5 and 50")
    return float(value)


def run_source(value):
    """A start body's "source": None, or the Jira ticket a run works on, {"kind": "jira", "key", "url"}, with the url on
    the configured site. Only for linking back from the dashboard; it changes nothing about the run."""
    if value is None:
        return None
    if (not isinstance(value, dict) or value.get("kind") != "jira" or not isinstance(value.get("key"), str)
            or not TICKET_KEY.fullmatch(value["key"]) or not isinstance(value.get("url"), str)):
        raise ValueError('source must be {"kind": "jira", "key": <ticket key>, "url": <ticket link>}')
    site = tickets_config()["site"]
    if not site or not value["url"].startswith(site + "/"):
        raise ValueError("source.url must be a link on the configured Jira site")
    return {"kind": "jira", "key": value["key"], "url": value["url"]}


class BudgetUsedUp(ValueError):
    """A run's budget_usd is spent, so it can't be resumed or messaged; budget and spent are in US$."""

    def __init__(self, budget, spent):
        super().__init__("The budget for this run is used up")
        self.budget, self.spent = budget, spent


def run_budget(meta, resume=None):
    """--max-budget-usd of a run started with budget_usd: always the whole budget, as team_budget does (on a resume the
    CLI's check already counts the session's earlier spend); a used-up budget is refused with BudgetUsedUp."""
    budget = float(meta["budget_usd"])
    spent = float(meta.get("cost_total") or 0)
    if resume and spent >= budget:
        raise BudgetUsedUp(budget, spent)
    return budget


def message_run(body):
    meta = load_meta(body.get("id"))
    with team_slot(meta):  # a no-op for runs that are not bot team runs
        return _message_run(body, meta)


def _message_run(body, meta):
    if not meta or meta["id"] in PROCS:
        raise ValueError("run not found or still running")
    if not meta.get("session_id"):
        raise ValueError("this run has no session to continue")
    if meta.get("budget_usd") is not None:
        run_budget(meta, resume=True)  # refuses before anything is saved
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
        if run.get("budget_usd") is not None:
            run_budget(run, resume=True)  # a used-up budget is refused before anything changes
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
            "queue_max_runs": int(cfg.get("queue_max_runs", 1)), "presentation": bool(cfg.get("presentation", False))}


def save_settings(body):
    if body.get("presentation") is True:  # presentation mode needs a showcase.json to mask with; else nothing is saved
        try:
            present.Presenter.load(cco.ORCH, HOME)
        except present.PresentError as exc:
            raise ValueError(str(exc)) from None
    with _config_lock:
        cfg = cco.installed_config()
        for key in ("notifications", "commit_steps", "presentation"):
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
    """A bot team run: headless Operations Manager in the team workspace, no git branch, seeded demo data if there is none.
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


TIMELINE_KEYS = ("ts", "clock", "elapsed", "kind", "who", "to", "text")  # every item has these; detail adds more
DEV_LOG_EVENTS = {"dev-request": 0, "ticket-created": 2, "ticket-failed": 2}  # log events shown, and their order in a second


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
        issuer = dispatched.get(parent, "subagent") if isinstance(parent, str) and parent else "Operations Manager"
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
                    add(ts, "handoff", "Operations Manager", to, f"{desc}: {prompt}" if desc else prompt, call=c.get("id"), desc=desc, full=brief)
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
                    add(ts, "return", dispatched[c["tool_use_id"]], "Operations Manager", shown, call=c["tool_use_id"], full=report)
        elif o.get("type") == "system" and o.get("subtype") == "task_notification" and o.get("tool_use_id") in async_ids:
            report = _report_text(str(o.get("summary") or ""))
            add(ts, "return", dispatched[o["tool_use_id"]], "Operations Manager", report[:300], call=o["tool_use_id"], full=report)
        elif o.get("type") == "result":
            cost, turns, ms, sub = o.get("total_cost_usd"), o.get("num_turns"), o.get("duration_ms"), o.get("subtype")
            num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
            parts = [f"${cost:.2f} of ${budget:.2f} budget" if num(cost) else "cost not reported"]
            if num(turns):
                parts.append(f"{turns} turn{'' if turns == 1 else 's'}")
            parts.append(f"{round(ms / 1000) if num(ms) else 0} s")
            add(ts, "result", "Operations Manager", "", ", ".join(parts) + (f" ({sub})" if isinstance(sub, str) and sub not in ("", "success") else ""))

    # When agents run in the background, the Operations Manager's session ends in several "result" events in a row, one per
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
            logged = [e for e in loan_crm.get_log(conn, run_id) if e.get("event") in DEV_LOG_EVENTS]
        for ts, _, _, args, more in sorted(_db_timeline(actions, logged), key=lambda f: f[:3]):
            add(ts, *args, **more)
    order = sorted(range(len(rows)), key=lambda i: (rows[i][0] is not None, rows[i][0] or 0.0, i))
    out = []
    for i in order:
        ts, item = rows[i]
        if ts is not None and base is not None:
            secs = max(0, int(ts - base))
            item["elapsed"] = f"{secs // 60:02d}:{secs % 60:02d}"
        out.append(item)
    return out


def _local_ts(stamp):
    """POSIX time of a demo database stamp (local time, ISO), or None."""
    try:
        return datetime.fromisoformat(str(stamp)).timestamp()
    except (TypeError, ValueError):
        return None


def _db_timeline(actions, logged):
    """The timeline items the demo database adds, as (ts, order, id, add() arguments, detail fields): each decision,
    and each dev request raised and its ticket made or failed (from the log). order puts a raise before its decision
    and the decision before its ticket when they share a second."""
    out, by_id = [], {a["id"]: a for a in actions}
    for a in actions:
        ts = _local_ts(a.get("decided_at")) if a.get("decided_at") else None
        if ts is None:
            continue
        word = "Rejected" if a["status"] == "rejected" else "Approved"
        note = (a.get("decision_note") or "").strip()
        if a.get("kind") == "change":
            what = f"change #{a['id']} ({a['deal_id']} {a.get('field')} -> {a.get('new_value') or ''})"
        elif a.get("kind") == loan_crm.DEV_REQUEST:
            what = f"dev request #{a['id']} ({a.get('subject') or ''})"
        else:
            what = f"#{a['id']} ({a['deal_id']})"
        out.append((ts, 1, a["id"], ("decision", a.get("decided_by") or "", "", f"{word} {what}" + (f": {note}" if note else "")),
                    {"action": a["id"]}))
    for e in logged:
        ts = _local_ts(e.get("ts"))
        m = re.match(r"#(\d+)\s*(.*)", str(e.get("detail") or ""), re.S)
        if ts is None or not m:
            continue
        aid, rest = int(m.group(1)), m.group(2).strip()
        event = e["event"]
        if event == "dev-request":
            row = by_id.get(aid) or {}
            title, rule = str(row.get("subject") or ""), str(row.get("purpose") or "")
            text = (title + (f" ({rule})" if rule and rule.casefold() not in title.casefold() else "")) if title else rest
            actor = e.get("actor") or ""
            args = ("dev-request", "Operations Manager" if actor in ("", "head-of-staff") else actor, "approval queue",
                    f"Dev request #{aid}: {text}")
        elif event == "ticket-created":
            args = ("ticket-created", "dashboard", "Jira", f"Ticket {rest} created for dev request #{aid}")
        else:
            args = ("ticket-failed", "dashboard", "Jira", f"Ticket for dev request #{aid} not created: {rest}")
        out.append((ts, DEV_LOG_EVENTS[event], e.get("id") or 0, args, {"action": aid}))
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


def _is_sweep(meta):
    return ((meta.get("team") or {}).get("job") or "sweep") == "sweep"  # runs from before jobs existed were sweeps


def _clock_of(created):
    """HH:MM, in local time, of a run's "created" stamp (UTC, "...Z"); "" when it can't be read."""
    try:
        when = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone().strftime("%H:%M")


def _team_run_rows(meta, cfg):
    """The deal board's rows for one run, read on a fresh connection: (deals, its actions, its escalations, its call
    tasks), closed ones too. All empty while the run's demo database does not exist (reading never creates it)."""
    db = (meta.get("team") or {}).get("db") or team_db(cfg)
    if not os.path.exists(db):
        return [], [], [], []
    with closing(loan_crm.connect(db)) as conn:
        return (loan_crm.list_deals(conn), loan_crm.list_actions(conn, meta["id"]),
                [e for e in loan_crm.list_escalations(conn, "") if e.get("run_id") == meta["id"]],
                [t for t in loan_crm.list_call_tasks(conn, "") if t.get("run_id") == meta["id"]])


def team_state(run_id=None):
    """Everything the Bot team view shows: the run, its actions (plus anything still pending), the timeline and rule files,
    the bots with their status in that run, and the deal board of the latest sweep (board_run)."""
    runs, cfg = team_runs(), team_config()
    if run_id:
        meta = next((m for m in runs if m["id"] == run_id), None)
        if not meta:
            raise KeyError(run_id)
    else:
        meta = runs[0] if runs else None  # all_runs is newest first
    team = (meta or {}).get("team") or {}
    db = team.get("db") or team_db(cfg)
    actions, escalations, call_tasks, briefing, dev_rows = [], [], [], None, []
    deals, mine, run_escalations, run_calls = [], [], [], []  # the deal board's rows: this run's only, closed ones too
    if os.path.exists(db):  # reading never creates the demo database
        with closing(loan_crm.connect(db)) as conn:
            mine = loan_crm.list_actions(conn, meta["id"]) if meta else []
            pending = loan_crm.list_actions(conn, status="pending")
            deals = loan_crm.list_deals(conn)
            clients = {d["id"]: d["client"] for d in deals}
            escalations, call_tasks = loan_crm.list_escalations(conn, "open"), loan_crm.list_call_tasks(conn, "open")
            if meta:
                run_escalations = [e for e in loan_crm.list_escalations(conn, "") if e.get("run_id") == meta["id"]]
                run_calls = [t for t in loan_crm.list_call_tasks(conn, "") if t.get("run_id") == meta["id"]]
            briefing = loan_crm.latest_briefing(conn)
            dev_rows = loan_crm.list_actions(conn, kind=loan_crm.DEV_REQUEST)[:DEV_REQUESTS_SHOWN]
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
    # One parse for both: the board reads the bots' whole reports ("full"; the shown text is clipped to 300 characters),
    # the page gets the items exactly as team_timeline(run_id) makes them.
    timeline = team_timeline(meta["id"], detail=True) if meta else []
    # The deal board follows the latest sweep (or the sweep ?run= names), not the run shown: a briefing has no deals.
    board_meta = meta if run_id and meta and _is_sweep(meta) else next((m for m in runs if _is_sweep(m)), None)
    if board_meta is None:  # never a sweep: every deal is "Not checked yet"
        board_deals, board_rows, board_timeline = deals, ([], [], []), []
    elif board_meta is meta:
        board_deals, board_rows, board_timeline = deals, (mine, run_escalations, run_calls), timeline
    else:
        board_deals, *board_rows = _team_run_rows(board_meta, cfg)
        board_timeline = team_timeline(board_meta["id"], detail=True)
    deal_cards = deal_board.build(board_deals, *board_rows, board_timeline,
                                  run_started=board_meta.get("created") if board_meta else None)
    board_run = ({"id": board_meta["id"], "job": "sweep", "created": board_meta.get("created") or "",
                  "clock": _clock_of(board_meta.get("created"))} if board_meta else None)
    bot_list = bots.build(bots.read_agents(cfg["workspace"]), team.get("head_model") or cfg["head_model"],
                          [t[len(bots.LOAN_PREFIX):] for t in TEAM_ALLOWED if t.startswith(bots.LOAN_PREFIX)],
                          {"id": meta["id"], "job": team.get("job") or "sweep", "running": meta.get("status") in RUNNING}
                          if meta else None, timeline, deal_cards if board_meta is meta else None,
                          actions=mine, escalations=run_escalations, briefing=briefing)
    presenting = _presenting()
    dev_requests, dev_team, tcfg = _dev_team_view(dev_rows, presenting)
    state = {"demo": True, "run": run, "actions": actions,
             "timeline": [{k: v for k, v in item.items() if k in TIMELINE_KEYS} for item in timeline], "board": deal_cards,
             "board_run": board_run, "bots": bot_list,
             "rules": team_rules(cfg["workspace"]), "outbox": str(loan_crm.outbox_dir(db)), "approver": cfg["approver_name"],
             "schedules": team_schedules_view(cfg, sched, {m["id"]: m for m in runs}, now),
             "alerts": [a for a in reversed(sched["alerts"]) if not a["acked"]],
             "spend_today": daily_team_spend(runs=runs), "daily_budget": cfg["daily_budget_usd"],
             "job": (team.get("job") or "sweep") if meta else None,  # runs from before jobs existed were sweeps
             "escalations": escalations, "call_tasks": call_tasks, "briefing": briefing,
             "dev_requests": dev_requests, "dev_team": dev_team}
    if not presenting:
        return state
    for a in actions:  # presentation mode: no Jira address anywhere
        if "ticket_url" in a:
            a["ticket_url"] = ""
    return _hide_host(state, _jira_host(tcfg))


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
    """A person approves or rejects a pending action; the decision is stamped with the configured approver name. An
    approved dev request then gets its Jira ticket (team_create_dev_ticket): the answer is its row with ticket_key or
    ticket_error, and the approval stands whatever Jira or the ticket step does."""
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
        row = dict(conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone())
    if row.get("kind") != loan_crm.DEV_REQUEST or row["status"] != "approved":
        return row
    try:
        row = team_create_dev_ticket(aid)
    except Exception:
        log.exception("dev request #%s was approved, but the ticket step failed", aid)
        row = dict(row, ticket_error="Approved, but the ticket was not created (see the dashboard log). Press Retry.")
    return _dev_ticket_answer(row)


def team_reseed(body):
    """Reset the demo data (8 fictional deals, no messages, empty outbox), unless a team run is working on it."""
    with _team_lock:  # a run that is being started holds the lock until it is launched
        if any(m.get("status") in RUNNING for m in team_runs()):
            raise ValueError("A team run is still running. Wait for it to finish or stop it, then reset the demo data.")
        db = team_db()
        with closing(loan_crm.connect(db)) as conn:
            return {"deals": loan_crm.seed(conn, date.today()), "db": db}


# ---------------------------------------------------------------- bot team dev requests -> Jira tickets
# An approved dev request becomes a Jira ticket in the Tickets project (labels: its label, bot-team and the request's
# own cco-req-<hash>-<id>), which the ticket watcher then runs like any other. No double tickets: one creation at a time
# (DEV_TICKET_LOCK), a sent row is never sent again, a ticket made but not yet recorded is remembered in this process
# (DEV_TICKETS_MADE, since Jira's search can miss a ticket made seconds ago), and Jira is searched for the request's own
# label before every create, so a ticket made just before a crash or a busy database is recorded, not made again.

DEV_TICKET_LOCK = threading.Lock()
DEV_TICKETS_MADE = {}  # label -> (key, url) of a ticket created but not recorded yet; guarded by DEV_TICKET_LOCK
DEV_TICKET_DB_TRIES = 3  # mark_ticket / mark_ticket_error attempts while the demo database is busy
DEV_TICKET_PAUSE = (0.05, 0.1)  # seconds between those attempts (random in this range)
DEV_REQUESTS_SHOWN = 5
DEV_REQUEST_FIELDS = ("id", "status", "subject", "body", "purpose", "created_at", "decided_at", "ticket_key",
                      "ticket_url", "ticket_error")
DEV_TICKET_FOOTER = "Demo data: fictional deals only."
DEV_TICKET_UNEXPECTED = "the ticket could not be created: an unexpected error (details in the dashboard log)"


def _presenting():
    """True unless presentation mode is known to be off (a setting that can't be read counts as on)."""
    return presentation_state() is not False


def _jira_host(tcfg):
    return (urlparse(tcfg["site"]).hostname or "").lower() if tcfg.get("site") else ""


def _dev_ticket_label(row):
    """The request's own Jira label, cco-req-<8 hex>-<id>. Row ids restart after Reset demo data and a request raised
    outside a run has the run id "manual", so the hash takes the run id, the row id and when it was raised."""
    seed = f"{row.get('run_id') or ''}:{int(row['id'])}:{row.get('created_at') or ''}"
    return f"cco-req-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]}-{int(row['id'])}"


def _dev_ticket_missing(tcfg, token):
    """The Tickets settings a dev ticket still needs (the target folder is the watcher's, not needed here)."""
    return [m for m in tickets_missing(tcfg, token) if m != "target_path"]


def _dev_ticket_paragraphs(row, approver):
    run = str(row.get("run_id") or "")[:8] or "unknown"
    day = str(row.get("decided_at") or "")[:10] or date.today().isoformat()
    head = (f"Raised by the Bot team's Operations Manager (run {run}), approved by {row.get('decided_by') or approver} "
            f"on {day}.")
    body = [p.strip() for p in re.split(r"\n[ \t]*\n", str(row.get("body") or "")) if p.strip()]
    return [head] + body + [DEV_TICKET_FOOTER]


def _dev_ticket_reason(text, tcfg, token):
    """An error text fit to store and show: no token, no e-mail address, no Jira site."""
    text = str(text or "")
    for secret in (token, tcfg.get("email")):
        if secret:
            text = re.sub(re.escape(secret), "[hidden]", text, flags=re.I)
    text = TICKET_EMAIL.sub("[hidden]", text)
    host = _jira_host(tcfg)
    if host:
        text = re.sub(r"(?:https?://)?" + re.escape(host) + r"\S*", "[Jira site]", text, flags=re.I)
    return text


def _dev_db_retry(fn, conn, *args):
    """fn(conn, *args), tried up to DEV_TICKET_DB_TRIES times while the demo database is busy (sqlite OperationalError);
    the last OperationalError is raised."""
    for attempt in range(1, DEV_TICKET_DB_TRIES + 1):
        try:
            return fn(conn, *args)
        except sqlite3.OperationalError:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            if attempt == DEV_TICKET_DB_TRIES:
                raise
            time.sleep(random.uniform(*DEV_TICKET_PAUSE))


def _dev_action(conn, aid):
    row = conn.execute("SELECT * FROM actions WHERE id = ?", (aid,)).fetchone()
    if row is None:
        raise KeyError(f"no action {aid}")
    return dict(row)


def _dev_ticket_failed(conn, row, reason):
    """Store why there is no ticket (the row stays approved, so Retry works) and return the row with it. When even that
    can't be stored, the answer still carries it."""
    try:
        _dev_db_retry(loan_crm.mark_ticket_error, conn, row["id"], reason)
        return _dev_action(conn, row["id"])
    except Exception:
        log.exception("dev request #%s: could not store why its ticket was not created", row["id"])
        return dict(row, ticket_error=" ".join(reason.split())[:300])


def team_create_dev_ticket(aid):
    """Create and record the Jira ticket of an approved dev request (team_decide after an approve, and Retry). Under
    DEV_TICKET_LOCK the row is read again: a sent row comes back as it is, with no Jira call; a pending, rejected or
    other row is a ValueError. Any failure is stored as the row's ticket_error and the row comes back with it."""
    cfg = team_config()
    db = team_db(cfg)
    if not os.path.exists(db):
        raise KeyError("no demo data yet")
    with DEV_TICKET_LOCK, closing(loan_crm.connect(db)) as conn:
        row = _dev_action(conn, aid)
        if row.get("kind") != loan_crm.DEV_REQUEST:
            raise ValueError(f"action {aid} is not a dev request")
        if row["status"] == "sent" or row.get("ticket_key"):
            return row
        if row["status"] == "pending":
            raise ValueError(f"dev request #{aid} is still pending: approve it first")
        if row["status"] != "approved":
            raise ValueError(f"dev request #{aid} is {row['status']}, so it gets no ticket")
        label = _dev_ticket_label(row)
        if label in DEV_TICKETS_MADE:  # made by this dashboard but not recorded: record it, no Jira call
            key, url = DEV_TICKETS_MADE[label]
        else:
            tcfg = tickets_config()
            token = jira_client.read_token(cco.ORCH)[0]
            missing = _dev_ticket_missing(tcfg, token)
            if missing:
                return _dev_ticket_failed(conn, row,
                                          f"Jira isn't set up: add {', '.join(missing)} in Tickets settings")
            reason, key, url = None, None, None
            try:
                client = jira_client.JiraClient(tcfg["site"], tcfg["email"], token, api_base=tcfg["api_base"] or None)
                jql = f'project = {tcfg["project_key"]} AND labels = "{label}" ORDER BY created ASC'
                key = next((i["key"] for i in client.search(jql, ["summary"], max_total=5)
                            if isinstance(i, dict) and isinstance(i.get("key"), str) and TICKET_KEY.fullmatch(i["key"])),
                           None)
                if key:  # made before (a crash or a busy database stopped it being recorded): record that one
                    url = client.browse_url(key)
                else:
                    made = client.create_issue(tcfg["project_key"], row["subject"],
                                               _dev_ticket_paragraphs(row, cfg["approver_name"]),
                                               list(dict.fromkeys([tcfg["label"], "bot-team", label])))
                    key, url = made["key"], made["url"]
                    DEV_TICKETS_MADE[label] = (key, url)
            except jira_client.RateLimited as exc:
                reason = f"Jira asked to wait {exc.retry_after} s (rate limit): press Retry after that"
            except jira_client.JiraError as exc:
                reason = f"Jira error: {exc.reason}"
            except ValueError as exc:  # a setting JiraClient or create_issue refused; their texts hold no secrets
                reason = f"Jira settings: {exc}"
            except Exception:
                log.exception("dev request #%s: the ticket could not be created", aid)
                reason = DEV_TICKET_UNEXPECTED
            if reason:
                return _dev_ticket_failed(conn, row, _dev_ticket_reason(reason, tcfg, token))
        try:
            _dev_db_retry(loan_crm.mark_ticket, conn, aid, key, url)
        except Exception as exc:  # the ticket exists: DEV_TICKETS_MADE (or, after a restart, the label lookup) makes
            # Retry record it instead of making another
            why = "the demo database was busy" if isinstance(exc, sqlite3.OperationalError) else "the request changed"
            log.error("dev request #%s: Jira ticket %s was created but could not be recorded (%s)", aid, key, why)
            return _dev_ticket_failed(conn, row, f"Jira ticket {key} was created, but {why}, so it is not recorded "
                                                 f"yet. Press Retry: it finds {key} and records it.")
        DEV_TICKETS_MADE.pop(label, None)
        return _dev_action(conn, aid)


def _dev_ticket_answer(row):
    """A dev request row as a POST answers it: in presentation mode without its ticket url or any Jira address."""
    if not _presenting():
        return row
    return _hide_host(dict(row, ticket_url=""), _jira_host(tickets_config()))


def team_dev_ticket(body):
    """POST /api/team/dev-ticket {"id"}: try again to create the Jira ticket of an approved dev request (a sent one
    comes back as it is)."""
    return _dev_ticket_answer(team_create_dev_ticket(_row_id(body, "a dev request")))


def _dev_runner(t):
    """What the ticket watcher is doing with a dev request's ticket; None while it doesn't track it."""
    if not isinstance(t, dict):
        return None
    run_ids = t.get("run_ids") or []
    meta = _ticket_run_meta(run_ids[-1]) if run_ids else None
    cost = _number(t.get("cost")) or 0.0
    live = _number((meta or {}).get("cost_total"))
    if live is not None and live > cost:
        cost = round(float(live), 4)
    return {"state": t.get("state"), "branch": t.get("branch") or "", "cost": cost, "note": t.get("note") or "",
            "run_status": meta.get("status") if meta else None}


def _dev_team_view(rows, presenting):
    """(dev_requests, dev_team, tickets config) for team_state: the newest dev requests with their ticket's runner state,
    and the Jira side's readiness. presenting: no ticket url and no target folder name."""
    tcfg = tickets_config()
    token = jira_client.read_token(cco.ORCH)[0]
    tracked = _peek_tickets_state()["tickets"] if any(r.get("ticket_key") for r in rows) else {}
    out = []
    for r in rows:
        item = {k: r.get(k) for k in DEV_REQUEST_FIELDS}
        item["runner"] = _dev_runner(tracked.get(r["ticket_key"])) if r.get("ticket_key") else None
        if presenting:
            item["ticket_url"] = ""
        out.append(item)
    target = tcfg["target_path"]
    team = {"jira_ready": not _dev_ticket_missing(tcfg, token), "watcher_on": bool(tcfg["enabled"]),
            "project_key": tcfg["project_key"], "label": tcfg["label"],
            "target": "" if presenting or not target else os.path.basename(os.path.normpath(target))}
    return out, team, tcfg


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


# ---------------------------------------------------------------- tickets (Jira tickets drive runs)
# The watcher (tickets_loop, started by serve()) polls one Jira project and runs each ticket labelled cfg["label"] as a
# normal full run in the agent copy: a detached git worktree of the target repo, so the user's own checkout is never
# touched. ticket_watch decides; this section reads run records, calls Jira and git, and carries the actions out.
# Ticket text only fills the task's framed block: the repo, branch, mode, permissions and budget come from config.
# The Jira token is read per use (jira_client.read_token) and never stored, logged or returned.

TICKETS_TRANSITIONS = {"start": "In Progress", "review": "In Review", "blocked": ""}
TICKETS_DEFAULTS = {"enabled": False, "source": "jira", "site": "", "api_base": "", "email": "", "project_key": "",
                    "label": "agent", "allowed_reporters": [], "target_path": "", "worktree_path": "", "base_branch": "",
                    "mode": "full", "permission_mode": "auto", "planner_model": "", "planner_effort": "",
                    "commit_steps": True, "transitions": dict(TICKETS_TRANSITIONS), "poll_seconds": 60,
                    "max_parallel": 1, "max_tickets_per_day": 6, "daily_budget_usd": 10.0, "run_budget_usd": 3.0,
                    "notify": True, "setup_command": ""}
TICKETS_RULES = {  # what each setting must be; errors read "<key> <rule>"
    "enabled": "must be true or false", "commit_steps": "must be true or false", "notify": "must be true or false",
    "source": 'must be "jira"',
    "site": "must be your Jira address, like https://example.atlassian.net",
    "api_base": "must be empty or https://api.atlassian.com/ex/jira/<cloud id>",
    "email": "must be the e-mail address of your Atlassian account",
    "project_key": "must be a Jira project key such as LANE (capital letters, digits and _)",
    "label": "must be 1-64 letters, digits, '_', '.', ':' or '-' (no spaces)",
    "allowed_reporters": "must be a list of up to 50 Jira account ids (letters, digits, ':', '_' and '-')",
    "target_path": "must be an existing folder inside your user folder",
    "worktree_path": "must be empty or a folder inside your user folder",
    "base_branch": "must be empty or a branch name such as main",
    "mode": 'must be "full"',
    "permission_mode": "must be auto, acceptEdits or default",
    "planner_model": f"must be empty, one of {', '.join(cco.MODELS)} or a full model id",
    "planner_effort": f"must be empty or one of {', '.join(cco.EFFORTS)}",
    "transitions": "must be an object with start, review and blocked status names (60 characters at most each)",
    "poll_seconds": "must be a whole number from 30 to 3600",
    "max_parallel": "is fixed at 1: the agent copy runs one ticket at a time",
    "max_tickets_per_day": "must be a whole number from 1 to 50",
    "daily_budget_usd": "must be a number above 0",
    "run_budget_usd": "must be a number from 0.5 to 50",
    "setup_command": ('must be empty or a plain command such as "npm ci": letters, digits and - _ . / \\ : = @ + , only, '
                      "no quotes or shell symbols, 300 characters at most"),
}
TICKETS_NUMBERS = {"poll_seconds": (30, 3600, True), "max_tickets_per_day": (1, 50, True),
                   "daily_budget_usd": (0, math.inf, False), "run_budget_usd": (0.5, 50, False)}
TICKETS_PERMISSIONS = ("auto", "acceptEdits", "default")
PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,19}")
TICKET_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")  # never a quote: the label goes into the JQL
TICKET_EMAIL = re.compile(r"[^@\s\"'<>,;]+@[^@\s\"'<>,;]+\.[^@\s\"'<>,;]+")
ACCOUNT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_-]{0,127}")
BRANCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
SETUP_WORD = re.compile(r"[A-Za-z0-9_@=:+,./\\-]+")  # no quotes, %, !, ^, &, |, <, >: nothing cmd.exe would act on
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
SETUP_TIMEOUT = 20 * 60
TICKETS_MAX_PAUSE = 30  # the loop wakes at least this often (seconds), and at once for "Check now"
TICKETS_MAX_WAIT = 3600  # a Jira Retry-After longer than this is cut to it
TICKETS_EVENTS_SHOWN, TICKETS_ACKED_SHOWN = 100, 10
_tickets_lock = threading.Lock()  # one watcher pass at a time; the routes that change the state file take it too
_tickets_wake = threading.Event()  # set by "Check now", the toggle and a settings save: the loop checks at once


class Conflict(Exception):
    """A request that is valid but refused in the current state: HTTP 409 with the message."""


def _fresh_tickets_rt():
    """The watcher's in-memory side: what the last pass found, when the next one is due, the lock and the alerts already
    raised this session (state, reason and next_poll are shown by GET /api/tickets). start_failed: why the last new run
    could not start; no other starts until "Check now" (a settings save or the toggle too) or a restart."""
    return {"state": "", "reason": "", "next_poll": None, "check": False, "lock": None, "watching_since": None,
            "alert_tags": set(), "self_id": {}, "start_failed": ""}


TICKETS_RT = _fresh_tickets_rt()


def _tickets_defaults():
    return dict(TICKETS_DEFAULTS, allowed_reporters=[], transitions=dict(TICKETS_TRANSITIONS))


def _inside(path, folder):
    """True when `path` is `folder` or anything below it."""
    p, f = norm(os.path.abspath(path)), norm(os.path.abspath(folder)).rstrip("\\/")
    return p == f or p.startswith(f + os.sep)


def _in_user_folder(path):
    home = os.path.expanduser("~")
    return _inside(path, home) and norm(os.path.abspath(path)) != norm(home).rstrip("\\/")


def _ticket_number(value, low, high, whole):
    """value as a number in [low, high] (a whole one when `whole`), also from a form's numeric text; None otherwise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        return None
    if whole:
        return int(value) if value == int(value) else None
    return float(value)


def _ticket_value(key, value, cfg):
    """One tickets setting checked and tidied; ValueError("<key> <rule>") when it is not valid. cfg: the settings it
    goes into (transitions are merged over cfg's)."""
    def fail():
        raise ValueError(f"{key} {TICKETS_RULES[key]}")
    if key in ("enabled", "commit_steps", "notify"):
        if not isinstance(value, bool):
            fail()
        return value
    if key in TICKETS_NUMBERS:
        low, high, whole = TICKETS_NUMBERS[key]
        n = _ticket_number(value, low, high, whole)
        if n is None or (key == "daily_budget_usd" and n <= 0):
            fail()
        return n
    if key == "max_parallel":
        if _ticket_number(value, 1, 1, True) is None:
            fail()
        return 1
    if key == "transitions":
        if not isinstance(value, dict):
            fail()
        out = dict(cfg.get("transitions") or TICKETS_TRANSITIONS)
        for name in TICKETS_TRANSITIONS:
            if name in value:
                v = value[name]
                if not isinstance(v, str) or len(v.strip()) > 60 or CONTROL_CHARS.search(v):
                    fail()
                out[name] = v.strip()
        return out
    if key == "allowed_reporters":
        items = re.split(r"[\s,]+", value.strip()) if isinstance(value, str) else value  # the form sends a comma list
        if not isinstance(items, list):
            fail()
        out = []
        for item in items:
            if not isinstance(item, str) or (item.strip() and not ACCOUNT_ID.fullmatch(item.strip())):
                fail()
            if item.strip() and item.strip() not in out:
                out.append(item.strip())
        if len(out) > 50:
            fail()
        return out
    if not isinstance(value, str):
        fail()
    text = value.strip()
    if key in ("site", "api_base"):
        clean = (jira_client.normalize_site if key == "site" else jira_client.normalize_api_base)(text) if text else ""
        if clean is None:
            fail()
        return clean
    if key in ("target_path", "worktree_path"):
        if not text:
            return ""
        path = os.path.abspath(os.path.expanduser(text))
        if (not _in_user_folder(path) or (key == "target_path" and not os.path.isdir(path))
                or (key == "worktree_path" and os.path.isfile(path))):
            fail()
        return path
    checks = {"source": lambda t: t == "jira",
              "email": lambda t: not t or (len(t) <= 254 and TICKET_EMAIL.fullmatch(t)),
              "project_key": lambda t: not t or PROJECT_KEY.fullmatch(t),
              "label": lambda t: TICKET_LABEL.fullmatch(t),
              "base_branch": lambda t: not t or (BRANCH_NAME.fullmatch(t) and t != "HEAD" and ".." not in t
                                                 and "//" not in t and not t.endswith(("/", ".", ".lock"))),
              "mode": lambda t: t == "full",
              "permission_mode": lambda t: t in TICKETS_PERMISSIONS,
              "planner_model": lambda t: not t or t in cco.MODELS or cco.MODEL_ID.fullmatch(t),
              "planner_effort": lambda t: not t or t in cco.EFFORTS,
              "setup_command": lambda t: not t or (len(t) <= 300 and len(t.split()) <= 20
                                                   and all(SETUP_WORD.fullmatch(w) for w in t.split()))}
    if not checks[key](text):
        fail()
    return " ".join(text.split()) if key == "setup_command" else text


def _ticket_cross(cfg):
    """A problem between settings, else None: the agent copy must not sit inside the target repo (it would show up as
    untracked files in the user's own checkout) nor hold it."""
    wt, target = cfg["worktree_path"], cfg["target_path"]
    if wt and target and (_inside(wt, target) or _inside(target, wt)):
        return "worktree_path must be a folder outside the target project (and not one that holds it)"
    return None


def tickets_config():
    """The "tickets" block of config.json over TICKETS_DEFAULTS; an invalid value keeps the default (logged once)."""
    block = cco.installed_config().get("tickets")
    block = block if isinstance(block, dict) else {}
    cfg = _tickets_defaults()
    for key in TICKETS_DEFAULTS:
        if key not in block:
            continue
        try:
            cfg[key] = _ticket_value(key, block[key], cfg)
        except ValueError as exc:
            _warn_once(f"tickets.{key} in config.json is not valid ({exc}); using the default")
    problem = _ticket_cross(cfg)
    if problem:
        _warn_once(f"tickets.worktree_path in config.json is not valid ({problem}); using the default")
        cfg["worktree_path"] = ""
    return cfg


def tickets_worktree(cfg):
    """The agent copy's folder: worktree_path, else <ORCH>/worktrees/<target folder name>-agent ("" with no target)."""
    if cfg["worktree_path"]:
        return cfg["worktree_path"]
    if not cfg["target_path"]:
        return ""
    return os.path.join(cco.ORCH, "worktrees", os.path.basename(os.path.normpath(cfg["target_path"])) + "-agent")


def tickets_state_path():
    return os.path.join(cco.ORCH, "tickets_state.json")


def tickets_lock_path():
    return os.path.join(cco.ORCH, "tickets.lock")


def tickets_missing(cfg, token):
    """The settings the watcher still needs, by name."""
    missing = [name for name in ("site", "email") if not cfg[name]]
    if not token:
        missing.append("token")
    return missing + [name for name in ("project_key", "target_path") if not cfg[name]]


def _tickets_status(state, reason):
    TICKETS_RT.update(state=state, reason=reason)


def _tickets_wait(now, seconds):
    """Put the next check `seconds` (cut to 0..TICKETS_MAX_WAIT) after now; returns the seconds used."""
    try:
        wait = min(max(int(seconds), 0), TICKETS_MAX_WAIT)
    except (TypeError, ValueError, OverflowError):
        wait = jira_client.DEFAULT_RETRY_AFTER
    TICKETS_RT["next_poll"] = now + timedelta(seconds=wait)
    return wait


def _tickets_alert_once(st, now, level, text, tag, toasts, toast=None):
    """An alert (and a toast) once per tag for the life of this dashboard; _tickets_clear_tags re-arms a tag."""
    if tag in TICKETS_RT["alert_tags"]:
        return
    TICKETS_RT["alert_tags"].add(tag)
    ticket_watch.add_alert(st, now, level, text)
    if toast:
        toasts.append(toast)


def _tickets_clear_tags(prefix):
    TICKETS_RT["alert_tags"] = {t for t in TICKETS_RT["alert_tags"] if not t.startswith(prefix)}


def _ticket_toast(title, body):
    try:
        notify.toast(title, body, f"http://127.0.0.1:{PORT}/#tickets")
    except Exception:
        pass


def _stderr_tail(run_id, start):
    """The last 4000 characters of the stderr this run's latest launch wrote (from meta["stderr_from"])."""
    try:
        path = os.path.join(run_dir(run_id), "stderr.log")
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(start if isinstance(start, int) and not isinstance(start, bool) else 0, size - 16000, 0))
            return f.read().decode("utf-8", "replace")[-4000:]
    except (OSError, KeyError):
        return ""


def _ticket_run_meta(run_id, tail=False):
    """A ticket run's record as the dashboard sees it (a running status with no live process reads "interrupted"),
    with "stderr_tail" added when `tail` (for ticket_watch; never written back). None when it can't be read."""
    try:
        meta = load_meta(run_id)
    except (KeyError, ValueError, OSError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get("status") in RUNNING and meta.get("id") not in PROCS:
        meta["status"] = "interrupted"
    if tail:
        meta["stderr_tail"] = _stderr_tail(run_id, meta.get("stderr_from") or 0)
    return meta


def _plan_summary_of(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    return ticket_watch.plan_summary(board.build_board(text), text)


def _plan_listing(label, listing=None):
    """[(plan file, mtime)] of a project folder's plans, newest first; `listing` (a dict) keeps it for one view."""
    if listing is not None and label in listing:
        return listing[label]
    out = []
    try:
        files = plan_files(label)
    except OSError:
        files = []
    for path in files:
        try:
            out.append((path, os.path.getmtime(path)))
        except OSError:
            continue
    if listing is not None:
        listing[label] = out
    return out


def _ticket_plan(meta, listing=None):
    """(plan_summary, plan file) of a ticket run: the newest plan of its project folder's name that was written while
    the run went on (from its start to 2 minutes after it last finished, so a later ticket's plan doesn't count);
    (None, None) when there is none. listing: a dict shared by the rows of one view, so the folder is listed once."""
    folder = meta.get("project_path") if isinstance(meta, dict) else None
    started = ticket_watch.parse_time(meta.get("created")) if isinstance(folder, str) and folder else None
    if not started:
        return None, None
    ended = ticket_watch.parse_time(meta.get("finished")) if meta.get("status") not in RUNNING else None
    for path, mtime in _plan_listing(os.path.basename(os.path.normpath(folder)), listing):
        if mtime < started.timestamp() - 5:
            break  # newest first: the rest are older still
        if ended and mtime > ended.timestamp() + 120:
            continue
        try:
            return cached(("ticket-plan", path), mtime, lambda: _plan_summary_of(path)), path
        except OSError:
            continue
    return None, None


_ticket_projects = {}  # norm(folder) -> (looked up at, dashboard project name or None)


def _ticket_project_name(folder):
    """The dashboard project (a transcript folder under PROJECTS) whose sessions ran in `folder`, for /api/board; None
    until Claude Code has made one. A name found is kept; a miss is looked up again after a minute."""
    if not isinstance(folder, str) or not folder:
        return None
    want = norm(folder)
    hit = _ticket_projects.get(want)
    if hit and (hit[1] or time.time() - hit[0] < 60):
        return hit[1]
    guess = re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(folder))  # how Claude Code names a project's folder
    tail = re.sub(r"[^A-Za-z0-9]", "-", os.path.basename(os.path.normpath(folder))).lower()
    try:
        names = [guess] + sorted(e.name for e in os.scandir(PROJECTS)
                                 if e.is_dir() and e.name != guess and e.name.lower().endswith(tail))
    except OSError:
        names = [guess]
    found = None
    for name in names:
        d = os.path.join(PROJECTS, name)
        try:
            cwd = next((c for _, p in main_transcripts(d)[:3] for c in (first_field(p, "cwd"),) if c), None)
        except OSError:
            continue
        if cwd and norm(cwd) == want:
            found = name
            break
    _ticket_projects[want] = (time.time(), found)
    return found


def tickets_spend_today(now, runs):
    """US$ of ticket runs (meta source.kind "jira") started on now's local date: the daily cap's count. A run no longer
    going with no cost recorded is read from its events, as the bot team's daily cap does, and counts its whole
    budget_usd when they show none either, if it has a session (it reached claude and may have spent it unrecorded; a
    hard cap counts the worst case); a run with no session never reached the API and counts nothing. A run still going
    counts what it has spent so far: it holds the agent copy's one slot, so no ticket starts meanwhile."""
    total = 0.0
    for m in runs:
        if not isinstance(m.get("source"), dict) or m["source"].get("kind") != "jira":
            continue
        started = ticket_watch.parse_time(m.get("created"))
        if not started or started.astimezone(now.tzinfo).date() != now.date():
            continue
        cost = _number(m.get("cost_total")) or 0
        if cost <= 0 and m.get("status") not in RUNNING:
            cost = _events_cost(m.get("id")) or (_number(m.get("budget_usd")) if m.get("session_id") else 0) or 0
        total += max(cost, 0)
    return round(total, 4)


SLOT_STATUSES = RUNNING + ("paused", "awaiting-approval", "interrupted")  # a run that is going or can still go on
TICKETS_ADOPT_DAYS = 7  # an untracked ticket run older than this is never adopted
TICKETS_RELEASED_KEPT = 200  # run ids of released tickets kept in the state file, so they are never adopted


def _ever_started(m):
    """A run that reached claude: it has a session id, or its process is live (the id comes with the first event). A
    record without either never launched, so it can't go on and holds nothing."""
    return bool(m.get("session_id")) or m.get("id") in PROCS


def _slot_holders(st, runs, worktree):
    """(tickets in working or waiting-limit, other runs in the agent copy that are going or can still go on there)."""
    active = [t for t in st["tickets"].values() if t.get("state") in ticket_watch.ACTIVE]
    counted = {r for t in active for r in t.get("run_ids") or []}
    here = norm(worktree)
    others = [m for m in runs if m.get("id") not in counted and norm(m.get("project_path")) == here
              and m.get("status") in SLOT_STATUSES and _ever_started(m)]
    return active, others


def tickets_active(st, runs, worktree):
    """How many jobs hold the agent copy, which is one slot: tickets in working or waiting-limit, plus any other run in
    the agent copy that is still going or can still go on there (a blocked ticket's run a person continued by hand, or
    one a restart interrupted). A failed run, or one that never launched, doesn't hold it."""
    active, others = _slot_holders(st, runs, worktree)
    return len(active) + len(others)


def _holder_reason(st, m):
    """The watcher's reason when a run that waits for a person holds the agent copy: which run, of which ticket, and
    what frees it (Mark stopped sets "stopped", which holds nothing)."""
    src = m.get("source") if isinstance(m.get("source"), dict) else {}
    key = src.get("key") if src.get("kind") == "jira" else None
    key = key or next((k for k, t in st["tickets"].items() if m.get("id") in (t.get("run_ids") or [])), None)
    act = "approve its plan" if m.get("status") == "awaiting-approval" else "Continue"
    return f"Run {m.get('id')}{f' of {key}' if key else ''} holds the agent copy: open it and {act}, or Mark stopped"


def _tickets_adopt(st, cfg, now, worktree, client, toasts, path):
    """Track the ticket runs the state file doesn't know: a run started for a ticket (meta source.kind "jira") in the
    agent copy that can still go on, when the dashboard stopped after starting it but before the state file recorded
    it. Each becomes a working ticket with that run (picked when the run started), saved, then moved and commented as a
    pickup is. Never a ticket already tracked, a released ticket's run (watcher.released_runs), a run older than
    TICKETS_ADOPT_DAYS or one that never launched (_ever_started)."""
    here = norm(worktree)
    tracked = {r for t in st["tickets"].values() for r in t.get("run_ids") or []}
    released = set(st["watcher"].get("released_runs") or [])
    for m in all_runs():  # newest first: of two runs for one ticket, the newer one is adopted
        src = m.get("source")
        key = src.get("key") if isinstance(src, dict) and src.get("kind") == "jira" else None
        if (not isinstance(key, str) or not TICKET_KEY.fullmatch(key) or key in st["tickets"]
                or not isinstance(m.get("id"), str) or m["id"] in tracked or m["id"] in released
                or norm(m.get("project_path")) != here or m.get("status") not in SLOT_STATUSES
                or not _ever_started(m)):
            continue
        started = ticket_watch.parse_time(m.get("created"))
        if started is None or now - started > timedelta(days=TICKETS_ADOPT_DAYS):
            continue
        first, prefix = str(m.get("task") or "").split("\n", 1)[0], f"Jira ticket {key}: "  # task_text's first line
        g = m.get("git") or {}
        t, actions = ticket_watch.start_actions({"key": key, "fields": {"summary": first[len(prefix):]
                                                                        if first.startswith(prefix) else ""}},
                                                m["id"], g.get("branch") or "" if g.get("enabled") else "", now, cfg)
        t["picked_at"] = ticket_watch.iso(started)
        actions = [a for a in actions if a[0] != "event"] + [
            ("event", "picked", f"Adopted run {m['id']} after a restart: it started before the state file recorded it.")]
        st["tickets"][key] = t
        try:  # recorded before any Jira call, as a pickup is
            ticket_watch.save_state(path, st)
        except OSError:
            log.exception("ticket watcher: run %s of %s was adopted, but the state file could not be saved", m["id"], key)
        _ticket_actions(st, now, key, actions, client, toasts, cfg)


def _setup_files(worktree):
    """(log, status file) of the agent copy's setup command, beside the default agent copies."""
    name = os.path.basename(os.path.normpath(worktree)) or "agent-copy"
    folder = os.path.join(cco.ORCH, "worktrees")
    return os.path.join(folder, name + ".setup.log"), os.path.join(folder, name + ".setup.json")


def _setup_status(path):
    try:
        status = cco.read_json(path, None)
    except (OSError, ValueError):
        return {"ok": False, "command": "", "why": "the setup status file could not be read"}
    return status if isinstance(status, dict) else None


def _find_program(name):
    """The program a setup command names: an absolute path to an existing file, or a bare name found in an absolute
    PATH folder (with PATHEXT on Windows). Unlike shutil.which on Windows, never the dashboard's current folder, a
    relative PATH entry or a relative path; None when not found."""
    if os.path.isabs(name) and (os.name != "nt" or os.path.splitdrive(name)[0]):
        return name if os.path.isfile(name) else None
    if os.sep in name or (os.altsep and os.altsep in name) or ":" in name:
        return None
    exts = [""]
    if os.name == "nt":
        pathext = [e for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e.strip()]
        known = os.path.splitext(name)[1].lower() in {e.strip().lower() for e in pathext}
        exts = ([""] if known else []) + [e.strip() for e in pathext]
    for folder in (os.environ.get("PATH") or "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder) or (os.name == "nt" and not os.path.splitdrive(folder)[0]):
            continue
        for ext in exts:
            found = os.path.join(folder, name + ext)
            if os.path.isfile(found) and (os.name == "nt" or os.access(found, os.X_OK)):
                return found
    return None


def _setup_limit_text(seconds):
    return f"{seconds // 60} minutes" if seconds >= 120 and seconds % 60 == 0 else f"{seconds} seconds"


def _kill_tree(proc):
    """Stop a setup command that ran too long, with what it started: taskkill /T /F on Windows (an install's child
    processes would otherwise go on in the agent copy), proc.kill() elsewhere."""
    if os.name == "nt":
        root = os.environ.get("SystemRoot") or ""
        exe = os.path.join(root, "System32", "taskkill.exe") if root else ""
        if not (os.path.isabs(exe) and os.path.isfile(exe)):
            exe = _find_program("taskkill.exe")
        if exe:
            try:
                subprocess.run([exe, "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, shell=False,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                log.warning("ticket watcher: taskkill could not stop the setup command (pid %s)", proc.pid)
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        log.warning("ticket watcher: the setup command (pid %s) did not stop", proc.pid)


def _log_tail(path, chars=2000):
    try:
        with open(path, "rb") as f:
            f.seek(max(os.path.getsize(path) - chars * 4, 0))
            return f.read().decode("utf-8", "replace")[-chars:]
    except OSError:
        return ""


def _run_setup(command, worktree, now):
    """Run the configured setup command in the agent copy (cwd): split on spaces (no shell, shell=False), the program
    from _find_program, output to the log, SETUP_TIMEOUT at most (then stopped with its process tree). The watcher reads
    "setup" meanwhile (never the command), from the moment the log is open: a log that can't be written is a failed
    setup, never a pass that dies in the "setup" state. Writes and returns the status {command, ok, at, exit_code, tail,
    why, log}."""
    log_path, status_path = _setup_files(worktree)
    words = command.split()
    exe = _find_program(words[0])
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV and k != jira_client.TOKEN_ENV}
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    code, why = None, ""
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "wb") as out:
            _tickets_status("setup", "setting up the agent copy")
            out.write(f"{ticket_watch.stamp(now)}  {command}\nin {worktree}\n\n".encode("utf-8"))
            out.flush()
            if exe is None:
                why = f"{words[0]} was not found"
            else:
                try:
                    proc = subprocess.Popen([exe, *words[1:]], cwd=worktree, stdin=subprocess.DEVNULL, stdout=out,
                                            stderr=subprocess.STDOUT, env=env, shell=False, creationflags=flags)
                except OSError as exc:
                    why = exc.strerror or type(exc).__name__
                else:
                    try:
                        code = proc.wait(timeout=SETUP_TIMEOUT)
                    except subprocess.TimeoutExpired:
                        _kill_tree(proc)
                        why = f"it ran longer than {_setup_limit_text(SETUP_TIMEOUT)}"
            why = why or ("" if code == 0 else f"exit code {code}")
            if why:
                out.write(f"\nsetup failed: {why}\n".encode("utf-8"))
    except OSError as exc:
        why = why or f"the setup log could not be written ({exc.strerror or type(exc).__name__})"
    status = {"command": command, "ok": not why, "at": ticket_watch.iso(now), "exit_code": code,
              "tail": _log_tail(log_path), "why": why, "log": log_path}
    try:
        cco.write_json_atomic(status_path, status)
    except OSError:
        log.exception("ticket watcher: the setup status could not be saved")
    return status


def _ensure_agent_copy(st, cfg, now, worktree, base, toasts):
    """(ok, reason): the agent copy exists as a worktree of the target repo. A copy made now drops the stored setup
    status (it was about the copy that is gone), so the setup command runs in the new one."""
    res = run_git.ensure_worktree(cfg["target_path"], worktree, base)
    if not res["ok"]:
        error = res["error"] or "git worktree add failed"
        _tickets_alert_once(st, now, "error", f"The ticket watcher can't use its agent copy at {worktree}: {error}. No "
                            "ticket starts until a person fixes it.", "copy:" + error, toasts,
                            ("Ticket watcher: agent copy problem", error))
        return False, f"agent copy: {error}"
    _tickets_clear_tags("copy:")
    if res["created"]:
        ticket_watch.add_event(st, now, "", "created-copy", f"Created the agent copy at {worktree} from {base}.")
        try:
            os.remove(_setup_files(worktree)[1])
        except OSError:
            pass
    return True, ""


def _agent_copy_setup(st, cfg, now, worktree, forced, toasts):
    """(ok, reason) of the agent copy's setup command, run only while nothing works in the copy. It runs when no status
    is stored for it or the stored command differs (a command added or changed), and after a failure only when "Check
    now" was pressed; a failed setup keeps every pickup off until then."""
    command = cfg["setup_command"]
    log_path, status_path = _setup_files(worktree)
    status = _setup_status(status_path)
    if command and (status is None or status.get("command") != command or (not status.get("ok") and forced)):
        status = _run_setup(command, worktree, now)
        if status["ok"]:
            ticket_watch.add_event(st, now, "", "created-copy", f"setup ok: {command}")
        else:
            ticket_watch.add_event(st, now, "", "error", f"The agent copy's setup command failed ({status['why']}); "
                                                         f"see {log_path}.")
            _tickets_alert_once(st, now, "error", f'The agent copy\'s setup command "{command}" failed '
                                f"({status['why']}). No ticket starts until it works: see {log_path}, fix the cause, "
                                "then press Check now (or change setup_command).", f"setup:{command}:{status['at']}",
                                toasts, ("Ticket watcher: agent copy setup failed", status["why"]))
    elif not command and status is not None:
        try:
            os.remove(status_path)  # no setup command any more: adding one later (even the same) runs it
        except OSError:
            pass
        status = None
    if status and not status.get("ok"):
        return False, f"agent copy setup failed: see {log_path}"
    return True, ""


def _tickets_self_id(cfg, client):
    """The token owner's Jira account id (the only allowed reporter when the list is empty), asked once per site+email."""
    key = (cfg["site"], cfg["email"])
    if key not in TICKETS_RT["self_id"]:
        TICKETS_RT["self_id"][key] = client.myself()["accountId"]
    return TICKETS_RT["self_id"][key]


def _ticket_actions(st, now, key, actions, client, toasts, cfg):
    """Carry out ticket_watch's actions in order. A Jira error is an event plus one alert per ticket, kind and target
    status. A resume refused because the run's budget is used up blocks the ticket at once (ticket_watch.block: the
    blocked move, comment, alert and toast) and the actions after it are dropped; any other refused resume is an
    event. Nothing here stops the pass."""
    for action in actions:
        kind = action[0]
        try:
            if kind == "resume":
                why = ""
                meta = _ticket_run_meta(action[1])
                if meta is not None and not _ever_started(meta):
                    why = "the run never started"  # no session to resume: _resume would do nothing
                else:
                    try:
                        resume({"run_id": action[1]})
                    except BudgetUsedUp as exc:
                        why = f"run budget used up (US${exc.budget:.2f})"
                if why:
                    if key not in st["tickets"]:
                        raise ValueError(why)
                    t2, blocked = ticket_watch.block(st["tickets"][key], why, now, cfg)
                    st["tickets"][key] = t2
                    _ticket_actions(st, now, key, blocked, client, toasts, cfg)
                    return  # what followed assumed the run went on
            elif kind == "transition":
                moved = client.transition_to(action[1], action[2])
                ticket_watch.add_event(st, now, action[1], "moved", f"Moved to {moved or action[2]}.")
            elif kind == "comment":
                client.comment(action[1], action[2])
                ticket_watch.add_event(st, now, action[1], "commented",
                                       "Commented: " + next((p for p in action[2] if p), ""))
            elif kind == "alert":
                ticket_watch.add_alert(st, now, action[1], action[2])
            elif kind == "toast":
                toasts.append((action[1], action[2]))
            elif kind == "event":
                ticket_watch.add_event(st, now, key, action[1], action[2])
        except jira_client.JiraError as exc:
            if isinstance(exc, jira_client.RateLimited):
                _tickets_wait(now, exc.retry_after)
            if kind == "transition":
                text, tag = f"Could not move {key} to {action[2]} in Jira: {exc.reason}", f"{key}:{kind}:{action[2]}"
            else:
                text, tag = f"Could not comment on {key} in Jira: {exc.reason}", f"{key}:{kind}"
            ticket_watch.add_event(st, now, key, "error", text)
            _tickets_alert_once(st, now, "warning", text, tag, toasts)
        except Exception as exc:  # a refused resume (ValueError) or anything unexpected: logged, the pass goes on
            if not isinstance(exc, ValueError):
                log.exception("ticket watcher: %s for %s failed", kind, key)
            what = f"resume run {action[1]}" if kind == "resume" else kind
            ticket_watch.add_event(st, now, key, "error", f"Could not {what}: {str(exc) or type(exc).__name__}")


def _tickets_work(st, cfg, now, client, toasts, forced, path):
    """The body of one pass, on a loaded state: setup checks, the agent copy, reconcile, then at most one pickup."""
    w = st["watcher"]
    if not cfg["enabled"]:
        w["started_at"], TICKETS_RT["watching_since"] = None, None
        return _tickets_status("off", "")
    if TICKETS_RT["watching_since"] is None or not w.get("started_at"):
        TICKETS_RT["watching_since"], w["started_at"] = now, ticket_watch.iso(now)
    token, _ = jira_client.read_token(cco.ORCH)
    missing = tickets_missing(cfg, token)
    if missing:
        return _tickets_status("setup needed", "missing: " + ", ".join(missing))
    if client is None:
        try:
            client = jira_client.JiraClient(cfg["site"], cfg["email"], token, api_base=cfg["api_base"] or None)
        except ValueError as exc:
            return _tickets_status("setup needed", str(exc))
    target = cfg["target_path"]
    base = cfg["base_branch"] or w.get("base_branch") or ""
    if not base:
        base = run_git.current_branch(target) or ""
        if not base:
            code, out, _ = run_git.git(target, "rev-parse", "--is-inside-work-tree")
            if code != 0 or out.strip() != "true":
                return _tickets_status("setup needed", "target_path is not a git repository")
            return _tickets_status("setup needed", "set base_branch (the target repo is on a detached HEAD)")
        w["base_branch"] = base  # the branch the target was on when the watcher first ran; never "HEAD"
    worktree = tickets_worktree(cfg)
    _tickets_adopt(st, cfg, now, worktree, client, toasts, path)
    copy_ok, copy_reason = _ensure_agent_copy(st, cfg, now, worktree, base, toasts)
    try:
        limits_hit = plan_limits.over()
    except Exception:
        limits_hit = None

    for key in list(st["tickets"]):
        t = st["tickets"][key]
        if t.get("state") not in ticket_watch.ACTIVE:
            continue
        meta = _ticket_run_meta((t.get("run_ids") or [None])[-1], tail=True)
        summary = _ticket_plan(meta)[0] if meta and meta.get("status") == "done" else None
        t2, actions = ticket_watch.reconcile(t, meta, now, limits_hit, cfg, summary=summary)
        if t2 is not t:
            st["tickets"][key] = t2
        _ticket_actions(st, now, key, actions, client, toasts, cfg)

    if not copy_ok:
        return _tickets_status("error", copy_reason)
    runs = all_runs()
    active = tickets_active(st, runs, worktree)
    repo_ok, dirty = (True, ""), ""
    if not active:  # never while something works in the copy: the setup waits until it is free
        setup_ok, setup_reason = _agent_copy_setup(st, cfg, now, worktree, forced, toasts)
        if not setup_ok:
            return _tickets_status("error", setup_reason)
    if not active:  # while a ticket works its files are expected to change
        clean, detail = run_git.is_clean(worktree)
        if clean:
            _tickets_clear_tags("dirty:")
        elif re.fullmatch(r"\d+ changed files", detail or ""):
            dirty, repo_ok = detail, (False, f"agent copy has uncommitted changes: {detail}")
        else:
            repo_ok = (False, f"agent copy is not usable: {detail or 'git status failed'}")
    spent = tickets_spend_today(now, runs)
    ok, reason = ticket_watch.can_start(cfg, st, now, active, spent, limits_hit, repo_ok)
    if ok and round(spent + cfg["run_budget_usd"], 4) > cfg["daily_budget_usd"]:
        ok = False  # a hard cap: the next run may spend its whole budget, so that must fit under the cap too
    if not ok and (not reason or reason.startswith("daily spend cap reached")):
        reason = (f"daily spend cap reached: today's ticket runs count US${spent:.2f} and the next may use up to "
                  f"US${cfg['run_budget_usd']:.2f}, over the US${cfg['daily_budget_usd']:.2f} cap")
    if not ok:
        if not repo_ok[0] and reason == repo_ok[1]:
            if dirty:
                _tickets_alert_once(st, now, "warning", f"The agent copy at {worktree} has uncommitted changes ({dirty}), "
                                    "so no new ticket starts. A person should commit, move or remove them.",
                                    "dirty:" + dirty, toasts, ("Agent copy needs a person", reason))
            return _tickets_status("error", reason)
        held = [m for m in _slot_holders(st, runs, worktree)[1] if m.get("status") not in RUNNING]
        if reason.startswith("busy") and held:  # it waits for a person: say which run and what frees the copy
            reason = _holder_reason(st, held[0])
            _tickets_alert_once(st, now, "warning", f"{reason}. No new ticket starts until then.",
                                f"holds:{held[0].get('id')}", toasts)
            return _tickets_status("waiting", reason)
        return _tickets_status("watching" if reason.startswith("busy") else "waiting", reason)
    if forced:
        TICKETS_RT["start_failed"] = ""
    if TICKETS_RT["start_failed"]:  # a run could not start: no new one (and no new run record) until a person asks
        return _tickets_status("error", f"{TICKETS_RT['start_failed']}; press Check now to try again")

    jql = (f'project = {cfg["project_key"]} AND labels = "{cfg["label"]}" AND statusCategory = "To Do" '
           "ORDER BY created ASC")
    try:
        issues = client.search(jql, jira_client.issue_fields(), max_total=50)
        self_id = _tickets_self_id(cfg, client) if issues and not cfg["allowed_reporters"] else None
    except jira_client.RateLimited as exc:
        wait = _tickets_wait(now, exc.retry_after)
        w["polls_failed"] += 1
        w["last_error"] = f"Jira asked the watcher to wait {wait} s (rate limit)"
        return _tickets_status("waiting", f"Jira rate limit: next check in {wait} s")
    except jira_client.JiraError as exc:
        w["polls_failed"] += 1
        w["fail_streak"] += 1
        w["last_error"] = str(exc.reason)
        if w["fail_streak"] == 3:
            ticket_watch.add_alert(st, now, "error", f"Jira checks failed 3 times in a row ({exc.reason}). The watcher "
                                                     "keeps trying; check the site, e-mail, token and network.")
            toasts.append(("Ticket watcher: Jira is failing", str(exc.reason)))
        return _tickets_status("error", f"Jira: {exc.reason}")
    w.update(last_ok=ticket_watch.iso(now), last_error="", fail_streak=0, polls_ok=w["polls_ok"] + 1)
    picks = ticket_watch.eligible(issues, st, cfg, self_id)
    if not picks:
        return _tickets_status("watching", "no new tickets")

    pick = picks[0]  # at most one new ticket per pass
    key = pick["key"]
    reset = run_git.reset_to_base(worktree, base)
    if not reset["ok"]:
        text = f"Could not reset the agent copy to {base}: {reset['error']}"
        ticket_watch.add_event(st, now, key, "error", text)
        _tickets_alert_once(st, now, "error", text + ". No ticket starts until a person fixes it.",
                            "reset:" + reset["error"], toasts)
        return _tickets_status("error", f"agent copy: {reset['error']}")
    body = {"project_path": worktree, "task": ticket_watch.task_text(pick, cfg["site"], jira_client.adf_text),
            "mode": cfg["mode"], "permission_mode": cfg["permission_mode"], "commit_steps": cfg["commit_steps"],
            "budget_usd": cfg["run_budget_usd"], "source": {"kind": "jira", "key": key, "url": client.browse_url(key)}}
    if cfg["planner_model"]:
        body.update(planner_model=cfg["planner_model"], planner_effort=cfg["planner_effort"])
    try:
        meta = start_run(body)
    except Exception as exc:  # nothing is tracked and nothing goes to Jira: the ticket stays in To Do
        text = str(exc) or type(exc).__name__
        if not isinstance(exc, ValueError):
            log.exception("ticket watcher: the run for %s could not start", key)
        ticket_watch.add_event(st, now, key, "error", f"Could not start a run: {text}")
        _tickets_alert_once(st, now, "error", f"{key} could not start: {text}", f"{key}:start", toasts)
        TICKETS_RT["start_failed"] = f"{key} could not start: {text}"
        return _tickets_status("error", TICKETS_RT["start_failed"])
    g = meta.get("git") or {}
    t, actions = ticket_watch.start_actions(pick, meta["id"], g.get("branch") or "" if g.get("enabled") else "", now,
                                            cfg)
    st["tickets"][key] = t
    try:  # the run has started: record it before any Jira call, so a failure there can't start it twice
        ticket_watch.save_state(path, st)
    except OSError:
        log.exception("ticket watcher: %s started as run %s, but the state file could not be saved", key, meta["id"])
    _ticket_actions(st, now, key, actions, client, toasts, cfg)
    return _tickets_status("watching", f"started {key} as run {meta['id']}")


def tickets_tick(now=None, client=None):
    """One pass of the ticket watcher: tickets_loop calls it when a check is due (tests call it with a fake client).
    Reconciles every tracked ticket with its run, then starts at most one new ticket. Returns {"state", "reason"}."""
    now = now if now is not None else datetime.now().astimezone()
    toasts, cfg = [], None
    with _tickets_lock:
        forced, TICKETS_RT["check"] = TICKETS_RT["check"], False
        cfg = tickets_config()
        TICKETS_RT["next_poll"] = now + timedelta(seconds=cfg["poll_seconds"])
        path = tickets_state_path()
        try:
            st = ticket_watch.load_state(path)
        except OSError as exc:
            _tickets_status("error", f"the ticket state file could not be read ({exc.strerror or type(exc).__name__})")
            st = None
        if st is not None:
            st["watcher"]["last_poll"] = ticket_watch.iso(now)
            try:
                _tickets_work(st, cfg, now, client, toasts, forced, path)
            finally:
                try:
                    ticket_watch.save_state(path, st)
                except OSError as exc:
                    log.warning("ticket watcher: the state file could not be saved: %s", exc)
                    _tickets_status("error", "the ticket state file could not be saved")
    if cfg["notify"]:
        for title, text in toasts:
            _ticket_toast(title, text)
    return {"state": TICKETS_RT["state"], "reason": TICKETS_RT["reason"]}


def _tickets_due():
    nxt = TICKETS_RT["next_poll"]
    return TICKETS_RT["check"] or nxt is None or datetime.now(timezone.utc) >= nxt


def _tickets_pause():
    try:
        pause = min(tickets_config()["poll_seconds"], TICKETS_MAX_PAUSE)
    except Exception:
        pause = TICKETS_MAX_PAUSE
    nxt = TICKETS_RT["next_poll"]
    if nxt is not None:
        pause = min(pause, max(1.0, (nxt - datetime.now(timezone.utc)).total_seconds()))
    return pause


def tickets_loop(passes=None):
    """The ticket watcher, started by serve() only (never on import). It runs tickets_tick when a check is due or
    "Check now" was pressed, and only while this process holds tickets.lock: a second dashboard on the same home shows
    "no-lock" and takes over if the first exits. passes: stop after that many passes (tests)."""
    held, n = None, 0
    try:
        while passes is None or n < passes:
            n += 1
            try:
                if held is None:
                    held = acquire_scheduler_lock(tickets_lock_path())
                    TICKETS_RT["lock"] = "held" if held is not None else "no-lock"
                if held is not None and _tickets_due():
                    tickets_tick()
            except Exception:
                log.exception("ticket watcher pass failed")
            if passes is None or n < passes:
                _tickets_wake.wait(_tickets_pause())
                _tickets_wake.clear()
    finally:
        if held is not None:
            release_scheduler_lock(held)
            TICKETS_RT["lock"] = None


@contextmanager
def _tickets_held(timeout=15):
    """The watcher's lock for a route that changes the state file; a pass that holds it longer is a 400."""
    if not _tickets_lock.acquire(timeout=timeout):
        if TICKETS_RT["state"] == "setup":
            raise ValueError("Setting up the agent copy; try again in a few minutes.")
        raise ValueError("The ticket watcher is busy with a check; try again in a moment.")
    try:
        yield
    finally:
        _tickets_lock.release()


def _peek_tickets_state():
    """The state file for a read-only view. A file that isn't valid JSON is not set aside here (the watcher's next pass
    does that and raises the alert); the view shows a fresh state meanwhile."""
    try:
        return ticket_watch.load_state(tickets_state_path(), set_aside=False)
    except (OSError, ValueError, RecursionError):
        return ticket_watch.default_state()


def _tickets_view_state(cfg, token):
    if not cfg["enabled"]:
        return "off", ""
    if TICKETS_RT["lock"] == "no-lock":
        return "no-lock", "another dashboard on this PC holds tickets.lock and does the watching"
    missing = tickets_missing(cfg, token)
    if missing:
        return "setup needed", "missing: " + ", ".join(missing)
    if TICKETS_RT["state"] in ("", "off"):
        return "watching", "the first check is coming up"
    return TICKETS_RT["state"], TICKETS_RT["reason"]


def _presented_plan(p, meta, plan_path, listing):
    """(plan_name, plan_file) in presentation mode: the project's presentation id and the plan name /api/board takes
    there (the file name for an own project, "task-<n>" for a client project or a name that spells a hidden word);
    (None, None) when the project isn't shown or the plan isn't one of the plans it lists."""
    label = os.path.basename(os.path.normpath(meta.get("project_path") or ""))
    shown = p.public(label)
    if not plan_path or not shown:
        return None, None
    files = [f for f, _ in _plan_listing(label, listing)][:DETAIL_PLANS]  # the list presented_board numbers
    for n, f in enumerate(files, 1):
        if norm(f) == norm(plan_path):
            for name in (os.path.basename(f), f"task-{n}"):
                if p.plan_file(label, name, files) == f:
                    return shown["id"], name
    return None, None


def _hide_jira_site(view, cfg):
    """Presentation mode: no Jira address anywhere (a site name is often a person's or a company's): config site and
    api_base and every ticket url blanked, then any other string holding the site's host hidden and any such key
    dropped. demo_scrubber still runs after this."""
    view["config"].update(site="", api_base="", allowed_reporters=[], setup_command="")
    for row in view["tickets"]:
        row["url"] = ""
    return _hide_host(view, _jira_host(cfg))


def _hide_host(obj, host):
    """obj with every string holding `host` (any case) as present.HIDDEN and every key holding it dropped; obj itself
    when host is empty."""
    if not host:
        return obj

    def walk(o):
        if isinstance(o, str):
            return present.HIDDEN if host in o.lower() else o
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items() if not (isinstance(k, str) and host in k.lower())}
        if isinstance(o, (list, tuple)):
            return [walk(v) for v in o]
        return o
    return walk(obj)


def _tickets_presenter():
    """The Presenter while presentation mode is on (do_POST has already refused when showcase.json can't be read)."""
    return present.Presenter.load(cco.ORCH, HOME) if presentation_state() else None


def tickets_view(now=None, presenter=None):
    """GET /api/tickets: the settings (never the token: only whether one was found and where), the watcher's heartbeat,
    today's numbers against the caps, the usage-limit wait, every tracked ticket newest first with its run and plan,
    the newest events and the alerts. presenter (presentation mode): plans are named the way that mode's /api/board
    takes them and the Jira site is hidden; the caller's demo_scrubber does the rest."""
    now = now if now is not None else datetime.now().astimezone()
    cfg = tickets_config()
    token, source = jira_client.read_token(cco.ORCH)
    st = _peek_tickets_state()
    w = st["watcher"]
    state, reason = _tickets_view_state(cfg, token)
    runs = all_runs()
    by_id = {m.get("id"): m for m in runs}
    rows, listing = [], {}
    for t in st["tickets"].values():
        meta = by_id.get((t.get("run_ids") or [None])[-1])
        summary, plan_path = _ticket_plan(meta, listing) if meta else (None, None)
        if presenter is not None:
            plan_name, plan_file = _presented_plan(presenter, meta, plan_path, listing) if meta else (None, None)
        else:
            plan_name = _ticket_project_name(meta.get("project_path")) if plan_path else None
            plan_file = os.path.basename(plan_path) if plan_path else None
        row = dict(t, run_status=meta.get("status") if meta else None, plan=summary, plan_name=plan_name,
                   plan_file=plan_file)
        live = _number((meta or {}).get("cost_total"))
        if live is not None and live > (row.get("cost") or 0):
            row["cost"] = round(float(live), 4)
        rows.append(row)
    rows.sort(key=lambda r: r.get("picked_at") or "", reverse=True)
    try:
        hit = plan_limits.over()
    except Exception:
        hit = None
    alerts = st["alerts"]
    nxt = TICKETS_RT["next_poll"]
    view = {
        "config": dict(cfg, transitions=dict(cfg["transitions"]), allowed_reporters=list(cfg["allowed_reporters"]),
                       token_present=bool(token), token_source=source if token else None,
                       token_file=fold_home(os.path.join(cco.ORCH, "jira_token")) + " (or jira_token.txt)"),
        "watcher": {"state": state, "reason": reason, "last_poll": w.get("last_poll"), "last_ok": w.get("last_ok"),
                    "next_poll": ticket_watch.iso(nxt) if cfg["enabled"] and nxt is not None else None,
                    "started_at": w.get("started_at") if cfg["enabled"] else None, "polls_ok": w.get("polls_ok", 0),
                    "polls_failed": w.get("polls_failed", 0), "last_error": w.get("last_error") or "",
                    "base_branch": cfg["base_branch"] or w.get("base_branch") or "", "agent_copy": tickets_worktree(cfg)},
        "today": {"tickets": ticket_watch.picks_today(st, now), "max_tickets": cfg["max_tickets_per_day"],
                  "spend": tickets_spend_today(now, runs), "cap": cfg["daily_budget_usd"]},
        "limits": ({"window": hit[0], "pct": hit[1], "resets_at": iso(hit[2]) if _number(hit[2]) else None}
                   if hit else None),
        "tickets": rows,
        "events": list(reversed(st["events"]))[:TICKETS_EVENTS_SHOWN],
        "alerts": ([a for a in reversed(alerts) if not a["acked"]]
                   + [a for a in reversed(alerts) if a["acked"]][:TICKETS_ACKED_SHOWN]),
    }
    return _hide_jira_site(view, cfg) if presenter is not None else view


def _tickets_save_block(changes):
    """Merge `changes` into config.json's tickets block (the user's other keys stay as they are)."""
    with _config_lock:
        full = cco.installed_config()
        block = full.get("tickets") if isinstance(full.get("tickets"), dict) else {}
        full["tickets"] = dict(block, **changes)
        cco.save_config(full)


def tickets_save_settings(body):
    """POST /api/tickets/settings: any setting but "enabled" (unknown keys are ignored). The first invalid value is a
    400 and nothing is saved. The target, agent copy and base branch can't change while a ticket is in work."""
    if not isinstance(body, dict):
        raise ValueError("send the settings as a JSON object")
    cur = tickets_config()
    changes = {key: _ticket_value(key, body[key], cur) for key in TICKETS_DEFAULTS if key != "enabled" and key in body}
    new = dict(cur, **changes)
    problem = _ticket_cross(new)
    if problem:
        raise ValueError(problem)
    with _tickets_held():
        path = tickets_state_path()
        st = ticket_watch.load_state(path)
        auto = st["watcher"].get("base_branch") or ""
        # compared as the watcher uses them: folders normalized, the agent copy and base branch as they take effect,
        # so sending back the values GET showed (or the default agent copy / detected branch) is no change
        moved = [k for k, old, now_ in (("target_path", norm(cur["target_path"]), norm(new["target_path"])),
                                        ("worktree_path", norm(tickets_worktree(cur)), norm(tickets_worktree(new))),
                                        ("base_branch", cur["base_branch"] or auto, new["base_branch"] or auto))
                 if k in changes and old != now_]
        busy = [k for k, t in st["tickets"].items() if t.get("state") in ticket_watch.ACTIVE]
        if moved and busy:
            raise ValueError(f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} still in work: wait until it is "
                             f"in review or needs a person before changing {', '.join(moved)}")
        _tickets_save_block(changes)
        if "target_path" in moved and auto:
            st["watcher"]["base_branch"] = ""  # read again from the new target's current branch
            ticket_watch.save_state(path, st)
    TICKETS_RT["check"] = True
    _tickets_wake.set()
    return tickets_view(presenter=_tickets_presenter())


def tickets_toggle(body):
    """POST /api/tickets/toggle {"enabled": bool}: switch the watcher on or off without a restart. Turning it on with
    setup missing is a 400 that lists what is missing. Runs already going are not touched."""
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    if enabled:
        missing = tickets_missing(tickets_config(), jira_client.read_token(cco.ORCH)[0])
        if missing:
            raise ValueError("The watcher can't be turned on yet. Missing: " + ", ".join(missing))
    _tickets_save_block({"enabled": enabled})
    TICKETS_RT.update(check=True, next_poll=None)
    _tickets_wake.set()
    return tickets_view(presenter=_tickets_presenter())  # presentation mode allows this POST: same view as its GET


def tickets_check(body=None):
    """POST /api/tickets/check: the loop checks at once instead of at the next due time."""
    TICKETS_RT["check"] = True
    _tickets_wake.set()
    return {"queued": True}


def tickets_test(body=None, client=None):
    """POST /api/tickets/test with the saved settings: who the token belongs to, whether the project answers, how many
    of its tickets are visible and the transitions of the newest one. Reads only: never moves or comments."""
    out = {"ok": False, "account": "", "project_found": False, "issues_seen": 0, "transitions": [], "error": ""}
    cfg = tickets_config()
    token, _ = jira_client.read_token(cco.ORCH)
    if client is None:
        missing = [m for m in tickets_missing(cfg, token) if m in ("site", "email", "token")]
        if missing:
            out["error"] = "missing: " + ", ".join(missing)
            return out
        try:
            client = jira_client.JiraClient(cfg["site"], cfg["email"], token, api_base=cfg["api_base"] or None)
        except ValueError as exc:
            out["error"] = str(exc)
            return out
    try:
        out["account"] = client.myself().get("displayName") or ""
        if not cfg["project_key"]:
            out["error"] = "connected, but project_key is not set"
            return out
        issues = client.search(f"project = {cfg['project_key']} ORDER BY created DESC", ["summary", "status"], max_total=5)
        out["project_found"], out["issues_seen"] = True, len(issues)
        first = next((i["key"] for i in issues if isinstance(i, dict) and isinstance(i.get("key"), str)
                      and TICKET_KEY.fullmatch(i["key"])), None)
        if first:
            out["transitions"] = [(m.get("to") or {}).get("name") or m.get("name") or "" for m in client.transitions(first)]
    except jira_client.JiraError as exc:
        out["error"] = str(exc.reason)
        return out
    out["ok"] = True
    return out


def _release_ticket(st, key, now):
    """ticket_watch.release as (ok, reason): (True, "") once the ticket is forgotten, (False, "not tracked"), or
    (False, why) for a ticket still in work, which holds the agent copy until its run is stopped."""
    t = (st.get("tickets") or {}).get(key)
    if t is None:
        return False, "not tracked"
    if t.get("state") in ticket_watch.ACTIVE:
        return False, f"{key} is still in work ({t.get('state')}): stop its run in the dashboard first"
    result = ticket_watch.release(st, key, now)
    if isinstance(result, tuple):
        return bool(result[0]), str(result[1] or "")
    return (True, "") if result else (False, "not tracked")


def tickets_release(body):
    """POST /api/tickets/release {"key"}: forget a ticket in review or needing a person, so it is picked up again once
    it is back in To Do. 404 for an unknown key, 409 for a ticket still in work."""
    key = body.get("key")
    if not isinstance(key, str) or not TICKET_KEY.fullmatch(key):
        raise ValueError("key must be a Jira ticket key such as LANE-1")
    with _tickets_held():
        path = tickets_state_path()
        st = ticket_watch.load_state(path)
        run_ids = list((st["tickets"].get(key) or {}).get("run_ids") or [])
        ok, reason = _release_ticket(st, key, datetime.now().astimezone())
        if not ok:
            if reason == "not tracked":
                raise KeyError(key)
            raise Conflict(reason)
        kept = [r for r in st["watcher"].get("released_runs") or [] if isinstance(r, str)]
        # never adopted again (_tickets_adopt), even if a person continues one by hand
        st["watcher"]["released_runs"] = (kept + [r for r in run_ids if r not in kept])[-TICKETS_RELEASED_KEPT:]
        ticket_watch.save_state(path, st)
    return {"released": key}


def tickets_alerts_ack(body):
    """POST /api/tickets/alerts/ack {"id": 3} or {"id": "all"}; returns the alerts still showing."""
    target = body.get("id")
    if target != "all":
        if isinstance(target, bool) or not isinstance(target, (int, str)) or not str(target).strip().isdigit():
            raise ValueError('id must be the number of an alert, or "all"')
        target = int(target)
    with _tickets_held():
        path = tickets_state_path()
        st = ticket_watch.load_state(path)
        hits = [a for a in st["alerts"] if target == "all" or a["id"] == target]
        if target != "all" and not hits:
            raise KeyError(f"alert {target}")
        for a in hits:
            a["acked"] = True
        ticket_watch.save_state(path, st)
    return {"alerts": [a for a in reversed(st["alerts"]) if not a["acked"]]}


# ---------------------------------------------------------------- presentation mode
# While it is on (settings "presentation"), only these GET routes answer, and every answer but /api/team goes through
# the presenter's scrub. Everything else under /api/ is refused with 403, including any route added later until it is
# listed here. Decisions, route by route:
#   /api/projects   allowed: configured projects only, by alias and opaque id; also the header's usage chips (limits)
#   /api/project    allowed: masked detail of a presentation id
#   /api/board      allowed: the plan board of a presentation id (client boards built with hide_text)
#   /api/settings   allowed: switches and numbers only; the page needs it to show and turn off the toggle
#   /api/roles      allowed: the header's Models panel (role models and fixed help text, no project data)
#   /api/team       allowed: fictional demo data, scrubbed but example.com addresses spared (demo_scrubber); "~" paths
#   /api/tickets    allowed: the ticket watcher's view through demo_scrubber (home folded to "~", e-mail addresses other
#                   than example.com ones hidden, never_show words hidden in strings and keys); it never holds the token
#   /api/session    403: prompts, tool calls and file paths of a session
#   /api/run        403: a run's task text and messages
#   /api/activity   403: the live view (files, diffs, commands)
#   /api/git        403: the session's repo tree and diffs
#   /api/attachment 403: a run's images
# POST answers only /api/settings, /api/team/* (every Bot team button but the run buttons), /api/run/start for a bot
# team run, and the ticket watcher's Check now and On/Off (see present_post_allowed); their answers and error texts go
# through demo_scrubber. Ticket settings, Test connection, Release and alert acks are 403. The static page itself is
# unaffected.
PRESENT_GET = ("/api/projects", "/api/project", "/api/board", "/api/settings", "/api/roles", "/api/team",
               "/api/tickets")
PRESENT_TICKET_POSTS = ("/api/tickets/check", "/api/tickets/toggle")
PRESENT_HIDDEN = "Hidden in presentation mode"
PRESENT_FAILED = "Something went wrong (the details are hidden in presentation mode)"
PRESENT_UNREADABLE = ("The presentation setting in ~/.claude/orchestrator/config.json could not be read, so the dashboard "
                      "shows nothing. Fix the file (or set presentation to true or false), then refresh.")


def present_post_allowed(path, body):
    """True when a POST may run in presentation mode. /api/run/start only when the parsed body starts a bot team run
    (the Bot team view's run buttons send {"kind": "team", "job": ...}): start_run hands exactly that body to
    start_team_run, which ignores any project folder in it, so no project run can start this way."""
    if path == "/api/settings" or path.startswith("/api/team/") or path in PRESENT_TICKET_POSTS:
        return True
    return path == "/api/run/start" and isinstance(body, dict) and body.get("kind") == "team"


def presented_project(p, ident):
    """(config label, dashboard project name) behind a presentation id; KeyError("project") for anything else.

    resolve() gives the config's spelling of the folder: it matches the dashboard label case-insensitively, and the
    first match in list_projects order is the row p.projects() kept for that id."""
    label = p.resolve(ident)
    if label is not None:
        for row in list_projects()["projects"]:
            if str(row.get("label") or "").lower() == label.lower():
                return label, row["name"]
    raise KeyError("project")


def presented_detail(p, ident):
    label, name = presented_project(p, ident)
    return p.detail(project_detail(name), label)


def presented_board(p, ident, plan=None):
    """The board of a presentation id. plan: a plan name as presented_detail lists it ("task-<n>" for a client
    project), else the newest. A client project's board is built with hide_text, and every board is scrubbed."""
    label, name = presented_project(p, ident)
    cwd, _ = project_home(name)
    files = plan_files(os.path.basename(cwd.rstrip("\\/")))[:DETAIL_PLANS]  # the list detail() numbered its plans in
    if plan:
        if BAD_PLAN_NAME.search(plan):
            raise KeyError("plan")
        path = checked_plan(p.plan_file(label, plan, files))
    else:
        path = checked_plan(files[0] if files else None)
    return p.board(read_board(path, hide_text=not p.public(label)["show_titles"]), label)


def fold_home(obj):
    """Deep copy of a JSON-like value with the home folder's path, anywhere in a string or a key, written as "~"
    (also with "/" or JSON-doubled backslashes between its parts)."""
    home = os.path.normpath(HOME).rstrip("\\/")
    if len(home) < 3:
        return obj
    variants = {home.replace("/", "\\"), home.replace("\\", "/"), home.replace("/", "\\").replace("\\", "\\\\")}
    pattern = re.compile("(?:" + "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True)) + r")(?![\w.-])",
                         re.I)  # "(?!...)": a sibling folder whose name only starts like the user's is not home

    def walk(o):
        if isinstance(o, str):
            return pattern.sub("~", o)
        if isinstance(o, dict):
            return {walk(k) if isinstance(k, str) else k: walk(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [walk(v) for v in o]
        return o
    return walk(obj)


# showcase.EMAIL, except addresses at the demo's domain (example.com and its subdomains): the demo deals' recipients
DEMO_EMAIL = re.compile(r"[\w.+-]+@(?!(?:[\w-]+\.)*example\.com(?![\w.-]))[\w-]+(?:\.[\w-]+)+", re.I)


def demo_scrubber(cfg=None):
    """The scrub for presentation mode's /api/team and for the POSTs it allows: home paths folded to "~", then every
    string that hits the showcase deny list -> "(hidden)" and every key that hits it dropped. The e-mail rule spares
    example.com addresses only, so the demo's fictional recipients stay visible and a real address a bot writes does
    not. cfg: the loaded showcase config; None (showcase.json cannot be read) keeps only the home folder, user name,
    drive path and e-mail rules."""
    p = present.Presenter(cfg or {"projects": [], "never_show": []}, HOME)
    p.deny = [(reason, DEMO_EMAIL if pattern is showcase.EMAIL else pattern) for reason, pattern in p.deny]
    return lambda obj: p.scrub(fold_home(obj))


def presentation_state():
    """Config "presentation": True or False; None when config.json cannot be read or the value is not true/false.
    None is not "off": every /api/ route but /api/settings then answers a generic error, so nothing unmasked slips out,
    and the settings stay reachable to fix it."""
    try:
        value = cco.installed_config().get("presentation", False)
    except Exception:
        return None
    return value if isinstance(value, bool) else None


def present_error(exc):
    """What a failed Presenter.load may say to the page (PresentError messages never echo names or paths)."""
    return str(exc) if isinstance(exc, present.PresentError) else "Presentation mode could not read showcase.json"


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
        except Conflict as exc:
            self.reply(409, {"error": str(exc)})
        except Exception as exc:
            self.reply(500, {"error": repr(exc)})

    def handle_presented(self, fn, clean, echo=True):
        """handle_api for presentation mode: the answer and every error text go through `clean`; an unexpected error
        says nothing about itself. echo=False (showcase.json is unreadable, so the deny list is unknown): every error is
        the generic 500."""
        try:
            body = fn()
        except Exception as exc:
            if echo and isinstance(exc, (KeyError, FileNotFoundError)):
                return self.reply(404, {"error": clean(f"not found: {exc}")})
            if echo and isinstance(exc, ValueError):
                return self.reply(400, {"error": clean(str(exc))})
            return self.reply(500, {"error": PRESENT_FAILED})
        self.reply(200, clean(body))

    def presented_get(self, path, q):
        """A GET under /api/ while presentation mode is on: PRESENT_GET only; errors never echo a name or a path."""
        if path not in PRESENT_GET:
            return self.reply(403, {"error": PRESENT_HIDDEN})
        try:
            p = present.Presenter.load(cco.ORCH, HOME)  # per request: a small file, and an edit applies at once
        except Exception as exc:  # fail closed; the settings still answer, so the page can turn the mode off
            if path == "/api/settings":
                return self.handle_presented(lambda: dict(settings(), presentation_error=present_error(exc)),
                                             demo_scrubber(), echo=False)
            return self.reply(503, {"error": present_error(exc)})
        if path == "/api/team":
            return self.handle_presented(lambda: team_state(q.get("run")), demo_scrubber(p.cfg))
        if path == "/api/tickets":
            return self.handle_presented(lambda: tickets_view(presenter=p), demo_scrubber(p.cfg))
        views = {"/api/projects": lambda: p.projects(list_projects()),
                 "/api/project": lambda: presented_detail(p, q.get("name")),
                 "/api/board": lambda: presented_board(p, q.get("name"), q.get("plan")),
                 "/api/settings": lambda: p.scrub(settings()),
                 "/api/roles": lambda: p.scrub(roles_state())}
        try:
            body = views[path]()
        except (KeyError, FileNotFoundError):
            return self.reply(404, {"error": "not found"})
        except Exception:
            return self.reply(500, {"error": PRESENT_FAILED})
        self.reply(200, body)

    def do_GET(self):
        if not self.allowed_host():
            return self.reply(403, {"error": "bad host"})
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            with open(os.path.join(cco.REPO, "ui", "index.html"), "rb") as f:
                return self.reply(200, f.read().replace(b"__TOKEN__", TOKEN.encode()), "text/html; charset=utf-8")
        if u.path.startswith("/api/"):
            state = presentation_state()
            if state is None and u.path != "/api/settings":
                return self.reply(500, {"error": PRESENT_UNREADABLE})
            if state:
                return self.presented_get(u.path, q)
        if u.path == "/api/attachment":
            try:
                data, ctype = attachment(q.get("id"), q.get("name"))
            except (KeyError, OSError):
                return self.reply(404, {"error": "not found"})
            return self.reply(200, data, ctype)
        routes = {
            "/api/projects": list_projects,
            "/api/project": lambda: project_detail(q["name"]),
            "/api/board": lambda: plan_board(q["name"], q.get("plan")),
            "/api/session": lambda: session_detail(q["name"], q["id"]),
            "/api/run": lambda: run_detail(q["id"], int(q.get("since", 0))),
            "/api/roles": roles_state,
            "/api/settings": settings,
            "/api/activity": lambda: activity(q["session"], int(q["since"]) if q.get("since", "").isdigit() else 0),
            "/api/git": lambda: git_tree(q["session"]),
            "/api/team": lambda: team_state(q.get("run")),
            "/api/tickets": tickets_view,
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
                  "/api/team/calls/done": team_call_done, "/api/team/dev-ticket": team_dev_ticket,
                  "/api/tickets/settings": tickets_save_settings,
                  "/api/tickets/toggle": tickets_toggle, "/api/tickets/check": tickets_check,
                  "/api/tickets/test": tickets_test, "/api/tickets/release": tickets_release,
                  "/api/tickets/alerts/ack": tickets_alerts_ack}
        path = urlparse(self.path).path
        state = presentation_state()
        if state is None and path != "/api/settings":
            return self.reply(500, {"error": PRESENT_UNREADABLE})
        if state and not present_post_allowed(path, body):
            return self.reply(403, {"error": PRESENT_HIDDEN})
        if path not in routes:
            return self.reply(404, {"error": "no such route"})
        if not state:
            return self.handle_api(lambda: routes[path](body))
        try:
            cfg = present.Presenter.load(cco.ORCH, HOME).cfg
        except Exception as exc:  # fail closed, but presentation mode can still be turned off
            if path != "/api/settings":
                return self.reply(503, {"error": present_error(exc)})
            cfg = None
        self.handle_presented(lambda: routes[path](body), demo_scrubber(cfg), echo=cfg is not None)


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
    threading.Thread(target=tickets_loop, daemon=True).start()  # always: it does nothing until tickets.enabled is on
    print(f"Orchestrator dashboard on {url}  (close this window or press Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
