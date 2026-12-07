# Frontend design brief

## Who uses it
The owner or accounts person of a small Indian distributor, often on a phone between other work, sometimes on a laptop or a
projector at judging. They need to see what needs them, decide money questions safely, and trust what they decided.

## Direction
Calm finance tool, not a marketing site: light surfaces, one green accent (#0f7b5f, close to WhatsApp's family so the chat feels
native), hairline edges, soft shadows, tabular numbers, Hindi rendered with Noto Sans Devanagari fallback. Every page answers
"what needs me now" first. Money actions are big, coloured, separated (Approve green, Reject red, Needs info quiet) and always POST.

## Patterns used (from established products, adapted, not copied)
- Side nav with sections + sticky top bar; phone: horizontal pill nav (banking/accounting apps: Razorpay, Stripe, Zoho Books).
- Key figures row at the top of the overview ("Waiting for you", "Collected today", "Open balance", "Overdue").
- Approval as a decision card: what was claimed, what the bank shows, what the rule decided and why, then the three actions.
- Conversations as WhatsApp bubbles (in left white, out right green) with the input at the bottom.
- Audit log as a dense sticky-header table with step badges and expandable JSON per row (`<details>`).
- Empty states that say what will appear and why; one-line notices after every action.
- Live state in the nav footer (status dot: polling / not configured).

## Components
From designs.here (free, vendored as CSS in app/web/static/dh/, recoloured only through --dh-* tokens in app/web/static/app.css):
button, badge, status-dot, notice, alert, toast, side-nav, tabs, segmented-control, empty-state, timeline, stepper, text-field,
input-affix, skeleton, spinner, progress-bar, key-chip, avatar. Licence: https://designs.here/licence/ (use in own projects allowed).

## Rules for page code
- Build pages with `app.web.ui.page(...)`; never write a second `<html>` shell.
- Every dynamic value through `esc`. No inline event handlers. JavaScript only as progressive enhancement; every page works without it.
- No GET changes state. Admin pages stay behind `app.api.auth.admin_guard`.
- Check layouts at 1366x768 and 390x844 with headless Firefox screenshots before READY.

## Mobbin
Mobbin's MCP needs a paid Mobbin plan with OAuth sign-in; it was not available in this build. Patterns above come from general
knowledge of those products, not from Mobbin screenshots.
