# Bot team demo

A Head of Staff bot runs a morning sweep of a fictional loan pipeline and hands the work to three specialist bots. A person approves each outgoing message in the dashboard. Only approved messages are "sent", by writing them to a local outbox folder.

## Where the rules live

| What | File | Read when |
|---|---|---|
| The Head of Staff's steps | `.claude/skills/head-of-staff/SKILL.md` | start of each run |
| Each bot's job, tools and model | `.claude/agents/<bot>.md` | each time the bot is briefed |
| When a deal needs action | `rules/sweep-rules.md` | each sweep (get_rules) |
| What a client message may say | `rules/message-rules.md` | each draft and each check (get_rules) |

To change a rule, edit the file and save it. The next run uses the new version. There's nothing to rebuild or redeploy.

## What each bot can touch

| Bot | Tools |
|---|---|
| Head of Staff | brief bots; queue_message, wait_for_decision, send_message, add_note, list_actions |
| pipeline-checker | list_deals, get_deal, get_rules (read-only) |
| followup-writer | get_deal, get_rules (read-only) |
| compliance-checker | get_deal, get_rules (read-only) |

The loan server enforces the hard limits itself, whatever a prompt says:
- It queues a message only to the deal's contact on file, and only after a compliance check.
- It sends a message only after a person approved it.
- The bots have no shell, file-write or web access.

Each run also has a spend cap (`--max-budget-usd`).

## A rule change to show

1. Run the sweep and note which deals get messages.
2. In `rules/sweep-rules.md`, change rule 4 from "7 days" to "10 days" and save.
3. Run again. The lead with 9 days since contact (D-104) no longer gets a check-in.

Reset the demo data from the dashboard (Bot team > Reset demo data) or with `python cco.py team seed`.
