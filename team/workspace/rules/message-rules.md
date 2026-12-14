# Message rules (demo)

The followup-writer writes to these rules, and the compliance-checker checks every draft against them. A draft that breaks any rule gets FIX. The loan server also enforces the hard limits in guardrails.json (read it with get_rules "guardrails") and refuses to queue a draft that breaks one.

1. Send only to the contact on file for the deal.
2. Email: 120 words or fewer, with a subject line. SMS: 300 characters or fewer, no subject.
3. Say exactly what is needed and by when, as a date. Never "ASAP".
4. Give one clear next step and invite a reply or a call.
5. Never promise an approval, a rate or a settlement date that the lender has not confirmed. Avoid the words "guarantee" and "guaranteed" altogether, even in "we can't guarantee"; the server blocks them.
6. No financial advice and no pressure wording ("act now", "last chance", "don't miss out").
7. Never ask for documents or ID numbers by email or SMS. Point the client to the secure upload page in their client portal.
8. Never include account numbers, tax numbers, ID numbers or phone numbers. The server blocks long digit groups; to invite a call, ask the client to reply with a good time. Write times as "9 am to 5 pm", not "0900-1700".
9. Greet the client by first name and sign off "Demo Broker".
10. Every draft states its purpose. "service" is about a loan the person already has with us or asked us about, including a check-in with a lead who enquired. Every follow-up the sweep rules ask for is "service". "marketing" promotes a product or offer the person didn't ask about: it needs the client's consent on file and an opt-out ("Reply STOP to opt out" for SMS, an unsubscribe line for email).
11. Don't repeat yourself: read the deal's notes and recent_actions, and don't send a message that a person rejected again in different words.
