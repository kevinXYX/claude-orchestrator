# Bot team handover

Start here. Each bot has its own runbook in this folder.

## How a run works

Each run is a headless Claude Code session in `team/workspace`: the Operations Manager, following the `head-of-staff` skill. It has two jobs:

- Morning sweep: pipeline-checker finds deals that need action (and any rule the CRM has no data for, a system gap), followup-writer drafts messages, call-list-writer prepares calls and compliance-checker checks the drafts. The Operations Manager queues passing drafts, proposes CRM changes, and sends (to the outbox) or applies only what a person approves. For each system gap it raises one dev request (step 1a); a person (the CTO / Head of Engineering) approves it and the dashboard creates a Jira ticket for the dev team: the Architect / Team Lead (`planner`), Mid Developers (`coder`), Code Reviewers (`reviewer`) and the other roles in the "Dev team roles" table of the main README.
- Daily briefing: briefing-writer writes it and the Operations Manager saves it.

The specialists only read, and the loan server (`team/mcp_server.py`) refuses to send or apply anything unapproved. A dev request is neither sent nor applied: only its Jira ticket is created, by the dashboard, after a person approves.

## Where everything lives

| What | Where |
|---|---|
| Operations Manager steps | `.claude/skills/head-of-staff/SKILL.md` |
| Bots | `.claude/agents/<bot>.md` |
| Rules | `rules/*.md` |
| Guardrails | `rules/guardrails.json` |
| Settings | `team` block of `config.json` |
| Database | `~/.claude/orchestrator/team/loan_demo.db` (default) |
| Outbox, briefings, schedule state | `outbox/`, `briefings/`, `schedule_state.json` next to the database |

The first four are under `team/workspace/`. A `config.json` in `~/.claude/orchestrator/` wins over the repo copy.

## Change a rule

Edit and save; nothing to redeploy. The loan server reads a rule file on every `get_rules` call and `guardrails.json` on every `queue_message` call. Each run is a new Claude Code process that loads the skill and agent files from the workspace.

## Add a bot

1. Add `.claude/agents/<name>.md` with `name`, `description`, `model` and a `tools:` line of `mcp__loan__<tool>` names.
2. List it under "The team" in `SKILL.md` and add a step that briefs it.
3. A new loan tool needs a function in `loan_crm.py`, a wrapper in `mcp_server.py` and its name in `TOOLS` in `team/tool_names.py`. Restart the dashboard, which reads `TOOLS` at start, and run `python -m unittest discover tests`.

## Schedules and alerts

`team.schedules` has two entries, both off: the briefing at 07:45 and the sweep at 08:30, Monday to Friday, Brisbane time. Switch one on, or start it now, in the dashboard's Bot team view. Switching on never starts a past time.

- Due within `grace_minutes` (15): it starts.
- Within `catchup_hours` (6): one catch-up run and a "Ran late" alert.
- Older: a "Missed" alert and no run.
- A run the scheduler started that fails or is interrupted is retried once after `retry_delay_seconds` (120), then an alert asks a person to look (`max_attempts` 2). Stopped runs are not retried.
- Any team run that fails or is interrupted raises an alert.

Alerts show in the Bot team view until dismissed, and as a Windows notification when notifications are on.

Run one dashboard per orchestrator home. Only the dashboard that holds `scheduler.lock` runs schedules, retries and failure alerts, and only with `team.scheduler` true. A second dashboard on the same folder can still change schedule settings and race the state file.

## Approvals and escalations

Approve or reject each message, change and dev request in the Bot team view. A rejection reason goes into the deal's notes; one that asks for a call puts the deal on the call list as high priority. Anything approved after a run ended is sent or applied by the next sweep. A dev request is different: the dashboard creates its ticket the moment a person approves it, even after the run ended, and a rejected one just ends there (no ticket, no note on a deal).

The Operations Manager escalates when a draft fails the check twice, a guardrail refuses it twice, a tool fails twice, or `guardrails.json` is not valid. Fix the cause, then resolve it with a note. No bot can resolve one.

## Costs

`team.budget_usd` (US$2.00) is passed as `--max-budget-usd` on every launch, and Continue is refused once the run's recorded cost reaches it. `team.daily_budget_usd` (US$5.00) refuses new team runs and Continue once today's team spend reaches it. It is checked at start, so the last run can go over. In the two v2 test runs on fictional data, as reported by Claude Code, a morning sweep cost US$0.31 and US$0.27, and a daily briefing cost US$0.07 each time.

## Recovery

- Failed run: read the error, then press Continue. `python cco.py team trace <run id>` shows every brief and return, with names, emails and mobiles masked.
- Missed schedule: start it now in the Bot team view.
- Broken `guardrails.json`: the Operations Manager stops queueing and raises one `guardrail` escalation. Fix the file, test it from the repo root with `python -c "from team import loan_crm; print(loan_crm.load_guardrails('team/workspace/rules'))"`, resolve the escalation and run the sweep again. A deleted file falls back to the built-in limits.
- Corrupt `schedule_state.json`: it is kept as `schedule_state.json.corrupt` and an alert says so.
- A dev request approved but with no ticket ("Ticket not created" on its card, in the Hand-off to the dev team box or in the decided list): the Jira settings in Tickets are missing something, or Jira refused the ticket. The approval stands. Fix the cause and press Retry; a ticket that was made but not recorded is found again, never made twice.
- Reset the data: Reset demo data, or `python cco.py team seed`.

## Limits of the demo

- Fictional data. Nothing is emailed or texted: "send" writes a file to the outbox. The one thing that leaves this PC is a dev ticket a person approved, which goes to Jira with fictional deal ids and no client details.
- The compliance check is a bot's judgement; code enforces the guardrails, the contact on file and the approvals.
- The rules are modelled on Australian basics (Spam Act 2003) and are not legal advice.
- One team run at a time.
