# Head of Staff

## Purpose

Runs each bot team run. It briefs the specialist bots and checks what they return. It is the only one that writes: it queues, sends, proposes and applies changes, saves call tasks and the briefing, and escalates. It never writes message text, talking points or the briefing itself.

## When it runs

On every team run, manual or scheduled. The task picks the job: "Run the morning pipeline sweep." or "Run the daily briefing."

## Model

`team.head_model` in `config.json`, default `sonnet`, which the dashboard passes to Claude Code as `--model`. In the two v2 test runs on fictional data, as reported by Claude Code, a morning sweep cost US$0.31 and US$0.27, and a daily briefing cost US$0.07 each time.

## Tools it can use

`mcp__loan__` plus each name in `team/tool_names.py`: `list_deals`, `get_deal`, `add_note`, `queue_message`, `wait_for_decision`, `send_message`, `list_actions`, `get_rules`, `escalate`, `propose_change`, `apply_change`, `pipeline_summary`, `save_briefing`, `save_call_task`. Also `Agent`, `Task` and `Skill`. No shell, file or web tools.

## What it reads

`SKILL.md`, the bots' returns, actions from all runs (`list_actions`, which also holds each person's reason), and the decisions as they arrive (`wait_for_decision`).

## What it returns or writes

Queued messages, proposed changes, outbox files, applied changes, call tasks, notes on rejected deals, escalations and the briefing. It ends with a short report of what was done and what is left for a person.

## Guardrails that apply

The loan server queues a message only to the contact on file, with a named checker, inside `guardrails.json` and the 3-day cooldown. It sends or applies only what a person approved, changes only `stage`, `settlement_date` or `docs_outstanding`, and refuses a change if the field moved since the proposal. No bot tool approves an action or resolves an escalation. The skill allows at most 4 messages per sweep.

## What a person does

Approve or reject each message and change in the Bot team view, with a reason when rejecting. Resolve escalations with a note.

## When it goes wrong and what to do

- A tool fails twice: it escalates (`tool-error`) and carries on.
- `queue_message` says "guardrails.json is not valid": it stops queueing, raises one `guardrail` escalation for the whole run and leaves the drafts out. Fix the file, resolve the escalation and run the sweep again.
- Nobody decides after 20 waits of up to 45 seconds: items stay pending, and the next sweep handles what was approved since.
- The run fails or hits its budget: see Recovery in the handover page.

## How to change it

Edit `SKILL.md`. Set the model with `team.head_model` and the budget with `team.budget_usd`.
