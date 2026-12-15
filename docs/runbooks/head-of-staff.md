# Operations Manager

## Purpose

Runs each bot team run. It briefs the specialist bots and checks what they return. It is the only one that writes: it queues, sends, proposes and applies changes, raises dev requests, saves call tasks and the briefing, and escalates. It never writes message text, talking points or the briefing itself.

## When it runs

On every team run, manual or scheduled. The task picks the job: "Run the morning pipeline sweep." or "Run the daily briefing."

## Model

`team.head_model` in `config.json`, default `sonnet`, which the dashboard passes to Claude Code as `--model`. In the two v2 test runs on fictional data, as reported by Claude Code, a morning sweep cost US$0.31 and US$0.27, and a daily briefing cost US$0.07 each time.

## Tools it can use

`mcp__loan__` plus each name in `team/tool_names.py`: `list_deals`, `get_deal`, `add_note`, `queue_message`, `wait_for_decision`, `send_message`, `list_actions`, `get_rules`, `escalate`, `propose_change`, `apply_change`, `pipeline_summary`, `save_briefing`, `save_call_task`, `raise_dev_request` (15 tools). Only the Operations Manager has `raise_dev_request`. Also `Agent`, `Task` and `Skill`. No shell, file or web tools.

## What it reads

`SKILL.md`, the bots' returns (the pipeline checker's SYSTEM GAPS list is what it raises dev requests from, in step 1a), actions from all runs (`list_actions`, which also holds each person's reason), and the decisions as they arrive (`wait_for_decision`).

## What it returns or writes

Queued messages, proposed changes, dev requests, outbox files, applied changes, call tasks, notes on rejected deals, escalations and the briefing. It ends with a short report of what was done and what is left for a person.

## Guardrails that apply

A dev request is raised once per system gap, with deals named by id only: `raise_dev_request` refuses a title under 8 or over 120 characters, text that holds a client name, an e-mail address or a phone number, a title that is already open (pending, approved or sent), and a fourth request in one run. It is not a message or a change: the server refuses to send or apply it, and the Operations Manager never waits on it or lists it in the carry-over (step 0). The loan server queues a message only to the contact on file, with a named checker, inside `guardrails.json` and the 3-day cooldown. It sends or applies only what a person approved, changes only `stage`, `settlement_date` or `docs_outstanding`, and refuses a change if the field moved since the proposal. No bot tool approves an action or resolves an escalation. The skill allows at most 4 messages per sweep.

## What a person does

Approve or reject each message, change and dev request in the Bot team view, with a reason when rejecting. Approving a dev request makes the dashboard create a Jira ticket in the Tickets project; the Operations Manager does nothing further with it. With Tickets on, the dev team's Architect / Team Lead (`planner`), Mid Developers (`coder`) and Code Reviewers (`reviewer`) pick the ticket up; merging stays with the CTO / Head of Engineering (the person). If the ticket isn't created (Jira isn't set up, or Jira refused it), the card says why: fix the cause and press Retry. Resolve escalations with a note.

## When it goes wrong and what to do

- A tool fails twice: it escalates (`tool-error`) and carries on.
- `queue_message` says "guardrails.json is not valid": it stops queueing, raises one `guardrail` escalation for the whole run and leaves the drafts out. Fix the file, resolve the escalation and run the sweep again.
- `raise_dev_request` says a request with that title is already open, or the run has 3: it does not retry or escalate, and names it in its final report. If it refuses the text (a name or number it took for contact details), it rewrites the request once without it; a second refusal is a `tool-error` escalation.
- Nobody decides after 20 waits of up to 45 seconds: items stay pending, and the next sweep handles what was approved since.
- The run fails or hits its budget: see Recovery in the handover page.

## How to change it

Edit `SKILL.md`. Set the model with `team.head_model` and the budget with `team.budget_usd`.
