# Frontend design brief

## Who uses it
The owner or accounts person of a small Indian distributor, often on a phone between other work, sometimes on a laptop or a
projector at judging. They need to see what needs them, decide money questions safely, and trust what they decided.

## Direction
Premium blue and white finance tool: a white sidebar with a blue active pill, and a deep blue designs.here dither-wave band behind each page header that breaks into dots and dissolves into the near-white page. White cards with hairline edges and soft blue-tinted shadows float over the band's dissolving edge. Tabular numbers; Hindi uses a Noto Sans Devanagari fallback. Anything placed directly on the band must be white text or a light pill (filters, chips, the invoices count). Colour is reserved for meaning: Reject is a white rim button with red text, warnings amber, errors red. Every page answers
"what needs me now" first. Money actions use designs.here rim buttons, big and separated (Approve blue, Reject white with red text, Needs info white) and always POST.

## Patterns used (from established products, adapted, not copied)
- Side nav with sections + sticky top bar; phone: horizontal pill nav (banking/accounting apps: Razorpay, Stripe, Zoho Books).
- Key figures row at the top of the overview ("Waiting for you", "Collected today", "Open balance", "Overdue").
- Approval as a decision card: what was claimed, what the bank shows, what the rule decided and why, then the three actions.
- Conversations as WhatsApp-style bubbles (in left white, out right blue) with the input at the bottom.
- Audit log as a dense sticky-header table with step badges and expandable JSON per row (`<details>`).
- Empty states that say what will appear and why; one-line notices after every action.
- Live state in the nav footer on every page (status dot: polling / not configured), via `set_status_provider`.
- Entry animations are switched off because pages auto-refresh; they would replay and hide content mid-fade.

## Components
From designs.here (free, vendored as CSS in app/web/static/dh/, recoloured only through --dh-* tokens in app/web/static/app.css):
button, badge, status-dot, notice, alert, toast, side-nav, tabs, segmented-control, empty-state, timeline, stepper, text-field,
input-affix, skeleton, spinner, progress-bar, key-chip, avatar, dither-wave (header band), rim-button (all buttons). Licence: https://designs.here/licence/ (use in own projects allowed).

## Rules for page code
- Build pages with `app.web.ui.page(...)`; never write a second `<html>` shell.
- Every dynamic value through `esc`. No inline event handlers. JavaScript only as progressive enhancement; every page works without it.
- No GET moves money. The listing pages (`/approvals`, `/logs`) do time out approvals that passed their timeout, which only marks them TIMED_OUT. Admin pages stay behind `app.api.auth.admin_guard`.
- Check layouts at 1366x768 and 390x844 with headless Firefox screenshots before READY.

## Mobbin
Mobbin's MCP needs a paid Mobbin plan with OAuth sign-in; it was not available in this build. Patterns above come from general
knowledge of those products, not from Mobbin screenshots.
