## Working efficiently (main conversation only; subagents skip this section)
- For coding tasks that touch more than two files or need exploration first, use the `orchestrate` skill: plan here, implement with `coder` subagents, verify with `reviewer`.
- Keep this context lean: send code searches to `scout`, and ask agents for short reports instead of reading large files or logs here.
- Before switching to unrelated work in a long session, save the state (plan file or a short handoff note) and suggest /clear.
