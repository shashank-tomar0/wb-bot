# Runbook: the live demo

This runs the bot in `WHATSAPP_MODE=twilio_poll` on a Twilio trial account. A phone sends real WhatsApp messages to the
Twilio trial sender. The app polls Twilio for them, runs them through real SIE models, and shows the bot's replies and
the owner's approval prompts in the web chat at `/chat`. The owner approves on `/approvals`. The README section
"Delivery modes" explains why this mode exists.

You need:

- Python 3.12+, [uv](https://docs.astral.sh/uv/), and `cloudflared` on PATH.
- An SIE Serverless API key from console.superlinked.com.
- A Twilio trial account: its Account SID and Auth Token from console.twilio.com.
- One phone with WhatsApp. It plays every customer in the script below.

## 1. Install

```sh
git clone https://github.com/shashank-tomar0/wb-bot.git
cd wb-bot
uv sync
cp .env.example .env
```

## 2. Fill in `.env`

```sh
SIE_API_KEY=<from console.superlinked.com>
TWILIO_ACCOUNT_SID=<AC... from console.twilio.com>
TWILIO_AUTH_TOKEN=<from console.twilio.com>
TWILIO_WHATSAPP_FROM=whatsapp:+17372508034
WHATSAPP_MODE=twilio_poll
OWNER_PHONE=+919800000000
ADMIN_TOKEN=<long random string>
DATABASE_PATH=data/live.sqlite3
PUBLIC_BASE_URL=
```

- `.env.example` already has `WHATSAPP_MODE=twilio_poll` and `DATABASE_PATH`; keep them as shown.
- `OWNER_PHONE` must not be the demo phone. Every message from the owner's number is read as an approval reply, so the
  demo phone would never reach the customer path. In poll mode nothing is sent to the owner, so any other valid number
  works. The value above is the one the scripted demo uses.
- `uv run python -c 'import secrets; print(secrets.token_urlsafe(24))'` prints a usable `ADMIN_TOKEN`.
- `PUBLIC_BASE_URL` is filled in at step 5.

## 3. Connect the phone to the trial sender

In the Twilio console open Messaging > Try it out > Send a WhatsApp message. From the demo phone, send
`join twilio-trial` to `+1 737 250 8034` (or scan the QR code shown there). The poller skips this message.

The trial sender keeps one phone connected at a time. Connecting a second phone disconnects the first.

## 4. Warm up SIE

```sh
uv run python -m scripts.warm_sie
```

It prints one line per model, e.g. `fastino/gliner2-large-v1: warm in 0.9s`. It calls the extract, embed and rerank
models. It does not call the speech-to-text model, so the first voice note can take longer.

## 5. Start the tunnel, then the app

Terminal 1:

```sh
cloudflared tunnel --url http://localhost:8000
```

cloudflared prints a `https://<random>.trycloudflare.com` URL. Put it in `.env` as `PUBLIC_BASE_URL`. A quick tunnel
gets a new URL every time it starts.

Terminal 2:

```sh
uv run uvicorn app.main:app --port 8000
```

Check it:

```sh
curl -s localhost:8000/healthz
```

The answer should contain `"whatsapp_mode":"twilio_poll"` and, after the first poll, a `last_poll` time. If the log
says `WHATSAPP_MODE=twilio_poll but Twilio credentials are empty; not polling`, the Twilio keys did not load and
`last_poll` stays `null`.

## 6. Onboard with the demo data

Set two shell variables for the commands below:

```sh
export BASE=<PUBLIC_BASE_URL> ADMIN_TOKEN=<ADMIN_TOKEN>
```

Rules, with the values from `demo/data/rules.json` and the owner number from `.env`:

```sh
curl -s -o /dev/null -w '%{http_code}\n' -H "X-Admin-Token: $ADMIN_TOKEN" \
  -F owner_phone=+919800000000 -F escalation_thresholds_days='15, 30, 45' \
  -F match_confidence_threshold=0.75 -F ambiguity_margin=0.1 -F approval_timeout_minutes=60 \
  "$BASE/onboarding/rules"
```

The same form is at `<PUBLIC_BASE_URL>/onboarding?token=<ADMIN_TOKEN>` in a browser.

Invoices, with the demo phone on the two Sharma invoices. Case 4 needs that: the "which invoice?" reply names only
invoices on file for the sender's phone. The other cases name an invoice number or a UPI ref, so they do not need the
phone on file.

```sh
PHONE=+91XXXXXXXXXX   # the demo phone, international format
sed -E "s/^(INV-(2255|2256),[^,]*),[^,]*/\1,$PHONE/" demo/data/invoices.csv > /tmp/invoices-live.csv
curl -s -H "X-Admin-Token: $ADMIN_TOKEN" -F file=@/tmp/invoices-live.csv "$BASE/onboarding/invoices" \
  | grep -o 'Uploaded [0-9]* invoices'
```

It prints `Uploaded 8 invoices`.

Bank statement:

```sh
curl -s -H "X-Admin-Token: $ADMIN_TOKEN" -F file=@demo/data/statement.csv "$BASE/statements"
```

The JSON answer lists two credit rows and two new approvals: ₹12,000 from `MEERA GEN STR` matched to INV-2250, and
₹4,000 from `PATEL PROV` matched to INV-2270. Leave both pending. Cases 3 and 6 supersede them.

## 7. Message script

Send these from the demo phone to `+1 737 250 8034`, one at a time. After each, open `/chat`, wait for the bot's reply
(the poller runs every 4 seconds), then do the owner step on `/approvals`.

| Case | What it shows | Send | Owner step on `/approvals` | Expected |
|---|---|---|---|---|
| 1 | Hindi text, partial reference | `नमस्ते, मैंने 15000 रुपये भेज दिए हैं, बिल 2234 का` | Approve the INV-2234 card | Hindi "we are checking" reply, then a Hindi paid confirmation. INV-2234 paid |
| 2 | Hindi voice note | A voice note saying "मैंने इनवॉइस दो दो चार एक के लिए आठ हज़ार पाँच सौ रुपये भेज दिए हैं" | Approve the INV-2241 card | The transcript is in `/logs`, step `transcribe`. Paid confirmation in Hindi |
| 3 | Messy reference, bank row | `UPI ref 412345678901` | Approve the new INV-2250 card | The statement-row approval for INV-2250 is replaced by one that carries the phone. English paid confirmation |
| 4 | The agent asks | `Sharma ji ki taraf se 20000 bhej diya hai` | None | Hinglish reply that lists INV-2255 and INV-2256 and asks which one. No approval |
| 5 | The agent holds back | `Hi, Bansal Agencies here. Paid 5000 today against INV-2262, rest next week.` | Reject the INV-2262 card | `partial_payment_hold`. INV-2262 stays open |
| 6 | Bank vs customer amount | `Patel Provisions here, paid 3500 for INV-2270, UPI ref 409876543210` | Leave it pending | The card shows Amount ₹4,000 and rule `statement_amount_conflict`. The owner chat says which approval replaced which |

If a voice note does not come through, the phone's chat shows the "we are checking" reply and `/logs` has a record
with step `error`. To show the voice path anyway, open the phone's chat, choose "Type as this customer (simulate)",
and attach `tests/fixtures/hindi_tts_payment.ogg`, the recording the live demo run used. That message is marked
`(web)`.

Case 4b from the scripted demo (an unknown sender) needs a second phone. On `/chat`, "Open chat" with
`+919877700001`, then "Type as this customer (simulate)" sends the case 4 text from that number; the reply asks for the
invoice number and names no invoice.

## 8. What to show

- `/chat`: one row per phone. The demo phone's conversation has each message on the left and the bot's replies on the
  right. Inbound lines are the real WhatsApp messages; lines starting with `(web)` were typed on the page. The page
  reloads every 4 seconds.
- `/chat/+919800000000` (the owner): every approval prompt, marked with an `approval` badge and a link to
  `/approvals`, plus owner notices such as which approval replaced which.
- `/approvals`: one card per pending approval with customer, invoice, amount, statement amount, action, rule and
  reason, and Approve / Reject / Need more info buttons. After a choice the page says what happened, e.g.
  `Approved apr_...: payment recorded.` The "Owner inbox" section is for `twilio_trial` mode and stays empty here.
- `/logs`: the audit log as a table, newest first, with the spec section 5.8 fields plus `step` and `rule_reason`.
  `/logs.json` is the same data as JSON.

Open each page once with `?token=<ADMIN_TOKEN>`. That sets a cookie and redirects to the URL without the token.

## 9. Reset

Stop uvicorn (Ctrl+C), then:

```sh
rm data/live.sqlite3
```

Start uvicorn again and repeat step 6. The poller looks back 10 minutes when it starts, and the list of messages it
has already handled was in the deleted database. Messages sent in the 10 minutes before the restart are handled again,
before onboarding, against no invoices. Wait 10 minutes after the last message before restarting, or expect those
replies in `/chat`.

## Without a phone

`uv run python demo/run_demo.py --live` runs the same cases through the app with real SIE, using signed webhook posts
instead of WhatsApp, and prints every outgoing message. `--offline` does the same with scripted SIE answers and no
keys. See `demo/README.md`.
