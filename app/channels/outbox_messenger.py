"""ports.Messenger for the Twilio trial account, which may only reply to an inbound message.

Every outgoing message is held in the Store outbox; the webhook returns a phone's held messages as the TwiML reply to
that phone's next message. Media download still goes through Twilio's REST API, which the trial allows.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from app.ports import Store


class OutboxMessenger:
    def __init__(
        self, store: Store, business_id: str, fallback_download: Callable[[str], bytes], *, public_base_url: str = ""
    ):
        self._store = store
        self._business_id = business_id
        self._download = fallback_download
        self._approvals_url = f"{public_base_url.rstrip('/')}/approvals"

    def send_text(self, to: str, body: str) -> str:
        self._store.enqueue_outbound(self._business_id, to, body, "text")
        return _message_id()

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        prompt = f"{body}\n\nApprove on the dashboard: {self._approvals_url}"
        self._store.enqueue_outbound(self._business_id, to, prompt, "approval", approval_id)
        return _message_id()

    def download_media(self, url: str) -> bytes:
        return self._download(url)


def _message_id() -> str:
    """Not a Twilio sid: the message has not been sent yet."""
    return f"outbox_{uuid.uuid4().hex}"
