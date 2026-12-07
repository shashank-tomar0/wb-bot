"""Inbound WhatsApp for WHATSAPP_MODE=twilio_poll: the trial sender has no configurable webhook, but the REST API lists
the messages sent to it. `poll_once` lists inbound messages to TWILIO_WHATSAPP_FROM sent since the poller started (minus
a 10 minute lookback, so a message sent just before a restart is not lost), oldest first, maps each to Twilio's webhook
form params and calls `handler.handle`. Every poll lists the whole window again; MessageSid dedupe in the handler
(Store.mark_inbound_seen) makes that safe.

Skipped: anything not inbound, and the sandbox "join <keyword>" message.

A message the handler raises on is logged (audit step "poll_error") and the poll goes on with the next one; if the
handler had not claimed its MessageSid yet, the next poll retries it. A failed list is logged the same way by `run`,
which never stops on an exception. `last_success` is when the last poll listed Twilio without raising.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from app.config import Settings
from app.domain import ApprovalStatus, InputType, LogRecord
from app.ports import Store

logger = logging.getLogger(__name__)

LOOKBACK = timedelta(minutes=10)
TWILIO_API = "https://api.twilio.com"
# The sandbox opt-in: "join" and one hyphenated keyword, nothing else.
JOIN_KEYWORD = re.compile(r"\s*join\s+[\w-]+\s*", re.I)


class Handler(Protocol):
    store: Store

    def handle(self, params: dict[str, str]) -> None: ...


class TwilioPoller:
    def __init__(
        self,
        client: Any,
        settings: Settings,
        handler: Handler,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        since: datetime | None = None,
    ):
        """`client` is a twilio.rest.Client (or anything with `messages.list` and `messages(sid).media.list`)."""
        self.client = client
        self.handler = handler
        self.to = settings.twilio_whatsapp_from
        self.interval = settings.poll_interval_s
        self.business_id = settings.business_id
        self.clock = clock
        self.since = since or clock() - LOOKBACK
        self.last_success: datetime | None = None
        self.skipped = 0
        self.failed_polls = 0  # consecutive failed polls; an outage is logged once when it starts and once when it ends

    def poll_once(self) -> int:
        """Hands every new inbound message to the handler. Returns how many inbound messages the window holds.
        Raises if Twilio cannot be listed. After a successful poll the window starts LOOKBACK before that poll began, so
        it stays small on a long run; the overlap is safe because the handler dedupes on MessageSid."""
        started = self.clock()
        listed = self.client.messages.list(to=self.to, date_sent_after=self.since)
        inbound = [m for m in listed if getattr(m, "direction", None) == "inbound"]
        inbound.sort(key=lambda m: (m.date_sent or self.since, m.sid))
        skipped = 0
        for message in inbound:
            if JOIN_KEYWORD.fullmatch(message.body or ""):
                skipped += 1
                logger.info("skipped sandbox join message %s", message.sid)
                continue
            try:
                self.handler.handle(self._params(message))
            except Exception as exc:
                logger.exception("could not hand over inbound message %s", message.sid)
                self._log_error(exc, message.sid)
        self.skipped = skipped
        self.last_success = self.clock()
        self.since = max(self.since, started - LOOKBACK)
        return len(inbound)

    def run(self, stop: threading.Event) -> None:
        """Polls every `poll_interval_s` until `stop` is set."""
        while not stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                self.failed_polls += 1
                if self.failed_polls == 1:
                    logger.exception(
                        "Twilio poll failed; retrying every %ss and logging again when it recovers", self.interval
                    )
                    self._log_error(exc, None)
            else:
                if self.failed_polls:
                    logger.info("Twilio poll recovered after %s failed polls", self.failed_polls)
                    self._log("poll_recovered", {"failed_polls": self.failed_polls})
                    self.failed_polls = 0
            stop.wait(self.interval)

    def _params(self, message: Any) -> dict[str, str]:
        params = {
            "MessageSid": message.sid,
            "From": message.from_ or "",
            "To": message.to or "",
            "Body": message.body or "",
            "NumMedia": str(message.num_media or "0"),
        }
        if _int(params["NumMedia"]) > 0:
            try:
                media_list = self.client.messages(message.sid).media.list()
            except Exception as exc:
                # The Twilio trial sender lists the message but refuses its media (HTTP 403). Hand the message over
                # anyway, without a URL: the handler claims the MessageSid (so it is never retried) and replies.
                logger.warning("media for %s could not be listed: %s", message.sid, exc)
                params["MediaError"] = f"{type(exc).__name__}: {exc}"
                return params
            for i, media in enumerate(media_list):
                params[f"MediaUrl{i}"] = TWILIO_API + media.uri.removesuffix(".json")
                params[f"MediaContentType{i}"] = media.content_type or ""
        return params

    def _log_error(self, exc: Exception, message_sid: str | None) -> None:
        self._log("poll_error", {"error": f"{type(exc).__name__}: {exc}", "message_sid": message_sid})

    def _log(self, step: str, fields: dict) -> None:
        try:
            self.handler.store.append_log(
                LogRecord(
                    timestamp=self.clock(),
                    business_id=self.business_id,
                    customer_id=None,
                    input_type=InputType.TEXT,
                    input_language=None,
                    extracted_fields=fields,
                    match_candidate=None,
                    match_confidence=None,
                    rule_applied=None,
                    decision=None,
                    approval_status=ApprovalStatus.NOT_REQUIRED,
                    approver=None,
                    final_message_sent=None,
                    step=step,
                )
            )
        except Exception:
            logger.exception("could not write the %s log record", step)


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0
