"""Run the five spec section 9 cases (4 also as 4b), owner Approve and Reject, and a bank vs customer amount conflict.

    uv run python demo/run_demo.py --offline   # scripted SIE responses, no keys needed
    uv run python demo/run_demo.py --live      # real SIE (needs SIE_API_KEY in .env or the environment)

With neither flag the mode is --live when SIE_API_KEY is set, else --offline.

Both modes use the real FastAPI app (create_app + TestClient, signed Twilio webhook posts), the real SqliteStore on a
temp file, RuleEngine, Replies and the real SIE adapters in app/sie/. The only difference is the SIE client under those
adapters: --offline plugs in ScriptedSie, which answers from demo/scripted_sie.json; --live uses the SIE SDK client.
WhatsApp is never contacted: DemoMessenger prints outgoing messages and serves the voice note from
tests/fixtures/hindi_tts_payment.ogg. Setup goes through the owner endpoints: /onboarding for rules and invoices, then
POST /statements for the bank CSV, which opens owner approvals for the matched credit rows before case 1.

Writes demo/out/log.json (every LogRecord) and demo/out/summary.md. Exits 1 if any case's outcome differs from
the `expected` outcome table in CASES below.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

from app.config import Settings  # noqa: E402
from app.language import detect_language  # noqa: E402
from app.main import Deps, create_app  # noqa: E402
from app.sie.extractor import SieExtractor  # noqa: E402
from app.sie.matcher import SieMatcher  # noqa: E402
from app.sie.transcriber import SieTranscriber  # noqa: E402
from app.store import SqliteStore  # noqa: E402

DEMO = Path(__file__).resolve().parent
DATA = DEMO / "data"
OUT = DEMO / "out"
VOICE_NOTE = ROOT / "tests" / "fixtures" / "hindi_tts_payment.ogg"

OFFLINE_LABEL = "offline: scripted SIE outputs"
LIVE_LABEL = "live: real SIE; WhatsApp messages printed, not sent"

BIZ = "biz_001"
OWNER = "+919800000000"
TWILIO_TOKEN = "demo-twilio-token"
ADMIN_TOKEN = "demo-admin-token"
BASE_URL = "https://wb-demo.invalid"
IST = timezone(timedelta(hours=5, minutes=30))
START = datetime(2026, 11, 25, 10, 0, tzinfo=IST)


@dataclass
class Case:
    id: str
    title: str
    input_format: str
    sender: str
    form: dict[str, str]
    owner_action: str | None  # "approve", "reject" or None (no approval expected)
    expected: dict
    payment_ref: str | None = None  # bank credit whose approvals and payments the case counts over the whole run


CASES = [
    Case(
        id="1",
        title="Text, Hindi: amount plus a partial invoice reference",
        input_format="text",
        sender="+919811111111",
        form={"Body": "नमस्ते, मैंने 15000 रुपये भेज दिए हैं, बिल 2234 का"},
        owner_action="approve",
        expected={
            "invoice": "INV-2234",
            "rule": "exact_match_close",
            "approval": "approved",
            "invoices_after": {"INV-2234": "paid"},
            "reply_language": "hi",
        },
    ),
    Case(
        id="2",
        title="Voice note, Hindi: transcribed, extracted, matched by the spoken invoice number",
        input_format="voice",
        sender="+919822222222",
        form={
            "Body": "",
            "NumMedia": "1",
            "MediaUrl0": "https://api.twilio.com/demo/Media/hindi_tts_payment",
            "MediaContentType0": "audio/ogg",
        },
        owner_action="approve",
        expected={
            "invoice": "INV-2241",
            "invoice_ref": "INV-2241",
            "rule": "exact_match_close",
            "approval": "approved",
            "invoices_after": {"INV-2241": "paid"},
            "reply_language": "hi",
            "transcribed": True,
        },
    ),
    Case(
        id="3",
        title="UPI ref only, English: the ref supersedes the bank-row approval, one approve, customer confirmed",
        input_format="upi_ref",
        sender="+919833333333",
        form={"Body": "UPI ref 412345678901"},
        owner_action="approve",
        expected={
            "invoice": "INV-2250",
            "rule": "exact_match_close",
            "approval": "approved",
            "invoices_after": {"INV-2250": "paid"},
            "reply_language": "en",
            "statement_row_used": True,
            "live_approvals_for_ref": 1,
            "payments_for_ref": 1,
            "superseded_for_ref": [{"status": "rejected", "approver": "system", "reason": "customer_identified"}],
            "customer_confirmed": True,
        },
        payment_ref="412345678901",
    ),
    Case(
        id="4",
        title="Asks: one owner runs Sharma Traders and Sharma Trading Co, the reply names only their two invoices",
        input_format="text",
        sender="+919844444444",
        form={"Body": "Sharma ji ki taraf se 20000 bhej diya hai"},
        owner_action=None,
        expected={
            "invoice": None,
            "rule": "low_confidence_ask",
            "approval": "none",
            "invoices_after": {"INV-2255": "open", "INV-2256": "open"},
            "reply_language": "hinglish",
            "invoice_filter": "sender_several_customers",
            "ids_named": ["INV-2255", "INV-2256"],
        },
    ),
    Case(
        id="4b",
        title="Asks: unknown sender says 'Sharma'; the reply asks for the invoice number and names no invoice",
        input_format="text",
        sender="+919877700001",
        form={"Body": "Sharma ji ki taraf se 20000 bhej diya hai"},
        owner_action=None,
        expected={
            "invoice": None,
            "rule": "low_confidence_ask",
            "approval": "none",
            "invoices_after": {"INV-2255": "open", "INV-2256": "open"},
            "reply_language": "hinglish",
            "invoice_filter": "sender_unknown",
            "ids_named": [],
        },
    ),
    Case(
        id="5",
        title="Holds back: partial payment, owner rejects, invoice stays open",
        input_format="text",
        sender="+919855555555",
        form={"Body": "Hi, Bansal Agencies here. Paid 5000 today against INV-2262, rest next week."},
        owner_action="reject",
        expected={
            "invoice": "INV-2262",
            "rule": "partial_payment_hold",
            "approval": "rejected",
            "invoices_after": {"INV-2262": "open"},
            "reply_language": "en",
        },
    ),
    Case(
        id="6",
        title="Bank vs customer amount conflict: customer says 3,500, the bank row shows 4,000",
        input_format="text",
        sender="+919866666666",
        form={"Body": "Patel Provisions here, paid 3500 for INV-2270, UPI ref 409876543210"},
        owner_action=None,
        expected={
            "invoice": "INV-2270",
            "rule": "statement_amount_conflict",
            "approval": "pending",
            "invoices_after": {"INV-2270": "open"},
            "reply_language": "en",
            "owner_prompt_amounts": ["₹3,500", "₹4,000"],
            "superseded_statement_approval": True,
            "pending_for_ref": 1,
            "payments_for_ref": 0,
        },
        payment_ref="409876543210",
    ),
]


class Printer:
    """Every printed line carries the mode label, so offline output is never mistaken for live behaviour."""

    def __init__(self, label: str):
        self.prefix = f"[{label}]"

    def __call__(self, text: str = "") -> None:
        for line in text.splitlines() or [""]:
            print(f"{self.prefix} {line}".rstrip())


class DemoMessenger:
    """ports.Messenger that records and prints instead of calling Twilio."""

    def __init__(self, say: Printer, owner: str):
        self.say = say
        self.owner = owner
        self.sent: list[dict] = []

    def _show(self, to: str, body: str, kind: str) -> None:
        who = "owner" if to == self.owner else "customer"
        self.say(f"  OUT to {who} {to} ({kind}):")
        for line in body.splitlines():
            self.say(f"      {line}")

    def send_text(self, to: str, body: str) -> str:
        self.sent.append({"to": to, "body": body, "kind": "text"})
        self._show(to, body, "text")
        return f"SMdemo{len(self.sent):04d}"

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        self.sent.append({"to": to, "body": body, "kind": "approval", "approval_id": approval_id})
        self._show(to, f"{body}\n[buttons: Approve | Reject | Needs info] ref {approval_id}", "approval buttons")
        return f"SMdemo{len(self.sent):04d}"

    def download_media(self, url: str) -> bytes:
        return VOICE_NOTE.read_bytes()


class CallLog:
    """Wraps an SIE client and records which calls each case made."""

    def __init__(self, client):
        self._client = client
        self.calls: list[str] = []

    def extract(self, model, item, **kwargs):
        self.calls.append("extract(audio)" if "audio" in item else "extract(text)")
        return self._client.extract(model, item, **kwargs)

    def encode(self, model, items, **kwargs):
        self.calls.append("encode")
        return self._client.encode(model, items, **kwargs)

    def score(self, model, query, items, **kwargs):
        self.calls.append("score")
        return self._client.score(model, query, items, **kwargs)


class ScriptedSie:
    """Offline stand-in for the SIE client. Answers from demo/scripted_sie.json for the case set in `case`."""

    def __init__(self, script: dict, invoice_ids: list[str]):
        self.script = script
        self.ids = invoice_ids
        self.case = ""

    def _case(self) -> dict:
        return self.script["cases"][self.case]

    def extract(self, model, item, labels=None, **kwargs):
        if "audio" in item:
            return {"data": {"text": self._case()["transcript"]}}
        text = item["text"]
        entities = []
        for span in self._case()["extract"]:
            start = text.find(span["text"])
            if start < 0:
                raise ValueError(f"scripted span {span['text']!r} is not in {text!r}; fix demo/scripted_sie.json")
            entities.append({**span, "start": start, "end": start + len(span["text"])})
        return {"entities": entities}

    def _scores(self, query: dict) -> dict[str, float]:
        case = self._case()
        if "score_by_ref" not in case:
            return case["score"]
        # Statement upload: one SIE query per credit row, told apart by the UPI ref in the query text.
        ref = next((r for r in case["score_by_ref"] if r in query["text"]), None)
        if ref is None:
            raise ValueError(f"no scripted scores for statement query {query['text']!r}; fix demo/scripted_sie.json")
        return case["score_by_ref"][ref]

    def encode(self, model, items, is_query=False, **kwargs):
        if isinstance(items, dict):
            default = self.script["default_score"]
            scores = self._scores(items)
            return {"dense": np.array([scores.get(i, default) for i in self.ids])}
        return [{"dense": np.eye(len(self.ids))[self.ids.index(item["id"])]} for item in items]

    def score(self, model, query, items, **kwargs):
        default = self.script["default_score"]
        scores = self._scores(query)
        return {"scores": [{"item_id": i["id"], "score": scores.get(i["id"], default)} for i in items]}


def demo_settings(live: bool, database_path: str) -> Settings:
    values = {
        "twilio_auth_token": TWILIO_TOKEN,
        "public_base_url": BASE_URL,
        "admin_token": ADMIN_TOKEN,
        "business_id": BIZ,
        "owner_phone": OWNER,
        "database_path": database_path,
    }
    if live:
        env = Settings()  # .env and environment: only the SIE keys and model names are taken from it
        values |= {k: getattr(env, k) for k in Settings.model_fields if k.startswith("sie_")}
    return Settings(_env_file=None, **values)


class Demo:
    def __init__(self, live: bool, workdir: Path):
        self.live = live
        self.label = LIVE_LABEL if live else OFFLINE_LABEL
        self.say = Printer(self.label)
        self.settings = demo_settings(live, str(workdir / "demo.sqlite3"))
        self.store = SqliteStore(self.settings.database_path)
        self.messenger = DemoMessenger(self.say, OWNER)
        self.now = START
        self.sids = 0
        self.statement_upload: dict = {}
        invoice_ids = [line.split(",", 1)[0] for line in (DATA / "invoices.csv").read_text().splitlines()[1:] if line]
        self.invoice_ids = invoice_ids
        if live:
            from app.sie.client import make_client

            self.scripted = None
            self.sie = CallLog(make_client(self.settings))
        else:
            self.scripted = ScriptedSie(json.loads((DEMO / "scripted_sie.json").read_text()), invoice_ids)
            self.sie = CallLog(self.scripted)
        s = self.settings
        deps = Deps(
            store=self.store,
            messenger=self.messenger,
            extractor=SieExtractor(self.sie, s.sie_extract_model),
            transcriber=SieTranscriber(self.sie, s.sie_stt_model),
            matcher=SieMatcher(self.sie, s.sie_embed_model, s.sie_rerank_model),
            clock=lambda: self.now,
        )
        self.app = create_app(s, deps=deps)

    def post_twilio(self, client: TestClient, sender: str, form: dict[str, str]) -> None:
        self.now += timedelta(minutes=2)
        self.sids += 1
        form = {"NumMedia": "0", **form, "From": f"whatsapp:{sender}", "MessageSid": f"SMin{self.sids:04d}"}
        signature = RequestValidator(TWILIO_TOKEN).compute_signature(f"{BASE_URL}/twilio/whatsapp", form)
        response = client.post("/twilio/whatsapp", data=form, headers={"X-Twilio-Signature": signature})
        response.raise_for_status()

    def onboard(self, client: TestClient) -> None:
        headers = {"X-Admin-Token": ADMIN_TOKEN}
        rules = json.loads((DATA / "rules.json").read_text())
        form = {
            "owner_phone": rules["owner_phone"],
            "escalation_thresholds_days": ", ".join(str(d) for d in rules["escalation_thresholds_days"]),
            "match_confidence_threshold": str(rules["match_confidence_threshold"]),
            "ambiguity_margin": str(rules["ambiguity_margin"]),
            "approval_timeout_minutes": str(rules["approval_timeout_minutes"]),
        }
        if rules["auto_confirm_exact_match"]:
            form["auto_confirm_exact_match"] = "on"
        client.post("/onboarding/rules", data=form, headers=headers).raise_for_status()
        invoices = (DATA / "invoices.csv").read_bytes()
        files = {"file": ("invoices.csv", invoices, "text/csv")}
        client.post("/onboarding/invoices", files=files, headers=headers).raise_for_status()
        self.say(f"Mode: {self.label}")
        self.say("Setup: rules from demo/data/rules.json and invoices from demo/data/invoices.csv via /onboarding.")
        if self.scripted:
            self.scripted.case = "statement"
        self.sie.calls = []
        sent_before = len(self.messenger.sent)
        self.say("Setup: owner uploads demo/data/statement.csv to POST /statements (admin token).")
        statement = {"file": ("statement.csv", (DATA / "statement.csv").read_bytes(), "text/csv")}
        response = client.post("/statements", files=statement, headers=headers)
        response.raise_for_status()
        body = response.json()
        self.say(
            f"Setup: {len(body['payments'])} credit rows stored, {len(body['skipped'])} rows skipped, "
            f"{len(body['approvals'])} owner approvals opened from statement rows."
        )
        self.say(f"  SIE calls: {', '.join(self.sie.calls) or 'none'}")
        self.statement_upload = {
            "credit_rows": len(body["payments"]),
            "skipped_rows": len(body["skipped"]),
            "approvals": [
                {
                    "approval_id": a["approval_id"],
                    "payment_ref": a["payment_ref"],
                    "invoice": a["decision"]["invoice_id"],
                }
                for a in body["approvals"]
            ],
            "sie_calls": list(self.sie.calls),
            "owner_messages": len(self.messenger.sent) - sent_before,
        }

    def run_case(self, client: TestClient, case: Case) -> dict:
        if self.scripted:
            self.scripted.case = case.id
        self.sie.calls = []
        logs_before, sent_before = len(self.store.logs(BIZ)), len(self.messenger.sent)
        self.say()
        self.say(f"=== Case {case.id}: {case.title}")
        if case.input_format == "voice":
            note = "scripted transcript stands in for SIE speech-to-text" if self.scripted else "sent to SIE"
            self.say(f"  IN from customer {case.sender} (voice note {VOICE_NOTE.name}, {note})")
        else:
            self.say(f"  IN from customer {case.sender} ({case.input_format}): {case.form['Body']}")
        self.post_twilio(client, case.sender, case.form)

        approval_id = next(
            (m["approval_id"] for m in self.messenger.sent[sent_before:] if m["kind"] == "approval"), None
        )
        if approval_id is None:
            # The bank credit already has a pending approval from the statement upload; the message joins it.
            duplicate = next((r for r in self.store.logs(BIZ)[logs_before:] if r.step == "duplicate_payment_ref"), None)
            if duplicate:
                approval_id = duplicate.extracted_fields["existing_approval_id"]
                self.say(f"  (no new approval: UPI ref already has pending statement-row approval {approval_id})")
        owner_sent = None
        if case.owner_action and approval_id:
            button = {"approve": "Approve", "reject": "Reject"}[case.owner_action]
            self.say(f"  IN from owner {OWNER}: taps {button} on {approval_id}")
            owner_sent = len(self.messenger.sent)
            self.post_twilio(client, OWNER, {"Body": button, "ButtonPayload": f"{case.owner_action}:{approval_id}"})
            if len(self.messenger.sent) == owner_sent:
                resolved = self.store.get_approval(approval_id)
                if resolved and resolved.customer_phone is None and resolved.status.value == "approved":
                    self.say("  (no outgoing message: a statement-row approval has no customer phone to confirm to)")
                else:
                    self.say("  (no outgoing message: the approval is held and the invoice is unchanged)")

        records = self.store.logs(BIZ)[logs_before:]
        sent = self.messenger.sent[sent_before:]
        self.say(f"  LOG steps: {', '.join(r.step for r in records)}")
        self.say(f"  SIE calls: {', '.join(self.sie.calls) or 'none'}")
        after_owner = self.messenger.sent[owner_sent:] if owner_sent is not None else []
        actual = self.outcome(case, records, sent, approval_id, after_owner)
        count_keys = ("live_approvals_for_ref", "pending_for_ref", "payments_for_ref")
        counts = {k: actual[k] for k in count_keys if k in actual}
        if counts:
            shown = ", ".join(f"{k.replace('_for_ref', '')} {v}" for k, v in counts.items())
            self.say(f"  UPI ref {case.payment_ref} over the whole run: {shown}")
        for superseded in actual.get("superseded_for_ref", []):
            self.say(
                f"  superseded approval for the ref: {superseded['status']} by {superseded['approver']} "
                f"({superseded['reason']})"
            )
        if "customer_confirmed" in actual:
            self.say(f"  customer confirmed after Approve: {'yes' if actual['customer_confirmed'] else 'no'}")
        diffs = {k: {"expected": v, "actual": actual.get(k)} for k, v in case.expected.items() if actual.get(k) != v}
        for key, diff in diffs.items():
            self.say(f"  DIFF {key}: expected {diff['expected']!r}, got {diff['actual']!r}")
        return {
            "case": case.id,
            "title": case.title,
            "input_format": case.input_format,
            "input_language": next((r.input_language.value for r in records if r.input_language), None),
            "match_confidence": next((r.match_confidence for r in records if r.step == "match"), None),
            "owner_action": case.owner_action,
            "sie_calls": list(self.sie.calls),
            "actual": actual,
            "expected": case.expected,
            "result": "DIFF" if diffs else "OK",
            "diffs": diffs,
        }

    def approvals_for_ref(self, payment_ref: str) -> list:
        """Every approval opened for the bank credit over the whole run, superseded ones included. Each approval
        the app opens goes to the owner as a prompt, so the prompts sent so far list them all."""
        ids = dict.fromkeys(m["approval_id"] for m in self.messenger.sent if m["kind"] == "approval")
        approvals = (self.store.get_approval(i) for i in ids)
        return [a for a in approvals if a is not None and a.payment_ref == payment_ref]

    def outcome(
        self, case: Case, records: list, sent: list[dict], approval_id: str | None, after_owner: list[dict]
    ) -> dict:
        decide = next((r for r in records if r.step == "decide"), None)
        approval = self.store.get_approval(approval_id) if approval_id else None
        to_customer = [m["body"] for m in sent if m["to"] == case.sender]
        invoices = {}
        for invoice_id in case.expected["invoices_after"]:
            invoice = self.store.get_invoice(BIZ, invoice_id)
            invoices[invoice_id] = invoice.status.value if invoice else None
        actual = {
            "invoice": decide.match_candidate if decide and decide.rule_applied != "low_confidence_ask" else None,
            "rule": decide.rule_applied if decide else None,
            "approval": approval.status.value if approval else "none",
            "invoices_after": invoices,
            "reply_language": detect_language(to_customer[-1]).value if to_customer else None,
        }
        if "transcribed" in case.expected:
            actual["transcribed"] = any(r.step == "transcribe" for r in records)
        if "invoice_ref" in case.expected:
            extract = next((r for r in records if r.step == "extract"), None)
            actual["invoice_ref"] = extract.extracted_fields.get("invoice_ref") if extract else None
        if "statement_row_used" in case.expected:
            extract = next((r for r in records if r.step == "extract"), None)
            actual["statement_row_used"] = bool(extract and extract.extracted_fields.get("statement_credit"))
        if case.payment_ref:
            run_logs = self.store.logs(BIZ)
            for_ref = [r for r in run_logs if r.extracted_fields.get("upi_ref") == case.payment_ref]
            approvals = self.approvals_for_ref(case.payment_ref)
            if "live_approvals_for_ref" in case.expected:
                live = ("pending", "approved")
                actual["live_approvals_for_ref"] = sum(a.status.value in live for a in approvals)
            if "superseded_for_ref" in case.expected:
                reasons = {
                    r.extracted_fields.get("superseded_approval_id"): r.extracted_fields.get("reason")
                    for r in for_ref
                    if r.step == "approval_superseded"
                }
                actual["superseded_for_ref"] = [
                    {"status": a.status.value, "approver": a.approver, "reason": reasons.get(a.approval_id)}
                    for a in approvals
                    if a.status.value not in ("pending", "approved")
                ]
            if "payments_for_ref" in case.expected:
                actual["payments_for_ref"] = sum(r.step == "payment_applied" for r in for_ref)
            if "pending_for_ref" in case.expected:
                pending = self.store.pending_approvals(BIZ)
                actual["pending_for_ref"] = sum(a.payment_ref == case.payment_ref for a in pending)
        if "customer_confirmed" in case.expected:
            # A message to the customer after the owner's Approve that names the invoice, whatever its wording.
            invoice_id = case.expected["invoice"]
            actual["customer_confirmed"] = any(
                m["to"] == case.sender and m["kind"] == "text" and invoice_id in m["body"] for m in after_owner
            )
        if "superseded_statement_approval" in case.expected:
            actual["superseded_statement_approval"] = any(r.step == "approval_superseded" for r in records)
        if "owner_prompt_amounts" in case.expected:
            prompt = next((m["body"] for m in sent if m["kind"] == "approval"), "")
            actual["owner_prompt_amounts"] = [a for a in case.expected["owner_prompt_amounts"] if a in prompt]
        if "invoice_filter" in case.expected:
            extract = next((r for r in records if r.step == "extract"), None)
            actual["invoice_filter"] = extract.extracted_fields.get("invoice_filter") if extract else None
        if "ids_named" in case.expected:
            last = to_customer[-1] if to_customer else ""
            actual["ids_named"] = [i for i in self.invoice_ids if i in last]
        return actual

    def run(self) -> int:
        with TestClient(self.app) as client:
            self.onboard(client)
            rows = [self.run_case(client, case) for case in CASES]
        records = [r.model_dump(mode="json") for r in self.store.logs(BIZ)]
        table = summary_table(rows)
        self.say()
        self.say("=== Summary")
        for line in table:
            self.say(line)
        failed = [r["case"] for r in rows if r["result"] != "OK"]
        self.say()
        self.say(f"{len(records)} log records written to demo/out/log.json")
        self.say("All cases match the expected outcomes." if not failed else f"Cases differing: {', '.join(failed)}")
        OUT.mkdir(exist_ok=True)
        log = {
            "mode": self.label,
            "note": None if self.live else "SIE responses were scripted (demo/scripted_sie.json); no model ran.",
            "generated_at": datetime.now(IST).isoformat(timespec="seconds"),
            "statement_upload": self.statement_upload,
            "cases": rows,
            "records": records,
        }
        (OUT / "log.json").write_text(json.dumps(log, ensure_ascii=False, indent=2) + "\n")
        (OUT / "summary.md").write_text(f"Mode: {self.label}\n\n" + "\n".join(table) + "\n")
        return 1 if failed else 0


COLUMNS = [
    "Case",
    "Input",
    "Lang",
    "Matched",
    "Conf",
    "Rule",
    "Owner",
    "Approval",
    "Invoice after",
    "Reply",
    "SIE calls",
    "Result",
]


def _calls(calls: list[str]) -> str:
    counts = {c: calls.count(c) for c in dict.fromkeys(calls)}
    return " ".join(f"{c} x{n}" if n > 1 else c for c, n in counts.items()) or "none"


def summary_table(rows: list[dict]) -> list[str]:
    body = []
    for r in rows:
        actual = r["actual"]
        conf = r["match_confidence"]
        body.append(
            [
                r["case"],
                r["input_format"],
                r["input_language"] or "",
                actual["invoice"] or "(asks)",
                f"{conf:.2f}" if conf is not None else "",
                actual["rule"] or "",
                r["owner_action"] or "",
                actual["approval"],
                ", ".join(f"{k} {v}" for k, v in actual["invoices_after"].items()),
                actual["reply_language"] or "",
                _calls(r["sie_calls"]),
                r["result"],
            ]
        )
    widths = [max(len(str(x)) for x in col) for col in zip(COLUMNS, *body, strict=True)]

    def line(cells: list[str]) -> str:
        return "| " + " | ".join(str(c).ljust(w) for c, w in zip(cells, widths, strict=True)) + " |"

    return [line(COLUMNS), "|" + "|".join("-" * (w + 2) for w in widths) + "|", *[line(b) for b in body]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="scripted SIE responses (default without SIE_API_KEY)")
    mode.add_argument("--live", action="store_true", help="real SIE; needs SIE_API_KEY")
    args = parser.parse_args(argv)
    has_key = bool(Settings().sie_api_key.get_secret_value())
    live = args.live or (not args.offline and has_key)
    if live and not has_key:
        parser.error("--live needs SIE_API_KEY in .env or the environment")
    with tempfile.TemporaryDirectory(prefix="wb-demo-") as tmp:
        return Demo(live, Path(tmp)).run()


if __name__ == "__main__":
    sys.exit(main())
