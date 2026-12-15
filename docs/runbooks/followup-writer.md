# followup-writer

## Purpose

Drafts short client follow-up messages for the deals in its brief. It returns drafts only; it cannot queue or send anything.

## When it runs

Step 3 of the morning sweep, once with all the message items (at most 4), in the same turn as call-list-writer. It reworks a draft once after a FIX from compliance-checker, and once after a guardrail refusal from the server.

## Model

`sonnet`, from the `model:` line in its agent file, which Claude Code reads. Claude Code reports cost per run, not per bot, so this bot's share is part of the sweep total (US$0.31 and US$0.27 in the two v2 test runs).

## Tools it can use

`mcp__loan__get_deal`, `mcp__loan__get_rules`.

## What it reads

`message-rules` and `guardrails` through `get_rules`, and `get_deal` for each deal: the client's name, contact details, notes and `recent_actions`, so it does not repeat a message a person rejected.

## What it returns or writes

One block per deal: `DRAFT <deal id>`, then channel (email unless the brief asks for SMS), purpose (`service` or `marketing`), recipient, subject (email only) and body. It writes nothing.

## Guardrails that apply

The message rules, among them: 120 words per email or 300 characters per SMS, a real date instead of "ASAP", no promises of approval, rate or settlement date, no pressure wording, never ask for documents or ID numbers by email or SMS, no account, tax, ID or phone numbers, and the "Demo Broker" sign-off.

When the Operations Manager queues a draft, the loan server checks `guardrails.json` in code: banned phrases, length, sign-off, ID-like numbers, the opt-out text on marketing, and one message per deal every 3 days.

## What a person does

Read each draft in the approval queue, then approve it or reject it with a reason. A reason that asks for a call puts the deal on the call list.

## When it goes wrong and what to do

- A draft fails the check twice: it is not queued, and the Operations Manager escalates (`failed-check`). Read the findings, decide whether the draft or the rule is wrong, and resolve it with a note.
- The server refuses a reworked draft again: an escalation of kind `guardrail`.
- A cooldown refusal is expected and is only reported.

## How to change it

Edit `rules/message-rules.md` or `rules/guardrails.json`, and keep them in agreement: the email limit is in rule 2 and in `email_max_words`. Edit the agent file for its model or draft format.
