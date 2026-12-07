"""Web chat view for WHATSAPP_MODE=twilio_poll (admin token, app.api.auth). Plain HTML, no JS.

The trial account cannot send WhatsApp messages, so the bot's replies (ChatMessenger) and the inbound messages
(the handler records them) are shown here as a WhatsApp-style conversation:

- `GET /chat`: one row per phone with its last line, most recent first; `?phone=` opens a conversation.
- `GET /chat/{phone}`: the conversation, reloaded every 4 s by `<meta http-equiv="refresh">`.
- `GET /chat/{phone}/send`: the same conversation without the reload, plus a form to simulate an inbound message.
- `POST /chat/{phone}/send`: `body` and an optional `audio` file become Twilio-style params for `handler.handle`, the
  same entry point the poller uses. The inbound line is recorded here with the prefix "(web) " so a simulated
  message is never mistaken for a real one.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from typing import Annotated, Protocol
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from app.api.auth import admin_guard
from app.config import Settings
from app.phones import normalise_phone
from app.pipeline import Pipeline
from app.ports import Store
from app.web.ui import badge, empty, esc, page
from app.web.ui import notice as ui_notice

logger = logging.getLogger(__name__)

BANNER = (
    "Messages from WhatsApp are real; replies are shown here because the Twilio trial account cannot send WhatsApp "
    "messages."
)
WEB_PREFIX = "(web) "
VOICE_PLACEHOLDER = "[voice note]"
MAX_AUDIO_BYTES = 16 * 1024 * 1024  # WhatsApp's own media limit
IST = timezone(timedelta(hours=5, minutes=30), "IST")


class InboundHandler(Protocol):
    def handle(self, params: dict[str, str]) -> None: ...


def chat_router(
    store: Store,
    pipeline: Pipeline,
    handler: InboundHandler,
    settings: Settings,
    admin_token: str,
    secure_cookie: bool = False,
) -> APIRouter:
    business_id = settings.business_id
    router = APIRouter(dependencies=[Depends(admin_guard(admin_token, secure_cookie=secure_cookie))])

    def owner() -> str:
        rules = store.get_rules(business_id)
        return rules.owner_phone if rules else settings.owner_phone

    @router.get("/chat", response_model=None)
    def chats(phone: str | None = None) -> HTMLResponse | RedirectResponse:
        if phone is not None:
            try:
                return RedirectResponse(_chat_url(normalise_phone(phone)), status_code=303)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        last: dict[str, tuple[int, dict]] = {}
        for i, line in enumerate(store.chat(business_id)):
            last[line["phone"]] = (i, line)
        rows = [line for _, line in sorted(last.values(), key=lambda item: -item[0])]
        return HTMLResponse(_list_page(rows, owner()))

    @router.get("/chat/{phone}", response_class=HTMLResponse)
    def conversation(phone: str, error: str | None = None) -> HTMLResponse:
        phone = _path_phone(phone)
        notice = "The last message could not be processed; check the audit log." if error else None
        return HTMLResponse(
            _conversation_page(phone, store.chat(business_id, phone), owner(), live=True, notice=notice)
        )

    @router.get("/chat/{phone}/send", response_class=HTMLResponse)
    def compose(phone: str) -> HTMLResponse:
        phone = _path_phone(phone)
        return HTMLResponse(_conversation_page(phone, store.chat(business_id, phone), owner(), live=False))

    @router.post("/chat/{phone}/send")
    def send(
        phone: str, body: Annotated[str, Form()] = "", audio: Annotated[UploadFile | None, File()] = None
    ) -> RedirectResponse:
        phone = _path_phone(phone)
        text = body.strip()
        media = _read_audio(audio)
        if not text and media is None:
            return RedirectResponse(f"{_chat_url(phone)}/send", status_code=303)
        params = {"From": f"whatsapp:{phone}", "Body": text, "MessageSid": f"WEB{uuid.uuid4().hex}", "NumMedia": "0"}
        if media is not None:
            data, content_type = media
            register = getattr(pipeline.messenger, "register_upload", None)
            if register is None:
                raise HTTPException(status_code=400, detail="voice notes from the web need WHATSAPP_MODE=twilio_poll")
            params |= {"NumMedia": "1", "MediaUrl0": register(data, content_type), "MediaContentType0": content_type}
        kind = "voice" if media is not None else "text"
        store.record_chat(business_id, phone, "in", WEB_PREFIX + (text or VOICE_PLACEHOLDER), kind)
        try:
            handler.handle(params)
        except Exception:
            logger.exception("simulated inbound message failed")
            return RedirectResponse(f"{_chat_url(phone)}?error=1", status_code=303)
        return RedirectResponse(_chat_url(phone), status_code=303)

    return router


def _path_phone(raw: str) -> str:
    try:
        return normalise_phone(raw)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="no such conversation") from exc


def _read_audio(audio: UploadFile | None) -> tuple[bytes, str] | None:
    """None when no file was chosen (a browser still sends an empty part); 400/413 for anything but a voice note."""
    if audio is None or not audio.filename:
        return None
    data = audio.file.read(MAX_AUDIO_BYTES + 1)
    if not data:
        return None
    content_type = (audio.content_type or "").split(";")[0].strip().lower()
    if not content_type.startswith("audio/"):
        raise HTTPException(status_code=400, detail="only audio files can be sent as voice notes")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="voice note is larger than 16 MB")
    return data, content_type


def _chat_url(phone: str) -> str:
    return f"/chat/{quote(phone, safe='+')}"


def _time(value) -> str:
    """Store times are UTC; the business is in India, so show IST. Unknown formats are shown as they are."""
    if value is None:
        return ""
    try:
        when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        return escape(str(value))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return escape(when.astimezone(IST).strftime("%d %b, %H:%M"))


def _who(phone: str, owner: str) -> str:
    return "Owner" if owner and phone == owner else "Customer"


# Page-local stopgap: list rows, the scrolling thread and the sticky composer are not in app.css yet (contract change
# request in the PR). Bubbles and every component come from the shared stylesheets.
STYLE = """
.wb-chat-list{list-style:none;margin:0;padding:6px;display:grid}
.wb-chat-list a{display:flex;gap:12px;align-items:center;padding:10px 12px;border-radius:10px;text-decoration:none;
min-width:0}
.wb-chat-list a:hover{background:color-mix(in srgb,var(--dh-accent) 5%,transparent)}
.wb-chat-list li+li a{box-shadow:0 -1px 0 var(--dh-edge)}
.wb-chat-text{flex:1;min-width:0;display:grid;gap:2px}
.wb-chat-top{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;min-width:0}
.wb-chat-top strong{font-variant-numeric:tabular-nums;white-space:nowrap}
.wb-chat-top time{margin-left:auto;color:var(--dh-faint);font-size:12.5px;white-space:nowrap}
.wb-chat-last{color:var(--dh-muted);font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.wb-open{display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin:0}
.wb-open .dh-field{flex:1 1 14em}
.wb-open .dh-field input{width:100%}
.wb-chat-card{padding:0}
.wb-thread{display:flex;flex-direction:column-reverse;overflow-y:auto;max-height:calc(100dvh - 330px);min-height:240px}
.wb-lines{display:grid;gap:8px}
.wb-bubble[data-kind="approval"]{box-shadow:inset 3px 0 0 #e39b0b,0 1px 1px rgb(0 0 0 / .08)}
.wb-bubble-meta .dh-badge{height:1.6em;font-size:11px}
.wb-bubble-empty{justify-self:center;color:var(--dh-muted);background:var(--dh-raised);border-radius:10px;
padding:6px 12px;font-size:13.5px}
.wb-composer{position:sticky;bottom:0;z-index:4;display:grid;gap:6px;padding:12px;border-radius:var(--wb-radius);
background:var(--dh-raised);box-shadow:var(--wb-shadow)}
.wb-composer form{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:0}
.wb-composer textarea{flex:1 1 16em;min-height:2.6em;padding:.55em .85em;border:0;border-radius:.65em;
background:var(--dh-well);color:inherit;font:inherit;resize:vertical}
.wb-composer textarea:focus-visible{outline:2px solid var(--dh-faint)}
.wb-composer input[type=file]{flex:1 1 14em;min-width:0;font-size:13px;color:var(--dh-muted)}
.wb-composer p{margin:0}
a.dh-button{text-decoration:none}
.dh-alert{animation:none}
"""

KIND_TONE = {"voice": "blue", "approval": "warn"}


def _render(title: str, body: str, *, subtitle: str, actions: str, live: bool) -> str:
    return page(
        title,
        f"<style>{STYLE}</style>{body}",
        active="/chat",
        subtitle=subtitle,
        actions=actions,
        refresh_s=4 if live else None,
    )


def _banner() -> str:
    return (
        '<div class="dh-alert" data-kind="warn" role="status">'
        f"<div><strong>Twilio trial account</strong><p>{esc(BANNER)}</p></div></div>"
    )


def _role_badge(who: str) -> str:
    return badge(who, "green" if who == "Owner" else "")


def _approvals_link() -> str:
    return '<a class="dh-button wb-quiet" href="/approvals">Approvals</a>'


def _bubble(line: dict) -> str:
    direction = "out" if line.get("direction") == "out" else "in"
    kind = str(line.get("kind") or "text")
    tag = "" if kind == "text" else badge(kind, KIND_TONE.get(kind, ""))
    meta = f'<div class="wb-bubble-meta">{tag}<time>{_time(line.get("created_at"))}</time></div>'
    return (
        f'<div class="wb-bubble" data-dir="{direction}" data-kind="{esc(kind)}">'
        f"<div>{esc(line.get('body') or '')}</div>{meta}</div>"
    )


def _conversation_page(phone: str, lines: list[dict], owner: str, *, live: bool, notice: str | None = None) -> str:
    url = _chat_url(phone)
    bubbles = "".join(_bubble(line) for line in lines) or '<div class="wb-bubble-empty">No messages yet.</div>'
    who = _who(phone, owner)
    if live:
        composer = (
            f'<footer class="wb-composer"><div class="wb-row"><a class="dh-button" href="{url}/send">'
            f"Type as this {who.lower()} (simulate)</a>"
            '<span class="wb-faint">This page refreshes every 4 seconds.</span></div></footer>'
        )
    else:
        composer = (
            f'<footer class="wb-composer"><form method="post" action="{url}/send" enctype="multipart/form-data">'
            '<textarea name="body" rows="1" placeholder="Type a message" aria-label="Message" autofocus></textarea>'
            '<input type="file" name="audio" accept="audio/*" aria-label="Voice note (optional)">'
            '<button class="dh-button">Send</button></form>'
            f'<p class="wb-faint">Sent from the web, marked "(web)". <a href="{url}">Back to the live view</a></p>'
            "</footer>"
        )
    body = (
        f"{_banner()}{ui_notice(notice, 'bad') if notice else ''}"
        f'<div class="wb-chat wb-thread"><div class="wb-lines">{bubbles}</div></div>{composer}'
    )
    actions = f'<a class="dh-button wb-quiet" href="/chat">&#8249; All conversations</a>{_approvals_link()}'
    return _render(phone, body, subtitle=f"{who} · WhatsApp", actions=actions, live=live)


def _list_page(rows: list[dict], owner: str) -> str:
    items = "".join(_row(r, owner) for r in rows)
    listing = (
        f'<div class="wb-card wb-chat-card"><ul class="wb-chat-list">{items}</ul></div>'
        if items
        else empty("No conversations yet", "Messages to the bot and its replies appear here, one row per phone.")
    )
    opener = (
        '<form method="get" action="/chat" class="wb-card wb-open">'
        '<label class="dh-field"><span>Open a conversation</span>'
        '<input type="tel" name="phone" placeholder="+91 98111 11111" required></label>'
        '<button class="dh-button">Open chat</button></form>'
    )
    return _render(
        "Conversations",
        f"{_banner()}{listing}{opener}",
        subtitle="WhatsApp messages and the bot's replies",
        actions=f'<a class="dh-button wb-quiet" href="/chat">Refresh</a>{_approvals_link()}',
        live=False,
    )


def _row(r: dict, owner: str) -> str:
    who = _who(r["phone"], owner)
    you = "You: " if r.get("direction") == "out" else ""
    return (
        f'<li><a href="{_chat_url(r["phone"])}"><span class="dh-avatar" aria-hidden="true">{who[0]}</span>'
        f'<div class="wb-chat-text"><div class="wb-chat-top"><strong>{esc(r["phone"])}</strong>{_role_badge(who)}'
        f"<time>{_time(r.get('created_at'))}</time></div>"
        f'<div class="wb-chat-last">{you}{esc(r.get("body") or "")}</div></div></a></li>'
    )
