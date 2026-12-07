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


STYLE = """
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{font:clamp(17px,1.5vw,22px)/1.4 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans",sans-serif;color:#111b21;
background:#d1d7db;display:flex;justify-content:center}
.app{display:flex;flex-direction:column;width:100%;max-width:52em;height:100vh;height:100dvh;background:#efeae2}
header{background:#075e54;color:#fff;padding:.5em .8em;display:flex;align-items:center;gap:.7em;flex:none}
header a{color:#fff;text-decoration:none}
header .back{font-size:1.6em;line-height:1}
.avatar{width:2.2em;height:2.2em;border-radius:50%;background:#dfe5e7;color:#54656f;display:flex;align-items:center;
justify-content:center;font-weight:bold;flex:none}
header .title{flex:1;min-width:0}
header h1{font-size:1.1em;margin:0;font-weight:600;overflow-wrap:anywhere}
header small{opacity:.85}
header .approvals{background:#25d366;color:#073b33;border-radius:1em;padding:.25em .8em;font-weight:600;
white-space:nowrap}
.banner{background:#fff3c4;color:#54460a;font-size:.8em;padding:.4em .8em;text-align:center;flex:none}
.notice{background:#ffd7d5;color:#7a1712;padding:.5em .8em;flex:none}
.thread{flex:1;overflow-y:auto;display:flex;flex-direction:column-reverse;padding:.6em .8em}
.lines{display:flex;flex-direction:column;gap:.35em}
.msg{max-width:78%;padding:.35em .6em .25em;border-radius:.6em;box-shadow:0 1px .5px rgba(11,20,26,.13);
overflow-wrap:anywhere}
.msg.in{align-self:flex-start;background:#fff;border-top-left-radius:0}
.msg.out{align-self:flex-end;background:#d9fdd3;border-top-right-radius:0}
.msg.approval{border-left:4px solid #e9a23b}
.body{white-space:pre-wrap}
.meta{display:flex;justify-content:flex-end;gap:.5em;align-items:center;font-size:.7em;color:#667781;margin-top:.1em}
.kind{background:#e9edef;color:#3b4a54;border-radius:.6em;padding:0 .5em;text-transform:uppercase;letter-spacing:.03em}
.approval .kind{background:#fde7c2;color:#7a4b00}
.empty{align-self:center;background:#fff;border-radius:.6em;padding:.4em .8em;color:#54656f;font-size:.85em}
footer{background:#f0f2f5;padding:.5em .8em;flex:none}
footer form{display:flex;flex-wrap:wrap;gap:.5em;align-items:center;margin:0}
textarea{flex:1 1 12em;font:inherit;border:0;border-radius:1.2em;padding:.5em .9em;min-height:2.6em;resize:vertical}
input[type=file]{font-size:.8em;flex:1 1 14em}
button,.button{font:inherit;background:#00a884;color:#fff;border:0;border-radius:1.4em;padding:.5em 1.1em;
text-decoration:none;display:inline-block;min-height:2.4em}
footer .hint{font-size:.75em;color:#54656f;margin:.3em 0 0}
.list{flex:1;overflow-y:auto;background:#fff;margin:0;padding:0;list-style:none}
.list a{display:flex;gap:.7em;align-items:center;padding:.6em .8em;color:inherit;text-decoration:none;
border-bottom:1px solid #e9edef}
.list .text{flex:1;min-width:0}
.list .top{display:flex;justify-content:space-between;gap:.5em}
.list .top small{color:#667781;white-space:nowrap}
.list .last{color:#667781;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.list p{padding:1em;color:#54656f}
input[type=tel]{flex:1 1 10em;font:inherit;border:0;border-radius:1.2em;padding:.5em .9em}
"""


def _page(title: str, content: str, *, live: bool) -> str:
    refresh = '<meta http-equiv="refresh" content="4">\n' if live else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
{refresh}<title>{escape(title)}</title>
<style>{STYLE}</style></head>
<body><div class="app">
{content}
</div></body></html>
"""


def _bubble(line: dict) -> str:
    direction = "out" if line.get("direction") == "out" else "in"
    kind = str(line.get("kind") or "text")
    badge = "" if kind == "text" else f'<span class="kind">{escape(kind)}</span>'
    meta = f'<div class="meta">{badge}<time>{_time(line.get("created_at"))}</time></div>'
    body = escape(str(line.get("body") or ""))
    return f'<div class="msg {direction} {escape(kind)}"><div class="body">{body}</div>{meta}</div>'


def _conversation_page(phone: str, lines: list[dict], owner: str, *, live: bool, notice: str | None = None) -> str:
    url = _chat_url(phone)
    bubbles = "".join(_bubble(line) for line in lines) or '<div class="empty">No messages yet.</div>'
    who = _who(phone, owner)
    header = (
        '<header><a class="back" href="/chat" aria-label="All chats">&#8249;</a>'
        f'<div class="avatar" aria-hidden="true">{who[0]}</div>'
        f'<div class="title"><h1>{escape(phone)}</h1><small>{who} · WhatsApp</small></div>'
        '<a class="approvals" href="/approvals">Approvals</a></header>'
    )
    notice_html = f'<div class="notice" role="status">{escape(notice)}</div>' if notice else ""
    if live:
        footer = (
            f'<footer><a class="button" href="{url}/send">Type as this {who.lower()} (simulate)</a>'
            '<p class="hint">This page refreshes every 4 seconds.</p></footer>'
        )
    else:
        footer = (
            f'<footer><form method="post" action="{url}/send" enctype="multipart/form-data">'
            '<textarea name="body" rows="1" placeholder="Type a message" autofocus></textarea>'
            '<input type="file" name="audio" accept="audio/*" aria-label="Voice note">'
            "<button>Send</button></form>"
            f'<p class="hint">Sent from the web, marked "(web)". <a href="{url}">Back to the live view</a></p></footer>'
        )
    content = (
        f'{header}<div class="banner">{escape(BANNER)}</div>{notice_html}'
        f'<main class="thread"><div class="lines">{bubbles}</div></main>{footer}'
    )
    return _page(f"Chat {phone}", content, live=live)


def _list_page(rows: list[dict], owner: str) -> str:
    items = "".join(
        f'<li><a href="{_chat_url(r["phone"])}">'
        f'<div class="avatar" aria-hidden="true">{_who(r["phone"], owner)[0]}</div>'
        f'<div class="text"><div class="top"><strong>{escape(r["phone"])}</strong>'
        f"<small>{_time(r.get('created_at'))}</small></div>"
        f'<div class="last">{"You: " if r.get("direction") == "out" else ""}{escape(str(r.get("body") or ""))}</div>'
        "</div></a></li>"
        for r in rows
    )
    listing = f'<ul class="list">{items}</ul>' if items else '<div class="list"><p>No conversations yet.</p></div>'
    header = (
        '<header><div class="title"><h1>Chats</h1><small>WhatsApp bot</small></div>'
        '<a class="approvals" href="/approvals">Approvals</a></header>'
    )
    footer = (
        '<footer><form method="get" action="/chat">'
        '<input type="tel" name="phone" placeholder="+91 98111 11111" aria-label="Phone number" required>'
        "<button>Open chat</button></form>"
        '<p class="hint"><a href="/chat">Refresh</a></p></footer>'
    )
    return _page("Chats", f'{header}<div class="banner">{escape(BANNER)}</div>{listing}{footer}', live=False)
