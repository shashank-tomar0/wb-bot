"""OutboxMessenger holds every outgoing message in the store; only media download goes to Twilio."""

from __future__ import annotations

from app.channels.outbox_messenger import OutboxMessenger
from tests.fakes import FakeStore

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"


def messenger(store: FakeStore, downloads: list[str] | None = None, base: str = "https://bot.example.com/"):
    def download(url: str) -> bytes:
        (downloads if downloads is not None else []).append(url)
        return b"ogg-bytes"

    return OutboxMessenger(store, BIZ, download, public_base_url=base)


def test_send_text_is_held_for_the_recipient_and_nothing_else():
    store = FakeStore()

    message_id = messenger(store).send_text(CUSTOMER, "धन्यवाद")

    assert message_id
    assert store.outbound(BIZ, CUSTOMER) == [
        {"business_id": BIZ, "to": CUSTOMER, "body": "धन्यवाद", "kind": "text", "approval_id": None, "created_at": None}
    ]
    assert store.outbound(BIZ, OWNER) == []


def test_approval_request_is_held_with_its_id_and_points_to_the_dashboard():
    store = FakeStore()

    messenger(store).send_approval_request(OWNER, "apr_7", "Mark INV-2234 paid, Rs 15000?")

    [held] = store.outbound(BIZ, OWNER)
    assert (held["kind"], held["approval_id"]) == ("approval", "apr_7")
    assert held["body"].startswith("Mark INV-2234 paid, Rs 15000?")
    assert held["body"].endswith("Approve on the dashboard: https://bot.example.com/approvals")


def test_messages_come_back_oldest_first_and_are_taken_once():
    store = FakeStore()
    outbox = messenger(store)

    outbox.send_text(CUSTOMER, "first")
    outbox.send_text(CUSTOMER, "second")

    assert store.take_outbound(BIZ, CUSTOMER) == ["first", "second"]
    assert store.take_outbound(BIZ, CUSTOMER) == []


def test_download_media_delegates_to_the_fallback():
    downloads: list[str] = []

    audio = messenger(FakeStore(), downloads).download_media("https://api.twilio.com/Media/ME1")

    assert audio == b"ogg-bytes"
    assert downloads == ["https://api.twilio.com/Media/ME1"]
