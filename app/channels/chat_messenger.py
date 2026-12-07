"""ports.Messenger for WHATSAPP_MODE=twilio_poll: the trial account cannot send WhatsApp messages, so every outgoing
message becomes an "out" line in the Store chat log and the web chat view (/chat) shows it.

Media download goes through Twilio's REST API (the `download` callable), except voice notes uploaded on the web chat
form: `register_upload` keeps those in memory under an "upload:<id>" URL that `download_media` serves.
"""

from __future__ import annotations

import threading
import uuid
from collections import OrderedDict
from collections.abc import Callable

from app.config import Settings
from app.ports import Store

UPLOAD_PREFIX = "upload:"
# Uploads are read once, right after the form posts; keeping a few covers a retry without growing without bound.
MAX_UPLOADS = 20


class ChatMessenger:
    def __init__(self, store: Store, business_id: str, settings: Settings, *, download: Callable[[str], bytes]):
        self._store = store
        self._business_id = business_id
        self._download = download
        self._approvals_url = f"{settings.public_base_url.rstrip('/')}/approvals"
        self._uploads: OrderedDict[str, bytes] = OrderedDict()
        self._lock = threading.Lock()

    def send_text(self, to: str, body: str) -> str:
        self._store.record_chat(self._business_id, to, "out", body, "text")
        return _message_id()

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        prompt = f"{body}\n\nApprove on the dashboard: {self._approvals_url}"
        self._store.record_chat(self._business_id, to, "out", prompt, "approval")
        return _message_id()

    def download_media(self, url: str) -> bytes:
        if url.startswith(UPLOAD_PREFIX):
            with self._lock:
                return self._uploads[url]  # KeyError: evicted or never registered; never sent to Twilio
        return self._download(url)

    def register_upload(self, data: bytes, content_type: str) -> str:
        """Keep a web-uploaded voice note; the returned URL goes in MediaUrl0 (the type goes in MediaContentType0)."""
        url = f"{UPLOAD_PREFIX}{uuid.uuid4().hex}"
        with self._lock:
            self._uploads[url] = data
            while len(self._uploads) > MAX_UPLOADS:
                self._uploads.popitem(last=False)
        return url


def _message_id() -> str:
    """Not a Twilio sid: nothing was sent through Twilio."""
    return f"chat_{uuid.uuid4().hex}"
