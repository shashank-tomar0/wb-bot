# Demo

`demo/run_demo.py` runs the five cases from spec section 9, plus one owner Approve and one owner Reject, through the
real app. It builds the FastAPI app with `create_app`, posts signed Twilio webhook requests to `/twilio/whatsapp` with
FastAPI's `TestClient`, and uses the real `SqliteStore` (a temp file), `RuleEngine`, `Replies` and the SIE adapters in
`app/sie/`. WhatsApp is not contacted. A demo messenger prints every outgoing message instead.

## Files

| File | What it is |
|---|---|
| `data/invoices.csv` | 8 open invoices for small distributor customers, including Sharma Traders and Sharma Trading Co for the ambiguous case |
| `data/statement.csv` | HDFC-style statement export. The 22/11 credit `UPI/412345678901/MEERA GEN STR` is the bank row for case 3 |
| `data/rules.json` | The business rules posted to `/onboarding/rules` |
| `scripted_sie.json` | Offline mode only: hand-written stand-ins for SIE responses. No model produced these |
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
  `tests/fixtures/hinglish_payment.ogg` but nothing listens to them.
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

The same five cases go to SIE Serverless with the models named in `app/config.py`. Case 2 sends
`tests/fixtures/hinglish_payment.ogg` to the speech-to-text model, so its transcript, and with it the extracted amount
and match, depends on what the model hears. WhatsApp messages are still printed, not sent. Real models can score
differently from the script, so a live run can exit 1 with `DIFF` lines that show what changed.

## Why the statement is not uploaded through /statements

The runner parses `data/statement.csv` with `app.statement.parse_statement` and stores the credits with
`Store.save_statement_credits`. On this build `POST /statements` also opens an owner approval for every credit row
it can match, and case 3's customer message would then open a second approval for the same bank credit. The pipeline
does not yet stop that (see "Known weak points" in the top-level README). To try the endpoint yourself:

```sh
curl -H "X-Admin-Token: $ADMIN_TOKEN" -F file=@demo/data/statement.csv "$PUBLIC_BASE_URL/statements"
```

## Real WhatsApp with the Twilio sandbox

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
4. Start the app and a public tunnel in two terminals:

   ```sh
   uv run uvicorn app.main:app --port 8000
   cloudflared tunnel --url http://localhost:8000
   ```

   cloudflared prints a `https://<random>.trycloudflare.com` URL. Put it in `PUBLIC_BASE_URL` and restart uvicorn.
   The webhook signature check uses this value, so a wrong `PUBLIC_BASE_URL` makes every webhook fail with 403. A
   quick tunnel gets a new URL each time it starts.
5. In the sandbox settings set "When a message comes in" to `<PUBLIC_BASE_URL>/twilio/whatsapp`, method POST.
6. Open `<PUBLIC_BASE_URL>/onboarding?token=<ADMIN_TOKEN>`, save the rules and upload `demo/data/invoices.csv`.
   Optionally upload the statement with the `curl` command above.
7. Send the case messages from a customer phone, for example `नमस्ते, मैंने 15000 रुपये भेज दिए हैं, बिल 2234 का` or
   `UPI ref 412345678901`, or record a voice note. Approve or reject from the owner phone. The audit log is at
   `<PUBLIC_BASE_URL>/logs?token=<ADMIN_TOKEN>` and as JSON at `/logs.json`.

The sandbox only delivers to numbers that joined it, and free-form replies only go out within 24 hours of that
number's last message to the sandbox.
