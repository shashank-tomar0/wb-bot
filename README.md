# WhatsApp Receivables Reconciliation Agent

- **Workflow:** Accounts/collections person at a small distributor or manufacturer who matches payments to invoices by eye across WhatsApp and bank statements and decides who to chase.
- **Input:** WhatsApp text, UPI reference strings, voice notes (Hindi/English/Hinglish), bank/UPI CSV statement upload.
- **Action:** Matches payment to invoice, applies credit-term rules, proposes mark-paid/partial/escalate, executes only after the owner taps Approve.
- **Proof:** Structured JSON log of every match, decision and approval.

Status: under construction. See `docs/ARCHITECTURE.md` and `docs/tickets/`.

License: MIT. Superlinked has permission to republish this project as an example.
