"""ChatMessenger writes every outgoing message to the web chat log; media comes from Twilio or from a web upload."""

from __future__ import annotations

import pytest

from app.channels.chat_messenger import ChatMessenger
from app.config import Settings
from tests.fakes import FakeStore

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"


def messenger(store: FakeStore, downloads: list[str] | None = None, base: str = "https://bot.example.com/"):
    def download(url: str) -> bytes:
        (downloads if downloads is not None else []).append(url)
        return b"twilio-ogg"

    settings = Settings(_env_file=None, business_id=BIZ, public_base_url=base)
    return ChatMessenger(store, BIZ, settings, download=download)


def test_send_text_is_an_outgoing_chat_line_for_the_recipient():
    store = FakeStore()

    message_id = messenger(store).send_text(CUSTOMER, "धन्यवाद, ₹15,000 मिल गए")

    assert message_id
    assert store.chat(BIZ, CUSTOMER) == [
        {"phone": CUSTOMER, "direction": "out", "body": "धन्यवाद, ₹15,000 मिल गए", "kind": "text", "created_at": None}
    ]
    assert store.chat(BIZ, OWNER) == []
    assert store.outbound(BIZ) == []


def test_approval_request_is_an_approval_line_that_points_to_the_dashboard():
    store = FakeStore()

    messenger(store).send_approval_request(OWNER, "apr_7", "Mark INV-2234 paid, Rs 15000?")

    [line] = store.chat(BIZ, OWNER)
    assert (line["direction"], line["kind"]) == ("out", "approval")
    assert (
        line["body"] == "Mark INV-2234 paid, Rs 15000?\n\nApprove on the dashboard: https://bot.example.com/approvals"
    )


def test_message_ids_are_unique():
    chat = messenger(FakeStore())

    assert chat.send_text(CUSTOMER, "a") != chat.send_text(CUSTOMER, "b")


def test_download_media_delegates_twilio_urls():
    downloads: list[str] = []

    audio = messenger(FakeStore(), downloads).download_media("https://api.twilio.com/Media/ME1")

    assert audio == b"twilio-ogg"
    assert downloads == ["https://api.twilio.com/Media/ME1"]


def test_uploaded_audio_is_served_from_memory_without_calling_twilio():
    downloads: list[str] = []
    chat = messenger(FakeStore(), downloads)

    url = chat.register_upload(b"web-ogg", "audio/ogg")

    assert url.startswith("upload:")
    assert chat.download_media(url) == b"web-ogg"
    assert downloads == []


def test_each_upload_gets_its_own_url():
    chat = messenger(FakeStore())

    first, second = chat.register_upload(b"one", "audio/ogg"), chat.register_upload(b"two", "audio/webm")

    assert first != second
    assert (chat.download_media(first), chat.download_media(second)) == (b"one", b"two")


def test_unknown_upload_is_an_error_not_a_twilio_call():
    downloads: list[str] = []

    with pytest.raises(KeyError):
        messenger(FakeStore(), downloads).download_media("upload:nope")
    assert downloads == []
