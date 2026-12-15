# compliance-checker

## Purpose

Checks each client message draft against the message rules and the guardrails, and returns PASS or FIX with reasons. It never rewrites a draft.

## When it runs

Step 5 of the morning sweep, once with all the drafts exactly as followup-writer returned them. It checks again after each rework.

## Model

`sonnet`, from the `model:` line in its agent file, which Claude Code reads. Claude Code reports cost per run, not per bot, so this bot's share is part of the sweep total (US$0.31 and US$0.27 in the two v2 test runs).

## Tools it can use

`mcp__loan__get_deal`, `mcp__loan__get_rules`.

## What it reads

`message-rules` and `guardrails` through `get_rules`. For each draft it calls `get_deal` to confirm that the recipient is the contact on file for that channel and that the draft does not repeat a message a person rejected. It counts words and characters itself.

## What it returns or writes

One line per draft, and it writes nothing:

`<deal id> | PASS | <reason>` or `<deal id> | FIX | rule <n>: <quoted words>; guardrail <name>: ...`

The Operations Manager queues a PASS draft with `checked_by` "compliance-checker" and the reason as `check_note`, which the approval card shows.

## Guardrails that apply

Its PASS is a bot's judgement. Code backs it up: `queue_message` refuses a draft with no `checked_by`, and checks `guardrails.json`, the cooldown and the contact on file whatever the checker said. For the rules that need judgement, code catches only the banned phrases. Promises in other words, pressure wording and advice depend on this bot and on the person who approves.

## What a person does

Read the check note on each approval card before approving. Reject anything the checker should have caught.

## When it goes wrong and what to do

- It passes a draft the server then refuses: the draft goes back for one rework, and if the server refuses it again the Operations Manager escalates (`guardrail`). Check that the message rules state that guardrail clearly.
- A draft fails twice: an escalation of kind `failed-check`.
- It returns FIX on drafts that look fine: read its findings in the run's timeline and fix the rule wording.

## How to change it

Edit `rules/message-rules.md` and `rules/guardrails.json`; both apply on its next `get_rules` call. Edit the agent file for its model or return format, and keep steps 5 to 7 of `SKILL.md` in step with that format.
