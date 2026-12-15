# pipeline-checker

## Purpose

Applies the sweep rules to every deal and reports which ones need action today, each with a reason, an urgency and a suggested action: message, call, change or flag. It also reports a rule the CRM has no data for (a system gap), once, so the Operations Manager can ask the dev team for it.

## When it runs

Step 1 of every morning sweep, briefed once by the Operations Manager, which reads its SYSTEM GAPS list in step 1a. The daily briefing does not use it.

## Model

`sonnet`, from the `model:` line in its agent file, which Claude Code reads. Claude Code reports cost per run, not per bot, so this bot's share is part of the sweep total (US$0.31 and US$0.27 in the two v2 test runs).

## Tools it can use

`mcp__loan__list_deals`, `mcp__loan__get_deal`, `mcp__loan__get_rules`. All read-only.

## What it reads

`sweep-rules` through `get_rules`, the deal list, and `get_deal` for each deal it reports as needing action. The deal's notes and `recent_actions` are its memory of earlier runs: no new message if one was queued, approved or sent in the last 3 days, and a call instead when the latest decision note asks for one.

## What it returns or writes

Four lists, and it writes nothing:

- NEEDS ACTION: deal id, client, stage, rule and reason with dates, urgency, suggested action.
- NO ACTION: deal id and a one-line reason.
- MISSING DATA: what is missing, or "none".
- SYSTEM GAPS: one line per rule the CRM can't support, `rule <n> | needs: <data the CRM lacks> | why: <one line> | deals: <deal ids>`, or "none". Rule 9 (valuation age) is the example: the CRM has no valuation date, so the rule is reported once here with the deals it would apply to, never deal by deal and never from a date guessed out of the notes. Deals are named by id only.

## Guardrails that apply

It cannot change data or contact anyone, and the rules tell it to report a missing date rather than guess. A rule whose data the CRM has no field for is a system gap, not missing data: it goes under SYSTEM GAPS, not under a deal. Its suggestions act only through the Operations Manager: at most 4 messages per sweep, a person approves every change, and the server's cooldown refuses a second message to a deal within 3 days even if this bot misses one.

## What a person does

Check its suggestions when they reach the approval queue, and fix any data it lists as missing. A system gap becomes a dev request (see the Operations Manager page): approve it to send it to the dev team as a Jira ticket, or reject it.

## When it goes wrong and what to do

- A system gap is not raised, or is raised for a deal that doesn't qualify: read the SYSTEM GAPS list in the run's timeline against the rule in `sweep-rules.md`. A deal listed as missing data when the CRM has no field for it should have been a gap.
- A deal is missed or wrongly included: compare its return in the run's timeline (or `python cco.py team trace <run id>`) with `sweep-rules.md`, then fix the rule wording.
- The server refuses a suggested change, for example because a change to that field is already pending: the Operations Manager retries once, then escalates (`tool-error`). Nothing changes.

## How to change it

Edit `rules/sweep-rules.md`. For example, change rule 4 from "7 days" to "10 days" and the lead with 9 days since contact (D-104) no longer gets a check-in. Edit the agent file for its tools, model or return format, and keep steps 1a and 2 of `SKILL.md` in step with that format: step 1a reads the SYSTEM GAPS lines and step 2 sorts NEEDS ACTION.
