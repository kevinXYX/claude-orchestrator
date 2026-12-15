# Bot team demo workspace

This folder is the workspace for the orchestrator's bot team mode. Every client, deal and address here is fictional demo data.

- The Operations Manager follows `.claude/skills/head-of-staff/SKILL.md`.
- The specialist bots are defined in `.claude/agents/` (one file per bot: its job, its tools, its model).
- The business rules are in `rules/`, which the bots read through the loan connector's get_rules tool on every run.

Nothing here sends real email or SMS. An approved message is written to a text file in the local outbox folder.
