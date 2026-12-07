"""TwilioPoller (WB-46) against a fake Twilio REST client: no network, except the one live test that only lists."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import pytest

from app.channels.twilio_poller import TwilioPoller
from app.config import Settings
from app.domain import BusinessRules, ExtractedPayment, Invoice
from app.inbound import InboundHandler
from app.pipeline import Pipeline
from app.replies import Replies
from app.rules import RuleEngine
from tests.fakes import FakeExtractor, FakeMatcher, FakeMessenger, FakeStore, FakeTranscriber

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"
SENDER = "whatsapp:+17372508034"
START = datetime(2026, 11, 25, 4, 30, tzinfo=UTC)


@dataclass
class FakeMedia:
    uri: str
    content_type: str


@dataclass
class FakeMessage:
    sid: str
    body: str
    date_sent: datetime
    from_: str = f"whatsapp:{CUSTOMER}"
    to: str = SENDER
    direction: str = "inbound"
    num_media: str = "0"
    media: list[FakeMedia] = field(default_factory=list)


class FakeMediaList:
    def __init__(self, media: list[FakeMedia] | None):
        self._media = media

    def list(self, **_):
        if self._media is None:
            raise RuntimeError("HTTP 403 Message does not belong to account in request")
        return list(self._media)


class FakeMessageContext:
    def __init__(self, message: FakeMessage):
        self.media = FakeMediaList(message.media)


class FakeMessages:
    """`client.messages.list(...)` and `client.messages(sid).media.list()`, the two calls the poller makes."""

    def __init__(self, messages: list[FakeMessage]):
        self.messages = messages
        self.list_calls: list[dict] = []
        self.failures: list[Exception] = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        if self.failures:
            raise self.failures.pop(0)
        after = kwargs.get("date_sent_after")
        return [
            m for m in reversed(self.messages) if m.to == kwargs.get("to") and (after is None or m.date_sent >= after)
        ]  # Twilio lists newest first

    def __call__(self, sid: str) -> FakeMessageContext:
        return FakeMessageContext(next(m for m in self.messages if m.sid == sid))


class FakeTwilio:
    def __init__(self, *messages: FakeMessage):
        self.messages = FakeMessages(list(messages))


class RecordingHandler:
    def __init__(self, store: FakeStore | None = None):
        self.store = store or FakeStore()
        self.calls: list[dict[str, str]] = []

    def handle(self, params: dict[str, str]) -> None:
        self.calls.append(params)


def settings(**extra) -> Settings:
    return Settings(
        _env_file=None,
        business_id=BIZ,
        owner_phone=OWNER,
        twilio_whatsapp_from=SENDER,
        whatsapp_mode="twilio_poll",
        poll_interval_s=0.01,
        **extra,
    )


def poller(client: FakeTwilio, handler, now: datetime = START) -> TwilioPoller:
    return TwilioPoller(client, settings(), handler, clock=lambda: now)


def test_lists_inbound_messages_to_the_sender_since_ten_minutes_before_start():
    client = FakeTwilio()

    poller(client, RecordingHandler()).poll_once()

    [call] = client.messages.list_calls
    assert call["to"] == SENDER
    assert call["date_sent_after"] == START - timedelta(minutes=10)


def test_maps_a_text_message_to_twilio_form_params():
    client = FakeTwilio(FakeMessage("SM1", "paid 15000 INV-2234", START))
    handler = RecordingHandler()

    poller(client, handler).poll_once()

    assert handler.calls == [
        {
            "MessageSid": "SM1",
            "From": f"whatsapp:{CUSTOMER}",
            "To": SENDER,
            "Body": "paid 15000 INV-2234",
            "NumMedia": "0",
        }
    ]


def test_hands_messages_over_oldest_first():
    client = FakeTwilio(
        FakeMessage("SM2", "second", START + timedelta(seconds=5)),
        FakeMessage("SM1", "first", START - timedelta(minutes=9)),
        FakeMessage("SM3", "third", START + timedelta(seconds=9)),
    )
    handler = RecordingHandler()

    poller(client, handler).poll_once()

    assert [c["MessageSid"] for c in handler.calls] == ["SM1", "SM2", "SM3"]


def test_media_url_is_the_api_url_without_json_and_carries_the_content_type():
    uri = "/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1.json"
    client = FakeTwilio(FakeMessage("MM1", "", START, num_media="1", media=[FakeMedia(uri, "audio/ogg")]))
    handler = RecordingHandler()

    poller(client, handler).poll_once()

    [params] = handler.calls
    assert params["NumMedia"] == "1"
    assert params["MediaUrl0"] == "https://api.twilio.com/2010-04-01/Accounts/AC1/Messages/MM1/Media/ME1"
    assert params["MediaContentType0"] == "audio/ogg"


def test_skips_the_join_keyword_and_outbound_messages():
    client = FakeTwilio(
        FakeMessage("SM1", "join twilio-trial", START),
        FakeMessage("SM2", "  JOIN some-words ", START),
        FakeMessage("SM3", "reply", START, direction="outbound-api"),
        FakeMessage("SM4", "join me for chai? paid 500", START),
        FakeMessage("SM5", "joined payment 500", START),
    )
    handler = RecordingHandler()

    poller(client, handler).poll_once()

    assert [c["MessageSid"] for c in handler.calls] == ["SM4", "SM5"]


def test_records_the_last_successful_poll_time():
    client = FakeTwilio()
    clock = [START]
    p = TwilioPoller(client, settings(), RecordingHandler(), clock=lambda: clock[0])
    assert p.last_success is None

    clock[0] = START + timedelta(seconds=30)
    p.poll_once()
    assert p.last_success == START + timedelta(seconds=30)

    client.messages.failures.append(RuntimeError("Twilio 20003"))
    clock[0] = START + timedelta(seconds=60)
    with pytest.raises(RuntimeError):
        p.poll_once()
    assert p.last_success == START + timedelta(seconds=30)


def test_one_failing_message_does_not_block_the_others_and_is_logged():
    class Flaky(RecordingHandler):
        def handle(self, params):
            if params["MessageSid"] == "SM1":
                raise RuntimeError("store is locked")
            super().handle(params)

    client = FakeTwilio(FakeMessage("SM1", "a", START), FakeMessage("SM2", "b", START + timedelta(seconds=1)))
    handler = Flaky()

    poller(client, handler).poll_once()

    assert [c["MessageSid"] for c in handler.calls] == ["SM2"]
    [record] = [r for r in handler.store.logs(BIZ) if r.step == "poll_error"]
    assert record.extracted_fields["message_sid"] == "SM1"
    assert "store is locked" in record.extracted_fields["error"]


def test_run_keeps_polling_after_an_exception_and_logs_poll_error():
    client = FakeTwilio(FakeMessage("SM1", "paid", START))
    client.messages.failures.append(RuntimeError("Twilio 503"))
    handler = RecordingHandler()
    p = poller(client, handler)
    stop = threading.Event()

    thread = threading.Thread(target=p.run, args=(stop,), daemon=True)
    thread.start()
    for _ in range(500):
        if handler.calls:
            break
        threading.Event().wait(0.01)
    stop.set()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert handler.calls[0]["MessageSid"] == "SM1"
    [record] = [r for r in handler.store.logs(BIZ) if r.step == "poll_error"]
    assert "Twilio 503" in record.extracted_fields["error"]


def test_run_returns_promptly_when_stopped():
    p = TwilioPoller(FakeTwilio(), settings().model_copy(update={"poll_interval_s": 60}), RecordingHandler())
    stop = threading.Event()
    thread = threading.Thread(target=p.run, args=(stop,), daemon=True)
    thread.start()
    stop.set()
    thread.join(timeout=2)

    assert not thread.is_alive()


def test_poller_feeds_a_real_inbound_handler_and_repeated_polls_do_not_reprocess():
    store = FakeStore()
    store.save_rules(BusinessRules(business_id=BIZ, owner_phone=OWNER))
    store.upsert_invoices(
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
    messenger = FakeMessenger()
    pipeline = Pipeline(
        store=store,
        extractor=FakeExtractor(ExtractedPayment(amount=15000, invoice_ref="INV-2234")),
        transcriber=FakeTranscriber(""),
        matcher=FakeMatcher({"INV-2234": 1.0}, True),
        decider=RuleEngine(),
        replies=Replies(),
        messenger=messenger,
        clock=lambda: START,
    )
    handler = InboundHandler(pipeline, settings())
    client = FakeTwilio(
        FakeMessage("SM0", "join twilio-trial", START - timedelta(minutes=5)),
        FakeMessage("SM1", "15000 bhej diye INV-2234", START),
    )
    p = poller(client, handler)

    p.poll_once()
    p.poll_once()

    assert [(c["phone"], c["direction"], c["body"]) for c in store.chat(BIZ) if c["direction"] == "in"] == [
        (CUSTOMER, "in", "15000 bhej diye INV-2234")
    ]
    assert [m["kind"] for m in messenger.sent] == ["approval", "text"]
    assert messenger.sent[0]["to"] == OWNER


@pytest.mark.live
def test_live_lists_inbound_messages_and_skips_the_join_keyword():
    """Real Twilio, list only: the sandbox join message is the one inbound message we know exists."""
    from twilio.rest import Client

    real = Settings()
    if not (real.twilio_account_sid and real.twilio_auth_token.get_secret_value()):
        pytest.skip("TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN not set")
    client = Client(real.twilio_account_sid, real.twilio_auth_token.get_secret_value())
    handler = RecordingHandler()
    p = TwilioPoller(client, real, handler, since=datetime(2020, 1, 1, tzinfo=UTC))

    seen = p.poll_once()

    assert seen >= 1
    assert all(c["MessageSid"].startswith(("SM", "MM")) for c in handler.calls)
    assert not any(c["Body"].strip().lower().startswith("join ") for c in handler.calls)
    assert p.skipped >= 1


def run_until(p: TwilioPoller, done) -> None:
    stop = threading.Event()
    thread = threading.Thread(target=p.run, args=(stop,), daemon=True)
    thread.start()
    for _ in range(500):
        if done():
            break
        threading.Event().wait(0.01)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


def steps(handler) -> list[str]:
    return [r.step for r in handler.store.logs(BIZ) if r.step.startswith("poll_")]


def test_an_outage_is_logged_once_when_it_starts_and_once_when_it_ends():
    client = FakeTwilio(FakeMessage("SM1", "paid", START))
    client.messages.failures.extend(RuntimeError(f"Network is unreachable {i}") for i in range(5))
    handler = RecordingHandler()
    p = poller(client, handler)

    run_until(p, lambda: handler.calls)

    assert steps(handler) == ["poll_error", "poll_recovered"]
    first = next(r for r in handler.store.logs(BIZ) if r.step == "poll_error")
    assert "Network is unreachable 0" in first.extracted_fields["error"]
    recovered = next(r for r in handler.store.logs(BIZ) if r.step == "poll_recovered")
    assert recovered.extracted_fields["failed_polls"] == 5


def test_a_healthy_poller_writes_no_poll_records():
    client = FakeTwilio(FakeMessage("SM1", "paid", START))
    handler = RecordingHandler()
    p = poller(client, handler)

    run_until(p, lambda: len(client.messages.list_calls) >= 5)

    assert steps(handler) == []


def test_the_listing_window_moves_forward_after_each_successful_poll():
    later = START + timedelta(hours=2)
    times = iter([START, START, START, later, later])  # constructor, then (started, finished) for each poll
    client = FakeTwilio()
    p = TwilioPoller(client, settings(), RecordingHandler(), clock=lambda: next(times))

    p.poll_once()
    p.poll_once()

    assert client.messages.list_calls[0]["date_sent_after"] == START - timedelta(minutes=10)
    assert client.messages.list_calls[1]["date_sent_after"] == START - timedelta(minutes=10)
    assert p.since == later - timedelta(minutes=10)


def test_a_failed_poll_does_not_move_the_window():
    client = FakeTwilio()
    client.messages.failures.append(RuntimeError("down"))
    p = poller(client, RecordingHandler())
    before = p.since

    with pytest.raises(RuntimeError):
        p.poll_once()

    assert p.since == before


def test_a_voice_note_whose_audio_cannot_be_fetched_is_handed_over_without_media():
    msg = FakeMessage("SMvoice", "", START, num_media="1", media=None)  # Twilio trial: the media list is 403
    handler = RecordingHandler()
    p = poller(FakeTwilio(msg), handler)

    p.poll_once()

    [params] = handler.calls
    assert params["MessageSid"] == "SMvoice" and params["NumMedia"] == "1"
    assert "MediaUrl0" not in params
    assert params["MediaError"].startswith("RuntimeError: HTTP 403")
