"""Twilio WhatsApp webhook: signature check, MessageSid dedupe, then owner reply or customer message.

The HTTP response is an empty TwiML document sent before any SIE work runs (a background task does that), so Twilio
never times out and never sees a 500 to retry. Failures are written to the audit log as step "error" and the
customer gets the "we are checking, will confirm shortly" text in their language.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from twilio.request_validator import RequestValidator

from app.channels.twilio_messenger import TEXT_CHOICES, parse_owner_reply
from app.config import Settings
from app.domain import ApprovalStatus, InboundMessage, InputType, Language, LogRecord
from app.language import detect_language
from app.pipeline import Pipeline

logger = logging.getLogger(__name__)

TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'
CHOICE_STATUS = {
    "approve": ApprovalStatus.APPROVED,
    "reject": ApprovalStatus.REJECTED,
    "info": ApprovalStatus.NEEDS_INFO,
}
# A message that is only a UPI RRN, optionally labelled ("UTR 412345678901", "UPI ref: 4123 4567 8901").
UPI_REF_ONLY = re.compile(
    r"(?:(?:upi\s*)?(?:ref(?:erence)?|utr|rrn)(?:\s*no\.?)?\s*[:#.-]?\s*)?(?:\d{12}|\d{4} \d{4} \d{4})", re.I
)


def bare_phone(number: str | None) -> str:
    """'whatsapp:+9198...' -> '+9198...'. Store and rules keep bare E.164; TwilioMessenger adds the prefix back."""
    return (number or "").strip().removeprefix("whatsapp:").strip()


class _SeenSids:
    """MessageSids already accepted, so Twilio retries run once. In memory: a restart forgets them."""

    def __init__(self, limit: int = 10_000):
        self._sids: OrderedDict[str, None] = OrderedDict()
        self._limit = limit
        self._lock = threading.Lock()

    def add(self, sid: str) -> bool:
        with self._lock:
            if sid in self._sids:
                return False
            self._sids[sid] = None
            if len(self._sids) > self._limit:
                self._sids.popitem(last=False)
            return True


def twilio_router(pipeline: Pipeline, settings: Settings) -> APIRouter:
    router = APIRouter()
    store, messenger, replies, clock = pipeline.store, pipeline.messenger, pipeline.replies, pipeline.clock
    business_id = settings.business_id
    auth_token = settings.twilio_auth_token.get_secret_value()
    seen = _SeenSids()

    def signature_url(request: Request) -> str:
        # The tunnel rewrites Host, so the URL Twilio signed is PUBLIC_BASE_URL + path, not request.url.
        base = settings.public_base_url.rstrip("/") or str(request.base_url).rstrip("/")
        query = f"?{request.url.query}" if request.url.query else ""
        return f"{base}{request.url.path}{query}"

    @router.post("/twilio/whatsapp")
    async def whatsapp(request: Request, background: BackgroundTasks) -> Response:
        form = await request.form()
        params = {k: v for k, v in form.items() if isinstance(v, str)}
        signature = request.headers.get("x-twilio-signature")
        if (
            not auth_token
            or not signature
            or not RequestValidator(auth_token).validate(signature_url(request), params, signature)
        ):
            raise HTTPException(status_code=403, detail="invalid Twilio signature")
        sid = params.get("MessageSid") or params.get("SmsMessageSid") or ""
        if not sid or seen.add(sid):
            background.add_task(handle, params)
        return Response(TWIML, media_type="application/xml")

    def handle(params: dict[str, str]) -> None:
        sender = bare_phone(params.get("From"))
        rules = store.get_rules(business_id)
        owner = bare_phone(rules.owner_phone if rules else settings.owner_phone)
        if owner and sender == owner:
            try:
                owner_reply(params, rules.owner_phone if rules else sender)
            except Exception as exc:
                logger.exception("owner reply failed")
                record_error(sender, InputType.TEXT, None, {"error": _describe(exc), "form": params}, None)
            return
        msg = inbound_message(params, sender)
        try:
            pipeline.handle_customer_message(msg)
        except Exception as exc:
            logger.exception("customer message failed")
            customer_failure(msg, exc)

    def inbound_message(params: dict[str, str], sender: str) -> InboundMessage:
        text = (params.get("Body") or "").strip()
        content_type = params.get("MediaContentType0") or ""
        if _int(params.get("NumMedia")) > 0 and content_type.lower().startswith("audio/"):
            input_type = InputType.VOICE
        elif UPI_REF_ONLY.fullmatch(text):
            input_type = InputType.UPI_REF
        else:
            input_type = InputType.TEXT
        voice = input_type == InputType.VOICE
        return InboundMessage(
            business_id=business_id,
            sender_phone=sender,
            input_type=input_type,
            text=text or None,
            media_url=params.get("MediaUrl0") if voice else None,
            media_content_type=content_type if voice else None,
            received_at=clock(),
        )

    def owner_reply(params: dict[str, str], owner_id: str) -> None:
        parsed = parse_owner_reply(params)
        if parsed:
            choice, approval_id = parsed
            approval = store.get_approval(approval_id)
            if approval is None or approval.business_id != business_id:
                say(owner_id, f"No approval with ref {approval_id}.")
                return
            pipeline.handle_owner_reply(owner_id, approval_id, CHOICE_STATUS[choice])
            return

        choice = TEXT_CHOICES.get((params.get("Body") or "").strip().lower())
        if choice is None:
            say(owner_id, "Reply 1 Approve / 2 Reject / 3 Needs info followed by the ref, e.g. 1 apr_123.")
            return
        pipeline.expire_approvals(business_id)
        pending = store.pending_approvals(business_id)
        if len(pending) == 1:
            pipeline.handle_owner_reply(owner_id, pending[0].approval_id, CHOICE_STATUS[choice])
        elif not pending:
            say(owner_id, "No approvals are pending.")
        else:
            refs = ", ".join(a.approval_id for a in pending)
            say(
                owner_id,
                f"{len(pending)} approvals are pending: {refs}. "
                f"Which one? Reply with your choice and the ref, e.g. {choice_digit(choice)} {pending[0].approval_id}.",
            )

    def say(to: str, body: str) -> None:
        messenger.send_text(to, body)

    def customer_failure(msg: InboundMessage, exc: Exception) -> None:
        language = detect_language(msg.text) if msg.text else Language.ENGLISH
        body = replies.pending_acknowledgement(language)
        try:
            messenger.send_text(msg.sender_phone, body)
        except Exception:
            logger.exception("could not send the fallback reply")
            body = None
        fields = {"error": _describe(exc), "text": msg.text, "media_url": msg.media_url}
        record_error(msg.sender_phone, msg.input_type, language if msg.text else None, fields, body)

    def record_error(
        customer: str, input_type: InputType, language: Language | None, fields: dict, sent: str | None
    ) -> None:
        try:
            store.append_log(
                LogRecord(
                    timestamp=clock(),
                    business_id=business_id,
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
        except Exception:
            logger.exception("could not write the error log record")

    return router


def choice_digit(choice: str) -> str:
    return next(key for key, value in TEXT_CHOICES.items() if value == choice and key.isdigit())


def _describe(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0
