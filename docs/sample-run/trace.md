The Operations Manager was called Head of Staff when this trace was recorded.

# Run trace: bot team morning sweep

> **What this is.** A recorded run of the demo loan pipeline (the Bot team mode of claude-orchestrator) on **fictional data**: invented clients, `@example.com` addresses and fake phone numbers. Approvals were made by an automated approver ("smoke test", the script team/smoke.py), not a person; it approved some drafts and rejected one to exercise the approval flow. Nothing was sent anywhere: "send" writes a text file to a local outbox folder.
>
> Personal data: client names, e-mails and mobiles are masked as the deal id.

| | |
|---|---|
| Run id | `69776da7be79` |
| Started | 2026-12-14 02:26:34 UTC |
| Status | done |
| Head of Staff model | sonnet (claude-sonnet-5-5) |
| Bots (model set in each agent file) | briefing-writer: haiku; call-list-writer: haiku; compliance-checker: sonnet; followup-writer: sonnet; pipeline-checker: sonnet |
| Budget | $2.00 |
| Cost | $0.27 |
| Wall time | 2 min 12 s (run started to run finished) |
| Model time | 2 min 5 s (as reported in the result) |
| Turns | 25 |
| Handoffs / returns | 4 / 4 |
| Messages queued | 4 |
| Decisions | 5 (4 approved, 1 rejected) |
| Sent to the outbox | 3 |

## Tools the session had

From the session's init event, names only. Built-in: Task, Skill. MCP servers: loan.

MCP tools (14): `mcp__loan__add_note`, `mcp__loan__apply_change`, `mcp__loan__escalate`, `mcp__loan__get_deal`, `mcp__loan__get_rules`, `mcp__loan__list_actions`, `mcp__loan__list_deals`, `mcp__loan__pipeline_summary`, `mcp__loan__propose_change`, `mcp__loan__queue_message`, `mcp__loan__save_briefing`, `mcp__loan__save_call_task`, `mcp__loan__send_message`, `mcp__loan__wait_for_decision`

Shell, file and web tools: none (the session had none of Bash, PowerShell, Read, Write, Edit, Glob, Grep, WebFetch, WebSearch).

## Timeline

| Elapsed | Who -> To | Kind | What |
|---|---|---|---|
| 00:04 | Head of Staff -> pipeline-checker | handoff | Run pipeline sweep: Run today's sweep with the sweep rules. Return the NEEDS ACTION, NO ACTION and MISSING DATA lists. |
| 00:15 | pipeline-checker -> Head of Staff | return | NEEDS ACTION - D-101 \| <client D-101> \| docs-outstanding \| rule 1: documents outstanding (2 recent payslips, 3 months bank statements) and last contact 2026-12-08, which is 6 days before 2026-12-14 \| urgency normal \| message: chase the outstanding payslips and bank statements - D-102 \| <client D-102> (8537 tokens) |
| 00:17 | Head of Staff -> followup-writer | handoff | Draft client messages: Draft one follow-up message per deal, following the message rules and guardrails. Return each draft with channel, purpose, recipient, subject and body. - D-102 (high): approval expires 2026-12-17; valuation report still outstanding. Chase the valuation report. - D-101: documents outstanding (2 recen |
| 00:18 | Head of Staff -> call-list-writer | handoff | Prepare call items: Prepare call items (reason, talking points, priority) for: - D-102: approval expires 2026-12-17 (3 days); confirm client has seen the conditional approval and knows the valuation report is needed. Urgency high. - D-103: settlement 2026-12-19 (5 days); pre-settlement check-in call. Urgency normal. |
| 00:19 | smoke test -> - | decision | Approved change #1 (D-105 stage -> conditional-approval) |
| 00:19 | Head of Staff -> approval queue | change proposed | D-105 stage -> conditional-approval: rule 7: note says "Lender C emailed a conditional approval on 2026-12-13. CRM stage not updated yet." |
| 00:24 | call-list-writer -> Head of Staff | return | CALL D-102 \| priority high \| reason: conditional approval expires 2026-12-17 (3 days) and the valuation report is still outstanding \| talking points: confirm <name D-102> has seen the conditional approval and what it depends on; explain the valuation report is still needed and that it goes through the clie |
| 00:26 | Head of Staff -> call list | call task | D-102 (high): conditional approval expires 2026-12-17 (3 days) and the valuation report is still outstanding |
| 00:27 | followup-writer -> Head of Staff | return | DRAFT D-102 channel: email purpose: service recipient: <email D-102> subject: Valuation report needed by 16 December body: Hi <name D-102>, Your conditional approval with Lender B is still waiting on the valuation report. The approval expires on 17 December. To keep your application on trac |
| 00:27 | Head of Staff -> call list | call task | D-103 (normal): settlement is booked for 2026-12-19 (5 days), so a pre-settlement check-in is due |
| 00:32 | Head of Staff -> compliance-checker | handoff | Check message drafts: Check these four drafts against the message rules and guardrails. Return PASS or FIX for each with a one-line reason. DRAFT D-102 channel: email purpose: service recipient: <email D-102> subject: Valuation report needed by 16 December body: Hi <name D-102>, Your conditional approval with L |
| 01:19 | compliance-checker -> Head of Staff | return | D-102 \| PASS \| Rules 1-11 and guardrails met. The recipient matches the contact on file. The draft gives a date (16 December), points to the portal and has no banned phrases. 77 words. D-101 \| PASS \| Rules 1-11 and guardrails met. The recipient matches the contact on file. It names the documents and (8152 tokens) |
| 01:22 | Head of Staff -> approval queue | queued | D-102 to <email D-102>: Valuation report needed by 16 December |
| 01:23 | smoke test -> - | decision | Approved #2 (D-102) |
| 01:24 | Head of Staff -> approval queue | queued | D-101 to <email D-101>: Documents needed by 17 December |
| 01:26 | smoke test -> - | decision | Rejected #3 (D-101): Client asked for a call instead |
| 01:26 | Head of Staff -> approval queue | queued | D-104 to <email D-104>: Checking in on your home loan enquiry |
| 01:28 | Head of Staff -> approval queue | queued | D-107 to <email D-107>: Please confirm your settlement date by 18 December |
| 01:28 | smoke test -> - | decision | Approved #4 (D-104) |
| 01:32 | smoke test -> - | decision | Approved #5 (D-107) |
| 01:37 | Head of Staff -> a person | waiting | Waiting for a person to approve or reject #1, #2, #3, #4, #5 |
| 01:41 | Head of Staff -> CRM | change applied | Applied change #1 |
| 01:42 | Head of Staff -> outbox | sent | Sent #2 to the outbox folder |
| 01:42 | Head of Staff -> outbox | sent | Sent #4 to the outbox folder |
| 01:42 | Head of Staff -> outbox | sent | Sent #5 to the outbox folder |
| 01:59 | Head of Staff -> call list | call task | D-101 (high): A person asked for a call: Client asked for a call instead |
| 02:08 | Head of Staff -> - | result | $0.27 of $2.00 budget, 25 turns, 125 s |

The table shows the first 300 characters of each brief and return. The full text is below.

## Briefs and returns

### 1. Head of Staff -> pipeline-checker (at 00:04): Run pipeline sweep

**Brief**

```text
Run today's sweep with the sweep rules. Return the NEEDS ACTION, NO ACTION and MISSING DATA lists.
```

**Return** (at 00:15)

```text
NEEDS ACTION
- D-101 | <client D-101> | docs-outstanding | rule 1: documents outstanding (2 recent payslips, 3 months bank statements) and last contact 2026-12-08, which is 6 days before 2026-12-14 | urgency normal | message: chase the outstanding payslips and bank statements
- D-102 | <client D-102> | conditional-approval | rule 2: approval expires 2026-12-17, which is 3 days from 2026-12-14, and the valuation report is still outstanding | urgency high | message: chase the valuation report before the approval expires
- D-102 | <client D-102> | conditional-approval | rule 2 (expires within 3 days): approval expires 2026-12-17, 3 days from 2026-12-14 | urgency high | call: confirm the client has seen the conditional approval and knows the valuation report is needed
- D-103 | <client D-103> | settlement-booked | rule 5: settlement date 2026-12-19 is 5 days from 2026-12-14 | urgency normal | call: pre-settlement check-in (no client message, and no documents outstanding so no broker flag)
- D-104 | <client D-104> | lead | rule 4: last contact 2026-12-05, which is 9 days before 2026-12-14 | urgency normal | message: friendly check-in
- D-105 | <client D-105> | submitted | rule 7: note says "Lender C emailed a conditional approval on 2026-12-13. CRM stage not updated yet." | urgency normal | change: stage -> conditional-approval
- D-107 | <client D-107> | unconditional-approval | rule 3: unconditional approval with no settlement date (last contact 2026-12-10) | urgency normal | message: ask the client to confirm a settlement date

NO ACTION
- D-106 | Docs outstanding (photo ID), but last contact 2026-12-13 was only 1 day ago, so rule 1 does not apply.
- D-108 | Settled on 2026-12-04, so rule 6 applies and there is no client message.

Rule 8 memory check: D-101, D-102, D-103, D-104, D-105 and D-107 all have empty recent_actions and notes_log. No messages were sent recently, and there are no call requests in the notes.

MISSING DATA
- none
agentId: ad1c91de408c6501d
<usage>subagent_tokens: 8537
tool_uses: 8
duration_ms: 10179</usage>
```

### 2. Head of Staff -> followup-writer (at 00:17): Draft client messages

**Brief**

```text
Draft one follow-up message per deal, following the message rules and guardrails. Return each draft with channel, purpose, recipient, subject and body.
- D-102 (high): approval expires 2026-12-17; valuation report still outstanding. Chase the valuation report.
- D-101: documents outstanding (2 recent payslips, 3 months bank statements); last contact 2026-12-08. Chase them.
- D-104: lead, last contact 2026-12-05. Friendly check-in.
- D-107: unconditional approval with no settlement date. Ask client to confirm a settlement date.
```

**Return** (at 00:27)

```text
DRAFT D-102
channel: email
purpose: service
recipient: <email D-102>
subject: Valuation report needed by 16 December
body:
Hi <name D-102>,

Your conditional approval with Lender B is still waiting on the valuation report. The approval expires on 17 December. To keep your application on track, the report needs to be in by 16 December.

Please use the secure upload page in your client portal to add it. If you have any questions or want to talk it through, reply with a good time for a call and I will ring you.

Kind regards,
Demo Broker

DRAFT D-101
channel: email
purpose: service
recipient: <email D-101>
subject: Documents needed by 17 December
body:
Hi <name D-101>,

To keep your application with Lender A moving, we still need your 2 most recent payslips and 3 months of bank statements. Please add them by 17 December.

You can add them through the secure upload page in your client portal. Please don't send them by email or SMS.

If you have any questions, or would like a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker

DRAFT D-104
channel: email
purpose: service
recipient: <email D-104>
subject: Checking in on your home loan enquiry
body:
Hi <name D-104>,

Thanks for getting in touch about a home loan. I wanted to check in and see whether you still have questions, or whether you would like to talk through your options.

If you would like to go ahead, please reply by 18 December with a good time for a call, and I will ring you then. If the timing isn't right, just let me know and we can pick this up later.

Kind regards,
Demo Broker

DRAFT D-107
channel: email
purpose: service
recipient: <email D-107>
subject: Please confirm your settlement date by 18 December
body:
Hi <name D-107>,

Good news: your loan with Lender C has unconditional approval. The next step is to book a settlement date, and we don't have one yet.

Please reply by 18 December with the date you would like to settle. I will then check it with the lender and your conveyancer. The date is only confirmed once the lender agrees to it.

If you would prefer a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker
```

### 3. Head of Staff -> call-list-writer (at 00:18): Prepare call items

**Brief**

```text
Prepare call items (reason, talking points, priority) for:
- D-102: approval expires 2026-12-17 (3 days); confirm client has seen the conditional approval and knows the valuation report is needed. Urgency high.
- D-103: settlement 2026-12-19 (5 days); pre-settlement check-in call. Urgency normal.
```

**Return** (at 00:24)

```text
CALL D-102 | priority high | reason: conditional approval expires 2026-12-17 (3 days) and the valuation report is still outstanding | talking points: confirm <name D-102> has seen the conditional approval and what it depends on; explain the valuation report is still needed and that it goes through the client portal; ask when she expects to get the valuation report to us
CALL D-103 | priority normal | reason: settlement is booked for 2026-12-19 (5 days), so a pre-settlement check-in is due | talking points: confirm <name D-103> and <name D-103> have no changes since our last contact on 2026-12-13 and no open questions; walk through what happens next before settlement on 2026-12-19; give them the best contact route if anything comes up before settlement
```

### 4. Head of Staff -> compliance-checker (at 00:32): Check message drafts

**Brief**

```text
Check these four drafts against the message rules and guardrails. Return PASS or FIX for each with a one-line reason.

DRAFT D-102
channel: email
purpose: service
recipient: <email D-102>
subject: Valuation report needed by 16 December
body:
Hi <name D-102>,

Your conditional approval with Lender B is still waiting on the valuation report. The approval expires on 17 December. To keep your application on track, the report needs to be in by 16 December.

Please use the secure upload page in your client portal to add it. If you have any questions or want to talk it through, reply with a good time for a call and I will ring you.

Kind regards,
Demo Broker

DRAFT D-101
channel: email
purpose: service
recipient: <email D-101>
subject: Documents needed by 17 December
body:
Hi <name D-101>,

To keep your application with Lender A moving, we still need your 2 most recent payslips and 3 months of bank statements. Please add them by 17 December.

You can add them through the secure upload page in your client portal. Please don't send them by email or SMS.

If you have any questions, or would like a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker

DRAFT D-104
channel: email
purpose: service
recipient: <email D-104>
subject: Checking in on your home loan enquiry
body:
Hi <name D-104>,

Thanks for getting in touch about a home loan. I wanted to check in and see whether you still have questions, or whether you would like to talk through your options.

If you would like to go ahead, please reply by 18 December with a good time for a call, and I will ring you then. If the timing isn't right, just let me know and we can pick this up later.

Kind regards,
Demo Broker

DRAFT D-107
channel: email
purpose: service
recipient: <email D-107>
subject: Please confirm your settlement date by 18 December
body:
Hi <name D-107>,

Good news: your loan with Lender C has unconditional approval. The next step is to book a settlement date, and we don't have one yet.

Please reply by 18 December with the date you would like to settle. I will then check it with the lender and your conveyancer. The date is only confirmed once the lender agrees to it.

If you would prefer a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker
```

**Return** (at 01:19)

```text
D-102 | PASS | Rules 1-11 and guardrails met. The recipient matches the contact on file. The draft gives a date (16 December), points to the portal and has no banned phrases. 77 words.
D-101 | PASS | Rules 1-11 and guardrails met. The recipient matches the contact on file. It names the documents and the date (17 December), uses the secure portal and doesn't ask for documents by email or SMS. 75 words.
D-104 | PASS | Rules 1-11 and guardrails met. The recipient matches the contact on file. It is a service check-in with a lead who enquired, with a reply-by date (18 December) and a call invitation. 79 words.
D-107 | PASS | Rules 1-11 and guardrails met. The recipient matches the contact on file. The unconditional approval matches the deal stage. It promises no settlement date and says the date is confirmed only once the lender agrees. 81 words.
agentId: a2ce42312241b9854
<usage>subagent_tokens: 8152
tool_uses: 6
duration_ms: 39937</usage>
```

## Approvals and outbox

| # | Deal | To | Subject | Decision | By | When | Note | Outbox file |
|---|---|---|---|---|---|---|---|---|
| 1 | D-105 |  | Change stage | approved | smoke test | 00:19 | - | - |
| 2 | D-102 | <email D-102> | Valuation report needed by 16 December | approved | smoke test | 01:23 | - | 2-D-102.txt |
| 3 | D-101 | <email D-101> | Documents needed by 17 December | rejected | smoke test | 01:26 | Client asked for a call instead | - |
| 4 | D-104 | <email D-104> | Checking in on your home loan enquiry | approved | smoke test | 01:28 | - | 4-D-104.txt |
| 5 | D-107 | <email D-107> | Please confirm your settlement date by 18 December | approved | smoke test | 01:32 | - | 5-D-107.txt |

### Drafts as queued

**#1, D-105, CRM change stage: submitted -> conditional-approval** (proposed by pipeline-checker, status: applied)

```text
rule 7: note says "Lender C emailed a conditional approval on 2026-12-13. CRM stage not updated yet."
```

**#2, D-102, email to <email D-102>**: Valuation report needed by 16 December (drafted by followup-writer, checked by compliance-checker: Rules 1-11 and guardrails met; recipient matches contact on file.)

```text
Hi <name D-102>,

Your conditional approval with Lender B is still waiting on the valuation report. The approval expires on 17 December. To keep your application on track, the report needs to be in by 16 December.

Please use the secure upload page in your client portal to add it. If you have any questions or want to talk it through, reply with a good time for a call and I will ring you.

Kind regards,
Demo Broker
```

**#3, D-101, email to <email D-101>**: Documents needed by 17 December (drafted by followup-writer, checked by compliance-checker: Rules 1-11 and guardrails met; recipient matches contact on file.)

```text
Hi <name D-101>,

To keep your application with Lender A moving, we still need your 2 most recent payslips and 3 months of bank statements. Please add them by 17 December.

You can add them through the secure upload page in your client portal. Please don't send them by email or SMS.

If you have any questions, or would like a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker
```

**#4, D-104, email to <email D-104>**: Checking in on your home loan enquiry (drafted by followup-writer, checked by compliance-checker: Rules 1-11 and guardrails met; service check-in with enquiring lead.)

```text
Hi <name D-104>,

Thanks for getting in touch about a home loan. I wanted to check in and see whether you still have questions, or whether you would like to talk through your options.

If you would like to go ahead, please reply by 18 December with a good time for a call, and I will ring you then. If the timing isn't right, just let me know and we can pick this up later.

Kind regards,
Demo Broker
```

**#5, D-107, email to <email D-107>**: Please confirm your settlement date by 18 December (drafted by followup-writer, checked by compliance-checker: Rules 1-11 and guardrails met; promises no settlement date.)

```text
Hi <name D-107>,

Good news: your loan with Lender C has unconditional approval. The next step is to book a settlement date, and we don't have one yet.

Please reply by 18 December with the date you would like to settle. I will then check it with the lender and your conveyancer. The date is only confirmed once the lender agrees to it.

If you would prefer a call, reply with a good time and I will ring you.

Kind regards,
Demo Broker
```

## Final report

> **Morning sweep report, 2026-12-14**
>
> - **Deals checked:** 8. Seven needed action (D-101 to D-105 and D-107, with D-102 needing both a message and a call). D-106 and D-108 needed none. No data was missing.
> - **Carry-over:** there were no approved or pending actions from earlier runs.
> - **Messages:** 4 queued, 3 approved and sent, 1 rejected.
>   - Sent: D-102 (<name D-102>, valuation report), D-104 (<name D-104>, check-in) and D-107 (<name D-107>, settlement date).
>   - Rejected: D-101 (<name D-101>, document chase). The reason given was "Client asked for a call instead". I added that to the deal notes.
> - **Changes:** 1 proposed and applied. D-105 moved from submitted to conditional-approval.
> - **Call tasks saved:** 3.
>   - D-102 (high): the approval expires 2026-12-17.
>   - D-103 (normal): pre-settlement check-in before the 2026-12-19 settlement.
>   - D-101 (high): the call <name D-101> asked for.
> - **Escalations:** none.
> - **Left for a person:** the three call tasks above. D-101 is the one most likely to be time-sensitive, because <name D-101> still owes payslips and bank statements.
> - **Problems:** none. Every compliance check passed first time, and no tool returned an error.

