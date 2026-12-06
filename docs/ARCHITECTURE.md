# Architecture

```
WhatsApp (Twilio) ──webhook──> app/api/webhook.py ──> app/pipeline.py
                                                         │
     voice ──> Transcriber (SIE speech-to-text)          │
     text  ──> PaymentExtractor (SIE extract, GLiNER) ───┤
                InvoiceMatcher (SIE encode + score) ─────┤
                RuleEngine.decide (pure, JSON rules) ──────┤
                Store (SQLite) <─────────────────────────┤
                Messenger: owner approval buttons / customer reply in their language
Statement CSV ──> app/statement.py ──> same matcher + rules
Every step ──> LogRecord (spec 5.8) ──> /logs dashboard
```

Rules:
- `app/domain.py` holds the types, `app/ports.py` the seams. Adapters live behind ports, so slices build in parallel.
- `RuleEngine.decide` (app/rules.py) is pure and deterministic. No model reads or rewrites the rules.
- Nothing that closes an invoice or writes off money runs before an Approve from the owner's number.
- Low match confidence or an ambiguous top-2 means ask the customer, never guess.

SIE usage (load-bearing):
| Step | Primitive | Default model (config) |
|---|---|---|
| amount / invoice / UPI ref / payer / date | `extract` | `SIE_EXTRACT_MODEL` (`fastino/gliner2-large-v1`; `urchade/gliner_multi-v2.1` missed spans live, `.prove-it/sie-live-extractor.txt`) |
| voice notes | `extract` (audio) | `SIE_STT_MODEL` (Whisper large-v3-turbo; Parakeet has no Hindi) |
| payer/narration vs invoice embedding | `encode` | `SIE_EMBED_MODEL` (`BAAI/bge-m3`) |
| candidate rerank + confidence | `score` | `SIE_RERANK_MODEL` (`Qwen/Qwen3-Reranker-0.6B`; `BAAI/bge-reranker-v2-m3` is not on SIE Serverless) |

Money safety (where each guarantee lives):
- Only `Pipeline.handle_owner_reply` calls `Store.apply_payment`, after `Store.resolve_approval` moved the approval out of PENDING.
- One bank credit (UPI RRN / UTR) backs at most one applied approval: `Store.claim_payment_ref`, taken after resolve.
- Never more than the bank credit: `Pipeline._within_bank_credit`. Duplicates with new evidence supersede: `Pipeline._supersede`.
- Admin surfaces: onboarding form, `/statements`, `/logs`, `/approvals`, guarded by `app/api/auth.py`.
