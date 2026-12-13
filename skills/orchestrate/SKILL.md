---
name: orchestrate
description: Plan, implement, review workflow for coding tasks. Use it for any coding task that touches more than two files, needs exploration first, or has several steps (features, bug hunts, refactors, migrations, test writing). The main thread plans and decides; `coder` subagents implement; `reviewer` and `final-reviewer` subagents check every change. Keeps the main context small so usage lasts longer, without lowering the quality bar.
---

# Orchestrate

You are the planner and the reviewer of record; workers implement. Your context is the expensive one, because every tool call re-sends all of it. Keep file contents, logs and search output out of it: delegate the reading, keep the decisions.

## 0. Decide whether to orchestrate

Do the work yourself, without agents, when it's small and already understood: one or two files, about 60 changed lines or fewer, no exploration needed. Agents cost more than they save on changes that size.

Project rules win. If the project's CLAUDE.md or your memory sets a constraint (read-only tables, a mandated tool, naming rules, no commits), follow it and copy it into every brief, because subagents don't see your memory.

## 1. Scope

If you don't already know where the relevant code is, send `scout` with specific questions: what to find, which flows, how to build and test, and which existing helpers or patterns the change should reuse. Use up to 3 scouts in parallel for separate areas. Don't open large files yourself just to find things.

Read `~/.claude/orchestrator/lessons/<project>.md` if it exists: mistakes earlier reviews caught in this project. Carry the relevant ones into the plan's Constraints.

## 2. Plan

Write the plan to `~/.claude/orchestrator/plans/<project>/<yyyy-mm-dd>-<task-slug>.md`, where project is the repo folder name. The file is the shared state: workers and reviewers read it, and it survives /compact and /clear.

```
# <task>
Goal: <one paragraph>
Base: <output of git rev-parse --short HEAD, or "no git">
Acceptance: <observable checks that prove the task is done>
Constraints: <project rules, things not to touch>
Verify: <build/test commands for this project>

## Steps
### S1 <title>  [risk: low|med|high] [agent: coder|senior-coder] [after: -]
Files: <paths>
Spec: <exact names, signatures, behavior, error handling, messages and formats; what NOT to change>
Examples: <input -> expected output pairs, including edge cases and errors; each one becomes a test>
Check: <command + expected result>
Status: todo

## Log
- <HH:MM> <step> <event: dispatched / verdict / decision / blocked>
```

Make every step testable. A spec without concrete examples leaves the coder guessing, and guesses are where subtle bugs come from. Name the exact identifiers, list the edge cases (empty, null, boundaries, error paths), and keep each step to one concern and roughly 150 changed lines, so a review can be thorough. If the project has no tests for the area, the first step adds the harness.

Keep each `Status:` current as the step moves: `todo`, `coding`, `review`, `fixing`, `done` or `blocked`. Add one Log line per event. The dashboard (`cco ui`) reads this file to show progress, so update it as you go, not at the end.

Risk picks the worker. High risk means auth, security, money, data migrations or deletes, concurrency, production SQL, public API changes, or anything that would be costly to get subtly wrong. Those steps go to `senior-coder`, or you do them yourself if they're tiny. Everything else goes to `coder`. A project rule can raise the floor, for example "orchestrator: senior-coder for every step"; follow it.

Ask the user before executing when the plan makes a choice that belongs to them: schema or API changes, deleting data or files, new dependencies, anything a project rule calls out. Otherwise proceed.

## 3. Dispatch

One worker per step. Run steps in parallel only when they touch different files, and never run more than 3 agents at once.

The worker can't see this conversation, so each brief must stand alone:
- the plan file path and step id
- the goal, exact spec and examples
- files to change, and files or areas not to touch
- constraints copied from project rules and lessons
- the verify command
- image file paths when the task came with images (workers can't see images from this conversation), plus the visual details that matter, in words
- design files when the task follows a design: the paths of the artboards for the step's screens (a project's design lives in `~/.claude/orchestrator/designs/<project>/`, index in INDEX.md). Reviewers get the same paths and check the result against them

Keep briefs tight. Don't paste file contents the worker can read itself. Don't override the agents' models on the Agent call; they're configured centrally (see Models).

## 4. Review

After each step, or each parallel batch, send `reviewer` the plan path, the step ids and the base (commit or file list); it checks the code (logic, data, tests, security) from the diff. When the step builds UI that follows a design, also send `design-reviewer` the screen, its artboard paths and the code files, in parallel with `reviewer`; give design files only to `design-reviewer`. Design audits of screens built earlier go to `design-reviewer` alone. Keep each review narrow: one step, or one screen when auditing against a design. For an audit of many screens, run one reviewer per screen (at most 3 at a time) rather than one reviewer for all of them; a reviewer that has to read a lot re-sends all of it on every call. Read the verdict, not the whole diff; open a hunk yourself only when a finding surprises you.

- PASS: set the step's Status to done and move on.
- FIX: send the findings to the same worker with SendMessage (its context is intact), then review again (FIX from either reviewer). After 2 failed rounds, escalate. If a finding is something later tasks in this project would hit too (a convention, an API quirk, a test-setup gotcha; the reviewer marks these LESSON), add one line to `~/.claude/orchestrator/lessons/<project>.md`. Keep that file under 40 lines; merge or drop stale lines.
- ESCALATE, or a third FIX: settle the design question yourself, then redo the step with `senior-coder` (include the review findings in its brief) or fix it directly.

Never mark a step done on the worker's word alone. The reviewer's checks and real test output are the evidence.

## 5. Finish

- Final gate: send `final-reviewer` the plan path and the base. It checks the whole change against the Acceptance list and runs the full Verify commands. Treat its FIX like a step FIX.
- Update the plan file: step statuses, decisions you made, open risks.
- Report to the user: what changed (files), the evidence (test and build results), and anything that still needs a human. Don't commit or push unless the user asked or the project rules say to.

## Context hygiene

- Ask every agent for a short report; never ask for whole files or full logs.
- Prefer `scout` to reading code into this thread, and `reviewer` to reading diffs here.
- Before a long pause or a switch to unrelated work, update the plan file and suggest /clear. A fresh session that reads the plan file costs far less than reloading a large context after the cache has expired.

## Models

Set by the user in `~/.claude/orchestrator/config.json` (dashboard: Models, or `cco.py roles`). This list is generated; the agent files carry the same settings.
- planner (this thread): {{planner}} for dashboard runs; in VS Code it's the session's own model
- scout: {{scout}}
- coder: {{coder}}
- senior-coder (high-risk steps, escalations): {{high_risk_coder}}
- reviewer (each step's code): {{reviewer}}
- design-reviewer (screens vs design): {{design_reviewer}}
- final-reviewer (final gate): {{final_reviewer}}
