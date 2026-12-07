# Pitch and live demo script

Infer-a-Thon (Superlinked x GeekRoom), Track 1, Agentic Businesses in India.

## The 2-minute pitch (read aloud while recording)

**Problem (20 s).** A small distributor in India gets paid over UPI, and the customer says so on WhatsApp: "maine 15000 bhej
diya, bill 2234". Someone in accounts reads every message, opens the bank statement, finds the payment by eye, and marks the
invoice paid. Names don't match ("MEERA GEN STR" vs "Meera General Stores"), people pay part, people send voice notes in
Hindi, and a mistake means chasing a customer who already paid, or closing an invoice that wasn't.

**What we built (25 s).** A receivables agent on the business's WhatsApp number. It reads text, UPI references and voice notes
in Hindi, English and Hinglish, matches each payment to the right open invoice and checks it against the bank statement. It
never closes an invoice on its own: every money decision goes to the owner, who approves with one tap. Then the customer gets
a confirmation in their own language.

**How SIE is load-bearing (25 s).** Every model step runs on the Superlinked Inference Engine:
- Whisper large-v3-turbo transcribes the voice note.
- GLiNER2 pulls out the amount, invoice number, UPI reference and payer.
- bge-m3 shortlists the open invoices and Qwen3-Reranker scores them.

Take SIE away and nothing gets matched. The decision itself is not left to a model: it is fixed rules the owner set once,
stored as JSON.

**Why you can trust it (25 s).** It asks when it isn't sure: two similar shop names mean a question back, not a guess. It holds
back when the numbers disagree: if the customer says Rs 3,500 and the bank shows Rs 4,000, the owner sees both, and Approve
records nothing until it's resolved. One bank credit can pay one invoice once, even if the owner taps twice or two people
approve at the same moment. Every step is a structured JSON record.

**Close (15 s).** Closest products are Vyapar, Khatabook, Zoho Books and WhatsApp CRMs like Interakt and WATI. They send
reminders or match bank feeds with rules. We match the customer's own WhatsApp words, voice included, against the bank, with
confidence scores and an approval gate. Open source, MIT.

## Live demo on the phone (the 5 spec cases plus the ones you must show)

Send from the tester phone to **+1 737 250 8034** (Twilio trial). Show **Conversations** for the bot's reply (about 5-10 s)
and **Approvals** for the owner's decision. The invoices below carry the tester's number.

| # | Spec requirement | Send this | What to show | Owner taps |
|---|---|---|---|---|
| 1 | Text, Hindi, partial reference matched | `मैंने बिल 2234 के लिए 15000 रुपये भेज दिए` | Hindi "checking" reply; card INV-2234 Rajesh Traders, Rs 15,000, Mark paid | **Approve**, then send `ok`: Hindi "paid and closed" |
| 2 | Voice note (third input format) | voice: *"मैंने बिल 2262 के लिए 18000 रुपये भेज दिए"* | Voice line in the chat; card INV-2262 Bansal Agencies, Rs 18,000 | **Approve** |
| 3 | UPI reference, English, matched against the bank statement CSV | `Paid via UPI ref 412398765432` | Card INV-2280 Verma Electricals: the customer's message replaces the bank-row approval; Bank credit Rs 7,500 | **Approve**: one payment, customer confirmed |
| 4 | **Asks instead of guessing** | `Sharma ko 20000 bheje` | Reply asks INV-2255 or INV-2256 (two similar shops, same amount); no approval | nothing |
| 5 | **Holds back** (partial payment) | `INV-2255 ke liye 5000 bheje` | Card: Mark part paid, Rs 5,000 of Rs 20,000 | **Reject**: invoice stays open |
| + | Bank vs customer disagree (already on Approvals) | (seeded) | Patel Provisions: Customer says Rs 3,500, Bank statement shows Rs 4,000, "Approving records nothing" | show, don't tap |
| + | Structured JSON log | | **Audit log**: open one row's JSON (timestamp, extracted fields, match confidence, rule applied, decision, approval, approver, message sent) | |

Before recording:
1. Run `uv run python -m scripts.warm_sie`, so the first message doesn't wait on a cold model.
2. On the phone, send `hi` once. The trial sender talks only to a joined phone.
3. Open Overview and point out the figures: Collected today, Open balance and Overdue are computed from the store.

## What is honest to say if asked
- WhatsApp replies show in the web Conversations view because the Twilio trial account cannot send WhatsApp messages (REST
  sends are rejected, `docs/evidence/twilio-send-test.txt`). Inbound WhatsApp is real. On a paid account, `WHATSAPP_MODE=twilio`
  sends replies and approval buttons on WhatsApp with no code change; that mode is built but has not run end to end.
- Bank data comes from a CSV upload (scope cut). The production path is the Account Aggregator framework (Setu/Finvu) or a
  Razorpay/Cashfree webhook.
- Screenshot OCR and proactive reminders are not built.
- Seeded figures on the Overview come from real flows through the app with real SIE: setup form, statement upload, three
  messages sent through the web chat form (marked "(web)" in Conversations), and owner decisions on Approvals.
