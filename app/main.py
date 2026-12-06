"""FastAPI app: wires the production adapters into the Pipeline and mounts every router.

Run: `uv run uvicorn app.main:app`. SIE, Twilio and SQLite clients are built on first use, so the app imports and
serves /healthz with empty keys.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI

from app.api.dashboard import admin_router
from app.api.onboarding import onboarding_router
from app.api.webhook import twilio_router
from app.config import Settings, get_settings
from app.domain import BusinessRules
from app.phones import normalise_phone
from app.pipeline import Pipeline
from app.ports import InvoiceMatcher, Messenger, PaymentExtractor, Store, Transcriber
from app.replies import Replies
from app.rules import RuleEngine

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))


def ist_now() -> datetime:
    """Due dates and overdue days are Indian calendar days."""
    return datetime.now(IST)


@dataclass
class Deps:
    """Adapters to use instead of the production ones (tests pass fakes). Unset fields get the real adapter."""

    store: Store | None = None
    messenger: Messenger | None = None
    extractor: PaymentExtractor | None = None
    transcriber: Transcriber | None = None
    matcher: InvoiceMatcher | None = None
    clock: Callable[[], datetime] | None = None


class _Lazy:
    """Builds the wrapped adapter on first attribute access. Twilio's Client raises without credentials."""

    def __init__(self, factory: Callable[[], Any]):
        self._factory = factory
        self._target = None
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        if self._target is None:
            with self._lock:
                if self._target is None:
                    self._target = self._factory()
        return getattr(self._target, name)


WHATSAPP_MODES = ("twilio", "twilio_trial")


def _production(settings: Settings, deps: Deps) -> Deps:
    from app.channels.outbox_messenger import OutboxMessenger
    from app.channels.twilio_messenger import TwilioMessenger
    from app.sie.client import make_client
    from app.sie.extractor import SieExtractor
    from app.sie.matcher import SieMatcher
    from app.sie.transcriber import SieTranscriber
    from app.store import SqliteStore

    sie = _Lazy(lambda: make_client(settings))
    store = deps.store or _Lazy(lambda: SqliteStore(settings.database_path))
    twilio = _Lazy(lambda: TwilioMessenger(settings))
    if settings.whatsapp_mode == "twilio_trial":
        # The trial account rejects REST sends but allows media download.
        outbox = OutboxMessenger(
            store,
            settings.business_id,
            lambda url: twilio.download_media(url),
            public_base_url=settings.public_base_url,
        )
        messenger = deps.messenger or outbox
    else:
        messenger = deps.messenger or twilio
    return Deps(
        store=store,
        messenger=messenger,
        extractor=deps.extractor or SieExtractor(sie, settings.sie_extract_model),
        transcriber=deps.transcriber or SieTranscriber(sie, settings.sie_stt_model),
        matcher=deps.matcher or SieMatcher(sie, settings.sie_embed_model, settings.sie_rerank_model),
        clock=deps.clock or ist_now,
    )


def owner_phone(settings: Settings) -> str:
    """OWNER_PHONE as bare E.164, or "" when unset. Raises ValueError naming the setting when it is malformed."""
    if not settings.owner_phone.strip():
        return ""
    try:
        return normalise_phone(settings.owner_phone)
    except ValueError as exc:
        raise ValueError(f"OWNER_PHONE is invalid: {exc}. Use an international number like +919876543210.") from exc


def seed_rules(store: Store, settings: Settings) -> None:
    """Default rules for the deployment's business, so the bot works before onboarding. Never overwrites."""
    if store.get_rules(settings.business_id) is not None:
        return
    if not settings.owner_phone:
        logger.warning("OWNER_PHONE is empty and no rules exist for %s; set them at /onboarding", settings.business_id)
        return
    store.save_rules(BusinessRules(business_id=settings.business_id, owner_phone=settings.owner_phone))


def create_app(settings: Settings | None = None, *, deps: Deps | None = None, docs: bool = False) -> FastAPI:
    """`docs=True` serves /docs, /redoc and /openapi.json; production keeps them off."""
    settings = settings or get_settings()
    settings = settings.model_copy(update={"owner_phone": owner_phone(settings)})
    if settings.whatsapp_mode not in WHATSAPP_MODES:
        raise ValueError(f"WHATSAPP_MODE is {settings.whatsapp_mode!r}; use one of {', '.join(WHATSAPP_MODES)}.")
    wired = _production(settings, deps or Deps())
    pipeline = Pipeline(
        store=wired.store,
        extractor=wired.extractor,
        transcriber=wired.transcriber,
        matcher=wired.matcher,
        decider=RuleEngine(),
        replies=Replies(),
        messenger=wired.messenger,
        clock=wired.clock,
    )
    admin_token = settings.admin_token.get_secret_value()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        seed_rules(wired.store, settings)
        yield

    urls = {} if docs else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title="wb-bot", lifespan=lifespan, **urls)

    @app.get("/healthz")
    def healthz() -> dict:
        return {
            "ok": True,
            "sie": bool(settings.sie_api_key.get_secret_value()),
            "twilio": bool(settings.twilio_account_sid and settings.twilio_auth_token.get_secret_value()),
            "whatsapp_mode": settings.whatsapp_mode,
        }

    app.include_router(twilio_router(pipeline, settings))
    admin = {
        "admin_token": admin_token,
        "business_id": settings.business_id,
        "secure_cookie": settings.public_base_url.lower().startswith("https://"),
    }
    app.include_router(admin_router(pipeline, **admin))
    app.include_router(onboarding_router(wired.store, **admin))
    return app


app = create_app()
