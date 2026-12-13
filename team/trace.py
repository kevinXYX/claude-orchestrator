"""Run trace export for the bot team demo.

    python cco.py team trace <run id or path of a run folder> [--out DIR]

Writes DIR/trace.md (a readable account of one team run: who handed what to whom, what came back, which messages a person
approved or rejected, what it cost) and DIR/events.sanitized.jsonl (the run's events with only safe fields), so a run can be
shared without sharing the PC it ran on. The timeline is ui_server.team_timeline, the same code the dashboard uses.

Sanitizing is a whitelist plus a scrub. Events keep only the fields in clean_event(); the init event is reduced to its
tools and servers. Then every string is scrubbed: this checkout of the repo becomes "<repo>", the user's home folder
becomes "~", e-mail addresses other than @example.com are removed. Anything that still looks personal afterwards (the user name, another drive path, a session or
home-folder path) stops the export, and nothing is written.
"""
import getpass
import json
import os
import re
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone

import cco
import ui_server
from team import loan_crm

AUTOMATED_APPROVERS = {"smoke test"}  # decided_by values that mean a script, not a person (team/smoke.py)
SHELL_FILE_WEB_TOOLS = ("Bash", "PowerShell", "Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch")
RUN_ID = re.compile(r"[0-9a-f]{12}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
DRIVE_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
HOME_SUBFOLDER = re.compile(r"~[\\/]+(?:\.claude|\.vscode|AppData)\b|\.claude[\\/]+projects[\\/]", re.I)


class TraceError(Exception):
    """The run can't be exported, or the export would not be safe to publish. The message says why."""


# ---------------------------------------------------------------- scrubbing

class Scrubber:
    def __init__(self, home=None, repo=None):
        self.home, self.repo = home or os.path.expanduser("~"), repo or cco.REPO
        parts = [p for p in re.split(r"[\\/]+", self.home) if p]
        end = r"(?![A-Za-z0-9_])"

        def patterns(path):  # the folder with either slash, any case, and the way Claude names a project folder
            pieces = [re.escape(p) for p in re.split(r"[\\/]+", path) if p]
            lead = r"[\\/]+" if path[:1] in "\\/" else ""
            return [re.compile(lead + r"[\\/]+".join(pieces) + end, re.I),
                    re.compile(re.escape(re.sub(r"[^A-Za-z0-9]", "-", path)) + end, re.I)]
        # the repo first: it normally sits inside the home folder, and "<repo>" says more than "~\source\repos\..."
        self._paths = [(p, "<repo>") for p in patterns(self.repo)] + [(p, "~") for p in patterns(self.home)]
        names = {parts[-1]} if parts else set()
        if home is None:
            try:
                names.add(getpass.getuser())
            except Exception:  # noqa: BLE001 - no user name available: the folder name check still runs
                pass
        self._names = [re.compile(r"(?<![A-Za-z0-9])" + re.escape(n) + r"(?![A-Za-z0-9])", re.I) for n in names if len(n) >= 3]

    def text(self, s):
        for pattern, tag in self._paths:
            s = pattern.sub(tag, s)
        return EMAIL.sub(lambda m: m.group(0) if m.group(1).lower() == "example.com" else "<email removed>", s)

    def walk(self, obj):
        """The same structure with every string (keys too) scrubbed."""
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, list):
            return [self.walk(x) for x in obj]
        if isinstance(obj, dict):
            return {self.text(str(k)): self.walk(v) for k, v in obj.items()}
        return obj

    def problem(self, s):
        """What is still in a scrubbed string that must not be published, or None. Never echoes the text."""
        if any(n.search(s) for n in self._names):
            return "the user name"
        if DRIVE_PATH.search(s):
            return "an absolute path"
        if HOME_SUBFOLDER.search(s):
            return "a session or home-folder path"
        if any(m.group(1).lower() != "example.com" for m in EMAIL.finditer(s)):
            return "an e-mail address"
        return None

    def check(self, obj, where):
        stack = [obj]
        while stack:
            o = stack.pop()
            if isinstance(o, str):
                found = self.problem(o)
                if found:
                    raise TraceError(f"nothing was written: {found} is still in {where} after scrubbing")
            elif isinstance(o, list):
                stack.extend(o)
            elif isinstance(o, dict):
                stack.extend(o.keys())
                stack.extend(o.values())


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _text_blocks(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return [{"type": "text", "text": c["text"]} for c in content
                if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)]
    return None


def clean_content(content):
    """Message content without thinking blocks, tool-call metadata or anything but text, tool_use and tool_result."""
    if isinstance(content, str):
        return content
    out = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        kind = b.get("type")
        if kind == "text" and isinstance(b.get("text"), str):
            out.append({"type": "text", "text": b["text"]})
        elif kind == "tool_use":
            out.append({"type": "tool_use", "id": b.get("id"), "name": b.get("name"), "input": b.get("input")})
        elif kind == "tool_result":
            block = {"type": "tool_result", "tool_use_id": b.get("tool_use_id")}
            inner = _text_blocks(b.get("content"))
            if inner is not None:
                block["content"] = inner
            out.append(block)
    return out


def clean_event(o):
    """One event reduced to the fields that are safe and useful to publish."""
    out = {k: o[k] for k in ("type", "subtype") if isinstance(o.get(k), str)}
    if _num(o.get("_ts")):
        out["_ts"] = o["_ts"]
    if o.get("type") == "system" and o.get("subtype") == "init":
        for k in ("model", "permissionMode"):
            if isinstance(o.get(k), str):
                out[k] = o[k]
        out["tools"] = [t for t in o.get("tools") or [] if isinstance(t, str)]
        out["mcp_servers"] = [{"name": s.get("name"), "status": s.get("status")} for s in o.get("mcp_servers") or []
                              if isinstance(s, dict)]
        return out
    if isinstance(o.get("parent_tool_use_id"), str):
        out["parent_tool_use_id"] = o["parent_tool_use_id"]
    if isinstance(o.get("message"), dict):
        msg = {"content": clean_content(o["message"].get("content"))}
        if isinstance(o["message"].get("role"), str):
            msg = {"role": o["message"]["role"], **msg}
        out["message"] = msg
    for k in ("total_cost_usd", "num_turns", "duration_ms"):
        if _num(o.get(k)):
            out[k] = o[k]
    if o.get("type") == "result" and isinstance(o.get("result"), str):
        out["result"] = o["result"]
    if o.get("type") == "system" and o.get("subtype") in ("task_started", "task_notification"):
        for k in ("tool_use_id", "subagent_type", "status", "summary"):  # what the timeline needs to match a return to its handoff
            if isinstance(o.get(k), str):
                out[k] = o[k]
    return out


# ---------------------------------------------------------------- finding and reading the run

def _locate(run):
    """(run id, the runs folder that holds it, the run folder, was it given as a path)."""
    run = str(run or "").strip()
    if not run:
        raise TraceError("give a run id or the path of a run folder")
    path = os.path.abspath(os.path.expanduser(run))
    if os.path.isfile(os.path.join(path, "meta.json")):
        run_id = os.path.basename(path)
        if not RUN_ID.fullmatch(run_id):
            raise TraceError("a run folder is named after its run id (12 hex characters)")
        return run_id, os.path.dirname(path), path, True
    if RUN_ID.fullmatch(run):
        path = os.path.join(ui_server.RUNS, run)
        if os.path.isfile(os.path.join(path, "meta.json")):
            return run, ui_server.RUNS, path, False
        raise TraceError(f"no run {run} in the runs folder")
    raise TraceError(f"{run!r} is neither a run id nor a run folder (a folder with a meta.json in it)")


@contextmanager
def _runs_at(root):
    old = ui_server.RUNS
    ui_server.RUNS = root
    try:
        yield
    finally:
        ui_server.RUNS = old


def _read_events(path):
    events = []
    try:
        with open(os.path.join(path, "events.jsonl"), "rb") as f:
            for raw in f:
                try:
                    o = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(o, dict):
                    events.append(o)
    except FileNotFoundError:
        pass
    return events


def _find_db(run_path, meta, by_path):
    """The demo database of the run. A run folder copied from a smoke run has it beside the runs folder (<tmp>/runs/<id>
    next to <tmp>/loan_demo.db); otherwise the one the run recorded, else the configured one."""
    candidates = []
    if by_path:
        candidates.append(os.path.join(os.path.dirname(os.path.dirname(run_path)), "loan_demo.db"))
    recorded = (meta.get("team") or {}).get("db")
    if recorded:
        candidates.append(os.path.expanduser(str(recorded)))
    candidates.append(ui_server.team_db())
    return next((c for c in candidates if os.path.isfile(c)), None)


def _bot_models(meta):
    """{bot name: model} from the agent files of the run's workspace (the repo's own workspace if that folder is gone)."""
    folder = os.path.join(str(meta.get("project_path") or ""), ".claude", "agents")
    if not os.path.isdir(folder):
        folder = os.path.join(ui_server.TEAM_DEFAULTS["workspace"], ".claude", "agents")
    models = {}
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
            head = re.match(r"---\s*\n(.*?)\n---", f.read(), re.S)
        model = re.search(r"(?m)^model:\s*(\S+)", head.group(1)) if head else None
        models[name[:-3]] = model.group(1) if model else "not set"
    return models


# ---------------------------------------------------------------- trace.md

def _cell(text):
    return " ".join(str(text or "").split()).replace("|", "\\|")


def _fence(text, lang="text"):
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    bar = "`" * max(3, longest + 1)
    return f"{bar}{lang}\n{text.strip()}\n{bar}"


def _quote(text):
    return "\n".join(f"> {line}" if line else ">" for line in text.strip().splitlines())


def _seconds(n):
    n = int(round(n))
    return f"{n} s" if n < 120 else f"{n // 60} min {n % 60} s"


def _parse_utc(text):
    try:
        return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _who(approvers):
    auto = [a for a in approvers if a.casefold() in AUTOMATED_APPROVERS]
    people = [a for a in approvers if a not in auto]
    parts = []
    if auto:
        parts.append("an automated approver (" + ", ".join(f'"{a}"' for a in auto) + ", the script team/smoke.py), not a person; "
                     "it approved some drafts and rejected one to exercise the approval flow")
    if people:
        parts.append("a person in the dashboard (" + ", ".join(people) + ")")
    return " and ".join(parts)


def render_trace(meta, events, timeline, actions, models, outbox):
    team = meta.get("team") or {}
    results = [e for e in events if e.get("type") == "result"]
    merged = None
    for e in results:
        merged = ui_server._merge_results(merged, e) if merged else e
    merged = merged or {}
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    cost = meta.get("cost_total") if _num(meta.get("cost_total")) else merged.get("total_cost_usd")
    budget = team.get("budget_usd")
    kinds = Counter(i["kind"] for i in timeline)
    approvers = sorted({a["decided_by"] for a in actions if a.get("decided_by")})
    start, end = _parse_utc(meta.get("created")), _parse_utc(meta.get("finished"))
    wall = (end - start).total_seconds() if start and end else None

    L = ["# Run trace: bot team morning sweep", ""]
    decided = _who(approvers)
    L += ["> **What this is.** A recorded run of the demo loan pipeline (the Bot team mode of claude-orchestrator) on "
          "**fictional data**: invented clients, `@example.com` addresses and fake phone numbers. "
          + (f"Approvals were made by {decided}. " if decided else "No message was approved or rejected in this run. ")
          + "Nothing was sent anywhere: \"send\" writes a text file to a local outbox folder.", ""]
    rows = [("Run id", f"`{meta.get('id')}`"),
            ("Started", start.strftime("%Y-%m-%d %H:%M:%S UTC") if start else str(meta.get("created") or "unknown")),
            ("Status", str(meta.get("status") or "unknown")),
            ("Head of Staff model", str(team.get("head_model") or (meta.get("planner") or {}).get("model") or "unknown")
             + (f" ({init['model']})" if isinstance(init.get("model"), str) else "")),
            ("Bots (model set in each agent file)", "; ".join(f"{n}: {m}" for n, m in models.items()) or "not available"),
            ("Budget", f"${budget:.2f}" if _num(budget) else "not recorded"),
            ("Cost", f"${cost:.2f}" if _num(cost) else "not recorded"),
            ("Wall time", _seconds(wall) + " (run started to run finished)" if wall is not None else "not recorded"),
            ("Model time", _seconds(merged["duration_ms"] / 1000) + " (as reported in the result)" if _num(merged.get("duration_ms")) else "not recorded"),
            ("Turns", str(merged["num_turns"]) if _num(merged.get("num_turns")) else "not recorded"),
            ("Handoffs / returns", f"{kinds['handoff']} / {kinds['return']}"),
            ("Messages queued", str(kinds["queued"])),
            ("Decisions", f"{kinds['decision']} (" + ", ".join(f"{n} {s}" for s, n in sorted(Counter(
                "approved" if a["status"] in ("approved", "sent") else a["status"] for a in actions if a.get("decided_at")).items())) + ")"
             if kinds["decision"] else "0"),
            ("Sent to the outbox", str(kinds["sent"]))]
    L += ["| | |", "|---|---|"] + [f"| {k} | {_cell(v)} |" for k, v in rows] + [""]

    L += ["## Tools the session had", ""]
    if init:
        tools = [t for t in init.get("tools") or [] if isinstance(t, str)]
        servers = [s.get("name") for s in init.get("mcp_servers") or [] if isinstance(s, dict)]
        builtin = [t for t in tools if not t.startswith("mcp__")]
        mcp = [t for t in tools if t.startswith("mcp__")]
        risky = [t for t in tools if t in SHELL_FILE_WEB_TOOLS or "chrome" in t.lower()]
        L += [f"From the session's init event, names only. Built-in: {', '.join(builtin) or 'none'}. "
              f"MCP servers: {', '.join(str(s) for s in servers) or 'none'}.", "",
              f"MCP tools ({len(mcp)}): " + ", ".join(f"`{t}`" for t in mcp), "",
              "Shell, file and web tools: " + (", ".join(risky) if risky else "none (the session had none of Bash, PowerShell, Read, Write, Edit, Glob, Grep, WebFetch, WebSearch)") + ".", ""]
    else:
        L += ["No init event was recorded.", ""]

    L += ["## Timeline", "", "| Elapsed | Who -> To | Kind | What |", "|---|---|---|---|"]
    for i in timeline:
        L.append(f"| {i['elapsed'] or '--:--'} | {_cell(i['who'])} -> {_cell(i['to'] or '-')} | {i['kind']} | {_cell(i['text'])} |")
    L += ["", "The table shows the first 300 characters of each brief and return. The full text is below.", ""]

    L += ["## Briefs and returns", ""]
    returns = {i["call"]: i for i in timeline if i["kind"] == "return" and i.get("call")}
    handoffs = [i for i in timeline if i["kind"] == "handoff"]
    for n, h in enumerate(handoffs, 1):
        L += [f"### {n}. Head of Staff -> {h['to']} (at {h['elapsed'] or '--:--'})" + (f": {' '.join(h['desc'].split())}" if h.get("desc") else ""), "",
              "**Brief**", "", _fence(h.get("full") or ""), ""]
        back = returns.get(h.get("call"))
        if back:
            L += [f"**Return** (at {back['elapsed'] or '--:--'})", "", _fence(back.get("full") or ""), ""]
        else:
            L += ["**Return**: none recorded.", ""]
    if not handoffs:
        L += ["No handoffs were recorded.", ""]

    L += ["## Approvals and outbox", ""]
    if actions:
        decisions = {i["action"]: i for i in timeline if i["kind"] == "decision" and "action" in i}
        L += ["| # | Deal | To | Subject | Decision | By | When | Note | Outbox file |", "|---|---|---|---|---|---|---|---|---|"]
        for a in actions:
            d = decisions.get(a["id"])
            word = "pending" if not a.get("decided_at") else ("rejected" if a["status"] == "rejected" else "approved")
            name = f"{a['id']}-{a['deal_id']}.txt" if a["status"] == "sent" else ""
            if name and not os.path.isfile(os.path.join(outbox or "", name)):
                name += " (file not found)"
            L.append(f"| {a['id']} | {a['deal_id']} | {_cell(a['recipient'])} | {_cell(a['subject'])} | {word} | {_cell(a.get('decided_by') or '-')} | "
                     f"{(d or {}).get('elapsed') or '-'} | {_cell(a.get('decision_note') or '-')} | {_cell(name or '-')} |")
        L += ["", "### Drafts as queued", ""]
        for a in actions:
            L += [f"**#{a['id']}, {a['deal_id']}, {a['channel']} to {a['recipient']}**: {a['subject']} "
                  f"(drafted by {a['drafted_by']}, checked by {a['checked_by']}" + (f": {a['check_note']}" if a.get("check_note") else "") + ")",
                  "", _fence(a["body"]), ""]
    else:
        L += ["No approval records were found for this run (its demo database is not available).", ""]

    final = ((meta.get("result") or {}).get("text") if isinstance(meta.get("result"), dict) else "") or merged.get("result") or ""
    L += ["## Final report", "", _quote(str(final)) if str(final).strip() else "No final report was recorded.", ""]
    return "\n".join(L)


# ---------------------------------------------------------------- export

def export(run, out_dir=None, home=None, repo=None):
    """Write trace.md and events.sanitized.jsonl for one team run; returns their paths and a few counts.

    run: a run id (in the dashboard's runs folder) or the path of a run folder. home, repo: the folders to hide (default: this
    user's home folder and this checkout of the repo; they become "~" and "<repo>"). Raises TraceError, writing nothing, for a run that is not a team run, is missing, or would leak."""
    run_id, root, path, by_path = _locate(run)
    with _runs_at(root):
        meta = ui_server.load_meta(run_id)
        if not isinstance(meta, dict):
            raise TraceError(f"run {run_id} has no readable meta.json")
        if meta.get("kind") != "team":
            raise TraceError(f"run {run_id} is not a bot team run (kind: {meta.get('kind') or 'plan or full run'}); only team runs can be exported")
        db = _find_db(path, meta, by_path)
        timeline = ui_server.team_timeline(run_id, db=db, detail=True)
    events = _read_events(path)
    actions = []
    if db:
        with closing(loan_crm.connect(db)) as conn:
            actions = sorted(loan_crm.list_actions(conn, run_id), key=lambda a: a["id"])
    outbox = str(loan_crm.outbox_dir(db)) if db else ""
    scrub = Scrubber(home, repo)
    md = scrub.text(render_trace(meta, events, timeline, actions, _bot_models(meta), outbox))
    scrub.check(md, "trace.md")
    lines = []
    for n, o in enumerate(events, 1):
        cleaned = scrub.walk(clean_event(o))
        scrub.check(cleaned, f"events line {n}")
        lines.append(json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")))
    out = os.path.abspath(out_dir or os.path.join(os.getcwd(), f"trace-{run_id}"))
    os.makedirs(out, exist_ok=True)
    trace_path, events_path = os.path.join(out, "trace.md"), os.path.join(out, "events.sanitized.jsonl")
    with open(trace_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(md + "\n")
    with open(events_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(line + "\n" for line in lines))
    counts = Counter(i["kind"] for i in timeline)
    return {"run_id": run_id, "trace": trace_path, "events": events_path, "counts": {**counts, "events": len(lines)}}
