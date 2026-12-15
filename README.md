# Claude Orchestrator

Makes a Claude Max plan last longer without lowering the quality bar. A planner (Opus by default) plans and decides, coders (Sonnet by default) write the code, reviewers (Opus by default) check every step, and the expensive main conversation stays small. Every role's model is yours to change.

## Why it's built this way

Measured from local Claude Code logs, Sept 5 to Oct 5 2026, at API list prices (Anthropic doesn't publish how plan limits are weighted, so this is a proxy):

- 80% of usage was the main Opus conversation. Its median request carried 404k tokens of context, and every tool call re-sends all of it.
- Five sessions that stayed open for weeks accounted for 83% of usage.
- 15% went to reloading big contexts after more than an hour idle (423 times, 557k tokens each on average).
- Subagents were 20%. Moving all of them to Sonnet would only have saved about 7%.

So the tool keeps the main context small (workers read and edit in their own fresh contexts), caps how large a session gets (the 400k cap alone removes at least 23% of last month's usage), and stops accidental reloads of idle sessions. The cheaper coding model is part of it, not the core, which is why you can move coders back to Opus and keep most of the savings.

## Install

```
python cco.py install            # --dry-run first if you want to see the changes
```

| Piece | Where | What it does |
|---|---|---|
| `scout` agent | `~/.claude/agents/scout.md` | Read-only. Finds code and returns file:line maps instead of file contents. |
| `coder` agent | `~/.claude/agents/coder.md` | Implements one planned low/medium-risk step, runs its check, reports briefly. Can't commit or weaken tests. |
| `senior-coder` agent | `~/.claude/agents/senior-coder.md` | Same contract, for high-risk steps (auth, money, migrations, production SQL, concurrency, public APIs) and escalations. |
| `reviewer` agent | `~/.claude/agents/reviewer.md` | Read-only. Reviews each step against its spec and runs its checks. |
| `final-reviewer` agent | `~/.claude/agents/final-reviewer.md` | Read-only. Final gate over the whole change against the plan's Acceptance list. |
| `orchestrate` skill | `~/.claude/skills/orchestrate/` | The plan, dispatch, review, finish loop. Claude uses it on its own for multi-file coding work; you can also type `/orchestrate <task>`. |
| CLAUDE.md block | `~/.claude/CLAUDE.md` | Four lines telling the main conversation to orchestrate and keep its context lean. |
| Cost guard hook | `~/.claude/orchestrator/hooks/` | Holds a message that would reload a large session whose cache expired (see below). |
| Pause gate hook | `~/.claude/orchestrator/hooks/` | While a session is paused from the dashboard, blocks new agent launches so it stops after the current step. |
| `autoCompactWindow` | `~/.claude/settings.json` | 400000. Sessions compact at 400k instead of about 967k. |
| `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS` | `~/.claude/settings.json` env | 3 (from `max_concurrent_agents`). Claude Code refuses agent launches beyond it. |
| `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS` | `~/.claude/settings.json` env | 3 hours. Headless runs otherwise end 600 s after the planner's turn ends and kill agents still working. |

Your previous settings.json is backed up to `~/.claude/orchestrator/backups/<time>/` on every install. Open a new Claude Code session afterwards so the new agents are picked up.

## Choosing models per role

| Role | Default | Agent |
|---|---|---|
| Planner (main thread) | opus, xhigh | the session itself |
| Scout | sonnet, medium | `scout` |
| Coder | sonnet, xhigh | `coder` |
| Senior coder | opus, xhigh | `senior-coder` |
| Step reviewer | opus, xhigh | `reviewer` |
| Final reviewer | opus, xhigh | `final-reviewer` |

Change them any of these ways; Claude Code picks up agent changes within seconds:

- Dashboard: **Models** button (top right). It also sets the VS Code default model.
- Command line:
  ```
  python cco.py roles                         # show
  python cco.py roles coder opus high         # role, model, optional effort
  python cco.py roles scout haiku
  python cco.py roles vscode sonnet[1m]       # the planner in your VS Code sessions (same as /model)
  ```
- For one dashboard run: pick the planner model and effort in **New task**.
- For one project: add a line to that project's CLAUDE.md, such as `orchestrator: senior-coder for every step`. The skill treats project rules as overriding.

Models: `opus`, `sonnet`, `haiku`, `fable`, `inherit` (same as the main thread), or a full model id. Efforts: `low`, `medium`, `high`, `xhigh`, `max` (Haiku ignores effort). In VS Code sessions the planner is whatever model the session runs (`/model`); the Planner row applies to dashboard runs.

## Daily use

1. **In VS Code, as usual.** Give Claude the task. For multi-file coding work it writes a plan to `~/.claude/orchestrator/plans/<project>/`, sends coders to implement the steps, has the reviewer check each step and the final reviewer check the whole change, and reports back with test evidence.
2. **Dashboard:** double-click **Claude Orchestrator** on the desktop (or `Claude Orchestrator.cmd` in this folder, or `python cco.py ui`). It opens http://127.0.0.1:8765 in your browser. The page only works while the small dashboard window is open; it can stay minimized. Launching it again while it's running just reopens the page. `python cco.py autostart on` starts it minimized every time you sign in to Windows (`autostart off` undoes it; `uninstall` removes it too). A run that was working when the PC shut down shows as interrupted; click **Continue** to resume it from its plan file.
   - The left column lists every project you've used Claude Code in, plus every git repo under `~/source/repos` (change with `project_roots` in config.json). Sessions started in another folder (say your home folder) that worked in a repo also show up under that repo, marked "from <folder>".
   - **Board**, at the top of the project page: pick a task and see its steps as a kanban (To do, Coding, Review, Fixing, Done, Blocked). A card shows which agent has the step and its latest verdict. Click it to see every decision on that step (coder DONE/PARTIAL/BLOCKED, reviewer PASS/FIX/ESCALATE with the reason, planner notes), read from the plan's Log.
   - **Tasks** shows each plan with live step status (todo, coding, review, fixing, done, blocked) and its log.
   - **Sessions** shows context size, whether the cache is warm or cold, and running agents. Click a row to open the **Live view**.
   - **New task** starts a headless run in that project: plan first, you read the plan and approve (optionally with notes), then it executes. Paste (Ctrl+V), drop or pick up to 10 images (mockups, bug screenshots); they're saved with the run, and the planner passes their paths to every agent that needs them. You can pause, stop, continue and send follow-ups (with images) afterwards. It uses this PC's Claude Code sign-in, so it counts against your plan; there is nothing extra to connect.
   - **Live view** (any session, or **Live view** in a run), refreshed every 1.5 seconds. Left: one lane per agent with a tick for every action over time (edits, reads, commands, agent launches, reports, failures) and what it's doing now; click a lane for that agent's modification history. Right, in tabs: **Changes** streams every file edit as a diff the moment it happens, newest on top (if you've scrolled down to read, it holds still and shows "N new changes above"); **All activity**; **Working tree** (the project's current `git diff`); **Tokens & cost** per agent with the price per million tokens.
   - **Pause after current step** (Live view or run panel): the step that's running finishes, then no new agent starts; the planner records where it stopped in the plan file. **Continue** resumes a dashboard run from the plan file, checking for half-finished changes first. For a VS Code session, Continue lifts the pause, then you type "continue" in VS Code. **Stop now** ends a run immediately; Continue works after that too.
   - **Add to queue** (in New task) lines tasks up instead of starting them. The project page shows the **Queue** with why each task is waiting; reorder with the arrows or remove one. A queued task starts when its project has no run that is running, paused, waiting for approval or interrupted, fewer than "Queued tasks running at once" runs are going (Models > Settings, default 1), and plan usage is under the wrap-up threshold. **Mark stopped** clears a paused, interrupted or awaiting run that is holding up the queue.
   - **Git branch per run** (on by default, a checkbox in New task): the run switches the project to a new `cco/<task>-<id>` branch and the planner commits each step after it passes review, with only that step's files (files you had changed before the run are left alone). Nothing is pushed or merged; the run panel lists the branch and its commits, and you merge when you're happy. Runs in a repo with no commits, a merge in progress, or another active run in the same project skip branching and say why. A queued task that starts after another run in the same project branches from where that run left the project, so its commits build on the earlier ones.
   - **Notifications** (Models > Settings): a Windows notification when a run needs your approval, pauses for the usage limit, finishes, fails or is cut off, and when a queued task starts or can't start. Click it to open the run.
   - **Quality, last 7 days** on the project page: the reviewers' PASS/FIX/ESCALATE verdicts and the coders' DONE/PARTIAL/BLOCKED reports. If the reviewer sends back 40% or more of the steps while the coder role isn't Opus, it suggests trying Opus for coders.
3. **Weekly:** `python cco.py report` compares the last 7 days with the 7 before: totals, main-thread context, reloads after idle, limit hits, usage by agent and model, and quality signals.

## Bot team mode (demo)

A demo that shows a small team of bots working a fictional loan pipeline, with a person approving every client message and every CRM change. All the data is made up: invented names, `@example.com` addresses and fake `0400 000 1xx` mobiles.

**What it shows**
- A Head of Staff bot runs two jobs and hands the work to five specialist bots. The morning sweep uses `pipeline-checker`, `followup-writer`, `compliance-checker` and `call-list-writer`. The daily briefing uses `briefing-writer`.
- Drafts that pass the compliance check go into an approval queue, and so do proposed CRM changes (stage, settlement date or documents outstanding). You approve or reject each one in the dashboard.
- The sweep builds a call list for the call team, and the briefing gives the founder a short summary of the pipeline. Both show in the dashboard.
- When something needs a person (a draft that fails the check twice, a guardrail refusal, a tool that fails twice), the Head of Staff raises an escalation. Only a person can resolve it.
- The timeline lists every handoff, return, queued message, decision and send, with the time since the run started.
- The page is split into tabs: **Team**, **Waiting for you**, **Deal board**, **Briefing**, **Schedules**, **Timeline** and **Rules**. A strip above the tabs shows the run's status, its cost against the run cap and today's team spend against the daily cap.
- The **Team** tab shows each bot as a card in the order the work flows, with its model, its tools, its status in the run and a one-line summary. Click a card to see that bot's decisions, its prompt file and the rule files it reads.
- The **Rules** tab starts with a table of where each bot's rules live. Edit a rule file and save; the next run reads it, with nothing to redeploy. The hard limits in `rules/guardrails.json` are checked by the server in code.
- The **Deal board** shows the latest morning sweep and puts each deal in a column by where that sweep left it (Needs action, Drafted, Checked, Waiting for you, Sent, Call list, Escalated, No action) and lists every bot's decision on it: the pipeline checker's rule, the follow-up writer's draft, the compliance checker's PASS or FIX, the Head of Staff's queue or escalation, your approval and the send.
- The cost of the run is shown against a budget cap.

**How to run it**
1. Open the dashboard and go to **Bot team**. Click **Run morning sweep**. It starts a headless run in `team/workspace` and creates the demo data first if there is none. The daily briefing runs from its schedule or from the same view.
2. Approve or reject each queued message and change. The Head of Staff waits for you, then sends or applies only what you approved.
3. **Reset demo data** in the same view, or `python cco.py team seed`, puts back the 8 fictional deals and clears the queue, the outbox, escalations, call tasks and briefings. `seed` refuses while a team run is working. `python cco.py team status` shows how many queued actions (messages and CRM changes) are pending, approved and rejected, how many messages were sent and how many changes were applied.

**Schedules, alerts and the daily cap.** The `team` block of config.json has two schedules, both off by default: the founder's briefing at 07:45 and the morning sweep at 08:30, Monday to Friday, Brisbane time. Switch them on in the Bot team view. While the dashboard runs, a due job starts within `grace_minutes`. A late one gets one catch-up run within `catchup_hours`, and anything older raises a "missed" alert. A run the scheduler started that fails or is interrupted is retried once after `retry_delay_seconds`, then raises an alert. Any team run that fails or is interrupted raises an alert. `daily_budget_usd` refuses new team runs once the day's team spend reaches it. Run one dashboard per orchestrator home: only the dashboard that holds `scheduler.lock` runs the schedules.

**Where the rules live.** Change these files and save. There is nothing to rebuild or redeploy.
- `team/workspace/.claude/skills/head-of-staff/SKILL.md`: the Head of Staff's steps for both jobs.
- `team/workspace/.claude/agents/*.md`: each bot's job, tools and model.
- `team/workspace/rules/sweep-rules.md`, `message-rules.md`, `call-rules.md` and `briefing-rules.md`: when a deal needs action, what a client message may say, how to prepare a call and what the briefing covers. The bots read these through the loan server, which reads the file on every call.
- `team/workspace/rules/guardrails.json`: the hard message limits below.

**Approval is enforced by the loan server, not by prompts.** The server (`team/mcp_server.py`, backed by `team/loan_crm.py`) refuses to queue a message to anyone but the deal's contact on file, refuses to send a message or apply a change a person has not approved, and refuses a change if the field moved since it was proposed. No bot has a tool that approves an action or resolves an escalation. The compliance check works differently: the Head of Staff skill runs it before queueing, and the server only requires the draft to name the checker that passed it (`checked_by`). The skill enforces that check, not the code.

**Code guardrails.** `queue_message` reads `team/workspace/rules/guardrails.json` on every call and refuses a message that breaks a limit, naming each one: a banned phrase (such as "guaranteed"), an SMS over 300 characters, an email over 120 words, a missing "Demo Broker" sign-off, a number that looks like an account, tax, ID or phone number, a marketing message without its opt-out text, or a second message to the same deal within 3 days. If the file is not valid JSON, nothing can be queued until it is fixed. The limits are modelled on Australian basics (Spam Act 2003) and are not legal advice.

**Least privilege.** The Head of Staff can only use the loan tools and dispatch the bots. The bots get less:

| Bot | Model | Tools |
|---|---|---|
| `pipeline-checker` | sonnet | `list_deals`, `get_deal`, `get_rules` |
| `followup-writer` | sonnet | `get_deal`, `get_rules` |
| `compliance-checker` | sonnet | `get_deal`, `get_rules` |
| `call-list-writer` | haiku | `get_deal`, `get_rules` |
| `briefing-writer` | haiku | `pipeline_summary`, `list_deals`, `get_deal`, `get_rules` |

No bot has a shell, file read or write access, or web access. The run itself starts with `--strict-mcp-config`, `--no-chrome` and `--tools Task,Skill`, and a deny list for `Bash`, `PowerShell`, `Write`, `Edit`, `Read`, `Glob`, `Grep`, `WebFetch` and `WebSearch`.

**Budget caps.** Each run starts with `--max-budget-usd`. The default is US$2.00. Claude Code stops the run when it reaches the cap. All team runs together are also capped per day by `daily_budget_usd` (default US$5.00).

**Outbox and data.** Nothing leaves this PC. "Send" writes a text file to the `outbox` folder next to the demo database (`~/.claude/orchestrator/team/outbox`). Briefings are saved in the `briefings` folder beside it. The database is `~/.claude/orchestrator/team/loan_demo.db`.

**Run trace.** `python cco.py team trace <run id or run folder> [--out DIR]` writes `trace.md` (handoffs, full briefs and returns, approvals, cost) and `events.sanitized.jsonl` (the run's events with personal fields removed). Client names, emails and mobiles are masked as the deal id, and the export refuses to write if any remain. A real run on fictional data, with an automated "smoke test" approver, is in `docs/sample-run/`.

**Runbooks.** One page per bot and a handover page for the team that runs it: [docs/runbooks/README.md](docs/runbooks/README.md).

Settings are in the `team` block of config.json. Every key is optional.

| Key | Default | Meaning |
|---|---|---|
| `head_model` | `sonnet` | Model of the Head of Staff |
| `budget_usd` | `2.0` | Spend cap per run, in US dollars |
| `daily_budget_usd` | `5.0` | Spend cap for all team runs started on one day |
| `approver_name` | `Dashboard user` | Name recorded on each approval, resolved escalation and finished call |
| `workspace` | `team/workspace` | Folder the run starts in |
| `db` | the path above, or `CCO_TEAM_DB` | Demo database file |
| `scheduler` | `true` | Run the schedules while the dashboard runs |
| `schedules` | the two above, off | Each has `id`, `name`, `job` (`sweep` or `briefing`), `days`, `time`, `tz` and `enabled` |
| `grace_minutes` | `15` | How late a scheduled run may start and still count as on time |
| `catchup_hours` | `6` | How late a missed run may still start, once |
| `retry_delay_seconds` | `120` | Wait before retrying a failed scheduled run |
| `max_attempts` | `2` | Runs per scheduled slot, the first one included |

## Tickets 24/7 (Jira)

The dashboard can take its work from a Jira board and run unattended. A watcher checks one Jira project every minute for tickets with the label `agent` in the To Do column. It runs each one through the normal orchestrator workflow: a planner splits it into steps, coders write them, a reviewer checks every step and a final reviewer checks the whole change. Then it moves the ticket and comments on it. Open it with **Tickets 24/7** in the header.

**How a ticket flows**
1. The watcher picks the oldest matching ticket that you reported (or, when `allowed_reporters` is set, one reported by an account on that list), moves it to In Progress and comments with the run id and branch.
2. The run works in an agent copy of the target repo: a git worktree under `~/.claude/orchestrator/worktrees/`, reset to the base branch before every ticket. Your own checkout is never touched. Each run makes its own `cco/` branch there. Nothing is pushed or merged.
3. When the run ends with every plan step done and a final review PASS, the ticket moves to In Review with a comment: steps, review verdicts, branch, time and cost. Anything else (a stop, two failures, a missing or unfinished plan) puts it under **Needs a person** with a comment saying why. It stays there until you press **Release**.

**What keeps it safe when nobody is watching**
- One ticket at a time: the agent copy is one slot, and a paused or waiting ticket still holds it.
- Caps: a spend cap per run (`--max-budget-usd`), tickets per day and spend per day. A ticket starts only if today's spend plus one run's cap still fits under the daily cap. A run that reached Claude but ended without a recorded cost counts as its full run cap; one that never started counts nothing. A run that crosses midnight counts on the day it started. When a cap stops pickups, the view says which one. A ticket whose run hits its own cap before finishing goes to **Needs a person**.
- Claude usage limits: when the dashboard pauses a run for the plan limit, the ticket waits and resumes after the reset. A failed run is resumed once, an interrupted one (for example after a reboot) up to three times. A run you pause yourself stays paused.
- Ticket text is passed to the planner as data inside a marked block. It can't choose the repo, the branch, the permissions or any limit.
- The API token is read from `CCO_JIRA_TOKEN` or from `~/.claude/orchestrator/jira_token` (or `jira_token.txt`). The dashboard never shows it, logs it or sends it anywhere but your Jira site.
- Alerts and Windows notifications for tickets that need a person, Jira errors and an agent copy with uncommitted changes. Its state lives in `~/.claude/orchestrator/tickets_state.json`, so a restart picks up where it left off. If the dashboard stops right after starting a run, the next check finds that run from its own record and carries on with it instead of starting the ticket again. Only one dashboard watches at a time (`tickets.lock`).

**Set it up**
1. Make a Jira Cloud site and a project with the columns To Do, In Progress, In Review and Done.
2. Create an API token at https://id.atlassian.com/manage-profile/security/api-tokens and save it as one line in `~/.claude/orchestrator/jira_token`.
3. In **Tickets 24/7 > Settings**, fill in the site (`https://<name>.atlassian.net`), your Atlassian e-mail, the project key, the target repo and, if the repo needs one, a setup command for the agent copy (for example `npm ci`). Save. While the setup command runs, the view says it's setting up the agent copy and settings wait until it ends.
4. Press **Test connection**. It signs in, finds the project and lists the moves Jira allows, without changing anything.
5. Turn the switch on. Label a ticket `agent` and it's picked up at the next check (or press **Check now**).

The `tickets` block of config.json:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | The watcher's switch (also in the view) |
| `site`, `email`, `project_key`, `label` | empty, empty, empty, `agent` | Where tickets come from |
| `allowed_reporters` | `[]` | Jira account ids whose tickets are taken; empty means only the token's owner |
| `target_path`, `worktree_path`, `base_branch` | empty | The repo, its agent copy (default `worktrees/<repo>-agent`) and the branch each ticket starts from (default: the repo's branch when you first turn it on) |
| `setup_command` | empty | Runs in the agent copy with no shell: once, again when you change it or the agent copy is made again, and after a failure when you press **Check now**, save the settings or use the switch |
| `transitions` | In Progress, In Review, empty | Jira statuses for picked up, done and needs a person (empty leaves the ticket where it is) |
| `poll_seconds` | `60` | Time between checks, 30-3600 |
| `run_budget_usd`, `daily_budget_usd`, `max_tickets_per_day` | `3`, `10`, `6` | The caps, at API list prices |

## Showing the dev team's real work

`python cco.py showcase [--days N] [--out PATH]` writes one self-contained page that summarises what the planner, coders and reviewers did on chosen projects: tasks and steps from the plan files, agent runs by role, review verdicts and the newest tasks of each project. It reads `showcase.json` in the orchestrator home (`~/.claude/orchestrator`), never in the repo. Copy `docs/showcase.example.json` there and list your projects.

- `"show_titles": false` masks a project: it appears under its alias with counts and dates only, and its tasks are listed as "Task 12" with no title, file name or code.
- `never_show` lists names that must never appear. A task title of a shown project that contains one is replaced by "(title hidden)". Before writing, the whole page is checked for those names, the masked projects' folder names, your home path and user name, drive paths and e-mail addresses. If anything matches, nothing is written.
- The page goes to `~/.claude/orchestrator/showcase/index.html` by default. An `--out` inside the repo is refused, so the page and the config can't be committed by accident.

An agent run counts for a project only when its brief names that project's plan file, so runs started without a plan are not counted. Run counts only reach back as far as Claude Code keeps transcripts.

### Presentation mode

**Presentation** in the dashboard header masks client projects on screen, for recordings and screen shares. It uses the same `showcase.json`, and it won't turn on (and says why) if that file is missing or invalid. While it's on:

- Only the projects listed in `showcase.json` appear, under their aliases. A masked project's tasks show as "Task 1" and its steps as "Step S3", with who decided what but no text.
- Sessions, runs, the queue, the live view and git are hidden, and project runs and other changes are refused until you turn it off.
- Every answer the server sends is checked against the `never_show` names, the masked folder names, your home path and user name, drive paths and e-mail addresses, and anything that matches shows as "(hidden)". The check runs on the server, so the names never reach the browser.
- The Bot team view keeps working, because its data is fictional. Home paths show as "~", and only the demo e-mail addresses (example.com) stay visible.
- The Tickets 24/7 view keeps working too, without the Jira site address, ticket links or your e-mail. Its settings, Test connection, Release and alert buttons are off; the switch and Check now still work.

## How quality is protected

- The planner makes every judgment call: the plan, risk ratings and final sign-off. Reviews and the final gate run on Opus by default.
- Every step gets an independent review against the plan's spec, with the tests run, and the whole change gets a final review against the Acceptance list. A step is never marked done on the coder's word.
- Specs are executable: every step lists concrete examples (input to expected output, edge cases included), and each one becomes a test.
- Tests first: coders write the tests from the spec, watch them fail for the expected reason, then implement until they pass, and report both runs.
- Cheap checks before expensive review: reviewers re-run build and tests first and send failures straight back, so Opus review time goes to code that works.
- Project lessons: when a review catches a mistake later tasks would repeat, the planner adds one line to `~/.claude/orchestrator/lessons/<project>.md` and carries it into future plans.
- High-risk steps go to `senior-coder`. After two failed review rounds a step escalates to `senior-coder` too.
- Coders stop and ask (BLOCKED) instead of guessing, stay inside the files they were given, and can't commit, push or weaken tests.
- Small changes (one or two files, about 60 lines) skip the machinery entirely.
- Project rules in CLAUDE.md or memory override the workflow and get copied into every brief.

**Measuring it:** every review verdict (PASS / FIX / ESCALATE) and coder status (DONE / PARTIAL / BLOCKED) is counted in `cco.py report`, and the dashboard shows them per agent. A high FIX rate on one project means Sonnet is struggling there: give that project a `senior-coder for every step` rule, or move the coder role to Opus. The context and idle-reload savings stay either way.

## Cost guard

When a session holds 250k+ tokens and has been idle for 60+ minutes, its prompt cache has expired, and the next message re-uploads everything at the cache-write rate (40x a normal step on Opus 5.5). The guard holds that one message, shows the cost, and saves your text to `~/.claude/orchestrator/held/`. Then:

- send any message within 15 minutes to continue as-is,
- or run `/compact`, or `/clear` and continue from the plan file.

Slash commands and headless runs (`claude -p`, dashboard runs) are never held. If anything goes wrong inside the hook, your message goes through. To switch it off: set `"guard_mode": "off"` in `~/.claude/orchestrator/config.json`, or set `CCO_GUARD=off` in the environment of an automated session.

## Settings

`~/.claude/orchestrator/config.json`:

| Key | Default | Meaning |
|---|---|---|
| `roles` | see above | Model and effort per role (use the dashboard or `cco.py roles` so the agent files are rewritten) |
| `guard_mode` | `block` | `block` or `off` |
| `guard_min_context` | 250000 | Only guard sessions at least this large (tokens) |
| `guard_idle_minutes` | 60 | Idle time after which the cache counts as expired |
| `guard_resubmit_minutes` | 15 | After a hold, messages within this window go through |
| `auto_compact_window` | 400000 | Applied on install when settings.json has no `autoCompactWindow` |
| `project_roots` | `["~/source/repos"]` | Folders whose git repos are listed in the dashboard even without sessions |
| `max_concurrent_agents` | 3 | Agents a session may run at once (applied on install) |
| `wrapup_at_percent` | 95 | Plan usage at which runs and sessions wrap up and queued tasks wait |
| `notifications` | `true` | Windows notifications for runs and the queue (Models > Settings) |
| `commit_steps` | `true` | Default for "work on a git branch and commit each reviewed step" in New task |
| `queue_max_runs` | 1 | Queued tasks that may run at once, 1-3 (runs you start yourself count too) |
| `presentation` | `false` | Presentation mode, set with the **Presentation** button in the header; needs a valid `showcase.json` (see "Presentation mode") |

**About the cost figures:** a run's total in the run list comes from Claude Code itself. Per-agent figures in the Live view come from the session logs: input and cache tokens are exact, but the logs under-record output (thinking) tokens, so treat them as a lower bound. All dollar amounts are API list prices, a proxy for plan usage.

To change the compact window later: `python cco.py install --compact-window 300000`, or `/autocompact 300k` inside Claude Code.

Optional, not set by default: `CLAUDE_CODE_SUBAGENT_MODEL=sonnet` in settings.json `env` moves ad-hoc subagents (general-purpose, workflow agents) to Sonnet too, saving about 7% more but also moving reviews done by those agents off Opus.

## Uninstall

```
python cco.py uninstall
```

Removes the agents, skill, hook and CLAUDE.md block, and puts back the `autoCompactWindow` value you had. Plans, held messages, the guard log, backups and config stay in `~/.claude/orchestrator/`.

## Files

- `cco.py`: install, uninstall, status, roles, report, ui, autostart, team
- `ui_server.py`, `ui/index.html`: the dashboard (Python standard library only, listens on 127.0.0.1, every action needs the page's token)
- `team/`: the bot team demo (loan server, fictional data, rule files); see Bot team mode above
- `jira_client.py`, `ticket_watch.py`: the Jira client and the ticket watcher's decisions; see Tickets 24/7 above
- `run_git.py`: branch per run, and the agent copy (worktree) helpers
- `agents/`, `skills/`, `hooks/`, `claude_md_block.md`, `config.json`: what gets installed (agent model/effort lines and the skill's Models list are filled in from the roles)
- `tests/`: `python -m unittest discover -s tests`
