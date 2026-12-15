# call-list-writer

## Purpose

Turns the sweep's call items into a call list for the call team: a priority, a reason and short talking points per deal. It never calls or contacts anyone.

## When it runs

Step 3 of the morning sweep, once with all the call items, in the same turn as followup-writer.

## Model

`haiku`, from the `model:` line in its agent file, which Claude Code reads. Claude Code reports cost per run, not per bot, so this bot's share is part of the sweep total (US$0.31 and US$0.27 in the two v2 test runs).

## Tools it can use

`mcp__loan__get_deal`, `mcp__loan__get_rules`.

## What it reads

`call-rules` through `get_rules`, and `get_deal` for each deal: stage, dates, notes and `recent_actions`.

## What it returns or writes

One line per deal, and it writes nothing:

`CALL <deal id> | priority <high|normal> | reason: <one line> | talking points: <1>; <2>; <3>`

The Operations Manager saves each line with `save_call_task`.

When a person rejects a message with a reason that asks for a call, the Operations Manager saves a high-priority call task itself, without this bot.

## Guardrails that apply

The call rules: one call per deal; high priority when an approval expires within 3 days or a person asked for the call; a reason with the date that matters; at most 3 talking points; no promises the lender has not confirmed; no account, tax or ID numbers.

In code, `save_call_task` refuses an unknown deal, a priority other than `high` or `normal`, an empty reason, text over 2,000 characters and a second open task for the same deal. `guardrails.json` does not apply to call tasks, so the call rules are checked by this bot alone.

## What a person does

Work the call list in the dashboard's Bot team view and mark each call done when it is finished (`POST /api/team/calls/done`). The task is stamped with `team.approver_name`.

## When it goes wrong and what to do

- "already has an open call task": the deal is already on the list. Mark the old task done if the call happened.
- Weak or wrong talking points: check them against `call-rules.md`, fix the rule wording, or move the bot to `sonnet`.

## How to change it

Edit `rules/call-rules.md`. Edit the agent file for its model or line format, and keep step 8 of `SKILL.md` in step with that format.
