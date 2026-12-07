"""Shared page shell for every admin page: side nav, top bar, designs.here components, one stylesheet set.

Pages build only their body HTML and call `page(...)`. All dynamic values must go through `esc` (or `html.escape`).
Component CSS lives in app/web/static/dh/ (vendored from designs.here, recoloured only via --dh-* tokens in app.css).
"""

from __future__ import annotations

from collections.abc import Callable
from html import escape
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"
COMPONENTS = (
    "button", "badge", "status-dot", "notice", "alert", "toast", "side-nav", "tabs", "segmented-control",
    "empty-state", "timeline", "stepper", "text-field", "input-affix", "skeleton", "spinner", "progress-bar",
    "key-chip", "avatar", "dither-wave", "rim-button",
)  # fmt: skip

_WAVE_SVG = (STATIC_DIR / "dh" / "dither-wave.svg").read_text()
_BRAND_SVG = (
    "<svg width='20' height='20' viewBox='0 0 20 20' fill='none' "
    "xmlns='http://www.w3.org/2000/svg'>"
    "<rect x='2' y='2' width='7' height='7' rx='1.5' fill='currentColor'/>"
    "<rect x='11' y='2' width='7' height='7' rx='1.5' fill='currentColor' opacity='0.5'/>"
    "<rect x='2' y='11' width='7' height='7' rx='1.5' fill='currentColor' opacity='0.5'/>"
    "<rect x='11' y='11' width='7' height='7' rx='1.5' fill='currentColor'/>"
    "</svg>"
)

# (path, label, section). Section headers render as small caps in the side nav.
NAV = (
    ("/overview", "Overview", "Work"),
    ("/approvals", "Approvals", "Work"),
    ("/chat", "Conversations", "Work"),
    ("/invoices", "Invoices", "Books"),
    ("/logs", "Audit log", "Books"),
    ("/onboarding", "Setup", "Settings"),
)


_status_provider: Callable[[], str] | None = None


def set_status_provider(provider: Callable[[], str] | None) -> None:
    """The app registers one function that renders the nav-footer status (live poll state) for every page."""
    global _status_provider
    _status_provider = provider


def esc(value: object) -> str:
    return escape("" if value is None else str(value), quote=True)


def badge(text: str, tone: str = "") -> str:
    """tone: "" (neutral), "green" or "blue" (designs.here badge), or "warn"/"bad" (app tones)."""
    cls = {"green": " dh-badge--green", "blue": " dh-badge--blue", "warn": " wb-badge-warn", "bad": " wb-badge-bad"}
    return f'<span class="dh-badge{cls.get(tone, "")}">{esc(text)}</span>'


def notice(text: str, kind: str = "good") -> str:
    """One-line feedback after an action. kind: good, warn, bad."""
    role = "alert" if kind == "bad" else "status"
    return f'<p class="dh-notice wb-notice" data-kind="{esc(kind)}" role="{role}"><span>{esc(text)}</span></p>'


def empty(title: str, text: str) -> str:
    return (
        '<div class="dh-empty"><div class="dh-empty-top" aria-hidden="true"></div>'
        '<div class="dh-empty-art" aria-hidden="true">'
        "<span></span><span></span><span><i></i><b></b><b></b></span></div>"
        f'<p class="dh-empty-title">{esc(title)}</p><p class="dh-empty-text">{esc(text)}</p></div>'
    )


def page(
    title: str,
    body: str,
    *,
    active: str,
    subtitle: str = "",
    actions: str = "",
    refresh_s: int | None = None,
    status: str = "",
) -> str:
    """A full HTML document. `active` is the NAV path to highlight; `actions` is HTML for the top-right area;
    `status` is HTML for the side-nav footer (e.g. live poll state); `refresh_s` adds a meta refresh."""
    if not status and _status_provider is not None:
        try:
            status = _status_provider()
        except Exception:
            status = ""
    links = "".join(f'<link rel="stylesheet" href="/static/dh/{name}.css">' for name in COMPONENTS)
    refresh = f'<meta http-equiv="refresh" content="{int(refresh_s)}">' if refresh_s else ""
    side, section = [], None
    for path, label, group in NAV:
        if group != section:
            side.append(f"<p>{esc(group)}</p>")
            section = group
        current = ' aria-current="page"' if path == active else ""
        side.append(f'<a href="{path}"{current}>{esc(label)}</a>')
    phone = "".join(
        f'<a href="{path}"{" aria-current=page" if path == active else ""}>{esc(label)}</a>' for path, label, _ in NAV
    )
    sub = f'<p class="wb-faint">{esc(subtitle)}</p>' if subtitle else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">{refresh}
<title>{esc(title)} · Receivables agent</title>
{links}<link rel="stylesheet" href="/static/app.css"></head>
<body><div class="wb-app">
<aside class="wb-side">
<div class="wb-brand"><span class="wb-brand-mark">{_BRAND_SVG}</span>Receivables agent</div>
<nav class="dh-sidenav" aria-label="Main">{"".join(side)}</nav>
<div class="wb-side-foot">{status}</div></aside>
<div class="wb-main"><div class="dh-wave wb-bg" aria-hidden="true">{_WAVE_SVG}</div>
<header class="wb-top"><div class="wb-top-title"><h1>{esc(title)}</h1>{sub}</div>
<div class="wb-row">{actions}</div></header>
<nav class="wb-phone-nav" aria-label="Main">{phone}</nav>
<main class="wb-content">{body}</main></div></div></body></html>"""
