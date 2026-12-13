"""Local dashboard for claude-orchestrator: projects, plans, live agents, usage, headless runs.

Started by `python cco.py ui`. Listens on 127.0.0.1 only; every POST needs the page's token.
"""
import base64
import binascii
import glob
import itertools
import json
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
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import cco
import notify
import run_git
import task_queue

sys.path.insert(0, os.path.join(cco.REPO, "hooks"))
os.environ.setdefault("CCO_HOME", cco.ORCH)  # share limits.json and config with the installed hooks, not the repo copy
from cost_guard import last_main_usage, lines_reversed  # noqa: E402
import limits as plan_limits  # noqa: E402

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


def pump(run_id, proc, out, err):
    for line in proc.stdout:
        out.write(line)
        out.flush()
        if b"rate_limit_event" in line:
            note_usage(line)
        if b'"session_id"' in line or b'"type":"result"' in line:
            try:
                o = json.loads(line)
            except ValueError:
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
    PROCS.pop(run_id, None)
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
    """Clear the pause; a dashboard run that already stopped is resumed in its session."""
    run = load_meta(body["run_id"]) if body.get("run_id") else None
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
        launch(run, CONTINUE_PROMPT[phase].format(commit=commit_rule(run)), resume=run["session_id"])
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
                  "/api/queue/move": queue_move}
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
    print(f"Orchestrator dashboard on {url}  (close this window or press Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
