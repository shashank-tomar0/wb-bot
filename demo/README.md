# Demo

`demo/run_demo.py` runs the five cases from spec section 9 (case 4 twice: 4 from the phone on file
for both Sharma invoices, 4b from an unknown phone), plus one owner Approve, one owner Reject and a bank vs customer
amount conflict (case 6), through the real app. It builds the FastAPI app with `create_app`, posts signed Twilio webhook requests to `/twilio/whatsapp` with
FastAPI's `TestClient`, and uses the real `SqliteStore` (a temp file), `RuleEngine`, `Replies` and the SIE adapters in
`app/sie/`. WhatsApp is not contacted. A demo messenger prints every outgoing message instead.

## Files

| File | What it is |
|---|---|
| `data/invoices.csv` | 8 open invoices for small distributor customers, including Sharma Traders and Sharma Trading Co, one owner and one phone, for the ambiguous case |
| `data/statement.csv` | HDFC-style statement export. The 22/11 credit `UPI/412345678901/MEERA GEN STR` is the bank row for case 3, the 23/11 credit `UPI/409876543210/PATEL PROV` (₹4,000) the one for case 6 |
| `data/rules.json` | The business rules posted to `/onboarding/rules` |
| `scripted_sie.json` | Offline mode only: stand-ins for SIE responses. Case 2's transcript and spans were copied from live SIE output; the rest are hand-written |
| `run_demo.py` | The runner. The expected outcome for each case is in its `CASES` list |
| `out/log.json` | Written on each run: every LogRecord, the per-case outcome and the mode label |
| `out/summary.md` | Written on each run: the summary table |

## Offline mode

```sh
uv run python demo/run_demo.py --offline
```

No keys needed. The real SIE adapters (`SieExtractor`, `SieTranscriber`, `SieMatcher`) run on top of a scripted SIE
client that answers from `scripted_sie.json`:

- `extract` on text returns the scripted entity spans for the case. The extractor's own normalisation and regex
  fallback run on them as usual.
- `extract` on audio returns the scripted transcript. The voice note bytes are read from
  `tests/fixtures/hindi_tts_payment.ogg` but nothing listens to them. The scripted transcript and spans for case 2
  are what live Whisper and `gliner2-large-v1` returned for that file (`.prove-it/sie-whisper-tts.txt` line 1).
- `score` returns the scripted reranker scores. `encode` returns one-hot invoice vectors so the shortlist follows the
  same scores.

Every printed line starts with `[offline: scripted SIE outputs]` and `out/log.json` has
`"mode": "offline: scripted SIE outputs"`. Offline output shows how the app, rules, approvals and replies behave
given those SIE answers. It says nothing about how the real models would answer.

The script exits 1 if any case's outcome (matched invoice, rule, approval status, invoice status after, reply
language, plus per-case checks) differs from the expected outcome in `run_demo.py`. Without `--offline` or `--live`
it picks `--live` when `SIE_API_KEY` is set and `--offline` otherwise.

## Live mode

```sh
echo 'SIE_API_KEY=...' >> .env    # from console.superlinked.com
uv run python demo/run_demo.py --live
```

The statement upload and the same seven cases go to SIE Serverless with the models named in `app/config.py`. Case 2 sends
`tests/fixtures/hindi_tts_payment.ogg` to the speech-to-text model, so its transcript, and with it the extracted amount
and match, depends on what the model hears. WhatsApp messages are still printed, not sent. Real models can score
differently from the script, so a live run can exit 1 with `DIFF` lines that show what changed. The live run on
2026-12-07 passed all seven cases (`.prove-it/demo-live-2.txt`, lines 148-160; `.prove-it/` is kept out of git).

## Statement upload and one bank credit, one approval

Setup posts `data/statement.csv` to `POST /statements` with the admin token, as an owner would. The endpoint parses
the CSV with `app.statement.parse_statement_report` (no SIE), then `Pipeline.handle_statement` stores the credits and
runs each credit row through `SieMatcher` and the rules. In the demo both credit rows match an invoice, so the owner
gets two approval prompts before case 1. `log.json` lists them under `statement_upload`. Offline, the scripted SIE
scores for these rows are under `"statement"` in `scripted_sie.json`, keyed by UPI ref.

Two cases then send a customer message for a bank credit that already has a pending approval (`app/pipeline.py`):

- Case 3 sends only the UPI ref. `Pipeline._request_approval` finds the pending statement-row approval for the ref
  (`_pending_for_ref`). The message brings no new amount, but it identifies the customer, whom the statement row
  lacks, so `Pipeline._supersede` rejects the statement-row approval as `system` (logged as `approval_superseded`
  with reason `customer_identified`) and opens one approval for the same ₹12,000 that carries the customer's phone.
  The owner gets that new prompt and no separate "replaced" notice, since the money is unchanged. Matching runs
  twice in this case (`encode x4 score x2`): once for the message and once when the merged payment is decided again.
  The runner approves the new approval once. On Approve, `Pipeline._within_bank_credit` checks the amount against
  the bank credit, `Pipeline._claim` binds the credit with `Store.claim_payment_ref`, so no other approval for the
  ref could apply it again, and the customer gets the paid confirmation. The runner checks, over the whole run, that
  ref `412345678901` has exactly one live approval (pending or approved), one payment applied, and one superseded
  approval rejected by `system` with reason `customer_identified`, and that a message naming `INV-2250` went to the
  customer after Approve.
- Case 6 says ₹3,500 while the bank row shows ₹4,000. `Pipeline._supersede` rejects the statement-row approval as
  `system`, opens a `statement_amount_conflict` approval whose prompt shows both amounts, and tells the owner which
  approval replaced which. The runner leaves it pending, so the invoice stays open.

The same upload from a shell:

```sh
curl -H "X-Admin-Token: $ADMIN_TOKEN" -F file=@demo/data/statement.csv "$PUBLIC_BASE_URL/statements"
```

## Real WhatsApp

For the live demo on a Twilio trial account (`WHATSAPP_MODE=twilio_poll`, replies on `/chat`), follow
`docs/RUNBOOK.md`.

The steps below are for `WHATSAPP_MODE=twilio` (the default), where the app sends replies and approval buttons through
Twilio's REST API. The trial account used for this build rejects those sends (`ContentSid Required`), so this path is
covered by tests with a fake Twilio client and has not been run end to end.

1. In the Twilio console open Messaging > Try it out > Send a WhatsApp message. From each phone that will take part
   (the owner and any test customer), send `join <your-sandbox-code>` to the sandbox number `+1 415 523 8886`.
   The code is shown on that page.
2. Fill in `.env` (see `.env.example`): `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `OWNER_PHONE` (the owner's
   WhatsApp number, e.g. `+919812345678`), `ADMIN_TOKEN` (any long random string), `SIE_API_KEY`.
3. Create the owner approval template with Approve / Reject / Needs info buttons and put the printed `HX...` sid in
   `TWILIO_APPROVAL_CONTENT_SID`:

   ```sh
   uv run python -m scripts.create_approval_template
   ```

   Without it the owner gets a plain text prompt and replies `1 <ref>`, `2 <ref>` or `3 <ref>`.
4. Start a public tunnel and the app in two terminals:

   ```sh
   cloudflared tunnel --url http://localhost:8000
   uv run uvicorn app.main:app --port 8000
   ```

   cloudflared prints a `https://<random>.trycloudflare.com` URL. Put it in `PUBLIC_BASE_URL` before starting
   uvicorn. The webhook signature check uses this value, so a wrong `PUBLIC_BASE_URL` makes every webhook fail with
   403. A quick tunnel gets a new URL each time it starts.
5. In the sandbox settings set "When a message comes in" to `<PUBLIC_BASE_URL>/twilio/whatsapp`, method POST.
6. Open `<PUBLIC_BASE_URL>/onboarding?token=<ADMIN_TOKEN>`, save the rules and upload `demo/data/invoices.csv`.
   Optionally upload the statement with the `curl` command above. Its matched rows open owner approvals right away.
7. Send the case messages from a customer phone (the script is in `docs/RUNBOOK.md`, step 7). Approve or reject from
   the owner phone or on `<PUBLIC_BASE_URL>/approvals`. The audit log is at `<PUBLIC_BASE_URL>/logs` and as JSON at
   `/logs.json`.

The sandbox only delivers to numbers that joined it, and free-form replies only go out within 24 hours of that
number's last message to the sandbox.
