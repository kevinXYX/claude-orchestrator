# Sweep rules (demo)

The pipeline-checker applies these rules to every deal. A deal can match more than one rule; report each match. Each match ends in one suggested action: "message: ...", "call: ...", "change: <field> -> <value>" or "flag: ...".

1. Documents outstanding and no contact for 5 days or more: message, chase the documents. Urgency normal.
2. Conditional approval that expires within 7 days and still has documents outstanding: message, chase the missing item. Urgency high. If it expires within 3 days, also add a call to make sure the client has seen it.
3. Unconditional approval with no settlement date: message, ask the client to confirm a settlement date. Urgency normal.
4. Lead with no contact for 7 days or more: message, a friendly check-in. Urgency normal.
5. Settlement booked within 7 days: no client message. Call for a pre-settlement check-in. If documents are still outstanding, also flag it for the broker.
6. Submitted or settled: no client message.
7. The deal's notes say a lender decision arrived but the stage was not updated: change the stage to match (for example "change: stage -> conditional-approval"). No client message. Quote the note as the reason.
8. Memory: check each deal's recent_actions before you suggest a message.
   - A message queued, approved or sent in the last 3 days: no new message ("messaged on <date>").
   - The latest decision note asks for a call (call, phone, ring): suggest a call instead of a message.

Count days from today's date. If a date a rule needs is missing, report it as missing; never guess it.
