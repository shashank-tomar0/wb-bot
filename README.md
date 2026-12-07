# WhatsApp Receivables Reconciliation Agent

- **Workflow:** Accounts/collections person at a small distributor or manufacturer who matches payments to invoices by eye across WhatsApp and bank statements and decides who to chase.
- **Input:** WhatsApp text, UPI reference strings, voice notes (Hindi/English/Hinglish), bank/UPI CSV statement upload.
- **Action:** Matches payment to invoice, applies credit-term rules, proposes mark paid / mark partial / ask the customer / flag a mismatch, executes only after the owner approves. Reminder tone comes from the overdue thresholds, but reminders are not sent proactively.
- **Proof:** Structured JSON log of every match, decision and approval. The demo shows a messy reference matched, one case where the agent asks, and one it holds back.

A customer tells the business on WhatsApp that they paid. The bot pulls the amount, invoice number, UPI reference and
payer name out of the message (or voice note), checks a UPI reference against the uploaded bank statement, ranks the
open invoices, and applies the business's stored rules. Anything that changes an invoice waits for the owner to
choose Approve, Reject or Needs info. The customer gets a reply in the language they wrote in. Every step is written to
an audit log.

To run the live demo from a clean clone, follow `docs/RUNBOOK.md`. The scripted demo needs no keys:
`uv run python demo/run_demo.py --offline`.

## Architecture

```
Customer WhatsApp
   ├─ webhook POST /twilio/whatsapp  app/api/webhook.py     (modes twilio, twilio_trial; signature check)
   ├─ TwilioPoller                   app/channels/twilio_poller.py  (mode twilio_poll; lists inbound via REST)
   └─ web chat POST /chat/{phone}/send  app/api/chat.py     (simulated message, marked "(web)")
          │
          v
   InboundHandler  app/inbound.py   MessageSid dedupe, chat log line, owner reply or customer message
          │
          v
   Pipeline  app/pipeline.py
     voice note ──> SieTranscriber   app/sie/transcriber.py   SIE extract (audio)
     text       ──> SieExtractor     app/sie/extractor.py     SIE extract (GLiNER2 spans)
     UPI ref    ──> Store.find_statement_credit               bank row from the uploaded statement
                ──> SieMatcher       app/sie/matcher.py       SIE encode shortlist, SIE score rerank
                ──> RuleEngine       app/rules.py             pure Python over the stored rules JSON
                ──> Replies          app/replies.py           fixed templates: hi / en / hinglish
                ──> Messenger        app/channels/            owner approval prompt, customer reply
                ──> SqliteStore      app/store.py             invoices, approvals, audit_log, chat, outbox

Owner, browser (admin token):  /onboarding  /statements  /approvals  /logs  /logs.json  /chat
```

The messenger depends on `WHATSAPP_MODE` (next section). `app/domain.py` holds the types and `app/ports.py` the
interfaces between modules. `app/main.py` wires the production adapters. `docs/ARCHITECTURE.md` has the module map and
the money-safety map.

## Delivery modes

`WHATSAPP_MODE` picks how messages reach the customer and the owner. The pipeline, rules and approval checks are the
same in all three modes.

| Mode | Inbound | Outbound | Messenger |
|---|---|---|---|
| `twilio` (default) | Twilio webhook to `/twilio/whatsapp` | Twilio REST API, approval prompt with buttons | `TwilioMessenger` |
| `twilio_trial` | Twilio webhook to `/twilio/whatsapp` | Held in the outbox, returned as TwiML replies to the sender's next message | `OutboxMessenger` |
| `twilio_poll` | `TwilioPoller` lists inbound messages every `POLL_INTERVAL_S` (4 s) | Shown in the web chat at `/chat` | `ChatMessenger` |

Poll mode exists because of the Twilio trial account used for this build. On that account:

- REST sends are rejected with `HTTP 400 ... ContentSid Required` (`docs/evidence/twilio-send-test.txt`, line 24).
- The trial sender (`whatsapp:+17372508034`, joined with `join twilio-trial`) has no setting for an inbound webhook, so
  `twilio_trial` mode cannot receive anything either.
- The REST API does list the messages a phone sends to the trial sender (`docs/evidence/twilio-inbound.txt`, line 2).

So in poll mode a judge sends real WhatsApp messages (text or voice note) from their phone to the trial sender. The
poller picks them up within a few seconds and the pipeline handles them. The bot's replies and the owner's approval
prompt appear at `/chat`, under the customer's phone and the owner's phone. The owner approves or rejects on
`/approvals`, which goes through the same `Pipeline.handle_owner_reply` checks as a WhatsApp button tap. The customer
does not receive the replies on WhatsApp in this mode.

A paid Twilio account runs mode `twilio` with no code change: set `WHATSAPP_MODE=twilio`, point the sender's webhook
at `<PUBLIC_BASE_URL>/twilio/whatsapp`, and create the button template with
`uv run python -m scripts.create_approval_template`. This mode is covered by tests with a fake Twilio client. It has
not been run against a paid account in this project.

## Where SIE is used

| Step | SIE call | Default model (`app/config.py`) | Code |
|---|---|---|---|
| Voice note to text | `extract` with an audio item | `openai/whisper-large-v3-turbo` (`SIE_STT_MODEL`) | `app/sie/transcriber.py`, `SieTranscriber.transcribe` |
| Amount, invoice number, UPI reference, payer name, date from free text | `extract` with labels | `fastino/gliner2-large-v1` (`SIE_EXTRACT_MODEL`) | `app/sie/extractor.py`, `SieExtractor.extract` |
| Shortlist open invoices for a payment | `encode`, then cosine similarity | `BAAI/bge-m3` (`SIE_EMBED_MODEL`) | `app/sie/matcher.py`, `SieMatcher._shortlist` |
| Rank the shortlist and give a confidence | `score` | `Qwen/Qwen3-Reranker-0.6B` (`SIE_RERANK_MODEL`) | `app/sie/matcher.py`, `SieMatcher._rerank` |

Why these models: `BAAI/bge-reranker-v2-m3` is not served on SIE Serverless (`docs/evidence/sie-probe.txt`, line 4:
`Model 'BAAI/bge-reranker-v2-m3' not found`), so the reranker is `Qwen/Qwen3-Reranker-0.6B`.
On `maine 15000 bhej diya for invoice 2234`, `urchade/gliner_multi-v2.1` returned no entities and
`fastino/gliner2-large-v1` returned the amount and the invoice number (`docs/evidence/sie-extract-tuning.txt`, lines 1
and 17), so extraction uses `fastino/gliner2-large-v1`. Whisper was picked for speech because Parakeet has no Hindi.

Why each one carries weight:

- Speech-to-text is the only way a voice note gets read.
- `extract` is the only source of the payment fields. If SIE reports an error the message fails and the customer gets
  a "we are checking" reply. A regex fills a field only when SIE succeeded but found no span for it, and those
  entities are tagged `"source": "fallback"` in the log, so the log shows which values came from the model.
- `encode` and `score` do the fuzzy matching. When a message has no invoice number (demo cases 3 and 4), they decide
  which invoice it belongs to, and the rerank score is the confidence the rules compare against
  `match_confidence_threshold` and `ambiguity_margin`. Below the threshold, or with two candidates too close
  together, the bot asks the customer instead of picking one.
- When a message names an invoice number that exists, `SieMatcher` matches it directly with score 1.0 and does not call
  `encode` or `score` (demo cases 1, 2, 5 and 6).

The rules never go through a model. `RuleEngine.decide` in `app/rules.py` is plain Python over the rules JSON saved at
onboarding. The optional intent classifier and outgoing-message guard from spec section 6 are not built.

## Setup

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/). `ffmpeg` is needed only for voice notes in formats other than
ogg, mp3, m4a, wav and webm.

```sh
uv sync
cp .env.example .env    # then fill it in
uv run uvicorn app.main:app --port 8000
```

| Key | What it is |
|---|---|
| `SIE_API_KEY` | Superlinked SIE Serverless key from console.superlinked.com |
| `SIE_EXTRACT_MODEL`, `SIE_STT_MODEL`, `SIE_EMBED_MODEL`, `SIE_RERANK_MODEL` | Optional model overrides, defaults in the table above |
| `SIE_TIMEOUT_S` | Timeout per SIE call, default 10 |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio account. The token also verifies webhook signatures |
| `TWILIO_WHATSAPP_FROM` | Sender, default the sandbox `whatsapp:+14155238886`. The trial sender is `whatsapp:+17372508034` |
| `TWILIO_APPROVAL_CONTENT_SID` | `HX...` sid of the approval button template from `uv run python -m scripts.create_approval_template`. Empty means a text prompt |
| `WHATSAPP_MODE` | `twilio` (default), `twilio_trial` or `twilio_poll`. `.env.example` sets `twilio_poll` |
| `POLL_INTERVAL_S` | Seconds between polls in `twilio_poll` mode, default 4 |
| `PUBLIC_BASE_URL` | The public URL of the app, e.g. a cloudflared tunnel. Twilio signs webhooks against it, and an `https://` value makes the admin cookie Secure |
| `OWNER_PHONE` | Owner's WhatsApp number. Only messages from it count as approvals |
| `ADMIN_TOKEN` | Required for `/onboarding`, `/statements`, `/logs`, `/approvals`, `/chat` (header `X-Admin-Token`, or `?token=` once in a browser, which sets a cookie) |
| `BUSINESS_ID`, `DATABASE_PATH` | Defaults `biz_001` and `data/wb.sqlite3` |

`uv run python -m scripts.warm_sie` calls the extract, embed and rerank models once so the first message does not
wait for a cold model. It does not call the speech-to-text model.

Tests: `uv run pytest -q`. Live SIE and Twilio tests are marked `live` and skipped by default.

## How approvals gate money

- The only code that changes an invoice is `Store.apply_payment`, and the only caller is
  `Pipeline.handle_owner_reply` after the owner chose Approve (`app/pipeline.py`). The `/approvals` buttons call the
  same method with the owner's number.
- Mark paid and mark partial always create a pending approval, whatever the rules say. Invoice close and write-off
  approval are hardcoded to `True` in `BusinessRules` and are not form fields. This build has no write-off action.
- An approval moves out of pending once (`Store.resolve_approval` is a conditional SQL update), so a double tap, a
  Twilio retry or a late reply cannot apply a payment twice for the same approval.
- `InboundHandler` treats a message as an owner reply only when it comes from the owner's number. Anything else takes
  the customer path, so a customer cannot approve by sending an approval ref.
- Reject, Needs info and timeout leave the invoice untouched. Pending approvals are listed at `/approvals`, and held
  ones stay in the audit log at `/logs` with the owner's choice.
- While an approval is pending the customer only gets "we are checking, will confirm shortly". The paid or partial
  confirmation goes out after Approve.
- A low-confidence or ambiguous match creates no approval. The customer is asked which invoice, and the reply names
  only invoices on file for the sender's phone (`Pipeline._senders_candidates`).
- If the owner prompt cannot be sent, the approval is rejected by `system` at once, so nobody can approve a prompt the
  owner never saw (`Pipeline._create_approval`).
- One bank credit gets at most one pending approval. `Pipeline._request_approval` looks up a pending approval with the
  same UPI ref. If the new input adds nothing, it logs `duplicate_payment_ref`. If it brings a different amount or
  identifies the customer, `Pipeline._supersede` rejects the old approval as `system` and opens one with the merged
  evidence.
- When the customer's amount and the bank row differ, `RuleEngine.decide` returns `statement_amount_conflict` (flag
  mismatch, for the bank amount) and the owner prompt shows both amounts.
- On Approve, `Pipeline._still_fits` refuses the payment if the invoice balance changed since the request,
  `Pipeline._within_bank_credit` refuses more than the bank credit for that UPI ref, and `Pipeline._claim` binds the
  credit to the approval with `Store.claim_payment_ref`. A credit already applied through another approval is refused
  and logged as `payment_ref_already_applied`. `Store.apply_payment` checks the expected balance again inside its
  write transaction.

## Demo

`demo/run_demo.py` uploads the bank statement through `POST /statements`, then drives the five spec section 9 cases
(case 4 also as 4b, from an unknown sender), the owner Approve and Reject paths and a bank vs customer amount
conflict (case 6) through the real app with signed webhook posts. WhatsApp is never contacted; outgoing messages are
printed. `demo/README.md` explains both modes.

```sh
uv run python demo/run_demo.py --offline   # scripted SIE responses, no keys
uv run python demo/run_demo.py --live      # real SIE, needs SIE_API_KEY
```

Live run, 2026-12-07, real SIE Serverless with the models above (`docs/evidence/demo-live-2.txt`, lines 148-160, all
7 cases OK):

| Case | Input   | Lang     | Matched  | Conf | Rule                      | Owner   | Approval | Invoice after                | Reply    | SIE calls                        | Result |
|------|---------|----------|----------|------|---------------------------|---------|----------|------------------------------|----------|----------------------------------|--------|
| 1    | text    | hi       | INV-2234 | 1.00 | exact_match_close         | approve | approved | INV-2234 paid                | hi       | extract(text)                    | OK     |
| 2    | voice   | hi       | INV-2241 | 1.00 | exact_match_close         | approve | approved | INV-2241 paid                | hi       | extract(audio) extract(text)     | OK     |
| 3    | upi_ref | en       | INV-2250 | 1.00 | exact_match_close         | approve | approved | INV-2250 paid                | en       | extract(text) encode x4 score x2 | OK     |
| 4    | text    | hinglish | (asks)   | 1.00 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score    | OK     |
| 4b   | text    | hinglish | (asks)   | 1.00 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score    | OK     |
| 5    | text    | en       | INV-2262 | 1.00 | partial_payment_hold      | reject  | rejected | INV-2262 open                | en       | extract(text)                    | OK     |
| 6    | text    | en       | INV-2270 | 1.00 | statement_amount_conflict |         | pending  | INV-2270 open                | en       | extract(text)                    | OK     |

The offline run gives the same rows except the scripted confidences for case 3 (0.88) and cases 4 and 4b (0.71).
The captured outputs are in `docs/evidence/` (the demo phone number is masked).

- Case 1, Hindi text: `नमस्ते, मैंने 15000 रुपये भेज दिए हैं, बिल 2234 का`. The invoice number matches directly, the
  owner approves, the customer gets a Hindi confirmation.
- Case 2, Hindi voice note: `tests/fixtures/hindi_tts_payment.ogg`, Google TTS reading "मैंने इनवॉइस दो दो चार एक के लिए
  आठ हज़ार पाँच सौ रुपये भेज दिए हैं". Whisper writes `मैंने invoice 2-2-4-1 के लिए 8,500 रुपये भीज दिये हैं।`, and the
  extractor joins the spoken digits into `INV-2241`.
- Case 3, the messy reference: the customer sends only `UPI ref 412345678901`. The amount and the payer
  `MEERA GEN STR` come from the bank statement row, and `encode` plus `score` match it to "Meera General Stores". The
  statement upload had already opened an approval for that credit with no customer phone. The customer's message
  supersedes it with one approval for the same amount that carries the customer's phone. The owner approves once.
- Case 4, the agent asks: "Sharma ji ki taraf se 20000 bhej diya hai" fits Sharma Traders and Sharma Trading Co, both
  ₹20,000. Live, the top score was 1.00 and the second was within the 0.1 `ambiguity_margin`, so the bot does not
  pick one. One owner runs both shops from the same
  phone, so the reply lists both invoice ids. Case 4b sends the same message from a phone on file for no invoice, and
  the reply asks for the invoice number without naming any invoice.
- Case 5, the agent holds back: a ₹5,000 part payment on an ₹18,000 invoice goes to the owner, who rejects it, and the
  invoice stays open.
- Case 6, amount conflict: Patel Provisions says ₹3,500 but the bank row for its UPI ref shows ₹4,000. The owner prompt
  shows both amounts and the approval stays pending.

Other live evidence: `docs/evidence/sie-live-extractor.txt`, lines 1-7, has `gliner2-large-v1` returning the expected
amount, invoice, UPI ref and payer for seven Hindi, Hinglish and English messages. On line 2 (Devanagari, `बिल 2234`)
the regex fallback filled part of the result. These are single runs on a handful of messages, not an accuracy
measurement.

## Closest existing products

- Vyapar, Khatabook and Zoho Books send payment reminders over WhatsApp and SMS, often with a payment link, from the
  business's ledger. As far as their public feature pages show, a payment that arrives outside their payment links
  is recorded by hand. Zoho Books can also match bank-feed transactions to invoices with rules.
- Interakt and WATI are WhatsApp Business API inboxes with broadcasts and no-code chatbot flows. A bot built on them
  can collect a message, but it does not reconcile it against an invoice ledger.

What this does differently: it reads the customer's own payment message in the form they send it (Hindi, English or
Hinglish text, a bare UPI reference, a voice note), matches it to an open invoice by fuzzy name and reference
matching with a confidence score, asks the customer when the match is unclear, and changes the ledger only after the
owner approves. Each step is in a JSON audit log.

## Scope cuts (spec section 4)

- No bank or Account Aggregator integration (Setu, Finvu). Bank data comes from a CSV statement upload.
- No OCR. A UPI screenshot is not read; only its caption text, if any, goes through the pipeline.
- No conversational rule builder. Rules are set once on the `/onboarding` form and stored as JSON.
- Hindi and English (plus Hinglish, Hindi in Latin script) only.
- No proactive reminders. `RuleEngine.decide` picks a reminder tone from `escalation_thresholds_days` and the owner
  prompt shows it, but nothing sends reminders to customers.
- No payment gateway webhook (Razorpay, Cashfree). The extension point is a webhook that turns a gateway event into
  an `ExtractedPayment` and calls `Pipeline.handle_statement`, the same path a statement row takes.

## Known weak points

- UPI screenshots are not handled (see above).
- Bank and UPI data are simulated by CSV upload. The path to production is the Setu or Finvu Account Aggregator
  framework, or Razorpay or Cashfree payment webhooks.
- Rules come from a structured form, not free text. This is deliberate: misreading a rule here would change who gets
  paid.
- The live demo runs in `twilio_poll` mode on a trial account. Customers do not get replies on WhatsApp; the replies
  are on `/chat`. Messages arrive up to `POLL_INTERVAL_S` seconds late.
- Mode `twilio`, with real sends and approval buttons, has only been tested against a fake Twilio client.
- The trial sender keeps one phone connected at a time, so the owner approves on `/approvals` rather than from a
  second phone.
- Voice notes were tested live with one TTS recording, not with recorded human speech.
- Matching narrows to the sender's open invoices only when their phone is on file for exactly one customer name
  (`_senders_invoices`). A phone on file for several names, or for none, is matched against all open invoices.
- Approval timeouts are checked when the owner replies and when `/logs` or `/approvals` is loaded, not on a timer.
- The offline demo shows the app's behaviour given scripted SIE answers. How the real models score these cases is
  only shown by a live run.

## License

MIT, see `LICENSE`.

Superlinked has permission to republish this project as an example.
