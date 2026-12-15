# briefing-writer

## Purpose

Writes the founder's daily briefing from the pipeline summary. The briefing goes to the dashboard, not to clients.

## When it runs

Only in the daily briefing job: the "Founder's daily briefing" schedule (07:45 Monday to Friday, Brisbane time, off by default) or a briefing run started by hand.

## Model

`haiku`, from the `model:` line in its agent file, which Claude Code reads. A daily briefing run cost US$0.07 in each of the two v2 test runs, as reported by Claude Code. That figure is the whole run, Operations Manager included.

## Tools it can use

`mcp__loan__pipeline_summary`, `mcp__loan__list_deals`, `mcp__loan__get_deal`, `mcp__loan__get_rules`.

## What it reads

`briefing-rules` through `get_rules`, then `pipeline_summary` once: deal counts and loan totals by stage, settlements and approval expiries in the next 7 days, activity in the last 24 hours, open escalations and open call tasks. It uses `list_deals` or `get_deal` only to name a deal's client.

## What it returns or writes

`TITLE:` and `BODY:`, and it writes nothing. The Operations Manager saves them unchanged with `save_briefing`, which adds a row to the database and writes `briefings/<YYYY-MM-DD>-<id>.md` next to it. The latest briefing shows in the dashboard's Bot team view.

## Guardrails that apply

The briefing rules: every number from the summary, 200 words or fewer, a fixed order of sections, "none" for an empty one, deals named by id and client, no email addresses, mobiles or loan account details, and a title such as "Daily briefing Mon 14 Dec 2026".

In code, `save_briefing` refuses an empty title or body, a title over 120 characters and a body over 6,000. The word limit and the no-contact-details rule are checked by this bot alone.

## What a person does

Read the briefing and act on its "Needs a person" section: open escalations and call tasks.

## When it goes wrong and what to do

- A number looks wrong: rule 1 says every number comes from `pipeline_summary`, so compare the briefing with `loan_crm.pipeline_summary` run on the same database. Activity counts cover the 24 hours before the call.
- The save is refused: the Operations Manager retries once, then escalates (`tool-error`). Start a new briefing run once the cause is fixed.
- The run is refused at start: the daily cap or another running team run. See the handover page.

## How to change it

Edit `rules/briefing-rules.md` for content and order. Edit the agent file for its model. Change the schedule time in `team.schedules` in `config.json`.
