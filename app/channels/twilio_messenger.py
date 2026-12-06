"""Twilio WhatsApp adapter for ports.Messenger, plus webhook signature checks and owner-reply parsing."""

from __future__ import annotations

import json

import httpx
from twilio.request_validator import RequestValidator
from twilio.rest import Client
from twilio.rest.content.v1 import ContentList

from app.config import Settings

CHOICES = ("approve", "reject", "info")
TEXT_CHOICES = {
    "1": "approve",
    "approve": "approve",
    "2": "reject",
    "reject": "reject",
    "3": "info",
    "info": "info",
    "needs info": "info",
}

# Content API template. {{1}} is the approval prompt, {{2}} the approval id. Twilio substitutes {{2}} into each
# action id and returns the tapped one as ButtonPayload, e.g. "approve:apr_7". WhatsApp rejects template bodies that
# start or end with a variable, so both bodies keep plain text at the edges.
APPROVAL_TEMPLATE = {
    "friendly_name": "wb_owner_approval",
    "language": "en",
    "variables": {"1": "Mark INV-1 paid, Rs 5000?", "2": "apr_1"},
    "types": {
        "twilio/text": {"body": "Approval needed: {{1}}\n\nReply 1 Approve / 2 Reject / 3 Needs info (ref {{2}})."},
        "twilio/quick-reply": {
            "body": "Approval needed: {{1}}\n\nRef {{2}}. Tap a button below.",
            "actions": [
                {"title": "Approve", "id": "approve:{{2}}"},
                {"title": "Reject", "id": "reject:{{2}}"},
                {"title": "Needs info", "id": "info:{{2}}"},
            ],
        },
    },
}


def create_approval_template(client: Client) -> str:
    """Create the quick-reply approval template through the Content API and return its sid (HX...)."""
    content = client.content.v1.contents.create(
        content_create_request=ContentList.ContentCreateRequest(APPROVAL_TEMPLATE)
    )
    return content.sid


def parse_owner_reply(form: dict) -> tuple[str, str] | None:
    """Return (choice, approval_id) from a tapped button ("approve:<id>") or a typed "1 <id>" / "approve <id>"."""
    payload = (form.get("ButtonPayload") or "").strip()
    if payload:
        choice, _, approval_id = payload.partition(":")
        return (choice, approval_id) if choice in CHOICES and approval_id else None

    words = (form.get("Body") or "").split()
    if len(words) < 2:
        return None
    choice = TEXT_CHOICES.get(" ".join(words[:-1]).lower())
    return (choice, words[-1]) if choice else None


def _whatsapp(number: str) -> str:
    return number if number.startswith("whatsapp:") else f"whatsapp:{number}"


class TwilioMessenger:
    def __init__(self, settings: Settings, client: Client | None = None, http: httpx.Client | None = None):
        self._sid = settings.twilio_account_sid
        self._token = settings.twilio_auth_token.get_secret_value()
        self._from = settings.twilio_whatsapp_from
        self._content_sid = settings.twilio_approval_content_sid
        self._client = client or Client(self._sid, self._token)
        self._http = http or httpx.Client(timeout=30)

    def send_text(self, to: str, body: str) -> str:
        return self._client.messages.create(from_=self._from, to=_whatsapp(to), body=body).sid

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        if not self._content_sid:
            return self.send_text(to, f"{body}\n\nReply 1 Approve / 2 Reject / 3 Needs info (ref {approval_id})")
        message = self._client.messages.create(
            from_=self._from,
            to=_whatsapp(to),
            content_sid=self._content_sid,
            content_variables=json.dumps({"1": body, "2": approval_id}),
        )
        return message.sid

    def download_media(self, url: str) -> bytes:
        # Twilio answers with a redirect to its media CDN; httpx drops the credentials on the cross-host hop.
        response = self._http.get(url, auth=(self._sid, self._token), follow_redirects=True)
        response.raise_for_status()
        return response.content

    def verify_signature(self, url: str, params: dict, header: str | None) -> bool:
        if not self._token or not header:
            return False
        return RequestValidator(self._token).validate(url, params, header)
