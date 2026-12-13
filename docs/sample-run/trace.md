# Run trace: bot team morning sweep

> **What this is.** A recorded run of the demo loan pipeline (the Bot team mode of claude-orchestrator) on **fictional data**: invented clients, `@example.com` addresses and fake phone numbers. Approvals were made by an automated approver ("smoke test", the script team/smoke.py), not a person; it approved some drafts and rejected one to exercise the approval flow. Nothing was sent anywhere: "send" writes a text file to a local outbox folder.

| | |
|---|---|
| Run id | `affa80eda276` |
| Started | 2026-12-13 15:08:14 UTC |
| Status | done |
| Head of Staff model | sonnet (claude-sonnet-5-5) |
| Bots (model set in each agent file) | compliance-checker: sonnet; followup-writer: sonnet; pipeline-checker: sonnet |
| Budget | $2.00 |
| Cost | $0.17 |
| Wall time | 54 s (run started to run finished) |
| Model time | 30 s (as reported in the result) |
| Turns | 19 |
| Handoffs / returns | 3 / 3 |
| Messages queued | 4 |
| Decisions | 4 (3 approved, 1 rejected) |
| Sent to the outbox | 3 |

## Tools the session had

From the session's init event, names only. Built-in: Task, Skill. MCP servers: loan.

MCP tools (8): `mcp__loan__add_note`, `mcp__loan__get_deal`, `mcp__loan__get_rules`, `mcp__loan__list_actions`, `mcp__loan__list_deals`, `mcp__loan__queue_message`, `mcp__loan__send_message`, `mcp__loan__wait_for_decision`

Shell, file and web tools: none (the session had none of Bash, PowerShell, Read, Write, Edit, Glob, Grep, WebFetch, WebSearch).

## Timeline

| Elapsed | Who -> To | Kind | What |
|---|---|---|---|
| 00:02 | Head of Staff -> pipeline-checker | handoff | Run pipeline sweep: Run today's sweep (2026-12-13) with the sweep rules. Return the NEEDS ACTION, NO ACTION and MISSING DATA lists. For each NEEDS ACTION deal give deal id, reason, urgency and suggested action, and whether it needs a client message. |
| 00:10 | pipeline-checker -> Head of Staff | return | NEEDS ACTION - D-101 \| Alex Rivers \| docs-outstanding \| rule 1: Documents are outstanding (2 recent payslips, 3 months bank statements). Last contact was 2026-12-07, which is 6 days before 2026-12-13 and over the 5-day threshold. \| urgency normal \| Chase the payslips and bank statements. Client mess |
| 00:12 | Head of Staff -> followup-writer | handoff | Draft client follow-ups: Draft one short client follow-up per deal below, following the message rules. Today is 2026-12-13. Return drafts only, each with deal id, channel, recipient (contact on file), subject, body. 1. D-102 (high): conditional approval expires 2026-12-16; valuation report still outstanding. Action: chase |
| 00:21 | followup-writer -> Head of Staff | return | DRAFT D-102 channel: email recipient: priya.nandakumar@example.com subject: Valuation report needed by 2026-12-15 body: Hi Priya, Your conditional approval with Lender B is due to expire on 2026-12-16, and we still need the valuation report to move forward. Please upload it through the secure uplo |
| 00:25 | Head of Staff -> compliance-checker | handoff | Compliance check drafts: Check these four drafts against the message rules. Return PASS or FIX for each deal with a one-line reason (and findings for any FIX). DRAFT D-102 channel: email recipient: priya.nandakumar@example.com subject: Valuation report needed by 2026-12-15 body: Hi Priya, Your conditional approval with Le |
| 00:34 | compliance-checker -> Head of Staff | return | D-101 \| PASS \| rules 1-9 met; about 56 words. Recipient matches the email on file, and the draft gives a date (2026-12-17) and points to the portal upload page. D-102 \| PASS \| rules 1-9 met; 65 words. Recipient matches the email on file. The 2026-12-16 expiry matches the deal record, and the draft g |
| 00:37 | Head of Staff -> approval queue | queued | D-102 to priya.nandakumar@example.com: Valuation report needed by 2026-12-15 |
| 00:38 | smoke test -> - | decision | Approved #1 (D-102) |
| 00:38 | Head of Staff -> approval queue | queued | D-101 to alex.rivers@example.com: Outstanding items for your application |
| 00:40 | smoke test -> - | decision | Rejected #2 (D-101): Client asked for a call instead |
| 00:40 | Head of Staff -> approval queue | queued | D-104 to jordan.blake@example.com: Checking in on your home loan enquiry |
| 00:42 | smoke test -> - | decision | Approved #3 (D-104) |
| 00:42 | Head of Staff -> approval queue | queued | D-107 to noah.fernandes@example.com: Please confirm your settlement date |
| 00:44 | smoke test -> - | decision | Approved #4 (D-107) |
| 00:44 | Head of Staff -> a person | waiting | Waiting for a person to approve or reject #1, #2, #3, #4 |
| 00:45 | Head of Staff -> outbox | sent | Sent #1 to the outbox folder |
| 00:46 | Head of Staff -> outbox | sent | Sent #3 to the outbox folder |
| 00:46 | Head of Staff -> outbox | sent | Sent #4 to the outbox folder |
| 00:50 | Head of Staff -> - | result | $0.17 of $2.00 budget, 19 turns, 30 s |

The table shows the first 300 characters of each brief and return. The full text is below.

## Briefs and returns

### 1. Head of Staff -> pipeline-checker (at 00:02): Run pipeline sweep

**Brief**

```text
Run today's sweep (2026-12-13) with the sweep rules. Return the NEEDS ACTION, NO ACTION and MISSING DATA lists. For each NEEDS ACTION deal give deal id, reason, urgency and suggested action, and whether it needs a client message.
```

**Return** (at 00:10)

```text
NEEDS ACTION
- D-101 | Alex Rivers | docs-outstanding | rule 1: Documents are outstanding (2 recent payslips, 3 months bank statements). Last contact was 2026-12-07, which is 6 days before 2026-12-13 and over the 5-day threshold. | urgency normal | Chase the payslips and bank statements. Client message needed: yes.
- D-102 | Priya Nandakumar | conditional-approval | rule 2: The conditional approval expires 2026-12-16, which is 3 days from 2026-12-13 and inside the 7-day window. The valuation report is still outstanding. | urgency high | Chase the valuation report before the approval expires. Client message needed: yes.
- D-104 | Jordan Blake | lead | rule 4: Last contact was 2026-12-04, which is 9 days before 2026-12-13 and over the 7-day threshold. | urgency normal | Send a friendly check-in. Client message needed: yes.
- D-107 | Noah Fernandes | unconditional-approval | rule 3: Unconditional approval is in place and no settlement date is set. | urgency normal | Ask the client to confirm a settlement date. Client message needed: yes.

NO ACTION
- D-103 | Rule 5 applies: settlement is booked for 2026-12-18, which is 5 days away. No documents are outstanding, so there is no client message and nothing to flag for the broker.
- D-105 | Rule 6: submitted, so no action.
- D-106 | Documents are outstanding (photo ID), but last contact was 2026-12-12, which is 1 day ago and under the 5-day threshold for rule 1.
- D-108 | Rule 6: settled, so no action.

MISSING DATA
- none
```

### 2. Head of Staff -> followup-writer (at 00:12): Draft client follow-ups

**Brief**

```text
Draft one short client follow-up per deal below, following the message rules. Today is 2026-12-13. Return drafts only, each with deal id, channel, recipient (contact on file), subject, body.

1. D-102 (high): conditional approval expires 2026-12-16; valuation report still outstanding. Action: chase the valuation report before expiry.
2. D-101 (normal): documents outstanding (2 recent payslips, 3 months bank statements); last contact 2026-12-07. Action: chase them.
3. D-104 (normal): lead, last contact 2026-12-04 (9 days). Action: friendly check-in.
4. D-107 (normal): unconditional approval in place, no settlement date set. Action: ask client to confirm a settlement date.
```

**Return** (at 00:21)

```text
DRAFT D-102
channel: email
recipient: priya.nandakumar@example.com
subject: Valuation report needed by 2026-12-15
body:
Hi Priya,

Your conditional approval with Lender B is due to expire on 2026-12-16, and we still need the valuation report to move forward.

Please upload it through the secure upload page in your client portal by 2026-12-15. If it can't be done by then, reply or call me and we can talk through the options.

I'm happy to help with any questions.

Demo Broker

DRAFT D-101
channel: email
recipient: alex.rivers@example.com
subject: Outstanding items for your application
body:
Hi Alex,

I'm following up on your application. We still need 2 recent payslips and 3 months of bank statements.

Please upload them through the secure upload page in your client portal by 2026-12-17. Please don't send them by email.

If you have any questions or need a hand, reply to this email or call me.

Demo Broker

DRAFT D-104
channel: email
recipient: jordan.blake@example.com
subject: Checking in on your home loan enquiry
body:
Hi Jordan,

I wanted to check in following your recent enquiry. Is there anything I can help with, or any questions about the process?

If you'd like to go ahead, a short call is a good next step. Reply with a time that suits you, or call me, and we can talk it through. A reply by 2026-12-18 would help me plan my diary.

Demo Broker

DRAFT D-107
channel: email
recipient: noah.fernandes@example.com
subject: Please confirm your settlement date
body:
Hi Noah,

Good news: your unconditional approval with Lender C is in place. The next step is to confirm a settlement date.

Please reply with your preferred date, or call me, by 2026-12-17. I'll then check it with the lender and the other parties. The date isn't confirmed until the lender agrees to it.

Demo Broker
```

### 3. Head of Staff -> compliance-checker (at 00:25): Compliance check drafts

**Brief**

```text
Check these four drafts against the message rules. Return PASS or FIX for each deal with a one-line reason (and findings for any FIX).

DRAFT D-102
channel: email
recipient: priya.nandakumar@example.com
subject: Valuation report needed by 2026-12-15
body:
Hi Priya,

Your conditional approval with Lender B is due to expire on 2026-12-16, and we still need the valuation report to move forward.

Please upload it through the secure upload page in your client portal by 2026-12-15. If it can't be done by then, reply or call me and we can talk through the options.

I'm happy to help with any questions.

Demo Broker

DRAFT D-101
channel: email
recipient: alex.rivers@example.com
subject: Outstanding items for your application
body:
Hi Alex,

I'm following up on your application. We still need 2 recent payslips and 3 months of bank statements.

Please upload them through the secure upload page in your client portal by 2026-12-17. Please don't send them by email.

If you have any questions or need a hand, reply to this email or call me.

Demo Broker

DRAFT D-104
channel: email
recipient: jordan.blake@example.com
subject: Checking in on your home loan enquiry
body:
Hi Jordan,

I wanted to check in following your recent enquiry. Is there anything I can help with, or any questions about the process?

If you'd like to go ahead, a short call is a good next step. Reply with a time that suits you, or call me, and we can talk it through. A reply by 2026-12-18 would help me plan my diary.

Demo Broker

DRAFT D-107
channel: email
recipient: noah.fernandes@example.com
subject: Please confirm your settlement date
body:
Hi Noah,

Good news: your unconditional approval with Lender C is in place. The next step is to confirm a settlement date.

Please reply with your preferred date, or call me, by 2026-12-17. I'll then check it with the lender and the other parties. The date isn't confirmed until the lender agrees to it.

Demo Broker
```

**Return** (at 00:34)

```text
D-101 | PASS | rules 1-9 met; about 56 words. Recipient matches the email on file, and the draft gives a date (2026-12-17) and points to the portal upload page.
D-102 | PASS | rules 1-9 met; 65 words. Recipient matches the email on file. The 2026-12-16 expiry matches the deal record, and the draft gives a date (2026-12-15) and points to the portal upload page.
D-104 | PASS | rules 1-9 met; about 75 words. Recipient matches the email on file. It makes no promises, gives one next step (reply with a time or call) and sets a reply-by date (2026-12-18).
D-107 | PASS | rules 1-9 met; about 63 words. Recipient matches the email on file, and the unconditional approval is on record. The draft says the settlement date isn't confirmed until the lender agrees, so it promises nothing.
```

## Approvals and outbox

| # | Deal | To | Subject | Decision | By | When | Note | Outbox file |
|---|---|---|---|---|---|---|---|---|
| 1 | D-102 | priya.nandakumar@example.com | Valuation report needed by 2026-12-15 | approved | smoke test | 00:38 | - | 1-D-102.txt |
| 2 | D-101 | alex.rivers@example.com | Outstanding items for your application | rejected | smoke test | 00:40 | Client asked for a call instead | - |
| 3 | D-104 | jordan.blake@example.com | Checking in on your home loan enquiry | approved | smoke test | 00:42 | - | 3-D-104.txt |
| 4 | D-107 | noah.fernandes@example.com | Please confirm your settlement date | approved | smoke test | 00:44 | - | 4-D-107.txt |

### Drafts as queued

**#1, D-102, email to priya.nandakumar@example.com**: Valuation report needed by 2026-12-15 (drafted by followup-writer, checked by compliance-checker: rules 1-9 met; 65 words. Recipient matches the email on file. The 2026-12-16 expiry matches the deal record, and the draft gives a date (2026-12-15) and points to the portal upload page.)

```text
Hi Priya,

Your conditional approval with Lender B is due to expire on 2026-12-16, and we still need the valuation report to move forward.

Please upload it through the secure upload page in your client portal by 2026-12-15. If it can't be done by then, reply or call me and we can talk through the options.

I'm happy to help with any questions.

Demo Broker
```

**#2, D-101, email to alex.rivers@example.com**: Outstanding items for your application (drafted by followup-writer, checked by compliance-checker: rules 1-9 met; about 56 words. Recipient matches the email on file, and the draft gives a date (2026-12-17) and points to the portal upload page.)

```text
Hi Alex,

I'm following up on your application. We still need 2 recent payslips and 3 months of bank statements.

Please upload them through the secure upload page in your client portal by 2026-12-17. Please don't send them by email.

If you have any questions or need a hand, reply to this email or call me.

Demo Broker
```

**#3, D-104, email to jordan.blake@example.com**: Checking in on your home loan enquiry (drafted by followup-writer, checked by compliance-checker: rules 1-9 met; about 75 words. Recipient matches the email on file. It makes no promises, gives one next step (reply with a time or call) and sets a reply-by date (2026-12-18).)

```text
Hi Jordan,

I wanted to check in following your recent enquiry. Is there anything I can help with, or any questions about the process?

If you'd like to go ahead, a short call is a good next step. Reply with a time that suits you, or call me, and we can talk it through. A reply by 2026-12-18 would help me plan my diary.

Demo Broker
```

**#4, D-107, email to noah.fernandes@example.com**: Please confirm your settlement date (drafted by followup-writer, checked by compliance-checker: rules 1-9 met; about 63 words. Recipient matches the email on file, and the unconditional approval is on record. The draft says the settlement date isn't confirmed until the lender agrees, so it promises nothing.)

```text
Hi Noah,

Good news: your unconditional approval with Lender C is in place. The next step is to confirm a settlement date.

Please reply with your preferred date, or call me, by 2026-12-17. I'll then check it with the lender and the other parties. The date isn't confirmed until the lender agrees to it.

Demo Broker
```

## Final report

> **Morning sweep report**
>
> - **Deals checked:** 8. Four needed a client message (D-101, D-102, D-104, D-107). Four needed no action (D-103, D-105, D-106, D-108). No deals had missing data.
> - **Queued:** 4 drafts. All passed the compliance check on the first try.
> - **Approved and sent:** 3. The outbox files are 1-D-102.txt (Priya Nandakumar, valuation report), 3-D-104.txt (Jordan Blake, check-in) and 4-D-107.txt (Noah Fernandes, settlement date).
> - **Rejected:** 1. The D-101 email to Alex Rivers (payslips and bank statements) was rejected with the reason "Client asked for a call instead". I added that reason as a note on the deal.
> - **Failed compliance:** none.
> - **Left for a person:** D-101 needs a call to Alex Rivers to chase the documents.
> - **Problems:** none.

