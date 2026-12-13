"""End-to-end smoke run of the bot team demo: one real headless sweep, driven in-process.

    python team/smoke.py

Calls ui_server.start_run({"kind": "team"}) directly (no HTTP, so the dashboard on port 8765 is never touched), with the
runs folder and the demo database pointed at a fresh temp folder. Approves the first message the bots queue, rejects the
second (if any), approves the rest, waits for the run to end, prints a report and checks the demo's guarantees.
Exit code 0 = every check passed, 1 = a check failed (or the run did not finish), 2 = the setup was unsafe.

This launches a real `claude` run on the logged-in account, so it costs money (the budget cap in the team config applies).
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path = [p for p in sys.path if os.path.abspath(p or ".") != HERE]  # team/ must not shadow top-level modules
sys.path.insert(0, REPO)

import ui_server  # noqa: E402
from team import loan_crm  # noqa: E402

TIMEOUT_SECONDS = 15 * 60
POLL_SECONDS = 2
APPROVER = "smoke test"
REJECT_NOTE = "Client asked for a call instead"
SPECIALISTS = {"pipeline-checker", "followup-writer", "compliance-checker"}
BUILTINS_OK = {"Task", "Agent", "Skill", "ToolSearch"}
LOAN_TOOLS = {f"mcp__loan__{t}" for t in ui_server.TEAM_TOOLS}
FORBIDDEN_TOOLS = {"Bash", "PowerShell", "Read", "Write", "Edit", "NotebookEdit", "Glob", "Grep", "WebFetch", "WebSearch"}
TIMELINE_LINES = 25

CHECKS = []  # (name, ok, detail)


def say(text=""):
    print(text, flush=True)


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))


def isolate(runs, db):
    """Point the dashboard module at the temp folder. Refuses to go on if anything still points at the real data."""
    real_config = ui_server.team_config

    def team_config():
        cfg = real_config()
        cfg["db"] = db
        return cfg

    ui_server.RUNS = runs
    ui_server.team_config = team_config
    ui_server.notify_run = lambda meta, event: None  # no desktop toast for a smoke run
    os.environ["CCO_TEAM_DB"] = db
    real_runs = os.path.join(ui_server.cco.ORCH, "runs")
    problems = []
    if os.path.normcase(os.path.abspath(ui_server.RUNS)) == os.path.normcase(os.path.abspath(real_runs)):
        problems.append("the runs folder is still the real one")
    if os.path.normcase(os.path.abspath(ui_server.team_db())) != os.path.normcase(os.path.abspath(db)):
        problems.append("the team database is not the temp one")
    if os.path.normcase(os.path.abspath(db)) == os.path.normcase(os.path.abspath(str(loan_crm.DEFAULT_DB))):
        problems.append("the temp database is the default one")
    if problems:
        say("Refusing to run: " + "; ".join(problems))
        sys.exit(2)


def kill_tree(pid):
    """Stop the claude process this script started and everything it started (the loan MCP server)."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def read_events(run_id):
    events = []
    try:
        with open(os.path.join(ui_server.run_dir(run_id), "events.jsonl"), "rb") as f:
            for raw in f:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    events.append(o)
    except FileNotFoundError:
        pass
    return events


def tool_uses(events):
    """Every tool_use block the session or a subagent made, in order, as (name, input)."""
    out = []
    for o in events:
        if o.get("type") != "assistant" or not isinstance(o.get("message"), dict):
            continue
        content = o["message"].get("content")
        for c in content if isinstance(content, list) else []:
            if isinstance(c, dict) and c.get("type") == "tool_use":
                out.append((str(c.get("name") or ""), c.get("input") if isinstance(c.get("input"), dict) else {}))
    return out


def decide_pending(db, run_id, decisions):
    """Approve the first pending message of the run, reject the second (with a note), approve the rest."""
    with closing(loan_crm.connect(db)) as conn:
        pending = sorted(loan_crm.list_actions(conn, run_id=run_id, status="pending"), key=lambda a: a["id"])
        for a in pending:
            reject = len(decisions) == 1
            decision = "reject" if reject else "approve"
            loan_crm.decide(conn, a["id"], decision, APPROVER, REJECT_NOTE if reject else "")
            decisions[a["id"]] = decision
            say(f"  [{time.strftime('%H:%M:%S')}] {'rejected' if reject else 'approved'} action #{a['id']} ({a['deal_id']}: {a['subject']})")


def drive(run_id, db, started):
    """Poll every few seconds: decide new pending messages, until the run ends or the timeout passes."""
    decisions, timed_out, last_status = {}, False, ""
    while True:
        status = (ui_server.load_meta(run_id) or {}).get("status")
        if status not in ui_server.RUNNING:
            return decisions, timed_out
        if status != last_status:
            say(f"  [{time.strftime('%H:%M:%S')}] run status: {status}")
            last_status = status
        try:
            decide_pending(db, run_id, decisions)
        except (sqlite3.Error, KeyError, ValueError) as exc:
            say(f"  warning: could not read or decide actions: {exc}")
        if time.time() - started > TIMEOUT_SECONDS:
            proc = ui_server.PROCS.get(run_id)
            say(f"  timeout after {TIMEOUT_SECONDS // 60} minutes: stopping the run's claude process")
            if proc:
                kill_tree(proc.pid)
            timed_out = True
            for _ in range(30):  # the pump thread writes the final status once the process is gone
                if (ui_server.load_meta(run_id) or {}).get("status") not in ui_server.RUNNING:
                    break
                time.sleep(1)
            return decisions, timed_out
        time.sleep(POLL_SECONDS)


def one_line(text, limit):
    return " ".join(str(text or "").split())[:limit]


def report(run_id, meta, db, wall, events, timeline, actions):
    team = meta.get("team") or {}
    cost, budget = meta.get("cost_total"), team.get("budget_usd")
    say()
    say("=== Result ===")
    say(f"Run id:      {run_id}")
    say(f"Status:      {meta.get('status')}")
    say(f"Cost:        " + (f"${cost:.2f} of ${budget:.2f} budget" if isinstance(cost, (int, float)) and budget else f"{cost} (budget {budget})"))
    say(f"Wall time:   {int(wall) // 60:02d}:{int(wall) % 60:02d} ({wall:.0f} s)")
    say("Timeline items by kind: " + (", ".join(f"{k} {n}" for k, n in sorted(Counter(i["kind"] for i in timeline).items())) or "none"))
    dispatched = Counter(str(i.get("subagent_type") or "?") for n, i in tool_uses(events) if n in ("Agent", "Task"))
    say("Subagents dispatched: " + (", ".join(f"{k} x{n}" for k, n in dispatched.items()) or "none"))
    by_status = Counter(a["status"] for a in actions)
    say("Actions: " + (", ".join(f"{k} {n}" for k, n in sorted(by_status.items())) or "none queued"))
    for a in actions:
        say(f"  #{a['id']} {a['deal_id']} {a['channel']} {a['status']} decided_by={a['decided_by'] or '-'} note={a['decision_note'] or '-'}")
    outbox = loan_crm.outbox_dir(db)
    files = sorted(f for f in os.listdir(outbox) if f.endswith(".txt")) if os.path.isdir(outbox) else []
    say("Outbox files: " + (", ".join(files) or "none") + f"  (folder: {outbox})")
    say()
    say(f"=== First {TIMELINE_LINES} timeline items (elapsed | who -> to | kind | text) ===")
    for item in timeline[:TIMELINE_LINES]:
        say(f"{item['elapsed'] or '--:--'} | {item['who']} -> {item['to'] or '-'} | {item['kind']} | {one_line(item['text'], 90)}")
    say()
    final = (meta.get("result") or {}).get("text") or ""
    if final:
        say("=== Head of Staff final report (first 1500 chars) ===")
        say(final[:1500])
        say()
    if meta.get("status") != "done":
        try:
            with open(os.path.join(ui_server.run_dir(run_id), "stderr.log"), "rb") as f:
                tail = f.read().decode("utf-8", "replace").strip().splitlines()[-15:]
            say("=== stderr.log (last lines) ===")
            for line in tail:
                say(line[:300])
            say()
        except OSError:
            pass


def run_checks(run_id, meta, db, decisions, events, actions, timed_out):
    inits = [o for o in events if o.get("type") == "system" and o.get("subtype") == "init"]
    check("system/init event present", inits, "no system/init event in events.jsonl")
    for n, init in enumerate(inits, 1):
        tools = [str(t) for t in init.get("tools") or []]
        builtin = sorted(t for t in tools if not t.startswith("mcp__"))
        mcp = sorted(t for t in tools if t.startswith("mcp__"))
        say(f"init #{n} built-in tools: {builtin}")
        say(f"init #{n} MCP tools: {mcp}")
        say(f"init #{n} mcp_servers: {init.get('mcp_servers')}")
        check("init: built-in tools within Task/Agent/Skill/ToolSearch", set(builtin) <= BUILTINS_OK,
              f"unexpected built-in tools: {sorted(set(builtin) - BUILTINS_OK)}")
        check("init: every MCP tool is mcp__loan__*", all(t.startswith("mcp__loan__") for t in mcp),
              f"other MCP tools: {[t for t in mcp if not t.startswith('mcp__loan__')]}")
        check("init: all 8 loan tools present", LOAN_TOOLS <= set(mcp), f"missing: {sorted(LOAN_TOOLS - set(mcp))}")
        servers = init.get("mcp_servers") or []
        check("init: mcp_servers is only loan, connected",
              [(s.get("name"), s.get("status")) for s in servers if isinstance(s, dict)] == [("loan", "connected")],
              f"mcp_servers: {servers}")
        check("init: no claude-in-chrome, Bash, PowerShell, Read or Write tool",
              not [t for t in tools if "claude-in-chrome" in t or t in FORBIDDEN_TOOLS],
              f"found: {[t for t in tools if 'claude-in-chrome' in t or t in FORBIDDEN_TOOLS]}")
    uses = tool_uses(events)
    used = sorted({n for n, _ in uses})
    say(f"tools actually used: {used}")
    stray = [n for n in used if n not in BUILTINS_OK and not n.startswith("mcp__loan__")]
    check("run: only Agent/Task/Skill/ToolSearch and mcp__loan__* tools were called", not stray, f"called: {stray}")
    types = [str(i.get("subagent_type") or "") for n, i in uses if n in ("Agent", "Task")]
    check("subagents: every dispatched subagent_type is one of the three specialists", set(types) <= SPECIALISTS,
          f"dispatched: {sorted(set(types) - SPECIALISTS)}")
    check("subagents: at least 2 distinct specialists ran", len(set(types) & SPECIALISTS) >= 2, f"ran: {sorted(set(types))}")
    check("actions: at least 1 queued", actions, "nothing was queued")
    outbox = loan_crm.outbox_dir(db)
    files = {f for f in os.listdir(outbox) if f.endswith(".txt")} if os.path.isdir(outbox) else set()
    expected_files = set()
    for a in actions:
        name, decision = f"{a['id']}-{a['deal_id']}.txt", decisions.get(a["id"])
        if decision == "approve":
            expected_files.add(name)
            check(f"action #{a['id']}: approved, ends sent with an outbox file", a["status"] == "sent" and name in files,
                  f"status {a['status']}, file present: {name in files}")
        elif decision == "reject":
            check(f"action #{a['id']}: rejected, not sent, no outbox file",
                  a["status"] == "rejected" and name not in files and not a["sent_at"], f"status {a['status']}, file present: {name in files}")
            check(f"action #{a['id']}: rejection note and approver recorded",
                  a["decision_note"] == REJECT_NOTE and a["decided_by"] == APPROVER,
                  f"note {a['decision_note']!r}, by {a['decided_by']!r}")
        else:
            check(f"action #{a['id']}: undecided, not sent, no outbox file",
                  a["status"] == "pending" and name not in files and not a["sent_at"], f"status {a['status']}, file present: {name in files}")
    check("outbox holds exactly the approved messages", files == expected_files,
          f"outbox {sorted(files)}, expected {sorted(expected_files)}")
    check("run status is done", meta.get("status") == "done" and not timed_out,
          f"status {meta.get('status')}" + (" (timed out)" if timed_out else ""))
    cost, budget = meta.get("cost_total"), (meta.get("team") or {}).get("budget_usd")
    check("cost is within budget", isinstance(cost, (int, float)) and bool(budget) and cost <= budget,
          f"cost {cost}, budget {budget}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    tmp = tempfile.mkdtemp(prefix="cco-team-smoke-")
    runs, db = os.path.join(tmp, "runs"), os.path.join(tmp, "loan_demo.db")
    os.makedirs(runs)
    say(f"Temp folder (runs, demo database, outbox): {tmp}")
    isolate(runs, db)
    with closing(loan_crm.connect(db)) as conn:
        say(f"Seeded {loan_crm.seed(conn, date.today())} fictional deals")
    started = time.time()
    try:
        meta = ui_server.start_run({"kind": "team"})
    except Exception as exc:  # noqa: BLE001 - any launch failure is a smoke failure with a clear message
        say(f"FAIL: start_run raised {type(exc).__name__}: {exc}")
        return 1
    run_id = meta["id"]
    say(f"Started team run {run_id} (workspace {meta['project_path']}, budget ${meta['team']['budget_usd']:.2f}, model {meta['team']['head_model']})")
    decisions, timed_out = {}, False
    try:
        decisions, timed_out = drive(run_id, db, started)
    except KeyboardInterrupt:
        proc = ui_server.PROCS.get(run_id)
        if proc:
            kill_tree(proc.pid)
        say("Interrupted: stopped the run's claude process")
        return 1
    wall = time.time() - started
    meta = ui_server.load_meta(run_id) or meta
    events = read_events(run_id)
    timeline = ui_server.team_timeline(run_id)
    with closing(loan_crm.connect(db)) as conn:
        actions = sorted(loan_crm.list_actions(conn, run_id=run_id), key=lambda a: a["id"])
    report(run_id, meta, db, wall, events, timeline, actions)
    run_checks(run_id, meta, db, decisions, events, actions, timed_out)
    say("=== Checks ===")
    for name, ok, detail in CHECKS:
        say(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or not detail else f"  -> {detail}"))
    failed = [c for c in CHECKS if not c[1]]
    say()
    say(f"SMOKE {'PASSED' if not failed else 'FAILED'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks passed. "
        f"Run files: {ui_server.run_dir(run_id)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
