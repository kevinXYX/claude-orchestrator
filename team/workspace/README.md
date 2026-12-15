# Bot team demo

An Operations Manager bot works a fictional loan pipeline with five specialist bots. A person approves every client message and every CRM change in the dashboard. Only approved messages are "sent", by writing them to a local outbox folder, and only approved changes are applied.

The Operations Manager has two jobs:

- Morning pipeline sweep: pipeline check, follow-up drafts, compliance check, call list and CRM change proposals, then send or apply what a person approved. If a rule needs data the CRM doesn't hold (rule 9, valuation age, needs a valuation date), the pipeline checker reports it under SYSTEM GAPS and the Operations Manager raises one dev request for it.
- Daily briefing: the founder's briefing from the pipeline summary, saved to the dashboard.

Runbooks for each bot and a handover page are in [docs/runbooks](../../docs/runbooks/README.md).

## Where the rules live

| What | File | Used by |
|---|---|---|
| The Operations Manager's steps | `.claude/skills/head-of-staff/SKILL.md` | Operations Manager |
| Each bot's job, tools and model | `.claude/agents/<bot>.md` | that bot |
| When a deal needs action | `rules/sweep-rules.md` | pipeline-checker |
| What a client message may say | `rules/message-rules.md` | followup-writer, compliance-checker |
| How to prepare a call | `rules/call-rules.md` | call-list-writer |
| What the briefing covers | `rules/briefing-rules.md` | briefing-writer |
| Hard message limits | `rules/guardrails.json` | the loan server, on every `queue_message` call |

The bots read the rules through the loan server's `get_rules` tool, which reads the file on every call. To change a rule, edit the file and save it. There's nothing to rebuild or redeploy.

## What each bot can touch

| Bot | Model | Tools |
|---|---|---|
| Operations Manager | `team.head_model` (sonnet) | briefs the bots; every loan tool in `team/tool_names.py` |
| pipeline-checker | sonnet | list_deals, get_deal, get_rules |
| followup-writer | sonnet | get_deal, get_rules |
| compliance-checker | sonnet | get_deal, get_rules |
| call-list-writer | haiku | get_deal, get_rules |
| briefing-writer | haiku | pipeline_summary, list_deals, get_deal, get_rules |

The specialists are read-only. Only the Operations Manager has the write tools: add_note, queue_message, send_message, escalate, propose_change, apply_change, save_briefing, save_call_task and raise_dev_request.

The loan server enforces the hard limits itself, whatever a prompt says:
- It queues a message only to the deal's contact on file, only with a named checker, and only if it passes `guardrails.json`, including one message per deal every 3 days. If that file is not valid JSON, nothing can be queued.
- It sends a message or applies a change only after a person approved it.
- A dev request (`raise_dev_request`) names deals by id only: it refuses client names and contact details, a request that is already open, and a fourth request in one run. The Operations Manager never sends, applies or waits on it. A person approves it in the dashboard, and the dashboard then creates the Jira ticket.
- No tool approves an action or resolves an escalation. A person does both in the dashboard.
- The bots have no shell, file or web access.

Each run has a spend cap (`--max-budget-usd`), and all team runs share a daily cap (`team.daily_budget_usd`).

## A rule change to show

1. Run the sweep and note which deals get messages.
2. In `rules/sweep-rules.md`, change rule 4 from "7 days" to "10 days" and save.
3. Reset the demo data, then run again. The lead with 9 days since contact (D-104) no longer gets a check-in.

Reset the demo data from the dashboard (Bot team > Reset demo data) or with `python cco.py team seed`.
