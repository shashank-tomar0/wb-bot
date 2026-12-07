# Architecture

```
inbound:
  POST /twilio/whatsapp   app/api/webhook.py              modes twilio, twilio_trial: signature check, then the handler
  TwilioPoller            app/channels/twilio_poller.py   mode twilio_poll: lists inbound messages every POLL_INTERVAL_S
  POST /chat/{phone}/send app/api/chat.py                 any mode: a message typed on the web chat, marked "(web)"
        │
        v
  InboundHandler          app/inbound.py                  MessageSid dedupe, chat log line, owner reply or customer message
        │
        v
  Pipeline                app/pipeline.py
     voice ──> Transcriber      (SIE extract, audio)          app/sie/transcriber.py
     text  ──> PaymentExtractor (SIE extract, GLiNER2)        app/sie/extractor.py
     UPI ref ─> Store.find_statement_credit (bank row)
           ──> InvoiceMatcher   (SIE encode + score)          app/sie/matcher.py
           ──> RuleEngine.decide (pure, JSON rules)           app/rules.py
           ──> Replies          (fixed hi / en / hinglish)    app/replies.py
           ──> Messenger        (see the mode table)          app/channels/
           ──> Store            (SQLite)                      app/store.py

Statement CSV ──> POST /statements ──> app/statement.py (no SIE) ──> Pipeline.handle_statement ──> same matcher + rules
Owner, browser ──> /approvals buttons ──> Pipeline.handle_owner_reply
Every step ──> LogRecord (spec 5.8 + step, rule_reason) ──> audit_log table ──> /logs, /logs.json
```

## Modules

| Module | What it does |
|---|---|
| `app/domain.py` | Types: `Invoice`, `BusinessRules`, `ExtractedPayment`, `Decision`, `ApprovalRecord`, `LogRecord` |
| `app/ports.py` | Interfaces between modules: `Store`, `Messenger`, `PaymentExtractor`, `Transcriber`, `InvoiceMatcher`, `DecisionEngine`, `ReplyWriter` |
| `app/main.py` | `create_app`: picks the messenger by `WHATSAPP_MODE`, builds the `Pipeline`, one `InboundHandler` shared by the poller and `/chat`, starts the poller thread in the app lifespan, mounts every router |
| `app/inbound.py` | `InboundHandler.handle(params)` takes Twilio form fields from any source. `claim` marks the MessageSid seen (`Store.mark_inbound_seen`); `process` records the inbound chat line, sends a message from the owner's number to `Pipeline.handle_owner_reply` and anything else to `Pipeline.handle_customer_message`. Failures become an `error` log record and a "we are checking" reply |
| `app/api/webhook.py` | Twilio webhook. Checks the signature against `PUBLIC_BASE_URL`, then builds its own `InboundHandler` on the same pipeline. Mode `twilio` answers empty TwiML and processes in a background task. Mode `twilio_trial` processes first and answers with the sender's held outbox messages as TwiML |
| `app/channels/twilio_poller.py` | `TwilioPoller.poll_once` lists messages sent to `TWILIO_WHATSAPP_FROM` since 10 minutes before start, skips outbound messages and `join <keyword>`, maps each to webhook form fields (media URLs included) and calls the handler. After a successful poll the window moves to 10 minutes before that poll; the overlap is safe because MessageSid is deduped. `run` loops until stopped; an outage is logged once as `poll_error` when it starts and once as `poll_recovered` (with `failed_polls`) when it ends |
| `app/channels/twilio_messenger.py` | Mode `twilio`: REST sends, the approval template with Approve / Reject / Needs info buttons, owner reply parsing, media download |
| `app/channels/outbox_messenger.py` | Mode `twilio_trial`: every outgoing message goes to the Store outbox (`enqueue_outbound`) until the webhook returns it |
| `app/channels/chat_messenger.py` | Mode `twilio_poll`: every outgoing message becomes an "out" line in the Store chat log (`record_chat`). Voice notes uploaded on the web chat are kept in memory and served by `download_media` |
| `app/api/chat.py` | `/chat` list of conversations, `/chat/{phone}` conversation (reloads every 4 s), `/chat/{phone}/send` form that builds Twilio-style params and calls the handler |
| `app/api/dashboard.py` | `/statements` upload, `/logs`, `/logs.json`, `/approvals` cards and their Approve / Reject / Need more info buttons |
| `app/api/onboarding.py` | `/onboarding` rules form and invoice CSV upload |
| `app/api/auth.py` | Admin token guard for every admin page: header `X-Admin-Token`, the `wb_admin` cookie, or `?token=` once (sets the cookie and redirects) |
| `app/statement.py` | Bank CSV parser, credit rows only, no SIE |
| `app/store.py` | `SqliteStore`: rules, invoices, approvals, audit_log, inbound_seen, statement_credits, payment_claims, outbox, chat |

| `WHATSAPP_MODE` | Inbound | Messenger |
|---|---|---|
| `twilio` | webhook | `TwilioMessenger` |
| `twilio_trial` | webhook | `OutboxMessenger` |
| `twilio_poll` | `TwilioPoller` (only when Twilio credentials are set) | `ChatMessenger` |

The webhook and `/chat` are mounted in every mode.

## Rules

- `app/domain.py` holds the types, `app/ports.py` the seams. Adapters live behind ports.
- `RuleEngine.decide` (`app/rules.py`) is pure and deterministic. No model reads or rewrites the rules.
- Nothing that changes an invoice runs before an Approve from the owner's number.
- Low match confidence or an ambiguous top two means ask the customer, never guess.

## SIE usage

| Step | Primitive | Default model (config) |
|---|---|---|
| amount / invoice / UPI ref / payer / date | `extract` | `SIE_EXTRACT_MODEL` (`fastino/gliner2-large-v1`; `urchade/gliner_multi-v2.1` missed spans live, `docs/evidence/sie-extract-tuning.txt`) |
| voice notes | `extract` (audio) | `SIE_STT_MODEL` (`openai/whisper-large-v3-turbo`; Parakeet has no Hindi) |
| payer/narration vs invoice embedding | `encode` | `SIE_EMBED_MODEL` (`BAAI/bge-m3`) |
| candidate rerank + confidence | `score` | `SIE_RERANK_MODEL` (`Qwen/Qwen3-Reranker-0.6B`; `BAAI/bge-reranker-v2-m3` is not on SIE Serverless, `docs/evidence/sie-probe.txt`) |

An invoice number that names an open invoice is matched directly with score 1.0, without `encode` or `score`.

## Money safety

| Guarantee | Where |
|---|---|
| Only an owner Approve changes an invoice | `Store.apply_payment` has one caller, `Pipeline.handle_owner_reply`, after `Store.resolve_approval` succeeded with `APPROVED` |
| Only the owner's number approves | `InboundHandler.process` routes to owner replies only for the owner's number; `handle_owner_reply` logs `owner_reply_refused` for any other sender. `/approvals` buttons pass `rules.owner_phone` |
| An approval is answered once | `Store.resolve_approval` is `UPDATE ... WHERE status = 'pending'`; a second reply logs `approval_not_pending` |
| Mark paid and mark partial always need approval | `_needs_approval` in `app/pipeline.py` treats both as gated whatever `requires_approval` says; `BusinessRules` hardcodes invoice-close and write-off approval to `True` |
| An unseen prompt cannot be approved | `Pipeline._create_approval` rejects the approval as `system` if the owner prompt fails to send |
| Expired approvals cannot be approved | `Pipeline.expire_approvals` runs before each owner reply and on `/approvals` and `/logs` loads |
| The invoice still matches the approved numbers | `Pipeline._still_fits` before applying; `Store.apply_payment(expected_balance=...)` checks again inside the write transaction (`BalanceChangedError`, logged as `stale_decision`) |
| Never more than the bank credited | `Pipeline._within_bank_credit` against the stored statement row for the UPI ref (`amount_exceeds_bank_credit`) |
| One bank credit moves money once | `Pipeline._claim` calls `Store.claim_payment_ref` after resolve; a ref already claimed by another approval that is pending or approved is refused (`payment_ref_already_applied`) |
| One pending approval per bank credit | `Pipeline._request_approval` finds the pending approval for the ref; `Pipeline._supersede` replaces it when the new input changes the amount or names the customer, otherwise `duplicate_payment_ref` |
| Bank rows cannot be rewritten | `Store.save_statement_credits` keeps the first row per UPI ref; a re-upload with another amount logs `statement_credit_conflict` |
| A message is processed once | `Store.mark_inbound_seen` on the MessageSid, in `InboundHandler.claim`, for webhook, poller and web chat alike |
