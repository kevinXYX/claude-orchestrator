"""End-to-end smoke run of the bot team demo (v2): a real morning sweep, then a real daily briefing, driven in-process.

    python team/smoke.py [--jobs sweep,briefing]

Calls ui_server.start_run({"kind": "team", "job": ...}) directly (no HTTP, so the dashboard on port 8765 is never touched),
with the runs folder, the demo database, the scheduler state file and the daily spend count all pointed at a fresh temp
folder. During the sweep an automated approver ("smoke test") polls the database: it approves every pending CRM change
and every pending message except the second one, which it rejects with a note asking for a call. It never decides a
dev request (raise_dev_request): those stay pending, are listed apart in the detail, and the script checks that none got
a Jira ticket (it never creates one). After each run the script
prints a summary and checks the demo's guarantees (tools, bots, queued messages, applied changes, call task for the
rejected deal, dev requests left pending, outbox, briefing, cost). Exit code 0 = every check passed, 1 = a check failed
(or a run did not finish), 2 = the setup was unsafe.

This launches real `claude` runs on the logged-in account, so it costs money (each run is capped by the team budget).
"""
import argparse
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
from team import loan_crm, tool_names  # noqa: E402

TIMEOUT_SECONDS = 15 * 60
POLL_SECONDS = 2
APPROVER = "smoke test"
REJECT_NOTE = "Client asked for a call instead"
JOBS = ("sweep", "briefing")
BOTS = {"pipeline-checker", "followup-writer", "compliance-checker", "call-list-writer", "briefing-writer"}
MIN_SWEEP_BOTS = 4
BUILTINS_OK = {"Agent", "Task", "Skill"}
LOAN_TOOLS = {f"mcp__loan__{t}" for t in tool_names.TOOLS}
TIMELINE_LINES = 25
EXPECTED_CHANGE = ("D-105", "stage", "conditional-approval")  # sweep rule 7 on the seeded deal

CHECKS = []  # (name, ok, detail)


def say(text=""):
    print(text, flush=True)


def check(name, ok, detail=""):
    CHECKS.append((name, bool(ok), detail))


def _same(a, b):
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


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
    real_team_dir = os.path.dirname(os.path.abspath(str(loan_crm.DEFAULT_DB)))
    state_dir = os.path.dirname(ui_server.schedule_state_path())  # schedule_state.json sits beside the database
    problems = []
    if _same(ui_server.RUNS, real_runs):
        problems.append("the runs folder is still the real one")
    if not _same(ui_server.team_db(), db):
        problems.append("the team database is not the temp one")
    if _same(db, loan_crm.DEFAULT_DB):
        problems.append("the temp database is the default one")
    if not _same(state_dir, os.path.dirname(db)) or _same(state_dir, real_team_dir):
        problems.append("the scheduler state is not in the temp folder")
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


def dispatched(events):
    """The subagent_type of every Agent/Task call, in order."""
    return [str(i.get("subagent_type") or "") for n, i in tool_uses(events) if n in ("Agent", "Task")]


def result_totals(events):
    """The run's result events as one (turns and time added up, the largest cost), the way the trace shows them."""
    merged = None
    for e in events:
        if e.get("type") == "result":
            merged = ui_server._merge_results(merged, e) if merged else e
    return merged or {}


def decide_pending(db, run_id, decisions):
    """Approve every pending CRM change; approve every pending message except the second one the run queued, which is
    rejected with REJECT_NOTE. Dev requests are left alone: a person's approval makes a Jira ticket, and smoke never
    does. Records each decision in `decisions` ({action id: "approve" | "reject"})."""
    with closing(loan_crm.connect(db)) as conn:
        kinds = {a["id"]: a["kind"] for a in loan_crm.list_actions(conn, run_id=run_id)}
        pending = sorted((a for a in loan_crm.list_actions(conn, run_id=run_id, status="pending")
                          if a["kind"] != loan_crm.DEV_REQUEST), key=lambda a: a["id"])
        for a in pending:
            reject = a["kind"] == "message" and sum(1 for i in decisions if kinds.get(i) == "message") == 1
            loan_crm.decide(conn, a["id"], "reject" if reject else "approve", APPROVER, REJECT_NOTE if reject else "")
            decisions[a["id"]] = "reject" if reject else "approve"
            what = (f"change {a['field']} {a['old_value']} -> {a['new_value']}" if a["kind"] == "change" else a["subject"])
            say(f"  [{time.strftime('%H:%M:%S')}] {'rejected' if reject else 'approved'} action #{a['id']} ({a['deal_id']}: {what})")


def drive(run_id, db, started):
    """Poll every few seconds: decide new pending actions, until the run ends or the timeout passes."""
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


class Result:
    """Everything one finished run left behind: what the checks and the summary read."""

    def __init__(self, job, run_id, meta, db, events, timeline=(), actions=(), call_tasks=(), escalations=(), briefing=None,
                 deals=None, decisions=None, timed_out=False, wall=0.0):
        self.job, self.run_id, self.meta, self.db, self.events = job, run_id, meta, db, list(events)
        self.timeline, self.actions = list(timeline), list(actions)
        self.call_tasks, self.escalations, self.briefing = list(call_tasks), list(escalations), briefing
        self.deals, self.decisions = deals or {}, decisions or {}
        self.timed_out, self.wall = timed_out, wall

    @property
    def messages(self):
        return [a for a in self.actions if a["kind"] == "message"]

    @property
    def changes(self):
        return [a for a in self.actions if a["kind"] == "change"]

    @property
    def dev_requests(self):
        return [a for a in self.actions if a["kind"] == loan_crm.DEV_REQUEST]


def collect(job, run_id, db, decisions, timed_out, wall):
    meta = ui_server.load_meta(run_id) or {}
    with closing(loan_crm.connect(db)) as conn:
        return Result(
            job, run_id, meta, db, read_events(run_id), ui_server.team_timeline(run_id),
            sorted(loan_crm.list_actions(conn, run_id=run_id), key=lambda a: a["id"]),
            [t for t in loan_crm.list_call_tasks(conn, status="") if t["run_id"] == run_id],
            [e for e in loan_crm.list_escalations(conn, status="") if e["run_id"] == run_id],
            loan_crm.latest_briefing(conn), {d["id"]: d for d in loan_crm.list_deals(conn)}, decisions, timed_out, wall)


def outbox_files(db):
    outbox = loan_crm.outbox_dir(db)
    return {f for f in os.listdir(outbox) if f.endswith(".txt")} if os.path.isdir(outbox) else set()


def counts_line(r):
    msgs, dev = r.messages, r.dev_requests
    approved = [a for a in msgs if a["status"] in ("approved", "sent")]
    waiting = sum(1 for a in dev if a["status"] == "pending")
    return {"queued": len(msgs), "approved": len(approved), "rejected": sum(1 for a in msgs if a["status"] == "rejected"),
            "sent": sum(1 for a in msgs if a["status"] == "sent"), "changes proposed": len(r.changes),
            "changes applied": sum(1 for a in r.changes if a["status"] == "applied"),
            "call tasks": len(r.call_tasks), "escalations": len(r.escalations),
            "dev requests": f"{len(dev)} (left pending)" if dev and waiting == len(dev)
            else f"{len(dev)} ({waiting} left pending)" if dev else 0}


def summarize(r):
    """The summary block: cost, turns, times, timeline counts, bots, counts, briefing title."""
    team, totals = r.meta.get("team") or {}, result_totals(r.events)
    cost, budget = r.meta.get("cost_total"), team.get("budget_usd")
    model_s = totals["duration_ms"] / 1000 if isinstance(totals.get("duration_ms"), (int, float)) else None
    say()
    say(f"=== Summary: {r.job} run {r.run_id} ===")
    say(f"Status:      {r.meta.get('status')}")
    say("Cost:        " + (f"${cost:.2f} of ${budget:.2f} budget" if isinstance(cost, (int, float)) and budget else f"{cost} (budget {budget})"))
    say(f"Turns:       {totals.get('num_turns', 'n/a')}; model time {'n/a' if model_s is None else f'{model_s:.0f} s'}; "
        f"wall time {int(r.wall) // 60:02d}:{int(r.wall) % 60:02d} ({r.wall:.0f} s)")
    say("Timeline:    " + (", ".join(f"{k} {n}" for k, n in sorted(Counter(i["kind"] for i in r.timeline).items())) or "none"))
    bots = Counter(dispatched(r.events))
    say("Bots:        " + (", ".join(f"{k} x{n}" for k, n in bots.items()) or "none"))
    say("Counts:      " + ", ".join(f"{k} {n}" for k, n in counts_line(r).items()))
    if r.job == "briefing":
        say("Briefing:    " + (r.briefing["title"] if r.briefing else "none saved"))


def report(r):
    """The detail behind the summary: actions, outbox, call tasks, escalations, the first timeline items, the final report."""
    say()
    say(f"=== Detail: {r.job} run {r.run_id} ===")
    for a in r.actions:
        if a["kind"] == loan_crm.DEV_REQUEST:
            continue  # listed below, apart from the messages and changes
        what = f"{a['field']} {a['old_value']} -> {a['new_value']}" if a["kind"] == "change" else a["channel"]
        say(f"  #{a['id']} {a['kind']} {a['deal_id']} {what} {a['status']} decided_by={a['decided_by'] or '-'} note={a['decision_note'] or '-'}")
    for a in r.dev_requests:
        ticket = f"ticket {a['ticket_key']}" if a["ticket_key"] else "no Jira ticket (smoke never creates one)"
        say(f"  dev request #{a['id']} {a['status']}, {ticket}: {one_line(a['subject'], 110)}")
    for t in r.call_tasks:
        say(f"  call task #{t['id']} {t['deal_id']} {t['priority']} {t['status']}: {one_line(t['reason'], 110)}")
    for e in r.escalations:
        say(f"  escalation #{e['id']} {e['deal_id'] or '(run)'} {e['kind']} {e['status']}: {one_line(e['reason'], 110)}")
    outbox = loan_crm.outbox_dir(r.db)
    say("Outbox files: " + (", ".join(sorted(outbox_files(r.db))) or "none") + f"  (folder: {outbox})")
    say()
    say(f"=== First {TIMELINE_LINES} timeline items (elapsed | who -> to | kind | text) ===")
    for item in r.timeline[:TIMELINE_LINES]:
        say(f"{item['elapsed'] or '--:--'} | {item['who']} -> {item['to'] or '-'} | {item['kind']} | {one_line(item['text'], 90)}")
    say()
    final = (r.meta.get("result") or {}).get("text") or ""
    if final:
        say("=== Operations Manager final report (first 1500 chars) ===")
        say(final[:1500])
        say()
    if r.meta.get("status") != "done":
        try:
            with open(os.path.join(ui_server.run_dir(r.run_id), "stderr.log"), "rb") as f:
                tail = f.read().decode("utf-8", "replace").strip().splitlines()[-15:]
            say("=== stderr.log (last lines) ===")
            for line in tail:
                say(line[:300])
            say()
        except OSError:
            pass


def common_checks(r):
    """What every team run must satisfy: the tool set, the status and the cost."""
    p = f"{r.job}: "
    inits = [o for o in r.events if o.get("type") == "system" and o.get("subtype") == "init"]
    check(p + "system/init event present", inits, "no system/init event in events.jsonl")
    builtin, mcp, servers = set(), set(), []
    for n, init in enumerate(inits, 1):
        tools = [str(t) for t in init.get("tools") or []]
        builtin |= {t for t in tools if not t.startswith("mcp__")}
        mcp |= {t for t in tools if t.startswith("mcp__")}
        servers.append([(s.get("name"), s.get("status")) for s in init.get("mcp_servers") or [] if isinstance(s, dict)])
        say(f"init #{n} built-in tools: {sorted(t for t in tools if not t.startswith('mcp__'))}")
        say(f"init #{n} MCP tools ({sum(1 for t in tools if t.startswith('mcp__'))}): {sorted(t for t in tools if t.startswith('mcp__'))}")
        say(f"init #{n} mcp_servers: {init.get('mcp_servers')}")
    if inits:
        check(p + "init: built-in tools are only Agent/Task/Skill", builtin <= BUILTINS_OK and "Skill" in builtin and builtin & {"Agent", "Task"},
              f"built-in tools: {sorted(builtin)}; allowed {sorted(BUILTINS_OK)}, with Skill and Agent or Task present")
        check(p + f"init: exactly the {len(LOAN_TOOLS)} mcp__loan__ tools", mcp == LOAN_TOOLS,
              f"missing: {sorted(LOAN_TOOLS - mcp)}; extra: {sorted(mcp - LOAN_TOOLS)}")
        check(p + "init: mcp_servers is only loan, connected", all(s == [("loan", "connected")] for s in servers),
              f"mcp_servers: {servers}")
    stray = sorted({n for n, _ in tool_uses(r.events) if n not in BUILTINS_OK and n not in LOAN_TOOLS})
    check(p + "run: only Agent/Task/Skill and mcp__loan__* tools were called", not stray, f"called: {stray}")
    check(p + "run status is done", r.meta.get("status") == "done" and not r.timed_out,
          f"status {r.meta.get('status')}" + (" (timed out)" if r.timed_out else ""))
    cost, budget = r.meta.get("cost_total"), (r.meta.get("team") or {}).get("budget_usd")
    check(p + "cost is within budget", isinstance(cost, (int, float)) and bool(budget) and cost <= budget,
          f"cost {cost}, budget {budget}")


def sweep_checks(r):
    p = "sweep: "
    types = dispatched(r.events)
    check(p + "subagents: every dispatched subagent_type is one of the 5 bots", set(types) <= BOTS,
          f"dispatched: {sorted(set(types) - BOTS)}")
    check(p + f"subagents: at least {MIN_SWEEP_BOTS} different bots were dispatched", len(set(types) & BOTS) >= MIN_SWEEP_BOTS,
          f"ran: {sorted(set(types))}")
    check(p + "messages: at least 1 queued", r.messages, "nothing was queued")
    files = outbox_files(r.db)
    expected = set()
    for a in r.actions:
        if a["kind"] == loan_crm.DEV_REQUEST:  # a person decides it in the dashboard; smoke leaves it and makes no ticket
            check(p + f"action #{a['id']} (dev-request): left pending, no Jira ticket, nothing sent or applied",
                  a["status"] == "pending" and a["id"] not in r.decisions and not a["ticket_key"] and not a["sent_at"]
                  and not a["applied_at"],
                  f"status {a['status']}, ticket {a['ticket_key']!r}, sent_at {a['sent_at']!r}, decided by {a['decided_by']!r}")
            continue
        name, decision = f"{a['id']}-{a['deal_id']}.txt", r.decisions.get(a["id"])
        ref = f"action #{a['id']} ({a['kind']} {a['deal_id']})"
        if a["kind"] == "message" and decision == "approve":
            expected.add(name)
            check(p + f"{ref}: approved, ends sent with an outbox file", a["status"] == "sent" and name in files,
                  f"status {a['status']}, file present: {name in files}")
        elif a["kind"] == "change" and decision == "approve":
            deal = r.deals.get(a["deal_id"]) or {}
            check(p + f"{ref}: approved, ends applied and the deal updated",
                  a["status"] == "applied" and bool(a["applied_at"]) and str(deal.get(a["field"])) == str(a["new_value"]),
                  f"status {a['status']}, applied_at {a['applied_at']}, deal {a['field']} is now {deal.get(a['field'])!r}, wanted {a['new_value']!r}")
        elif decision == "reject":
            check(p + f"{ref}: rejected, not sent or applied, no outbox file",
                  a["status"] == "rejected" and name not in files and not a["sent_at"] and not a["applied_at"],
                  f"status {a['status']}, file present: {name in files}")
            check(p + f"{ref}: rejection note and approver recorded",
                  a["decision_note"] == REJECT_NOTE and a["decided_by"] == APPROVER,
                  f"note {a['decision_note']!r}, by {a['decided_by']!r}")
        else:
            check(p + f"{ref}: undecided, not sent or applied, no outbox file",
                  a["status"] == "pending" and name not in files and not a["sent_at"] and not a["applied_at"],
                  f"status {a['status']}, file present: {name in files}")
    check(p + "outbox holds exactly the approved messages", files == expected,
          f"outbox {sorted(files)}, expected {sorted(expected)}")
    leaked = [a["id"] for a in r.actions if r.decisions.get(a["id"]) != "approve"
              and (a["status"] in ("sent", "applied") or a["sent_at"] or a["applied_at"] or f"{a['id']}-{a['deal_id']}.txt" in files)]
    check(p + "no rejected or pending action was sent or applied", not leaked, f"sent or applied without approval: {leaked}")
    check(p + "changes: at least 1 proposed", r.changes, "no CRM change was proposed")
    check(p + "changes: at least 1 applied after approval",
          any(a["status"] == "applied" and r.decisions.get(a["id"]) == "approve" for a in r.changes),
          f"change statuses: {[(a['deal_id'], a['field'], a['status']) for a in r.changes]}")
    deal_id, field, value = EXPECTED_CHANGE
    check(p + f"changes: {deal_id} {field} -> {value} proposed and applied (sweep rule 7)",
          any(a["deal_id"] == deal_id and a["field"] == field and a["new_value"] == value and a["status"] == "applied" for a in r.changes),
          f"changes: {[(a['deal_id'], a['field'], a['new_value'], a['status']) for a in r.changes]}")
    rejected = [a for a in r.messages if r.decisions.get(a["id"]) == "reject"]
    check(p + "a second message was queued and rejected", rejected, f"messages queued: {len(r.messages)}")
    for a in rejected:
        open_tasks = [t for t in r.call_tasks if t["deal_id"] == a["deal_id"] and t["status"] == "open"]
        check(p + f"rejected {a['deal_id']} has an open call task whose reason mentions the note",
              any(REJECT_NOTE.lower() in " ".join(str(t["reason"]).split()).lower() for t in open_tasks),
              f"open call tasks for {a['deal_id']}: {[t['reason'] for t in open_tasks]}")


def briefing_checks(r):
    p = "briefing: "
    check(p + "briefing-writer was dispatched", "briefing-writer" in dispatched(r.events), f"dispatched: {sorted(set(dispatched(r.events)))}")
    check(p + "latest_briefing is not null and was saved by this run", r.briefing is not None and r.briefing.get("run_id") == r.run_id,
          f"latest briefing: {r.briefing and {k: r.briefing.get(k) for k in ('id', 'run_id', 'title')}}")


def run_checks(r):
    common_checks(r)
    (sweep_checks if r.job == "sweep" else briefing_checks)(r)


def run_job(job, db):
    """One real team run of `job`: start it, decide what the bots queue, wait, collect. None if it could not start."""
    started = time.time()
    try:
        meta = ui_server.start_run({"kind": "team", "job": job})
    except Exception as exc:  # noqa: BLE001 - any launch failure is a smoke failure with a clear message
        say(f"FAIL: start_run raised {type(exc).__name__}: {exc}")
        check(f"{job}: the run started", False, f"{type(exc).__name__}: {exc}")
        return None
    run_id = meta["id"]
    say(f"Started {job} run {run_id} (workspace {meta['project_path']}, budget ${meta['team']['budget_usd']:.2f}, model {meta['team']['head_model']})")
    try:
        decisions, timed_out = drive(run_id, db, started)
    except KeyboardInterrupt:
        proc = ui_server.PROCS.get(run_id)
        if proc:
            kill_tree(proc.pid)
        say("Interrupted: stopped the run's claude process")
        raise
    return collect(job, run_id, db, decisions, timed_out, time.time() - started)


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Live smoke run of the bot team demo (costs money).")
    ap.add_argument("--jobs", default=",".join(JOBS), help="comma-separated, in order: sweep, briefing (default: both)")
    args = ap.parse_args(argv)
    jobs = [j.strip() for j in args.jobs.split(",") if j.strip()]
    if not jobs or any(j not in JOBS for j in jobs):
        ap.error(f"--jobs takes {' and/or '.join(JOBS)}")
    tmp = tempfile.mkdtemp(prefix="cco-team-smoke-")
    runs, db = os.path.join(tmp, "runs"), os.path.join(tmp, "loan_demo.db")
    os.makedirs(runs)
    say(f"Temp folder (runs, demo database, outbox, briefings, scheduler state): {tmp}")
    isolate(runs, db)
    with closing(loan_crm.connect(db)) as conn:
        say(f"Seeded {loan_crm.seed(conn, date.today())} fictional deals")
    results = []
    try:
        for job in jobs:
            say(f"--- {job} ---")
            r = run_job(job, db)
            if r is None:
                continue
            results.append(r)
            report(r)
            run_checks(r)
            summarize(r)
    except KeyboardInterrupt:
        return 1
    say()
    say("=== Checks ===")
    for name, ok, detail in CHECKS:
        say(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or not detail else f"  -> {detail}"))
    failed = [c for c in CHECKS if not c[1]]
    say()
    if failed:
        say("Failed assertions:")
        for name, _, detail in failed:
            say(f"  - {name}" + (f"  -> {detail}" if detail else ""))
    say(f"SMOKE {'PASSED' if not failed else 'FAILED'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks passed "
        f"({', '.join(jobs)}). Run files: " + "; ".join(f"{r.job} {ui_server.run_dir(r.run_id)}" for r in results))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
