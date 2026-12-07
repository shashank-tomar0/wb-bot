"""End to end through the HTTP app: real RuleEngine, Replies and SqliteStore; fakes only for SIE and the messenger.

Posts carry no MessageSid unless a test passes one: dedupe goes through Store.mark_inbound_seen, and the dedupe tests
use FakeStore.
"""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from app.channels.outbox_messenger import OutboxMessenger
from app.config import Settings
from app.domain import ExtractedPayment, Invoice, InvoiceStatus, Language
from app.main import Deps, create_app
from app.replies import Replies
from app.store import SqliteStore
from tests.fakes import FakeExtractor, FakeMatcher, FakeMessenger, FakeStore, FakeTranscriber

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"
TOKEN = "twilio-auth-token"
ADMIN = "admin-s3cret"
BASE = "https://bot.example.com"
IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 11, 25, 10, 0, tzinfo=IST)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class RecordingMessenger(FakeMessenger):
    def __init__(self):
        super().__init__()
        self.downloads: list[str] = []

    def download_media(self, url: str) -> bytes:
        self.downloads.append(url)
        return super().download_media(url)


class BrokenExtractor:
    def extract(self, text: str) -> ExtractedPayment:
        raise RuntimeError("SIE extract failed: 503")


class BrokenTranscriber:
    def transcribe(self, audio: bytes, content_type: str) -> str:
        raise RuntimeError("SIE speech-to-text failed: 503")


class CustomerSendFailsAfterFirst(RecordingMessenger):
    """The customer's first text (the acknowledgement) goes out; every later text to them fails."""

    def send_text(self, to: str, body: str) -> str:
        if to == CUSTOMER and any(m["to"] == CUSTOMER for m in self.sent):
            raise RuntimeError("Twilio 63016: outside the 24h window")
        return super().send_text(to, body)


def settings(**overrides) -> Settings:
    values = {
        "twilio_auth_token": TOKEN,
        "public_base_url": BASE,
        "admin_token": ADMIN,
        "business_id": BIZ,
        "owner_phone": f"whatsapp:{OWNER}",
        "database_path": ":memory:",
    }
    return Settings(_env_file=None, **(values | overrides))


WORLDS: list[World] = []


@pytest.fixture(autouse=True)
def every_decision_record_has_a_rule_reason():
    """Spec 5.5: across every scenario in this file, a log record that carries a decision says why the rule fired."""
    WORLDS.clear()
    yield
    for world in WORLDS:
        missing = [(r.step, r.rule_applied) for r in world.store.logs(BIZ) if r.decision and not r.rule_reason]
        assert not missing, f"records with a decision but no rule_reason: {missing}"


class World:
    def __init__(
        self,
        payment: ExtractedPayment | None = None,
        scores: dict[str, float] | None = None,
        confident: bool = True,
        transcript: str = "",
        extractor=None,
        transcriber=None,
        store=None,
        messenger=None,
        **setting_overrides,
    ):
        self.store = store or SqliteStore(":memory:")
        self.store.upsert_invoices(
            BIZ,
            [
                Invoice(
                    invoice_id="INV-2234",
                    customer_name="Rajesh Traders",
                    customer_phone=CUSTOMER,
                    amount_due=15000,
                    due_date=date(2026, 11, 20),
                    credit_term_days=30,
                ),
                Invoice(
                    invoice_id="INV-2235",
                    customer_name="Rajesh Textiles",
                    amount_due=8000,
                    due_date=date(2026, 11, 22),
                    credit_term_days=30,
                ),
            ],
        )
        self.messenger = messenger or RecordingMessenger()
        self.extractor = extractor or FakeExtractor(payment or ExtractedPayment(amount=15000))
        self.clock = Clock(T0)
        self.settings = settings(**setting_overrides)
        self.deps = Deps(
            store=self.store,
            messenger=self.messenger,
            extractor=self.extractor,
            transcriber=transcriber or FakeTranscriber(transcript),
            matcher=FakeMatcher(scores if scores is not None else {"INV-2234": 1.0}, confident),
            clock=self.clock,
        )
        self.start()
        WORLDS.append(self)

    def start(self) -> None:
        """A new app process over the same store and adapters; entering the client runs the lifespan (rule seeding)."""
        self.app = create_app(self.settings, deps=self.deps)
        self.client = TestClient(self.app).__enter__()

    def post_twilio(self, form: dict, signature: str | None = None, sid: str | None = None):
        form = {"NumMedia": "0", **form} | ({"MessageSid": sid} if sid else {})
        if signature is None:
            signature = RequestValidator(TOKEN).compute_signature(f"{BASE}/twilio/whatsapp", form)
        return self.client.post("/twilio/whatsapp", data=form, headers={"X-Twilio-Signature": signature})

    def customer_says(self, body: str, sender: str = CUSTOMER, **extra):
        return self.post_twilio({"From": f"whatsapp:{sender}", "Body": body, **extra})

    def owner_says(self, body: str = "", payload: str | None = None):
        form = {"From": f"whatsapp:{OWNER}", "Body": body}
        if payload:
            form["ButtonPayload"] = payload
        return self.post_twilio(form)

    def approval_ids(self) -> list[str]:
        return [m["approval_id"] for m in self.messenger.sent if m["kind"] == "approval"]

    def texts_to(self, phone: str) -> list[str]:
        return [m["body"] for m in self.messenger.sent if m["kind"] == "text" and m["to"] == phone]

    def invoice(self, invoice_id: str = "INV-2234") -> Invoice:
        return self.store.get_invoice(BIZ, invoice_id)

    def logs(self) -> list[dict]:
        response = self.client.get("/logs.json", headers={"X-Admin-Token": ADMIN})
        assert response.status_code == 200
        return response.json()


def assert_empty_twiml(response) -> None:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert "<Response/>" in response.text


# --- spec section 9 demo cases ---------------------------------------------------------------------------------------


def test_case1_hindi_text_goes_to_owner_and_approve_button_closes_invoice_with_hindi_confirmation():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINDI))

    assert_empty_twiml(world.customer_says("मैंने 15000 भेज दिया बिल 2234"))

    [approval_id] = world.approval_ids()
    assert world.invoice().status == InvoiceStatus.OPEN  # nothing closes before the owner approves
    [ack] = world.texts_to(CUSTOMER)
    assert "धन्यवाद" in ack and "बंद" not in ack

    assert_empty_twiml(world.owner_says("Approve", payload=f"approve:{approval_id}"))

    assert world.invoice().status == InvoiceStatus.PAID
    ack, confirmation = world.texts_to(CUSTOMER)
    assert "INV-2234" in confirmation and "बंद" in confirmation
    assert "payment_applied" in [r["step"] for r in world.logs()]


def test_case2_hinglish_voice_note_is_downloaded_transcribed_and_matched():
    transcript = "maine 15000 bhej diya invoice 2234 ke liye"
    world = World(
        ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINGLISH), transcript=transcript
    )
    media = "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1"

    response = world.customer_says("", NumMedia="1", MediaUrl0=media, MediaContentType0="audio/ogg")

    assert_empty_twiml(response)
    assert world.messenger.downloads == [media]
    assert world.extractor.calls == [transcript]
    assert len(world.approval_ids()) == 1
    [ack] = world.texts_to(CUSTOMER)
    assert "dhanyavaad" in ack
    logs = world.logs()
    assert {r["input_type"] for r in logs} == {"voice"}
    assert logs[-1]["step"] == "transcribe"  # newest first, so the first step is last


def test_case3_bare_upi_reference_is_logged_as_upi_ref_and_routed_to_owner():
    world = World(ExtractedPayment(amount=15000, upi_ref="412345678901"))

    assert_empty_twiml(world.customer_says("412345678901"))

    assert len(world.approval_ids()) == 1
    assert {r["input_type"] for r in world.logs()} == {"upi_ref"}


def test_text_that_merely_contains_a_reference_is_text():
    world = World(ExtractedPayment(amount=15000, upi_ref="412345678901"))

    world.customer_says("paid 15000, ref 412345678901, invoice 2234")

    assert {r["input_type"] for r in world.logs()} == {"text"}


def test_case4_ambiguous_payer_gets_a_question_and_nothing_is_sent_to_the_owner():
    world = World(ExtractedPayment(amount=8000, payer_name="Rajesh"), {"INV-2234": 0.55, "INV-2235": 0.52}, False)

    assert_empty_twiml(world.customer_says("Rajesh here, sent 8000"))

    assert world.approval_ids() == []
    [question] = world.texts_to(CUSTOMER)
    assert "Is this payment for invoice INV-2234?" in question
    assert "INV-2235" not in question  # not the sender's invoice (WB-24)
    assert world.invoice().amount_paid == 0 and world.invoice("INV-2235").amount_paid == 0


def test_case5_partial_payment_is_held_and_owner_reject_leaves_the_invoice_untouched():
    world = World(ExtractedPayment(amount=10000, invoice_ref="INV-2234"))

    world.customer_says("sent 10000 for invoice 2234")
    [approval_id] = world.approval_ids()

    assert_empty_twiml(world.owner_says("Reject", payload=f"reject:{approval_id}"))

    assert world.invoice().amount_paid == 0
    assert world.invoice().status == InvoiceStatus.OPEN
    assert len(world.texts_to(CUSTOMER)) == 1  # only the "checking" acknowledgement
    held = [r for r in world.logs() if r["step"] == "approval_held"]
    assert [(r["approval_status"], r["approver"]) for r in held] == [("rejected", OWNER)]
    approvals = world.client.get("/approvals", headers={"X-Admin-Token": ADMIN}).json()
    assert approvals == []


# --- owner replies ---------------------------------------------------------------------------------------------------


def test_lone_1_from_owner_approves_the_single_pending_approval():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.customer_says("paid 15000 for INV-2234")

    world.owner_says("1")

    assert world.invoice().status == InvoiceStatus.PAID


def test_lone_1_with_two_pending_asks_the_owner_for_the_ref_and_changes_nothing():
    world = World(ExtractedPayment(amount=10000, invoice_ref="INV-2234"))
    world.customer_says("paid 10000")
    world.extractor.result = ExtractedPayment(amount=5000, invoice_ref="INV-2234")  # a repeat claim is a duplicate
    world.customer_says("paid 5000 more")
    first, second = world.approval_ids()

    world.owner_says("1")

    assert world.invoice().amount_paid == 0
    [question] = world.texts_to(OWNER)
    assert first in question and second in question
    pending = world.client.get("/approvals", headers={"X-Admin-Token": ADMIN}).json()
    assert [a["approval_id"] for a in pending] == [first, second]


def test_typed_choice_with_ref_resolves_that_approval():
    world = World(ExtractedPayment(amount=10000, invoice_ref="INV-2234"))
    world.customer_says("paid 10000")
    world.extractor.result = ExtractedPayment(amount=5000, invoice_ref="INV-2234")  # a repeat claim is a duplicate
    world.customer_says("paid 5000 more")
    first, second = world.approval_ids()

    world.owner_says(f"1 {second}")

    assert world.invoice().amount_paid == 5000
    pending = world.client.get("/approvals", headers={"X-Admin-Token": ADMIN}).json()
    assert [a["approval_id"] for a in pending] == [first]


def test_approve_button_from_a_customer_number_does_not_close_the_invoice():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.customer_says("paid 15000")
    [approval_id] = world.approval_ids()

    world.post_twilio({"From": f"whatsapp:{CUSTOMER}", "Body": "Approve", "ButtonPayload": f"approve:{approval_id}"})

    assert world.invoice().status == InvoiceStatus.OPEN


# --- webhook transport -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("signature", ["", "bm90LWEtc2lnbmF0dXJl"])
def test_bad_or_missing_signature_is_403_and_nothing_runs(signature):
    world = World()

    response = world.post_twilio({"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}, signature=signature)

    assert response.status_code == 403
    assert world.messenger.sent == []
    assert world.logs() == []


def test_signature_is_checked_against_public_base_url_not_the_request_host():
    world = World()
    form = {"MessageSid": "SMhost", "NumMedia": "0", "From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}
    host_signature = RequestValidator(TOKEN).compute_signature("http://testserver/twilio/whatsapp", form)

    response = world.client.post("/twilio/whatsapp", data=form, headers={"X-Twilio-Signature": host_signature})

    assert response.status_code == 403


def test_duplicate_message_sid_is_processed_once():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), store=FakeStore())
    form = {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}

    assert_empty_twiml(world.post_twilio(form, sid="SMdup"))
    assert_empty_twiml(world.post_twilio(form, sid="SMdup"))

    assert len(world.approval_ids()) == 1
    assert len(world.texts_to(CUSTOMER)) == 1


def test_duplicate_message_sid_after_a_restart_is_still_processed_once():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), store=FakeStore())
    form = {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}
    world.post_twilio(form, sid="SMdup")

    world.start()
    assert_empty_twiml(world.post_twilio(form, sid="SMdup"))

    assert len(world.approval_ids()) == 1
    assert len(world.texts_to(CUSTOMER)) == 1


def test_distinct_message_sids_are_each_processed():
    world = World(ExtractedPayment(amount=10000, invoice_ref="INV-2234"), store=FakeStore())
    form = {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 10000"}

    world.post_twilio(form, sid="SM1")
    world.extractor.result = ExtractedPayment(amount=5000, invoice_ref="INV-2234")  # a repeat claim is a duplicate
    world.post_twilio(form | {"Body": "paid 5000"}, sid="SM2")

    assert len(world.approval_ids()) == 2


def test_sie_failure_is_logged_and_customer_gets_a_polite_reply_in_their_language():
    world = World(extractor=BrokenExtractor())

    response = world.customer_says("मैंने 15000 भेज दिया")

    assert_empty_twiml(response)
    [reply] = world.texts_to(CUSTOMER)
    assert "जल्द" in reply  # Hindi in, Hindi out: "we will confirm shortly"
    [error] = [r for r in world.logs() if r["step"] == "error"]
    assert error["customer_id"] == CUSTOMER
    assert error["input_language"] == "hi"
    assert "503" in error["extracted_fields"]["error"]
    assert error["final_message_sent"] == reply


def test_voice_note_failure_replies_in_the_language_of_the_customers_last_message():
    world = World(ExtractedPayment(amount=10000, language=Language.HINDI), transcriber=BrokenTranscriber())
    world.customer_says("मैंने 10000 भेज दिया")

    world.customer_says("", NumMedia="1", MediaUrl0="https://api.twilio.com/m/ME1", MediaContentType0="audio/ogg")

    ack, fallback = world.texts_to(CUSTOMER)
    assert "जल्द" in fallback
    [error] = [r for r in world.logs() if r["step"] == "error"]
    assert error["input_type"] == "voice"
    assert error["input_language"] is None  # the voice note's own language is unknown
    assert error["final_message_sent"] == fallback


def test_voice_note_failure_from_a_new_customer_replies_in_hinglish():
    world = World(transcriber=BrokenTranscriber())

    world.customer_says("", NumMedia="1", MediaUrl0="https://api.twilio.com/m/ME1", MediaContentType0="audio/ogg")

    [fallback] = world.texts_to(CUSTOMER)
    assert fallback == Replies().pending_acknowledgement(Language.HINGLISH)


def test_failed_customer_confirmation_after_approval_is_logged_against_the_customer():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), messenger=CustomerSendFailsAfterFirst())
    world.customer_says("paid 15000 for INV-2234")
    [approval_id] = world.approval_ids()

    assert_empty_twiml(world.owner_says("Approve", payload=f"approve:{approval_id}"))

    assert world.invoice().status == InvoiceStatus.PAID
    [failed] = [r for r in world.logs() if r["step"] == "customer_notify_failed"]
    assert failed["customer_id"] == CUSTOMER
    assert failed["approval_status"] == "approved"
    assert failed["approver"] == OWNER
    assert "63016" in failed["extracted_fields"]["error"]
    assert failed["final_message_sent"] is None
    assert not [r for r in world.logs() if r["step"] == "error"]


def test_failed_lone_1_confirmation_is_logged_against_the_customer():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), messenger=CustomerSendFailsAfterFirst())
    world.customer_says("paid 15000 for INV-2234")

    world.owner_says("1")

    [failed] = [r for r in world.logs() if r["step"] == "customer_notify_failed"]
    assert failed["customer_id"] == CUSTOMER


def test_error_log_keeps_only_the_needed_twilio_fields():
    world = World(extractor=BrokenExtractor())

    world.customer_says(
        "paid 15000", ProfileName="Rajesh", AccountSid="AC123", WaId="919811111111", MediaUrl0="https://x/y"
    )

    [error] = [r for r in world.logs() if r["step"] == "error"]
    assert error["extracted_fields"]["form"] == {
        "Body": "paid 15000",
        "From": f"whatsapp:{CUSTOMER}",
        "NumMedia": "0",
    }


def test_unparseable_sender_is_logged_as_an_error_and_gets_no_reply():
    world = World()

    assert_empty_twiml(world.post_twilio({"From": "whatsapp:garbage", "Body": "paid 15000", "ProfileName": "X"}))

    assert world.messenger.sent == []
    [error] = world.logs()
    assert error["step"] == "error"
    assert error["customer_id"] is None
    assert "garbage" in error["extracted_fields"]["error"]
    assert error["extracted_fields"]["form"] == {"Body": "paid 15000", "From": "whatsapp:garbage", "NumMedia": "0"}


def test_owner_reply_is_recognised_whatever_the_owner_phone_formatting():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), owner_phone="+91 98000-00000")
    world.customer_says("paid 15000 for INV-2234")

    world.owner_says("1")

    assert world.invoice().status == InvoiceStatus.PAID


# --- statements ------------------------------------------------------------------------------------------------------

STATEMENT = (
    "Date,Narration,Chq/Ref No,Credit\n"
    "25/11/2026,UPI/412345678901/RAJESH TRADERS/rajesh@okaxis,0000412345678901,15000.00\n"
    "25/11/2026,bad row,,not-a-number\n"
    "25/11/2026,ATM withdrawal,,\n"
)


def test_statement_upload_routes_credit_rows_to_owner_and_reports_skipped_rows():
    world = World()

    response = world.client.post(
        "/statements",
        files={"file": ("statement.csv", STATEMENT.encode(), "text/csv")},
        headers={"X-Admin-Token": ADMIN},
    )

    assert response.status_code == 200
    body = response.json()
    assert [p["upi_ref"] for p in body["payments"]] == ["412345678901"]
    assert [s["row"] for s in body["skipped"]] == [3]
    assert [a["approval_id"] for a in body["approvals"]] == world.approval_ids()
    assert body["approvals"][0]["decision"]["action"] == "mark_paid"
    assert world.texts_to(CUSTOMER) == []  # statement rows never message a customer


def test_statement_with_unknown_headers_is_400():
    world = World()

    response = world.client.post(
        "/statements",
        files={"file": ("s.csv", b"foo,bar\n1,2\n", "text/csv")},
        headers={"X-Admin-Token": ADMIN},
    )

    assert response.status_code == 400


# --- admin endpoints -------------------------------------------------------------------------------------------------

ADMIN_ROUTES = [
    ("get", "/logs"),
    ("get", "/logs.json"),
    ("get", "/approvals"),
    ("post", "/statements"),
    ("get", "/onboarding"),
]


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_refuse_missing_or_wrong_token(method, path):
    world = World()

    assert getattr(world.client, method)(path).status_code == 401
    assert getattr(world.client, method)(path, headers={"X-Admin-Token": "nope"}).status_code == 401


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_are_closed_when_no_admin_token_is_configured(method, path):
    world = World(admin_token="")

    assert getattr(world.client, method)(path, headers={"X-Admin-Token": ""}).status_code == 503


@pytest.mark.parametrize("path", ["/logs", "/logs.json", "/approvals", "/onboarding"])
def test_admin_token_works_as_header_or_query(path):
    world = World()

    assert world.client.get(path, headers={"X-Admin-Token": ADMIN}).status_code == 200
    bootstrap = world.client.get(f"{path}?token={ADMIN}", follow_redirects=False)
    assert bootstrap.status_code == 303
    assert bootstrap.headers["location"] == path
    assert "Secure" in bootstrap.headers["set-cookie"]


def test_twilio_webhook_needs_no_admin_token():
    world = World()

    assert_empty_twiml(world.customer_says("paid 15000"))


# --- dashboard -------------------------------------------------------------------------------------------------------

SPEC_FIELDS = {
    "timestamp",
    "business_id",
    "customer_id",
    "input_type",
    "input_language",
    "extracted_fields",
    "match_candidate",
    "match_confidence",
    "rule_applied",
    "decision",
    "approval_status",
    "approver",
    "final_message_sent",
}


def test_logs_json_has_every_spec_field_newest_first():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINDI))
    world.customer_says("मैंने 15000 भेज दिया बिल 2234")

    logs = world.logs()

    assert [r["step"] for r in logs] == ["customer_reply", "approval_requested", "decide", "match", "extract"]
    assert all(r.keys() >= SPEC_FIELDS for r in logs)
    decide = logs[2]
    assert decide["customer_id"] == CUSTOMER
    assert decide["input_language"] == "hi"
    assert decide["match_candidate"] == "INV-2234"
    assert decide["match_confidence"] == 1.0
    assert decide["rule_applied"] == "exact_match_close"
    assert decide["decision"] == "mark_paid"
    assert decide["approval_status"] == "pending"
    assert decide["extracted_fields"]["amount"] == 15000
    assert logs[0]["final_message_sent"] == world.texts_to(CUSTOMER)[0]


def test_logs_html_table_shows_every_field_and_escapes_values():
    world = World(ExtractedPayment(amount=15000))
    world.customer_says("<script>alert(1)</script>")

    page = world.client.get("/logs", headers={"X-Admin-Token": ADMIN})

    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "<script>alert(1)</script>" not in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    for field in SPEC_FIELDS:
        assert f"<th>{field}</th>" in page.text
    assert page.text.index("customer_reply") < page.text.index(">extract<")


def test_approvals_lists_pending_and_expires_timed_out_ones():
    world = World(ExtractedPayment(amount=10000, invoice_ref="INV-2234"))
    world.customer_says("paid 10000")
    [approval_id] = world.approval_ids()

    [pending] = world.client.get("/approvals", headers={"X-Admin-Token": ADMIN}).json()
    assert pending["approval_id"] == approval_id
    assert pending["decision"]["action"] == "mark_partial"

    world.clock.now = T0 + timedelta(minutes=61)

    assert world.client.get("/approvals", headers={"X-Admin-Token": ADMIN}).json() == []
    held = [r for r in world.logs() if r["step"] == "approval_held"]
    assert [r["approval_status"] for r in held] == ["timed_out"]


@pytest.mark.parametrize("path", ["/logs", "/logs.json", "/approvals"])
def test_dashboard_works_before_any_rules_exist(path):
    world = World(owner_phone="")  # nothing seeded, onboarding not done yet

    response = world.client.get(path, headers={"X-Admin-Token": ADMIN})

    assert response.status_code == 200


# --- Twilio trial mode: replies as TwiML (WB-39) ---------------------------------------------------------------------

STRANGER = "+919822222222"
MEDIA = "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1"


class TrialWorld(World):
    """whatsapp_mode=twilio_trial with the real OutboxMessenger; media downloads are recorded instead of fetched."""

    def __init__(self, payment: ExtractedPayment | None = None, store=None, **kwargs):
        self.downloads: list[str] = []
        store = store or FakeStore()

        def download(url: str) -> bytes:
            self.downloads.append(url)
            return b"audio"

        outbox = OutboxMessenger(store, BIZ, download, public_base_url=BASE)
        super().__init__(payment, store=store, messenger=outbox, whatsapp_mode="twilio_trial", **kwargs)

    def held_for(self, phone: str) -> list[dict]:
        return self.store.outbound(BIZ, phone)

    def approval_ids(self) -> list[str]:
        return [a.approval_id for a in self.store.pending_approvals(BIZ)]


STORES = pytest.mark.parametrize("make_store", [FakeStore, lambda: SqliteStore(":memory:")], ids=["fake", "sqlite"])


def twiml_messages(response) -> list[str]:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    root = ElementTree.fromstring(response.text)
    assert root.tag == "Response"
    assert all(child.tag == "Message" for child in root)
    return [child.text or "" for child in root]


@STORES
def test_trial_hindi_text_gets_the_hindi_ack_as_twiml_and_the_owner_prompt_stays_held(make_store):
    world = TrialWorld(
        store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINDI)
    )

    [ack] = twiml_messages(world.customer_says("मैंने 15000 भेज दिया बिल 2234"))

    assert "धन्यवाद" in ack and "बंद" not in ack
    assert world.held_for(CUSTOMER) == []  # delivered, so no longer held
    [prompt] = world.held_for(OWNER)
    assert prompt["kind"] == "approval" and prompt["approval_id"] == world.approval_ids()[0]
    assert "INV-2234" in prompt["body"] and f"{BASE}/approvals" in prompt["body"]
    assert prompt["body"] not in ack
    assert world.invoice().status == InvoiceStatus.OPEN


@STORES
def test_trial_voice_note_is_downloaded_transcribed_and_acknowledged_in_the_reply(make_store):
    transcript = "maine 15000 bhej diya invoice 2234 ke liye"
    world = TrialWorld(
        store=make_store(),
        payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINGLISH),
        transcript=transcript,
    )

    [ack] = twiml_messages(world.customer_says("", NumMedia="1", MediaUrl0=MEDIA, MediaContentType0="audio/ogg"))

    assert "dhanyavaad" in ack
    assert world.downloads == [MEDIA]
    assert world.extractor.calls == [transcript]
    assert len(world.held_for(OWNER)) == 1


def test_trial_unknown_sender_gets_the_same_question_as_in_default_mode():
    payment, scores = ExtractedPayment(amount=8000, payer_name="Rajesh"), {"INV-2234": 0.55, "INV-2235": 0.52}
    default = World(payment, scores, False, store=FakeStore())
    default.customer_says("Rajesh here, sent 8000", sender=STRANGER)
    [expected] = default.texts_to(STRANGER)
    trial = TrialWorld(payment, scores=scores, confident=False)

    [question] = twiml_messages(trial.customer_says("Rajesh here, sent 8000", sender=STRANGER))

    assert question == expected
    assert trial.held_for(OWNER) == [] and trial.approval_ids() == []


@STORES
def test_trial_confirmation_after_approval_is_delivered_with_the_customers_next_message(make_store):
    world = TrialWorld(
        store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINDI)
    )
    world.customer_says("मैंने 15000 भेज दिया बिल 2234")
    [approval_id] = world.approval_ids()

    owner_reply = twiml_messages(world.owner_says("Approve", payload=f"approve:{approval_id}"))

    assert world.invoice().status == InvoiceStatus.PAID
    assert all("बंद" not in m for m in owner_reply)  # the customer's confirmation never goes to the owner
    [held] = world.held_for(CUSTOMER)
    assert "INV-2234" in held["body"] and "बंद" in held["body"]

    world.extractor.result = ExtractedPayment(language=Language.HINDI)
    confirmation, *_ = twiml_messages(world.customer_says("धन्यवाद"))

    assert confirmation == held["body"]  # oldest first
    assert world.held_for(CUSTOMER) == []


@STORES
def test_trial_reply_is_xml_escaped(make_store):
    world = TrialWorld(store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.store.enqueue_outbound(BIZ, CUSTOMER, 'a < b & "c" > d</Message><Message>x', "text")

    response = world.customer_says("paid 15000")

    held, ack = twiml_messages(response)
    assert held == 'a < b & "c" > d</Message><Message>x'
    assert "&lt;/Message&gt;" in response.text


@STORES
def test_trial_reply_strips_xml_invalid_control_characters(make_store):
    world = TrialWorld(store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.store.enqueue_outbound(BIZ, CUSTOMER, "line\x0bbreak\x00\x1f\tok\n", "text")

    held, ack = twiml_messages(world.customer_says("paid 15000"))

    assert held == "linebreak\tok\n" and ack


def post_then_disconnect(world: World, form: dict) -> tuple[int, bytes]:
    """Drive the ASGI app as a server would when Twilio hangs up mid-request: after the body, receive() says
    http.disconnect."""
    form = {"NumMedia": "0", **form}
    signature = RequestValidator(TOKEN).compute_signature(f"{BASE}/twilio/whatsapp", form)
    body = urlencode(form).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/twilio/whatsapp",
        "raw_path": b"/twilio/whatsapp",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"bot.example.com"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
            (b"x-twilio-signature", signature.encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("bot.example.com", 443),
        "state": {},
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    sent: list[dict] = []

    async def receive() -> dict:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(world.app(scope, receive, send))
    [start] = [m for m in sent if m["type"] == "http.response.start"]
    return start["status"], b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


@STORES
def test_trial_disconnected_request_keeps_every_reply_held_for_the_next_message(make_store):
    world = TrialWorld(store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.store.enqueue_outbound(BIZ, CUSTOMER, "earlier confirmation", "text")

    status, body = post_then_disconnect(world, {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"})

    assert status == 200 and list(ElementTree.fromstring(body)) == []
    held = [m["body"] for m in world.held_for(CUSTOMER)]
    assert held[0] == "earlier confirmation" and len(held) == 2  # the new ack is held too
    assert len(world.approval_ids()) == 1  # the message itself was processed

    world.extractor.result = ExtractedPayment()
    messages = twiml_messages(world.customer_says("hello"))

    assert messages[:2] == held
    assert world.held_for(CUSTOMER) == []


@STORES
def test_trial_duplicate_message_sid_returns_empty_twiml_and_keeps_held_messages(make_store):
    world = TrialWorld(store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    form = {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}
    assert len(twiml_messages(world.post_twilio(form, sid="SMdup"))) == 1
    world.store.enqueue_outbound(BIZ, CUSTOMER, "later confirmation", "text")

    assert twiml_messages(world.post_twilio(form, sid="SMdup")) == []

    assert [m["body"] for m in world.held_for(CUSTOMER)] == ["later confirmation"]
    assert len(world.approval_ids()) == 1


def test_trial_bad_signature_is_403_and_nothing_runs():
    world = TrialWorld()

    response = world.post_twilio({"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000"}, signature="bm90")

    assert response.status_code == 403
    assert world.store.outbox == [] and world.logs() == []


def test_trial_sie_failure_returns_the_polite_fallback_and_logs_the_error():
    world = TrialWorld(extractor=BrokenExtractor())

    [reply] = twiml_messages(world.customer_says("मैंने 15000 भेज दिया"))

    assert "जल्द" in reply
    [error] = [r for r in world.logs() if r["step"] == "error"]
    assert error["final_message_sent"] == reply


def test_trial_store_failure_while_taking_replies_still_returns_twiml():
    class TakeFails(FakeStore):
        def take_outbound(self, business_id, to):
            raise RuntimeError("database is locked")

    world = TrialWorld(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), store=TakeFails())

    assert twiml_messages(world.customer_says("paid 15000")) == []
    assert len(world.held_for(CUSTOMER)) == 1  # still held for the next message


@STORES
def test_trial_owner_message_gets_their_own_held_messages(make_store):
    world = TrialWorld(store=make_store(), payment=ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
    world.customer_says("paid 15000")
    [prompt] = world.held_for(OWNER)

    messages = twiml_messages(world.owner_says("hello"))

    assert messages[0] == prompt["body"]
    assert "Reply 1 Approve" in messages[-1]
    assert world.held_for(OWNER) == []


def test_default_mode_ignores_the_outbox_and_still_sends_through_the_messenger():
    store = FakeStore()
    store.enqueue_outbound(BIZ, CUSTOMER, "held", "text")
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), store=store)

    assert_empty_twiml(world.customer_says("paid 15000"))

    assert len(world.texts_to(CUSTOMER)) == 1 and len(world.approval_ids()) == 1
    assert [m["body"] for m in store.outbound(BIZ, CUSTOMER)] == ["held"]


class SlowExtractor(FakeExtractor):
    def __init__(self, result: ExtractedPayment, delay_s: float):
        super().__init__(result)
        self.delay_s = delay_s

    def extract(self, text: str) -> ExtractedPayment:
        time.sleep(self.delay_s)
        return super().extract(text)


def test_trial_reply_waits_for_the_pipeline_and_does_not_block_other_requests():
    """The SIE work runs off the event loop: /healthz answers while a slow message is in flight."""
    world = TrialWorld(extractor=SlowExtractor(ExtractedPayment(amount=15000, invoice_ref="INV-2234"), 0.5))
    with ThreadPoolExecutor(1) as pool:
        started = time.monotonic()
        slow = pool.submit(world.customer_says, "paid 15000")
        time.sleep(0.1)
        health = world.client.get("/healthz")
        health_s = time.monotonic() - started
        [ack] = twiml_messages(slow.result())
        total_s = time.monotonic() - started

    assert health.status_code == 200 and health_s < 0.4
    assert total_s >= 0.5 and ack
