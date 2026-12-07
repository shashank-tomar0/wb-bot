"""One inbound WhatsApp message, whatever delivered it (webhook, poller, web chat): MessageSid dedupe
(Store.mark_inbound_seen), the chat log line, then owner reply or customer message.

`params` use Twilio's form field names: From, Body, NumMedia, MediaUrl0, MediaContentType0, ButtonPayload, MessageSid.

Failures are written to the audit log as step "error" and the customer gets the "we are checking, will confirm
shortly" text in their language. A confirmation that cannot reach the customer after the owner approved is logged as
step "customer_notify_failed". `handle` never raises for a message it has accepted.
"""

from __future__ import annotations

import logging
import re

from app.channels.twilio_messenger import TEXT_CHOICES, parse_owner_reply
from app.config import Settings
from app.domain import ApprovalRecord, ApprovalStatus, InboundMessage, InputType, Language, LogRecord
from app.language import detect_language
from app.phones import normalise_phone
from app.pipeline import Pipeline

logger = logging.getLogger(__name__)

CHOICE_STATUS = {
    "approve": ApprovalStatus.APPROVED,
    "reject": ApprovalStatus.REJECTED,
    "info": ApprovalStatus.NEEDS_INFO,
}
# A message that is only a UPI RRN, optionally labelled ("UTR 412345678901", "UPI ref: 4123 4567 8901").
UPI_REF_ONLY = re.compile(
    r"(?:(?:upi\s*)?(?:ref(?:erence)?|utr|rrn)(?:\s*no\.?)?\s*[:#.-]?\s*)?(?:\d{12}|\d{4} \d{4} \d{4})", re.I
)
# The only Twilio form fields an error record keeps.
LOGGED_FIELDS = ("Body", "From", "NumMedia", "MediaContentType0", "MessageSid")


class InboundHandler:
    def __init__(self, pipeline: Pipeline, settings: Settings):
        self.pipeline = pipeline
        self.store = pipeline.store
        self.business_id = settings.business_id
        self.settings = settings

    def handle(self, params: dict[str, str]) -> None:
        """Processes the message unless its MessageSid was seen before."""
        if self.claim(params):
            self.process(params)

    def claim(self, params: dict[str, str]) -> bool:
        """Marks the MessageSid seen. False if it was already seen; a message without a sid is always new."""
        sid = params.get("MessageSid") or params.get("SmsMessageSid") or ""
        return not sid or self.store.mark_inbound_seen(sid)

    def process(self, params: dict[str, str]) -> None:
        """Handles an already-claimed message: no dedupe here."""
        form = {k: params[k] for k in LOGGED_FIELDS if k in params}
        sender = None
        try:
            sender = normalise_phone(params.get("From") or "")
            self._record_chat(params, sender)
            rules = self.store.get_rules(self.business_id)
            owner = rules.owner_phone if rules else self.settings.owner_phone
            if owner and sender == owner:
                self._owner_reply(params, owner)
                return
            msg = self._inbound_message(params, sender)
            if _int(params.get("NumMedia")) > 0 and not params.get("MediaUrl0"):
                self._voice_unavailable(msg, params, form)
                return
        except Exception as exc:
            logger.exception("inbound message failed")
            self._record_error(sender, InputType.TEXT, None, {"error": _describe(exc), "form": form}, None)
            return
        try:
            self.pipeline.handle_customer_message(msg)
        except Exception as exc:
            logger.exception("customer message failed")
            self._customer_failure(msg, exc, form)

    def _record_chat(self, params: dict[str, str], sender: str) -> None:
        if (params.get("MessageSid") or "").startswith("WEB"):
            return  # the web chat form records its own "(web) " line
        voice = _is_voice(params)
        body = (params.get("Body") or "").strip() or ("[voice note]" if voice else "")
        try:
            self.store.record_chat(self.business_id, sender, "in", body, "voice" if voice else "text")
        except Exception:
            logger.exception("could not record the inbound chat line")

    def _inbound_message(self, params: dict[str, str], sender: str) -> InboundMessage:
        text = (params.get("Body") or "").strip()
        content_type = params.get("MediaContentType0") or ""
        if _is_voice(params):
            input_type = InputType.VOICE
        elif UPI_REF_ONLY.fullmatch(text):
            input_type = InputType.UPI_REF
        else:
            input_type = InputType.TEXT
        voice = input_type == InputType.VOICE
        return InboundMessage(
            business_id=self.business_id,
            sender_phone=sender,
            input_type=input_type,
            text=text or None,
            media_url=params.get("MediaUrl0") if voice else None,
            media_content_type=content_type if voice else None,
            received_at=self.pipeline.clock(),
        )

    def _owner_reply(self, params: dict[str, str], owner_id: str) -> None:
        parsed = parse_owner_reply(params)
        if parsed:
            choice, approval_id = parsed
            approval = self.store.get_approval(approval_id)
            if approval is None or approval.business_id != self.business_id:
                self._say(owner_id, f"No approval with ref {approval_id}.")
                return
            self._resolve(owner_id, approval, CHOICE_STATUS[choice])
            return

        choice = TEXT_CHOICES.get((params.get("Body") or "").strip().lower())
        if choice is None:
            self._say(owner_id, "Reply 1 Approve / 2 Reject / 3 Needs info followed by the ref, e.g. 1 apr_123.")
            return
        self.pipeline.expire_approvals(self.business_id)
        pending = self.store.pending_approvals(self.business_id)
        if len(pending) == 1:
            self._resolve(owner_id, pending[0], CHOICE_STATUS[choice])
        elif not pending:
            self._say(owner_id, "No approvals are pending.")
        else:
            refs = ", ".join(a.approval_id for a in pending)
            self._say(
                owner_id,
                f"{len(pending)} approvals are pending: {refs}. "
                f"Which one? Reply with your choice and the ref, e.g. {choice_digit(choice)} {pending[0].approval_id}.",
            )

    def _resolve(self, owner_id: str, approval: ApprovalRecord, choice: ApprovalStatus) -> None:
        try:
            self.pipeline.handle_owner_reply(owner_id, approval.approval_id, choice)
        except Exception as exc:
            after = self.store.get_approval(approval.approval_id)
            was_pending = approval.status == ApprovalStatus.PENDING
            if not (was_pending and after and after.status == ApprovalStatus.APPROVED and approval.customer_phone):
                raise
            logger.exception("customer confirmation after approval failed")
            self._append(
                LogRecord(
                    timestamp=self.pipeline.clock(),
                    business_id=self.business_id,
                    customer_id=approval.customer_phone,
                    input_type=approval.input_type,
                    input_language=approval.language,
                    extracted_fields={**approval.extracted_fields, "error": _describe(exc)},
                    match_candidate=approval.decision.invoice_id,
                    match_confidence=approval.match_confidence,
                    rule_applied=approval.decision.rule_applied,
                    rule_reason=approval.decision.reason,
                    decision=approval.decision.action,
                    approval_status=ApprovalStatus.APPROVED,
                    approver=owner_id,
                    final_message_sent=None,
                    step="customer_notify_failed",
                )
            )

    def _say(self, to: str, body: str) -> None:
        self.pipeline.messenger.send_text(to, body)

    def _customer_failure(self, msg: InboundMessage, exc: Exception, form: dict[str, str]) -> None:
        language = detect_language(msg.text) if msg.text else self._last_language(msg.sender_phone)
        body = self.pipeline.replies.pending_acknowledgement(language)
        try:
            self.pipeline.messenger.send_text(msg.sender_phone, body)
        except Exception:
            logger.exception("could not send the fallback reply")
            body = None
        fields = {"error": _describe(exc), "form": form}
        self._record_error(msg.sender_phone, msg.input_type, language if msg.text else None, fields, body)

    def _voice_unavailable(self, msg: InboundMessage, params: dict[str, str], form: dict[str, str]) -> None:
        """No audio to transcribe (the Twilio trial refuses media downloads): ask for text instead of 'checking'."""
        language = self._last_language(msg.sender_phone)
        body = self.pipeline.replies.voice_unavailable(language)
        try:
            self.pipeline.messenger.send_text(msg.sender_phone, body)
        except Exception:
            logger.exception("could not send the voice-unavailable reply")
            body = None
        error = params.get("MediaError") or "voice note has no media URL"
        self._record_error(msg.sender_phone, InputType.VOICE, None, {"error": error, "form": form}, body)

    def _last_language(self, customer: str) -> Language:
        try:
            records = self.store.logs(self.business_id)
            known = [r.input_language for r in records if r.customer_id == customer and r.input_language]
        except Exception:
            logger.exception("could not read the customer's earlier messages")
            known = []
        return known[-1] if known else Language.HINGLISH

    def _record_error(
        self, customer: str | None, input_type: InputType, language: Language | None, fields: dict, sent: str | None
    ) -> None:
        self._append(
            LogRecord(
                timestamp=self.pipeline.clock(),
                business_id=self.business_id,
                customer_id=customer,
                input_type=input_type,
                input_language=language,
                extracted_fields=fields,
                match_candidate=None,
                match_confidence=None,
                rule_applied=None,
                decision=None,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                approver=None,
                final_message_sent=sent,
                step="error",
            )
        )

    def _append(self, record: LogRecord) -> None:
        try:
            self.store.append_log(record)
        except Exception:
            logger.exception("could not write the %s log record", record.step)


def choice_digit(choice: str) -> str:
    return next(key for key, value in TEXT_CHOICES.items() if value == choice and key.isdigit())


def _is_voice(params: dict[str, str]) -> bool:
    content_type = params.get("MediaContentType0") or ""
    return _int(params.get("NumMedia")) > 0 and content_type.lower().startswith("audio/")


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0
