import base64
import json
import os
from unittest.mock import MagicMock

import httpx
import pytest

from app.channels.twilio_messenger import (
    APPROVAL_TEMPLATE,
    TwilioMessenger,
    create_approval_template,
    parse_owner_reply,
)
from app.config import Settings

OWNER = "whatsapp:+919800000001"


def make_settings(**overrides) -> Settings:
    values = {
        "twilio_account_sid": "AC00000000000000000000000000000000",
        "twilio_auth_token": "secret-token",
        "twilio_whatsapp_from": "whatsapp:+14155238886",
        "twilio_approval_content_sid": "",
    }
    return Settings(_env_file=None, **(values | overrides))


def mock_client(sid: str = "SM123") -> MagicMock:
    client = MagicMock()
    client.messages.create.return_value.sid = sid
    return client


def test_send_text_posts_whatsapp_message_and_returns_sid():
    client = mock_client("SMabc")
    messenger = TwilioMessenger(make_settings(), client=client)

    sid = messenger.send_text(OWNER, "Payment received, thanks")

    assert sid == "SMabc"
    client.messages.create.assert_called_once_with(
        from_="whatsapp:+14155238886", to=OWNER, body="Payment received, thanks"
    )


def test_send_text_adds_whatsapp_prefix_to_bare_number():
    client = mock_client()
    TwilioMessenger(make_settings(), client=client).send_text("+919800000001", "hi")

    assert client.messages.create.call_args.kwargs["to"] == OWNER


def test_approval_request_uses_quick_reply_template_when_content_sid_configured():
    client = mock_client("SMtpl")
    messenger = TwilioMessenger(make_settings(twilio_approval_content_sid="HX111"), client=client)

    sid = messenger.send_approval_request(OWNER, "apr_7", "Mark INV-42 paid, Rs 5000?")

    assert sid == "SMtpl"
    kwargs = client.messages.create.call_args.kwargs
    assert set(kwargs) == {"from_", "to", "content_sid", "content_variables"}
    assert kwargs["from_"] == "whatsapp:+14155238886"
    assert kwargs["to"] == OWNER
    assert kwargs["content_sid"] == "HX111"
    assert json.loads(kwargs["content_variables"]) == {"1": "Mark INV-42 paid, Rs 5000?", "2": "apr_7"}


def test_approval_request_falls_back_to_numbered_text_without_content_sid():
    client = mock_client()
    messenger = TwilioMessenger(make_settings(), client=client)

    messenger.send_approval_request(OWNER, "apr_7", "Mark INV-42 paid, Rs 5000?")

    client.messages.create.assert_called_once_with(
        from_="whatsapp:+14155238886",
        to=OWNER,
        body="Mark INV-42 paid, Rs 5000?\n\nReply 1 Approve / 2 Reject / 3 Needs info (ref apr_7)",
    )


def test_fallback_reply_text_round_trips_through_parse_owner_reply():
    client = mock_client()
    TwilioMessenger(make_settings(), client=client).send_approval_request(OWNER, "apr_7", "ok?")

    assert "Reply 1 Approve" in client.messages.create.call_args.kwargs["body"]
    assert parse_owner_reply({"Body": "1 apr_7"}) == ("approve", "apr_7")


def test_approval_template_is_quick_reply_with_button_ids_per_choice():
    quick_reply = APPROVAL_TEMPLATE["types"]["twilio/quick-reply"]

    assert "{{1}}" in quick_reply["body"] and "{{2}}" in quick_reply["body"]
    assert quick_reply["actions"] == [
        {"title": "Approve", "id": "approve:{{2}}"},
        {"title": "Reject", "id": "reject:{{2}}"},
        {"title": "Needs info", "id": "info:{{2}}"},
    ]
    assert all(len(a["title"]) <= 20 for a in quick_reply["actions"])


def test_tapped_template_button_payload_parses_back_to_choice_and_id():
    # Twilio substitutes content_variables into the action id and returns it as ButtonPayload.
    for action, choice in zip(
        APPROVAL_TEMPLATE["types"]["twilio/quick-reply"]["actions"], ["approve", "reject", "info"], strict=True
    ):
        payload = action["id"].replace("{{2}}", "apr_9")
        assert parse_owner_reply({"ButtonPayload": payload, "ButtonText": action["title"]}) == (choice, "apr_9")


def test_create_approval_template_posts_content_api_request_and_returns_sid():
    client = MagicMock()
    client.content.v1.contents.create.return_value.sid = "HXnew"

    sid = create_approval_template(client)

    assert sid == "HXnew"
    request = client.content.v1.contents.create.call_args.kwargs["content_create_request"]
    sent = request.to_dict()
    assert sent["friendly_name"] == APPROVAL_TEMPLATE["friendly_name"]
    assert sent["language"] == "en"
    assert sent["variables"] == APPROVAL_TEMPLATE["variables"]
    quick_reply = sent["types"]["twilio/quick-reply"]
    assert quick_reply["body"] == APPROVAL_TEMPLATE["types"]["twilio/quick-reply"]["body"]
    assert [(a["title"], a["id"]) for a in quick_reply["actions"]] == [
        ("Approve", "approve:{{2}}"),
        ("Reject", "reject:{{2}}"),
        ("Needs info", "info:{{2}}"),
    ]
    assert sent["types"]["twilio/text"]["body"] == APPROVAL_TEMPLATE["types"]["twilio/text"]["body"]


@pytest.mark.parametrize(
    ("form", "expected"),
    [
        ({"ButtonPayload": "approve:apr_1", "Body": "Approve"}, ("approve", "apr_1")),
        ({"ButtonPayload": "reject:apr_2", "Body": "Reject"}, ("reject", "apr_2")),
        ({"ButtonPayload": "info:apr_3", "Body": "Needs info"}, ("info", "apr_3")),
        ({"Body": "1 apr_x"}, ("approve", "apr_x")),
        ({"Body": "2 apr_x"}, ("reject", "apr_x")),
        ({"Body": "3 apr_x"}, ("info", "apr_x")),
        ({"Body": "approve apr_x"}, ("approve", "apr_x")),
        ({"Body": "  Reject   apr_x "}, ("reject", "apr_x")),
        ({"Body": "info apr_x"}, ("info", "apr_x")),
        ({"Body": "needs info apr_x"}, ("info", "apr_x")),
        ({"ButtonPayload": "", "Body": "APPROVE apr_X"}, ("approve", "apr_X")),
    ],
)
def test_parse_owner_reply_accepts_buttons_and_text_fallback(form, expected):
    assert parse_owner_reply(form) == expected


@pytest.mark.parametrize(
    "form",
    [
        {},
        {"Body": ""},
        {"Body": "1"},
        {"Body": "approve"},
        {"Body": "paid 5000 for INV-42"},
        {"Body": "4 apr_x"},
        {"ButtonPayload": "approve:", "Body": "Approve"},
        {"ButtonPayload": "delete:apr_1", "Body": "Delete"},
        {"ButtonPayload": "flightid1", "Body": "Check flight"},
    ],
)
def test_parse_owner_reply_returns_none_for_anything_else(form):
    assert parse_owner_reply(form) is None


# Known-good vector from twilio-python's own suite (tests/unit/test_request_validator.py).
VECTOR_URL = "https://mycompany.com/myapp.php?foo=1&bar=2"
VECTOR_PARAMS = {
    "CallSid": "CA1234567890ABCDE",
    "Digits": "1234",
    "From": "+14158675309",
    "To": "+18005551212",
    "Caller": "+14158675309",
}
VECTOR_SIGNATURE = "RSOYDt4T1cUTdK1PDd93/VVr8B8="


def test_verify_signature_accepts_known_good_vector():
    messenger = TwilioMessenger(make_settings(twilio_auth_token="12345"), client=mock_client())

    assert messenger.verify_signature(VECTOR_URL, VECTOR_PARAMS, VECTOR_SIGNATURE) is True


@pytest.mark.parametrize(
    ("token", "url", "params", "header"),
    [
        ("12345", VECTOR_URL, VECTOR_PARAMS | {"Digits": "9999"}, VECTOR_SIGNATURE),
        ("12345", "https://evil.example/myapp.php?foo=1&bar=2", VECTOR_PARAMS, VECTOR_SIGNATURE),
        ("wrong", VECTOR_URL, VECTOR_PARAMS, VECTOR_SIGNATURE),
        ("12345", VECTOR_URL, VECTOR_PARAMS, ""),
        ("12345", VECTOR_URL, VECTOR_PARAMS, None),
        ("", VECTOR_URL, VECTOR_PARAMS, VECTOR_SIGNATURE),
    ],
)
def test_verify_signature_rejects_tampered_or_missing(token, url, params, header):
    messenger = TwilioMessenger(make_settings(twilio_auth_token=token), client=mock_client())

    assert messenger.verify_signature(url, params, header) is False


def test_download_media_authenticates_and_follows_redirect():
    media_url = "https://api.twilio.com/2010-04-01/Accounts/AC0/Messages/MM1/Media/ME1"
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.twilio.com":
            return httpx.Response(307, headers={"Location": "https://media.twiliocdn.com/ME1"})
        return httpx.Response(200, content=b"OggS-audio")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    settings = make_settings(twilio_account_sid="AC0", twilio_auth_token="tok")
    messenger = TwilioMessenger(settings, client=mock_client(), http=http)

    assert messenger.download_media(media_url) == b"OggS-audio"
    assert seen[0].headers["Authorization"] == "Basic " + base64.b64encode(b"AC0:tok").decode()
    assert "Authorization" not in seen[1].headers  # credentials stay on api.twilio.com


def test_download_media_raises_on_http_error():
    http = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    messenger = TwilioMessenger(make_settings(), client=mock_client(), http=http)

    with pytest.raises(httpx.HTTPStatusError):
        messenger.download_media("https://api.twilio.com/2010-04-01/Accounts/AC0/Messages/MM1/Media/ME1")


@pytest.mark.live
@pytest.mark.skipif(not os.environ.get("TWILIO_ACCOUNT_SID"), reason="needs TWILIO_ACCOUNT_SID")
def test_live_send_approval_request_to_owner():
    settings = Settings()
    assert settings.owner_phone, "set OWNER_PHONE to a number joined to the sandbox"

    sid = TwilioMessenger(settings).send_approval_request(settings.owner_phone, "apr_live", "Live test: approve?")

    assert sid.startswith(("SM", "MM"))
