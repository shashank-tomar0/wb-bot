"""InboundHandler directly, with Twilio form params: real Pipeline, RuleEngine and Replies over FakeStore; fakes for SIE
and the messenger."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from app.config import Settings
from app.domain import BusinessRules, ExtractedPayment, Invoice, InvoiceStatus, Language
from app.inbound import InboundHandler
from app.pipeline import Pipeline
from app.replies import Replies
from app.rules import RuleEngine
from tests.fakes import FakeExtractor, FakeMatcher, FakeMessenger, FakeStore, FakeTranscriber

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"
T0 = datetime(2026, 11, 25, 10, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
MEDIA = "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1"


class RecordingMessenger(FakeMessenger):
    def __init__(self):
        super().__init__()
        self.downloads: list[str] = []

    def download_media(self, url: str) -> bytes:
        self.downloads.append(url)
        return super().download_media(url)


class CustomerSendFailsAfterFirst(RecordingMessenger):
    def send_text(self, to: str, body: str) -> str:
        if to == CUSTOMER and any(m["to"] == CUSTOMER for m in self.sent):
            raise RuntimeError("Twilio 63016: outside the 24h window")
        return super().send_text(to, body)


class BrokenExtractor:
    def extract(self, text: str) -> ExtractedPayment:
        raise RuntimeError("SIE extract failed: 503")


class World:
    def __init__(self, payment=None, extractor=None, messenger=None, store=None, transcript=""):
        self.store = store or FakeStore()
        self.store.save_rules(BusinessRules(business_id=BIZ, owner_phone=OWNER))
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
                )
            ],
        )
        self.messenger = messenger or RecordingMessenger()
        self.extractor = extractor or FakeExtractor(payment or ExtractedPayment(amount=15000, invoice_ref="INV-2234"))
        pipeline = Pipeline(
            store=self.store,
            extractor=self.extractor,
            transcriber=FakeTranscriber(transcript),
            matcher=FakeMatcher({"INV-2234": 1.0}, True),
            decider=RuleEngine(),
            replies=Replies(),
            messenger=self.messenger,
            clock=lambda: T0,
        )
        settings = Settings(_env_file=None, business_id=BIZ, owner_phone=OWNER)
        self.handler = InboundHandler(pipeline, settings)

    def customer(self, body: str, **extra) -> None:
        self.handler.handle({"From": f"whatsapp:{CUSTOMER}", "Body": body, "NumMedia": "0", **extra})

    def owner(self, body: str = "", **extra) -> None:
        self.handler.handle({"From": f"whatsapp:{OWNER}", "Body": body, "NumMedia": "0", **extra})

    def approval_ids(self) -> list[str]:
        return [m["approval_id"] for m in self.messenger.sent if m["kind"] == "approval"]

    def texts_to(self, phone: str) -> list[str]:
        return [m["body"] for m in self.messenger.sent if m["kind"] == "text" and m["to"] == phone]

    def steps(self, step: str) -> list:
        return [r for r in self.store.logs(BIZ) if r.step == step]


def test_customer_text_goes_through_the_pipeline_and_is_recorded_in_the_chat():
    world = World(ExtractedPayment(amount=15000, invoice_ref="INV-2234", language=Language.HINDI))

    world.customer("मैंने 15000 भेज दिया बिल 2234", MessageSid="SM1")

    assert len(world.approval_ids()) == 1
    [ack] = world.texts_to(CUSTOMER)
    assert "धन्यवाद" in ack
    assert {r.input_type.value for r in world.store.logs(BIZ)} == {"text"}
    assert [(c["phone"], c["direction"], c["body"], c["kind"]) for c in world.store.chat(BIZ)] == [
        (CUSTOMER, "in", "मैंने 15000 भेज दिया बिल 2234", "text")
    ]


def test_customer_voice_note_is_downloaded_transcribed_and_recorded_as_a_voice_line():
    transcript = "maine 15000 bhej diya invoice 2234 ke liye"
    world = World(transcript=transcript)

    world.customer("", NumMedia="1", MediaUrl0=MEDIA, MediaContentType0="audio/ogg")

    assert world.messenger.downloads == [MEDIA]
    assert world.extractor.calls == [transcript]
    assert len(world.approval_ids()) == 1
    assert {r.input_type.value for r in world.store.logs(BIZ)} == {"voice"}
    assert [(c["body"], c["kind"]) for c in world.store.chat(BIZ, CUSTOMER)] == [("[voice note]", "voice")]


def test_bare_upi_reference_is_a_upi_ref_message():
    world = World(ExtractedPayment(amount=15000, upi_ref="412345678901"))

    world.customer("UTR 412345678901")

    assert {r.input_type.value for r in world.store.logs(BIZ)} == {"upi_ref"}


def test_owner_approve_button_closes_the_invoice_and_the_owner_line_is_recorded():
    world = World()
    world.customer("paid 15000 for INV-2234")
    [approval_id] = world.approval_ids()

    world.owner("Approve", ButtonPayload=f"approve:{approval_id}")

    assert world.store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PAID
    assert [(c["direction"], c["body"]) for c in world.store.chat(BIZ, OWNER)] == [("in", "Approve")]


def test_owner_lone_1_approves_the_single_pending_approval():
    world = World()
    world.customer("paid 15000 for INV-2234")

    world.owner("1")

    assert world.store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PAID


def test_owner_unknown_text_gets_the_reply_help():
    world = World()

    world.owner("hello")

    [help_text] = world.texts_to(OWNER)
    assert "Reply 1 Approve" in help_text


def test_duplicate_message_sid_is_processed_and_recorded_once():
    world = World()

    world.customer("paid 15000", MessageSid="SMdup")
    world.customer("paid 15000", MessageSid="SMdup")

    assert len(world.approval_ids()) == 1
    assert len(world.texts_to(CUSTOMER)) == 1
    assert len(world.store.chat(BIZ)) == 1


def test_claim_then_process_is_what_handle_does():
    world = World()
    params = {"From": f"whatsapp:{CUSTOMER}", "Body": "paid 15000", "NumMedia": "0", "MessageSid": "SM9"}

    assert world.handler.claim(params) is True
    world.handler.process(params)

    assert world.handler.claim(params) is False
    world.handler.handle(params)  # already seen: nothing happens
    assert len(world.approval_ids()) == 1


def test_pipeline_failure_sends_the_fallback_in_the_customers_language_and_logs_an_error():
    world = World(extractor=BrokenExtractor())

    world.customer("मैंने 15000 भेज दिया", ProfileName="Rajesh")

    [reply] = world.texts_to(CUSTOMER)
    assert "जल्द" in reply
    [error] = world.steps("error")
    assert error.customer_id == CUSTOMER
    assert error.input_language == Language.HINDI
    assert "503" in error.extracted_fields["error"]
    assert error.extracted_fields["form"] == {
        "Body": "मैंने 15000 भेज दिया",
        "From": f"whatsapp:{CUSTOMER}",
        "NumMedia": "0",
    }
    assert error.final_message_sent == reply


def test_unparseable_sender_is_logged_and_gets_no_reply():
    world = World()

    world.handler.handle({"From": "whatsapp:garbage", "Body": "paid 15000"})

    assert world.messenger.sent == []
    [error] = world.store.logs(BIZ)
    assert error.step == "error" and error.customer_id is None
    assert "garbage" in error.extracted_fields["error"]


def test_failed_confirmation_after_approval_is_logged_as_customer_notify_failed():
    world = World(messenger=CustomerSendFailsAfterFirst())
    world.customer("paid 15000 for INV-2234")
    [approval_id] = world.approval_ids()

    world.owner("Approve", ButtonPayload=f"approve:{approval_id}")

    assert world.store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PAID
    [failed] = world.steps("customer_notify_failed")
    assert failed.customer_id == CUSTOMER and failed.approver == OWNER
    assert "63016" in failed.extracted_fields["error"]
    assert world.steps("error") == []


def test_chat_log_failure_does_not_stop_the_message():
    class ChatFails(FakeStore):
        def record_chat(self, business_id, phone, direction, body, kind="text"):
            raise RuntimeError("database is locked")

    world = World(store=ChatFails())

    world.customer("paid 15000 for INV-2234")

    assert len(world.approval_ids()) == 1
    assert world.steps("error") == []


def test_web_chat_messages_are_not_recorded_twice():
    store = FakeStore()
    handler = InboundHandler.__new__(InboundHandler)
    handler.store, handler.business_id = store, "biz_001"
    handler._record_chat({"MessageSid": "WEBabc", "Body": "hi"}, "+919958780881")
    handler._record_chat({"MessageSid": "SMabc", "Body": "hi"}, "+919958780881")
    assert [line["body"] for line in store.chat("biz_001")] == ["hi"]


def test_voice_note_without_fetchable_audio_asks_for_text_once_and_runs_no_pipeline():
    store = FakeStore()
    messenger = FakeMessenger()
    extractor = FakeExtractor(ExtractedPayment(amount=1))
    pipeline = Pipeline(
        store=store,
        extractor=extractor,
        transcriber=FakeTranscriber("never used"),
        matcher=FakeMatcher({}, False),
        decider=RuleEngine(),
        replies=Replies(),
        messenger=messenger,
        clock=lambda: datetime(2026, 12, 7, tzinfo=UTC),
    )
    store.save_rules(BusinessRules(business_id="biz_001", owner_phone="+919800000000"))
    handler = InboundHandler(pipeline, Settings(_env_file=None, business_id="biz_001", owner_phone="+919800000000"))
    params = {
        "MessageSid": "SMv1",
        "From": "whatsapp:+919958780881",
        "Body": "",
        "NumMedia": "1",
        "MediaError": "TwilioException: HTTP 403 Message does not belong to account in request",
    }

    handler.handle(params)
    handler.handle(params)  # the poller lists it again: dedupe keeps it to one reply

    [sent] = [m for m in messenger.sent if m["to"] == "+919958780881"]
    assert sent["body"] == Replies().voice_unavailable(Language.HINGLISH)  # new customer: Hinglish
    assert extractor.calls == []
    [err] = [r for r in store.logs("biz_001") if r.step == "error"]
    assert err.input_type == "voice" and "403" in err.extracted_fields["error"]
