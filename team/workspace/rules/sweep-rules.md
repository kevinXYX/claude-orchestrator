# Sweep rules (demo)

The pipeline-checker applies these rules to every deal. A deal can match more than one rule; report each match.

1. Documents outstanding and no contact for 5 days or more: chase the documents. Urgency normal.
2. Conditional approval that expires within 7 days and still has documents outstanding: chase the missing item. Urgency high.
3. Unconditional approval with no settlement date: ask the client to confirm a settlement date. Urgency normal.
4. Lead with no contact for 7 days or more: send a friendly check-in. Urgency normal.
5. Settlement booked within 7 days: no client message. If documents are still outstanding, flag it for the broker instead.
6. Submitted or settled: no action.

Count days from today's date. If a date a rule needs is missing, report it as missing; never guess it.
