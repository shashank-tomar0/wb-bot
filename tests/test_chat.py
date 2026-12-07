"""Web chat view (WB-47): WhatsApp-style conversation pages and a web form that simulates an inbound message.

The router is mounted on a bare FastAPI app with FakeStore; the handler is a recording stub, except one test that
wires the real Pipeline with ChatMessenger so the bot's replies land in the chat log.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE
from app.api.chat import chat_router
from app.channels.chat_messenger import ChatMessenger
from app.config import Settings
from app.domain import (
    Action,
    BusinessRules,
    Decision,
    ExtractedPayment,
    InboundMessage,
    InputType,
    Invoice,
)
from app.pipeline import Pipeline
from app.web.ui import STATIC_DIR
from tests.fakes import FakeDecisionEngine, FakeExtractor, FakeMatcher, FakeReplyWriter, FakeStore

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"
OTHER = "+919822222222"
ADMIN = "admin-s3cret"
BANNER = (
    "Messages from WhatsApp are real; replies are shown here because the Twilio trial account cannot send WhatsApp "
    "messages."
)


class RecordingHandler:
    def __init__(self):
        self.calls: list[dict[str, str]] = []

    def handle(self, params: dict[str, str]) -> None:
        self.calls.append(params)


class RecordingTranscriber:
    def __init__(self):
        self.audio: list[tuple[bytes, str]] = []

    def transcribe(self, audio: bytes, content_type: str) -> str:
        self.audio.append((audio, content_type))
        return "15000 bhej diye INV-2234"


class PipelineHandler:
    """Stands in for app.inbound.InboundHandler: Twilio-style params -> InboundMessage -> Pipeline."""

    def __init__(self, pipeline: Pipeline):
        self.pipeline = pipeline

    def handle(self, params: dict[str, str]) -> None:
        voice = int(params.get("NumMedia") or 0) > 0
        self.pipeline.handle_customer_message(
            InboundMessage(
                business_id=BIZ,
                sender_phone=params["From"].removeprefix("whatsapp:"),
                input_type=InputType.VOICE if voice else InputType.TEXT,
                text=params.get("Body") or None,
                media_url=params.get("MediaUrl0"),
                media_content_type=params.get("MediaContentType0"),
                received_at=datetime(2026, 11, 25, 10, 0),
            )
        )


def settings() -> Settings:
    return Settings(_env_file=None, business_id=BIZ, owner_phone=OWNER, public_base_url="https://bot.example.com")


def build(store: FakeStore | None = None, handler=None, pipeline: Pipeline | None = None, login: bool = True):
    store = store if store is not None else FakeStore()
    if pipeline is None:
        pipeline = make_pipeline(store, RecordingTranscriber())
    handler = handler if handler is not None else RecordingHandler()
    app = FastAPI()
    app.include_router(chat_router(store, pipeline, handler, settings(), admin_token=ADMIN, secure_cookie=False))
    client = TestClient(app)
    if login:
        client.cookies.set(ADMIN_COOKIE, ADMIN)
    return client, store, handler, pipeline


def make_pipeline(store: FakeStore, transcriber) -> Pipeline:
    decision = Decision(
        action=Action.MARK_PAID,
        invoice_id="INV-2234",
        amount=15000,
        requires_approval=True,
        rule_applied="exact_match_close",
        reason="15000 == balance 15000",
    )
    return Pipeline(
        store=store,
        extractor=FakeExtractor(ExtractedPayment(amount=15000, invoice_ref="INV-2234")),
        transcriber=transcriber,
        matcher=FakeMatcher({"INV-2234": 0.95}, confident=True),
        decider=FakeDecisionEngine(decision),
        replies=FakeReplyWriter(),
        messenger=ChatMessenger(store, BIZ, settings(), download=lambda url: b"from-twilio"),
        clock=lambda: datetime(2026, 11, 25, 10, 0),
    )


def onboard(store: FakeStore) -> None:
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


# --- admin guard ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/chat", f"/chat/{CUSTOMER}", f"/chat/{CUSTOMER}/send"])
def test_pages_need_the_admin_token(path):
    client, *_ = build(login=False)

    assert client.get(path).status_code == 401


def test_sending_needs_the_admin_token():
    client, _, handler, _ = build(login=False)

    response = client.post(f"/chat/{CUSTOMER}/send", data={"body": "paid"}, follow_redirects=False)

    assert response.status_code == 401
    assert handler.calls == []


def test_token_in_the_url_starts_a_session_and_is_dropped_from_the_url():
    client, *_ = build(login=False)

    response = client.get(f"/chat?token={ADMIN}", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/chat"
    assert client.get("/chat").status_code == 200


# --- conversation list ---------------------------------------------------------------------------------------------


def test_chat_list_shows_each_phone_once_with_its_last_line_most_recent_first():
    store = FakeStore()
    store.record_chat(BIZ, CUSTOMER, "in", "paid 15000")
    store.record_chat(BIZ, OTHER, "in", "hello")
    store.record_chat(BIZ, CUSTOMER, "out", "Thanks, received")
    store.record_chat("biz_other", "+919833333333", "in", "not ours")
    client, *_ = build(store)

    page = client.get("/chat").text

    assert page.count(f'href="/chat/{CUSTOMER}"') == 1
    assert page.count(f'href="/chat/{OTHER}"') == 1
    assert "Thanks, received" in page
    assert "paid 15000" not in page
    assert page.index(CUSTOMER) < page.index(OTHER)
    assert "+919833333333" not in page and "not ours" not in page


def test_chat_list_without_conversations_says_so_and_offers_to_open_a_phone():
    client, *_ = build()

    page = client.get("/chat").text

    assert "No conversations yet" in page
    assert '<div class="dh-empty">' in page
    assert '<form method="get" action="/chat"' in page


def test_opening_a_phone_from_the_list_goes_to_its_conversation():
    client, *_ = build()

    response = client.get("/chat", params={"phone": "+91 98111-11111"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/chat/{CUSTOMER}"


def test_opening_a_bad_phone_is_rejected():
    client, *_ = build()

    assert client.get("/chat", params={"phone": "rajesh"}, follow_redirects=False).status_code == 400


def test_chat_list_rows_show_avatar_role_badge_and_preview_on_the_shell():
    store = FakeStore()
    store.save_rules(BusinessRules(business_id=BIZ, owner_phone=OWNER))
    store.record_chat(BIZ, CUSTOMER, "in", "पंद्रह हज़ार भेज दिए")
    store.record_chat(BIZ, OWNER, "out", "Mark INV-2234 paid?", "approval")
    client, *_ = build(store)

    page = client.get("/chat").text

    assert '<div class="wb-app">' in page  # the shared shell from app.web.ui.page
    assert '<a href="/chat" aria-current="page">Conversations</a>' in page
    assert '<span class="dh-avatar" aria-hidden="true">C</span>' in page
    assert '<span class="dh-avatar" aria-hidden="true">O</span>' in page
    assert '<span class="dh-badge">Customer</span>' in page
    assert '<span class="dh-badge dh-badge--green">Owner</span>' in page
    assert "पंद्रह हज़ार भेज दिए" in page
    assert "You: Mark INV-2234 paid?" in page
    assert 'http-equiv="refresh"' not in page
    assert "<script" not in page


def test_list_preview_is_escaped():
    store = FakeStore()
    store.record_chat(BIZ, CUSTOMER, "in", "<b>bold</b>")
    client, *_ = build(store)

    page = client.get("/chat").text

    assert "<b>bold</b>" not in page
    assert "&lt;b&gt;bold&lt;/b&gt;" in page


# --- conversation page ---------------------------------------------------------------------------------------------


def test_conversation_shows_in_and_out_bubbles_in_order_with_kind_and_time():
    store = FakeStore()
    store.chats.append(
        {
            "business_id": BIZ,
            "phone": CUSTOMER,
            "direction": "in",
            "body": "[voice note]",
            "kind": "voice",
            "created_at": "2026-11-25T04:30:00+00:00",
        }
    )
    store.record_chat(BIZ, CUSTOMER, "out", "Thanks, checking")
    store.record_chat(BIZ, OTHER, "in", "someone else")
    client, *_ = build(store)

    page = client.get(f"/chat/{CUSTOMER}").text

    assert '<div class="wb-bubble" data-dir="in" data-kind="voice">' in page
    assert '<div class="wb-bubble" data-dir="out" data-kind="text">' in page
    assert page.index("[voice note]") < page.index("Thanks, checking")
    assert '<span class="dh-badge dh-badge--blue">voice</span>' in page
    assert "10:00" in page  # 04:30 UTC shown in IST
    assert "someone else" not in page


def test_conversation_has_the_phone_header_banner_refresh_and_approvals_link():
    client, *_ = build()

    page = client.get(f"/chat/{CUSTOMER}").text

    assert f"<h1>{CUSTOMER}</h1>" in page
    assert '<div class="dh-alert" data-kind="warn" role="status">' in page
    assert BANNER in page
    assert '<meta http-equiv="refresh" content="4">' in page
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in page
    assert 'href="/approvals"' in page
    assert f'href="/chat/{CUSTOMER}/send"' in page
    assert "<script" not in page


def test_conversation_is_on_the_shell_with_the_role_and_a_link_back():
    client, *_ = build()

    page = client.get(f"/chat/{CUSTOMER}").text

    assert '<div class="wb-app">' in page
    assert '<a href="/chat" aria-current="page">Conversations</a>' in page
    assert 'href="/chat">' in page and "All conversations" in page
    assert "Customer · WhatsApp" in page
    assert "No messages yet" in page


def test_compose_page_has_a_sticky_composer_with_text_and_optional_audio():
    client, *_ = build()

    page = client.get(f"/chat/{CUSTOMER}/send").text

    assert '<footer class="wb-composer">' in page
    assert ".wb-composer{position:sticky;bottom:0" in (STATIC_DIR / "app.css").read_text()
    assert 'accept="audio/*"' in page
    assert '"(web)"' in page
    assert f'href="/chat/{CUSTOMER}"' in page  # back to the live view


def test_error_notice_uses_the_shared_notice():
    client, *_ = build()

    page = client.get(f"/chat/{CUSTOMER}?error=1").text

    assert 'class="dh-notice wb-notice" data-kind="bad" role="alert"' in page
    assert "could not be processed" in page


def test_message_bodies_are_escaped_and_keep_line_breaks():
    store = FakeStore()
    store.record_chat(BIZ, CUSTOMER, "in", '<script>alert("x")</script>\nline two')
    client, *_ = build(store)

    page = client.get(f"/chat/{CUSTOMER}").text

    assert "<script>alert" not in page
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in page
    assert "line two" in page


def test_approval_lines_are_marked_as_approvals():
    store = FakeStore()
    store.record_chat(BIZ, OWNER, "out", "Mark INV-2234 paid?", "approval")
    client, *_ = build(store)

    page = client.get(f"/chat/{OWNER}").text

    assert '<div class="wb-bubble" data-dir="out" data-kind="approval">' in page
    assert '<span class="dh-badge wb-badge-warn">approval</span>' in page


def test_whatsapp_prefixed_or_spaced_phone_in_the_url_shows_the_same_conversation():
    store = FakeStore()
    store.record_chat(BIZ, CUSTOMER, "in", "paid")
    client, *_ = build(store)

    assert "paid" in client.get("/chat/whatsapp:+919811111111").text


def test_conversation_for_a_bad_phone_is_404():
    client, *_ = build()

    assert client.get("/chat/not-a-phone").status_code == 404


def test_compose_page_shows_the_conversation_and_a_form_but_does_not_auto_refresh():
    store = FakeStore()
    store.record_chat(BIZ, CUSTOMER, "out", "Thanks")
    client, *_ = build(store)

    page = client.get(f"/chat/{CUSTOMER}/send").text

    assert "Thanks" in page
    assert 'http-equiv="refresh"' not in page  # typing must not be wiped by a reload
    assert f'<form method="post" action="/chat/{CUSTOMER}/send" enctype="multipart/form-data">' in page
    assert 'name="body"' in page and 'name="audio"' in page


# --- simulated inbound (option B) ----------------------------------------------------------------------------------


def test_sending_text_calls_the_handler_with_twilio_style_params_and_redirects_back():
    client, store, handler, _ = build()

    response = client.post(f"/chat/{CUSTOMER}/send", data={"body": "  paid 15000 INV-2234 "}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/chat/{CUSTOMER}"
    [params] = handler.calls
    assert params["From"] == f"whatsapp:{CUSTOMER}"
    assert params["Body"] == "paid 15000 INV-2234"
    assert params["NumMedia"] == "0"
    assert params["MessageSid"].startswith("WEB") and len(params["MessageSid"]) > 10
    assert "MediaUrl0" not in params


def test_sent_text_is_recorded_as_a_web_inbound_line():
    client, store, *_ = build()

    client.post(f"/chat/{CUSTOMER}/send", data={"body": "paid 15000"})

    assert store.chat(BIZ, CUSTOMER) == [
        {"phone": CUSTOMER, "direction": "in", "body": "(web) paid 15000", "kind": "text", "created_at": None}
    ]


def test_each_send_has_its_own_message_sid():
    client, _, handler, _ = build()

    client.post(f"/chat/{CUSTOMER}/send", data={"body": "one"})
    client.post(f"/chat/{CUSTOMER}/send", data={"body": "two"})

    assert handler.calls[0]["MessageSid"] != handler.calls[1]["MessageSid"]


def test_sending_a_voice_note_registers_the_upload_and_passes_its_url():
    client, store, handler, pipeline = build()

    client.post(f"/chat/{CUSTOMER}/send", data={"body": ""}, files={"audio": ("note.ogg", b"OggS-bytes", "audio/ogg")})

    [params] = handler.calls
    assert (params["NumMedia"], params["MediaContentType0"]) == ("1", "audio/ogg")
    assert params["MediaUrl0"].startswith("upload:")
    assert pipeline.messenger.download_media(params["MediaUrl0"]) == b"OggS-bytes"
    [line] = store.chat(BIZ, CUSTOMER)
    assert (line["body"], line["kind"]) == ("(web) [voice note]", "voice")


def test_non_audio_upload_is_rejected():
    client, _, handler, _ = build()

    response = client.post(
        f"/chat/{CUSTOMER}/send", data={"body": "x"}, files={"audio": ("a.png", b"PNG", "image/png")}
    )

    assert response.status_code == 400
    assert handler.calls == []


def test_empty_message_goes_back_to_the_form_without_calling_the_handler():
    client, store, handler, _ = build()

    response = client.post(f"/chat/{CUSTOMER}/send", data={"body": "   "}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/chat/{CUSTOMER}/send"
    assert handler.calls == []
    assert store.chat(BIZ) == []


def test_sending_to_a_bad_phone_is_404():
    client, _, handler, _ = build()

    assert client.post("/chat/rajesh/send", data={"body": "hi"}).status_code == 404
    assert handler.calls == []


def test_handler_failure_still_redirects_and_says_so():
    class Broken:
        def handle(self, params):
            raise RuntimeError("SIE down")

    client, *_ = build(handler=Broken())

    response = client.post(f"/chat/{CUSTOMER}/send", data={"body": "paid"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == f"/chat/{CUSTOMER}?error=1"
    assert "could not be processed" in client.get(response.headers["location"]).text


# --- real Pipeline -------------------------------------------------------------------------------------------------


def test_voice_note_from_the_web_runs_through_the_pipeline_and_replies_show_as_bubbles():
    store = FakeStore()
    onboard(store)
    transcriber = RecordingTranscriber()
    pipeline = make_pipeline(store, transcriber)
    client, *_ = build(store, handler=PipelineHandler(pipeline), pipeline=pipeline)

    client.post(f"/chat/{CUSTOMER}/send", files={"audio": ("note.ogg", b"OggS-real", "audio/ogg")})

    assert transcriber.audio == [(b"OggS-real", "audio/ogg")]
    customer = [(m["direction"], m["kind"], m["body"]) for m in store.chat(BIZ, CUSTOMER)]
    assert customer == [("in", "voice", "(web) [voice note]"), ("out", "text", "[en] checking")]
    [owner_line] = store.chat(BIZ, OWNER)
    assert owner_line["kind"] == "approval"
    assert owner_line["body"].endswith("Approve on the dashboard: https://bot.example.com/approvals")
    page = client.get(f"/chat/{CUSTOMER}").text
    assert '<div class="wb-bubble" data-dir="out" data-kind="text">' in page and "[en] checking" in page
