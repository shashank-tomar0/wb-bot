"""Twilio WhatsApp webhook: signature check, MessageSid dedupe (Store.mark_inbound_seen), then owner reply or customer
message.

In the default "twilio" mode the HTTP response is an empty TwiML document sent before any SIE work runs (a background
task does that), so Twilio never times out and never sees a 500 to retry. In "twilio_trial" mode the account may only
reply, so the message is processed before responding (in a worker thread, same error boundary) and the response is
TwiML with one <Message> per message held in the outbox for the sender, oldest first. If Twilio has hung up by the
time the reply is ready, the messages stay held (they go out with the sender's next message) and the response is empty
TwiML. A duplicate MessageSid gets empty TwiML in both modes.

Failures are written to the audit log as step "error" and the customer gets the "we are checking, will confirm
shortly" text in their language. A confirmation that cannot reach the customer after the owner approved is logged as
step "customer_notify_failed".
"""

from __future__ import annotations

import logging
import re
from xml.sax.saxutils import escape

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from twilio.request_validator import RequestValidator

from app.channels.twilio_messenger import TEXT_CHOICES, parse_owner_reply
from app.config import Settings
from app.domain import ApprovalRecord, ApprovalStatus, InboundMessage, InputType, Language, LogRecord
from app.language import detect_language
from app.phones import normalise_phone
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
# The only Twilio form fields an error record keeps.
LOGGED_FIELDS = ("Body", "From", "NumMedia", "MediaContentType0", "MessageSid")
# Control characters XML 1.0 forbids even when escaped; one in a <Message> would make the whole TwiML unparseable.
XML_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def twilio_router(pipeline: Pipeline, settings: Settings) -> APIRouter:
    router = APIRouter()
    store, messenger, replies, clock = pipeline.store, pipeline.messenger, pipeline.replies, pipeline.clock
    business_id = settings.business_id
    auth_token = settings.twilio_auth_token.get_secret_value()
    reply_only = settings.whatsapp_mode == "twilio_trial"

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
        first_time = not sid or store.mark_inbound_seen(sid)
        if not reply_only:
            if first_time:
                background.add_task(handle, params)
            return Response(TWIML, media_type="application/xml")
        if not first_time:
            return Response(TWIML, media_type="application/xml")
        # SIE calls block; a worker thread keeps the event loop serving other requests meanwhile.
        await run_in_threadpool(handle, params)
        if await request.is_disconnected():
            # Nobody would receive the TwiML; taking the messages now would lose them.
            return Response(TWIML, media_type="application/xml")
        return Response(await run_in_threadpool(held_replies, params), media_type="application/xml")

    def held_replies(params: dict[str, str]) -> str:
        """TwiML carrying every message held for the sender; empty TwiML if they cannot be read (they stay held)."""
        try:
            bodies = store.take_outbound(business_id, normalise_phone(params.get("From") or ""))
        except Exception:
            logger.exception("could not take the held replies")
            return TWIML
        if not bodies:
            return TWIML
        messages = "".join(f"<Message>{escape(XML_INVALID.sub('', body))}</Message>" for body in bodies)
        return f'<?xml version="1.0" encoding="UTF-8"?><Response>{messages}</Response>'

    def handle(params: dict[str, str]) -> None:
        form = {k: params[k] for k in LOGGED_FIELDS if k in params}
        sender = None
        try:
            sender = normalise_phone(params.get("From") or "")
            rules = store.get_rules(business_id)
            owner = rules.owner_phone if rules else settings.owner_phone
            if owner and sender == owner:
                owner_reply(params, owner)
                return
            msg = inbound_message(params, sender)
        except Exception as exc:
            logger.exception("inbound message failed")
            record_error(sender, InputType.TEXT, None, {"error": _describe(exc), "form": form}, None)
            return
        try:
            pipeline.handle_customer_message(msg)
        except Exception as exc:
            logger.exception("customer message failed")
            customer_failure(msg, exc, form)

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
            resolve(owner_id, approval, CHOICE_STATUS[choice])
            return

        choice = TEXT_CHOICES.get((params.get("Body") or "").strip().lower())
        if choice is None:
            say(owner_id, "Reply 1 Approve / 2 Reject / 3 Needs info followed by the ref, e.g. 1 apr_123.")
            return
        pipeline.expire_approvals(business_id)
        pending = store.pending_approvals(business_id)
        if len(pending) == 1:
            resolve(owner_id, pending[0], CHOICE_STATUS[choice])
        elif not pending:
            say(owner_id, "No approvals are pending.")
        else:
            refs = ", ".join(a.approval_id for a in pending)
            say(
                owner_id,
                f"{len(pending)} approvals are pending: {refs}. "
                f"Which one? Reply with your choice and the ref, e.g. {choice_digit(choice)} {pending[0].approval_id}.",
            )

    def resolve(owner_id: str, approval: ApprovalRecord, choice: ApprovalStatus) -> None:
        try:
            pipeline.handle_owner_reply(owner_id, approval.approval_id, choice)
        except Exception as exc:
            after = store.get_approval(approval.approval_id)
            was_pending = approval.status == ApprovalStatus.PENDING
            if not (was_pending and after and after.status == ApprovalStatus.APPROVED and approval.customer_phone):
                raise
            logger.exception("customer confirmation after approval failed")
            append(
                LogRecord(
                    timestamp=clock(),
                    business_id=business_id,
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

    def say(to: str, body: str) -> None:
        messenger.send_text(to, body)

    def customer_failure(msg: InboundMessage, exc: Exception, form: dict[str, str]) -> None:
        language = detect_language(msg.text) if msg.text else last_language(msg.sender_phone)
        body = replies.pending_acknowledgement(language)
        try:
            messenger.send_text(msg.sender_phone, body)
        except Exception:
            logger.exception("could not send the fallback reply")
            body = None
        fields = {"error": _describe(exc), "form": form}
        record_error(msg.sender_phone, msg.input_type, language if msg.text else None, fields, body)

    def last_language(customer: str) -> Language:
        try:
            records = store.logs(business_id)
            known = [r.input_language for r in records if r.customer_id == customer and r.input_language]
        except Exception:
            logger.exception("could not read the customer's earlier messages")
            known = []
        return known[-1] if known else Language.HINGLISH

    def record_error(
        customer: str | None, input_type: InputType, language: Language | None, fields: dict, sent: str | None
    ) -> None:
        append(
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

    def append(record: LogRecord) -> None:
        try:
            store.append_log(record)
        except Exception:
            logger.exception("could not write the %s log record", record.step)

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
