"""Twilio WhatsApp webhook: signature check, then app.inbound.InboundHandler (MessageSid dedupe, owner reply or customer
message, error boundary).

In the default "twilio" mode the HTTP response is an empty TwiML document sent before any SIE work runs (a background
task does that), so Twilio never times out and never sees a 500 to retry. In "twilio_trial" mode the account may only
reply, so the message is processed before responding (in a worker thread, same error boundary) and the response is
TwiML with one <Message> per message held in the outbox for the sender, oldest first. If Twilio has hung up by the
time the reply is ready, the messages stay held (they go out with the sender's next message) and the response is empty
TwiML. The MessageSid is claimed before responding, so a duplicate gets empty TwiML in both modes.
"""

from __future__ import annotations

import logging
import re
from xml.sax.saxutils import escape

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from twilio.request_validator import RequestValidator

from app.config import Settings
from app.inbound import InboundHandler
from app.phones import normalise_phone
from app.pipeline import Pipeline

logger = logging.getLogger(__name__)

TWIML = '<?xml version="1.0" encoding="UTF-8"?><Response/>'
# Control characters XML 1.0 forbids even when escaped; one in a <Message> would make the whole TwiML unparseable.
XML_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def twilio_router(pipeline: Pipeline, settings: Settings) -> APIRouter:
    router = APIRouter()
    store = pipeline.store
    handler = InboundHandler(pipeline, settings)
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
        first_time = handler.claim(params)
        if not reply_only:
            if first_time:
                background.add_task(handler.process, params)
            return Response(TWIML, media_type="application/xml")
        if not first_time:
            return Response(TWIML, media_type="application/xml")
        # SIE calls block; a worker thread keeps the event loop serving other requests meanwhile.
        await run_in_threadpool(handler.process, params)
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

    return router
