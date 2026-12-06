# WhatsApp Receivables Reconciliation Agent

- **Workflow:** Accounts/collections person at a small distributor or manufacturer who matches payments to invoices by eye across WhatsApp and bank statements and decides who to chase.
- **Input:** WhatsApp text, UPI reference strings, voice notes (Hindi/English/Hinglish), bank/UPI CSV statement upload.
- **Action:** Matches payment to invoice, applies credit-term rules, proposes mark paid / mark partial / ask the customer / flag a mismatch, executes only after the owner taps Approve. Reminder tone comes from the overdue thresholds, but reminders are not sent proactively.
- **Proof:** Structured JSON log of every match, decision and approval. The demo shows a messy reference matched, one case where the agent asks, and one it holds back.

A customer tells the business on WhatsApp that they paid. The bot pulls the amount, invoice number, UPI reference and
payer name out of the message (or voice note), checks a UPI reference against the uploaded bank statement, ranks the
open invoices, and applies the business's stored rules. Anything that changes an invoice goes to the owner's own
WhatsApp as an Approve / Reject / Needs info prompt. The customer hears back in the language they wrote in. Every step
is written to an audit log.

## Architecture

```
Customer WhatsApp ──Twilio webhook──> app/api/webhook.py ──> app/pipeline.py
                                      (signature check,          │
                                       MessageSid dedupe)        │
   voice note ──> SieTranscriber      app/sie/transcriber.py ────┤  SIE extract (audio)
   text       ──> SieExtractor        app/sie/extractor.py ──────┤  SIE extract (GLiNER spans)
   UPI ref    ──> bank credit lookup  Store.find_statement_credit┤
              ──> SieMatcher          app/sie/matcher.py ────────┤  SIE encode shortlist, SIE score rerank
              ──> RuleEngine.decide   app/rules.py ──────────────┤  pure, reads the stored rules JSON
              ──> Replies             app/replies.py ────────────┤  fixed templates: hi / en / hinglish
              ──> SqliteStore         app/store.py <─────────────┘
                                                                 │
   owner approval prompt ──> owner's WhatsApp ──Approve──> Pipeline.handle_owner_reply ──> Store.apply_payment
   customer reply        ──> customer's WhatsApp

Owner, browser:  /onboarding (rules form, invoice CSV)   app/api/onboarding.py
                 /statements (bank CSV upload)           app/api/dashboard.py, app/statement.py parses the CSV
                                                         (no SIE), then each credit row goes through SieMatcher
                 /logs, /logs.json, /approvals           app/api/dashboard.py
Every step ──> LogRecord (spec 5.8 fields + step) ──> audit_log table
```

`app/domain.py` holds the types and `app/ports.py` the interfaces between modules. `app/main.py` wires the production
adapters. More detail is in `docs/ARCHITECTURE.md`.

## Where SIE is used

| Step | SIE call | Default model (`app/config.py`) | Code |
|---|---|---|---|
| Voice note to text | `extract` with an audio item | `openai/whisper-large-v3-turbo` (`SIE_STT_MODEL`) | `app/sie/transcriber.py`, `SieTranscriber.transcribe` |
| Amount, invoice number, UPI reference, payer name, date from free text | `extract` with labels | `fastino/gliner2-large-v1` (`SIE_EXTRACT_MODEL`) | `app/sie/extractor.py`, `SieExtractor.extract` |
| Shortlist open invoices for a payment | `encode`, then cosine similarity | `BAAI/bge-m3` (`SIE_EMBED_MODEL`) | `app/sie/matcher.py`, `SieMatcher._shortlist` |
| Rank the shortlist and give a confidence | `score` | `Qwen/Qwen3-Reranker-0.6B` (`SIE_RERANK_MODEL`) | `app/sie/matcher.py`, `SieMatcher._rerank` |

Why these models: `BAAI/bge-reranker-v2-m3` is not served on SIE Serverless, so the reranker is
`Qwen/Qwen3-Reranker-0.6B`. `urchade/gliner_multi-v2.1` missed spans in live tests, so extraction uses
`fastino/gliner2-large-v1`.

What live runs have shown so far (evidence files under `.prove-it/`, kept out of git):

- `.prove-it/sie-live-extractor.txt` lines 1-7: `gliner2-large-v1` on seven Hindi, Hinglish and English messages
  returned the expected amount, invoice, UPI ref and payer for all seven. On line 2 (Devanagari, `बिल 2234`) the regex
  fallback filled part of the result (`src=['fallback', 'sie']`).
- `.prove-it/sie-whisper-tts.txt` lines 1-2: Whisper transcribed the Hindi TTS voice note
  (`tests/fixtures/hindi_tts_payment.ogg`) as `मैंने invoice 2-2-4-1 के लिए 8,500 रुपये भीज दिये हैं।`. The amount
  came out right (8500), but the spoken invoice number came out as `INV-2` instead of `INV-2241`. WB-36 (open)
  fixes this.
- `.prove-it/demo-live-1.txt` lines 164-175: the first live demo run passed cases 1, 3, 4, 4b, 5 and 6 and failed
  case 2. That run still used the older `hinglish_payment.ogg` fixture, and its transcript gave the reranker an
  empty query, which Qwen3 rejects (`Qwen2FlashCrossEncoder requires text input`, line 24). WB-36 also covers that.

These are single runs on a handful of messages. They are not an accuracy measurement.

Why each one carries weight:

- Speech-to-text is the only way a voice note gets read. Whisper was picked because Parakeet has no Hindi.
- `extract` is the only source of the payment fields. If SIE reports an error the message fails and the customer gets
  a "we are checking" reply. A regex fills a field only when SIE succeeded but found no span for it, and those
  entities are tagged `"source": "fallback"` in the log, so the log shows which values came from the model.
- `encode` and `score` do the fuzzy matching. When a message has no invoice number (demo cases 3 and 4), they decide
  which invoice it belongs to, and the rerank score is the confidence the rules compare against
  `match_confidence_threshold` and `ambiguity_margin`. Below the threshold, or with two candidates too close
  together, the bot asks the customer instead of picking one.
- When a message names an invoice number that exists, `SieMatcher` matches it directly with score 1.0 and does not call
  `encode` or `score` (demo cases 1 and 5, and case 2 once WB-36 merges).

The rules themselves never go through a model. `RuleEngine.decide` in `app/rules.py` is plain Python over the rules
JSON saved at onboarding. The optional intent classifier and outgoing-message guard from spec section 6 are not built.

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
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio account. The token also verifies webhook signatures |
| `TWILIO_WHATSAPP_FROM` | Sender, default the sandbox `whatsapp:+14155238886` |
| `TWILIO_APPROVAL_CONTENT_SID` | `HX...` sid of the approval button template from `uv run python -m scripts.create_approval_template`. Empty means a text prompt |
| `PUBLIC_BASE_URL` | The public URL Twilio posts to, e.g. a cloudflared tunnel |
| `OWNER_PHONE` | Owner's WhatsApp number. Only replies from it can approve |
| `ADMIN_TOKEN` | Required for `/onboarding`, `/statements`, `/logs`, `/approvals` (header `X-Admin-Token` or `?token=`) |
| `BUSINESS_ID`, `DATABASE_PATH` | Defaults `biz_001` and `data/wb.sqlite3` |

Twilio sandbox and tunnel steps are in `demo/README.md`. Tests: `uv run pytest -q` (live SIE/Twilio tests are marked
`live` and skipped by default).

## How approvals gate money

- The only code that changes an invoice is `Store.apply_payment`, and the only caller is
  `Pipeline.handle_owner_reply` after the owner chose Approve (`app/pipeline.py`).
- Mark paid and mark partial always create a pending approval, whatever the rules say. Invoice close and write-off
  approval are hardcoded to `True` in `BusinessRules` and are not form fields. This build has no write-off action.
- An approval moves out of pending exactly once (`Store.resolve_approval` is a conditional SQL update), so a double
  tap, a Twilio retry or a late reply cannot apply a payment twice for the same approval.
- The webhook treats a message as an owner reply only when it comes from the owner's number. Anything else takes
  the customer path, so a customer cannot approve by sending an approval ref.
- Reject, Needs info and timeout leave the invoice untouched. Pending approvals are listed at `/approvals`, and held
  ones stay in the audit log at `/logs` with the owner's choice.
- While an approval is pending the customer only gets "we are checking, will confirm shortly". The paid or partial
  confirmation goes out after Approve.
- A low-confidence or ambiguous match creates no approval at all. The customer is asked which invoice.
- One bank credit gets at most one pending approval (`app/pipeline.py`). `Pipeline._request_approval` looks up a
  pending approval with the same UPI ref (`_pending_for_ref`). If the new input adds nothing, it logs
  `duplicate_payment_ref` and leaves the existing approval alone. If it brings a different amount or the bank amount,
  `Pipeline._supersede` rejects the old approval as `system`, opens one with the merged evidence and tells the owner
  which approval replaced which. If it only identifies the customer behind a statement-row approval, the supersede
  happens without that notice (reason `customer_identified`), so the customer gets the paid confirmation on Approve.
- When the customer's amount and the bank row differ, `RuleEngine.decide` returns `statement_amount_conflict` (flag
  mismatch, for the bank amount) and the owner prompt shows both amounts.
- On Approve, `Pipeline._within_bank_credit` refuses to apply more than the bank credit for that UPI ref, and
  `Pipeline._claim` binds the credit to the approval with `Store.claim_payment_ref` only after `resolve_approval`
  succeeded. A credit already applied through another approval is refused and logged as
  `payment_ref_already_applied`, so one bank credit moves money once.

## Demo

`demo/run_demo.py` uploads the bank statement through `POST /statements`, then drives the five spec section 9 cases
(case 4 also as 4b, from an unknown sender), the owner Approve and Reject paths and a bank vs customer amount
conflict (case 6) through the real app.
See `demo/README.md` for both modes and the WhatsApp sandbox setup.

```sh
uv run python demo/run_demo.py --offline   # scripted SIE responses, no keys
uv run python demo/run_demo.py --live      # real SIE, needs SIE_API_KEY
```

Offline run on this branch (SIE responses scripted in `demo/scripted_sie.json`, no model ran). Case 2 shows `DIFF`
until WB-36 merges, because the extractor turns the transcript's `2-2-4-1` into `INV-2`:

| Case | Input   | Lang     | Matched  | Conf | Rule                      | Owner   | Approval | Invoice after                | Reply    | SIE calls                                    | Result |
|------|---------|----------|----------|------|---------------------------|---------|----------|------------------------------|----------|----------------------------------------------|--------|
| 1    | text    | hi       | INV-2234 | 1.00 | exact_match_close         | approve | approved | INV-2234 paid                | hi       | extract(text)                                | OK     |
| 2    | voice   | hi       | (asks)   | 0.02 | low_confidence_ask        | approve | none     | INV-2241 open                | hi       | extract(audio) extract(text) encode x2 score | DIFF   |
| 3    | upi_ref | en       | INV-2250 | 0.88 | exact_match_close         | approve | approved | INV-2250 paid                | en       | extract(text) encode x4 score x2             | OK     |
| 4    | text    | hinglish | (asks)   | 0.71 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score                | OK     |
| 4b   | text    | hinglish | (asks)   | 0.71 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score                | OK     |
| 5    | text    | en       | INV-2262 | 1.00 | partial_payment_hold      | reject  | rejected | INV-2262 open                | en       | extract(text)                                | OK     |
| 6    | text    | en       | INV-2270 | 1.00 | statement_amount_conflict |         | pending  | INV-2270 open                | en       | extract(text)                                | OK     |

Live run on this branch, 2026-12-07 (real SIE Serverless with the models above, WhatsApp printed, not sent):

| Case | Input   | Lang     | Matched  | Conf | Rule                      | Owner   | Approval | Invoice after                | Reply    | SIE calls                                    | Result |
|------|---------|----------|----------|------|---------------------------|---------|----------|------------------------------|----------|----------------------------------------------|--------|
| 1    | text    | hi       | INV-2234 | 1.00 | exact_match_close         | approve | approved | INV-2234 paid                | hi       | extract(text)                                | OK     |
| 2    | voice   | hi       | INV-2241 | 1.00 | exact_match_close         | approve | approved | INV-2241 paid                | hi       | extract(audio) extract(text) encode x2 score | DIFF   |
| 3    | upi_ref | en       | INV-2250 | 1.00 | exact_match_close         | approve | approved | INV-2250 paid                | en       | extract(text) encode x4 score x2             | OK     |
| 4    | text    | hinglish | (asks)   | 1.00 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score                | OK     |
| 4b   | text    | hinglish | (asks)   | 1.00 | low_confidence_ask        |         | none     | INV-2255 open, INV-2256 open | hinglish | extract(text) encode x2 score                | OK     |
| 5    | text    | en       | INV-2262 | 1.00 | partial_payment_hold      | reject  | rejected | INV-2262 open                | en       | extract(text)                                | OK     |
| 6    | text    | en       | INV-2270 | 1.00 | statement_amount_conflict |         | pending  | INV-2270 open                | en       | extract(text)                                | OK     |

Case 2 is a Hindi voice note (`tests/fixtures/hindi_tts_payment.ogg`, Google TTS reading "मैंने इनवॉइस दो दो चार एक
के लिए आठ हज़ार पाँच सौ रुपये भेज दिए हैं"). Offline, the transcript and extract spans are the ones live SIE returned
for that file (`2-2-4-1` as the invoice number, `8,500` as the amount). The extractor must join the spoken digits into
`INV-2241`, which then matches directly. Until WB-36 merges it produces `INV-2`, and case 2 is `DIFF` in both modes.
Offline, the `INV-2 | 8500.0` query falls to the scripted default score and the bot asks the customer. In the live
run above, the Qwen3 reranker scored INV-2241 at 1.00 on that query (its balance is ₹8,500), so the owner approved and
the invoice was paid, but the match came from the amount, not the spoken invoice number.
Case 3 is the messy reference: the customer sends only `UPI ref 412345678901`, the amount and payer `MEERA GEN STR`
come from the bank statement row, and the match is to "Meera General Stores". The statement upload already opened an
approval for that credit, with no customer phone. The customer's message supersedes it: the statement-row approval
is rejected by `system` (reason `customer_identified`) and one approval for the same amount opens with the customer
attached. The owner approves once, the invoice is paid and the customer gets the paid confirmation. The run checks
that the ref ends with one live approval, one payment applied and the one superseded approval (printed per case and
in `demo/out/log.json`). Case 4 asks: "Sharma ji" fits Sharma Traders and Sharma Trading Co, both for
₹20,000, and one owner runs both shops from the same phone, so the reply lists both invoice ids. Case 4b sends the
same message from a phone that is on file for no invoice: the reply asks for the invoice number and names no invoice.
Case 5 holds back: a ₹5,000 part payment on an ₹18,000 invoice goes to the owner, who rejects it, and the invoice
stays open. Case 6 is the amount conflict: Patel Provisions says ₹3,500
but the bank row for its UPI ref shows ₹4,000. The statement-row approval is superseded by a `statement_amount_conflict`
approval whose prompt shows both amounts, and it stays pending.

## Closest existing products

- Vyapar, Khatabook and Zoho Books send payment reminders over WhatsApp and SMS, often with a payment link, from the
  business's ledger. As far as their public feature pages show, a payment that arrives outside their payment links
  is recorded by hand. Zoho Books can also match bank-feed transactions to invoices with rules.
- Interakt and WATI are WhatsApp Business API inboxes with broadcasts and no-code chatbot flows. A bot built on them
  can collect a message, but it does not reconcile it against an invoice ledger.

What this does differently: it reads the customer's own payment message in the form they send it (Hindi, English or
Hinglish text, a bare UPI reference, a voice note), matches it to an open invoice by fuzzy name and reference
matching with a confidence score, asks the customer when the match is unclear, and changes the ledger only after the
owner approves on WhatsApp. Each step is in a JSON audit log.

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

- UPI screenshots are not handled at all (see above).
- Bank and UPI data are simulated by CSV upload. The path to production is the Setu or Finvu Account Aggregator
  framework, or Razorpay or Cashfree payment webhooks.
- Rules come from a structured form, not free text. This is deliberate: misreading a rule here would change who gets
  paid.
- Fixed by WB-24: the "which invoice?" reply used to list every shortlisted invoice id, including other customers'.
  `Pipeline._senders_candidates` now names only shortlisted invoices whose customer phone is the sender's, and asks
  for the invoice number when there are none (demo cases 4 and 4b).
- Fixed by WB-26: a customer's message for a credit with a pending statement-row approval used to join it as
  `duplicate_payment_ref`, so after Approve the customer got no paid confirmation. It now supersedes that approval
  with one that carries the customer's phone (demo case 3).
- Matching narrows to the sender's open invoices only when their phone is on file for exactly one customer name
  (`_senders_invoices`). A phone on file for several names, or for none, is matched against all open invoices.
- Approval timeouts are checked when the owner replies and when `/logs` or `/approvals` is loaded, not on a timer.
- The offline demo shows the app's behaviour given scripted SIE answers. How the real models score these cases is
  only shown by a live run.

## License

MIT, see `LICENSE`.

Superlinked has permission to republish this project as an example.
