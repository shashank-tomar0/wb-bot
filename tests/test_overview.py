"""Overview and Invoices pages (WB-51): key figures, needs-you list, activity, open invoices, recently paid.

Real Pipeline, RuleEngine and Replies through create_app; FakeStore and fakes for SIE and Twilio.
Money moves the real way: a statement upload opens an approval and the owner approves it on /approvals.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE
from app.api.overview import overview_router
from app.config import Settings
from app.domain import ApprovalStatus, ExtractedPayment, InputType, Invoice, InvoiceStatus, LogRecord
from app.main import Deps, create_app
from app.pipeline import Pipeline
from app.replies import Replies
from app.rules import RuleEngine
from tests.fakes import FakeExtractor, FakeMatcher, FakeMessenger, FakeStore, FakeTranscriber

BIZ = "biz_001"
OWNER = "+919800000000"
ADMIN = "admin-s3cret"
IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 11, 25, 10, 0, tzinfo=IST)
STATEMENT = (
    "Date,Narration,Chq/Ref No,Credit\n"
    "25/11/2026,UPI/412345678901/RAJESH TRADERS/rajesh@okaxis,0000412345678901,15000.00\n"
)


def invoices() -> list[Invoice]:
    return [
        # due + terms = 31 Oct: 25 days overdue on 25 Nov
        Invoice(
            invoice_id="INV-2234",
            customer_name="Rajesh Traders",
            customer_phone="+919811111111",
            amount_due=15000,
            due_date=date(2026, 10, 1),
            credit_term_days=30,
        ),
        # due + terms = 20 Dec: not overdue
        Invoice(
            invoice_id="INV-3001",
            customer_name="Gupta Stores",
            customer_phone="+919822222222",
            amount_due=20000,
            amount_paid=5000,
            due_date=date(2026, 11, 20),
            credit_term_days=30,
            status=InvoiceStatus.PARTIAL,
        ),
        # due + terms = 16 Sep: 70 days overdue
        Invoice(
            invoice_id="INV-4001",
            customer_name="शर्मा ट्रेडर्स",
            customer_phone="+919833333333",
            amount_due=8000,
            due_date=date(2026, 9, 1),
            credit_term_days=15,
        ),
    ]


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class World:
    def __init__(self, invoices: list[Invoice] | None = None, now: datetime = T0):
        self.store = FakeStore()
        self.store.upsert_invoices(BIZ, invoices if invoices is not None else globals()["invoices"]())
        self.clock = Clock(now)
        settings = Settings(_env_file=None, business_id=BIZ, owner_phone=OWNER, admin_token=ADMIN)
        deps = Deps(
            store=self.store,
            messenger=FakeMessenger(),
            extractor=FakeExtractor(ExtractedPayment(amount=15000)),
            transcriber=FakeTranscriber(""),
            matcher=FakeMatcher({"INV-2234": 0.95}, confident=True),
            clock=self.clock,
        )
        self.client = TestClient(create_app(settings, deps=deps))
        self.client.__enter__()  # lifespan seeds the owner's rules
        self.client.cookies.set(ADMIN_COOKIE, ADMIN)

    def upload_statement(self) -> str:
        response = self.client.post("/statements", files={"file": ("s.csv", STATEMENT.encode(), "text/csv")})
        assert response.status_code == 200, response.text
        [approval] = response.json()["approvals"]
        return approval["approval_id"]

    def approve(self, approval_id: str) -> None:
        response = self.client.post(f"/approvals/{approval_id}/approve", follow_redirects=False)
        assert response.status_code == 303
        assert "result=payment_applied" in response.headers["location"]

    def page(self, url: str) -> str:
        response = self.client.get(url)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/html")
        return response.text


def figure(html: str, label: str) -> str:
    """The value shown under a key-figure label, tags stripped."""
    match = re.search(rf'data-figure="{label}".*?class="wb-stat-value[^"]*">(.*?)</', html, re.S)
    assert match, f"no figure {label}"
    return match.group(1).strip()


def log(when: datetime, step: str, amount: float | None = 0, invoice: str | None = "INV-2234") -> LogRecord:
    return LogRecord(
        timestamp=when,
        business_id=BIZ,
        customer_id="+919811111111",
        input_type=InputType.TEXT,
        input_language=None,
        extracted_fields={"amount": amount},
        match_candidate=invoice,
        match_confidence=0.95,
        rule_applied="partial_payment_hold",
        decision=None,
        approval_status=ApprovalStatus.APPROVED,
        approver=OWNER,
        final_message_sent=None,
        step=step,
    )


def router_app(store: FakeStore, now: datetime = T0, **kwargs) -> TestClient:
    pipeline = Pipeline(
        store=store,
        extractor=FakeExtractor(ExtractedPayment()),
        transcriber=FakeTranscriber(""),
        matcher=FakeMatcher({}, confident=False),
        decider=RuleEngine(),
        replies=Replies(),
        messenger=FakeMessenger(),
        clock=Clock(now),
    )
    app = FastAPI()
    app.include_router(overview_router(pipeline, admin_token=ADMIN, business_id=BIZ, secure_cookie=False, **kwargs))
    client = TestClient(app)
    client.cookies.set(ADMIN_COOKIE, ADMIN)
    return client


def test_root_redirects_to_overview_without_needing_the_token():
    w = World()
    w.client.cookies.clear()

    response = w.client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/overview"


def test_overview_and_invoices_need_the_admin_token():
    w = World()
    w.client.cookies.clear()

    for url in ("/overview", "/invoices"):
        assert w.client.get(url).status_code == 401
        bootstrap = w.client.get(f"{url}?token={ADMIN}", follow_redirects=False)
        assert bootstrap.status_code == 303 and bootstrap.headers["location"] == url
        w.client.cookies.clear()


def test_key_figures_before_and_after_the_owner_approves():
    w = World()
    approval_id = w.upload_statement()

    before = w.page("/overview")
    assert figure(before, "waiting") == "1"
    assert figure(before, "collected") == "₹0"
    assert figure(before, "open") == "₹38,000"  # 15,000 + 15,000 + 8,000
    assert figure(before, "overdue") == "₹23,000"  # INV-2234 and INV-4001
    assert "2 invoices" in before
    assert 'content="10"' in before  # live page refreshes itself

    w.approve(approval_id)
    after = w.page("/overview")
    assert figure(after, "waiting") == "0"
    assert figure(after, "collected") == "₹15,000"
    assert figure(after, "open") == "₹23,000"
    assert figure(after, "overdue") == "₹8,000"


def test_needs_you_lists_pending_approvals_linking_to_the_approvals_page():
    w = World()
    approval_id = w.upload_statement()

    html = w.page("/overview")

    section = html.split('id="needs-you"')[1].split("</section>")[0]
    assert approval_id in section and "Rajesh Traders" in section and "₹15,000" in section
    assert 'href="/approvals"' in section
    assert 'method="post"' not in html  # the overview only links; deciding happens on /approvals


def test_collected_today_uses_the_indian_calendar_day():
    store = FakeStore()
    utc = UTC
    store.log.extend(
        [
            log(datetime(2026, 11, 24, 18, 15, tzinfo=utc), "payment_applied", 1000),  # 23:45 IST on the 24th
            log(datetime(2026, 11, 24, 18, 45, tzinfo=utc), "payment_applied", 2500),  # 00:15 IST on the 25th
            log(datetime(2026, 11, 25, 9, 0, tzinfo=IST), "payment_applied", 300.5),
            log(datetime(2026, 11, 25, 9, 5, tzinfo=IST), "approved", 9999),  # not money
            log(datetime(2026, 11, 25, 9, 6, tzinfo=IST), "stale_decision", 9999),  # refused, not money
        ]
    )
    client = router_app(store, now=datetime(2026, 11, 25, 0, 30, tzinfo=IST))

    html = client.get("/overview").text

    assert figure(html, "collected") == "₹2,800.50"


def test_recent_activity_shows_the_last_eight_records_newest_first_with_step_badges():
    store = FakeStore()
    store.log.extend(log(T0 - timedelta(minutes=20 - i), f"step_{i:02d}") for i in range(12))
    client = router_app(store)

    html = client.get("/overview").text

    timeline = html.split('class="dh-timeline"')[1].split("</ol>")[0]
    steps = re.findall(r"step_\d\d", timeline)
    assert steps == [f"step_{i:02d}" for i in range(11, 3, -1)]
    assert timeline.count('class="dh-badge') == 8


def test_overview_empty_states():
    client = router_app(FakeStore())

    html = client.get("/overview").text

    assert "Nothing needs you" in html
    assert "No activity yet" in html
    assert figure(html, "waiting") == "0" and figure(html, "open") == "₹0" and figure(html, "overdue") == "₹0"


def test_live_status_in_the_nav_footer():
    polled = router_app(
        FakeStore(),
        whatsapp_mode="twilio_poll",
        last_poll=lambda: datetime(2026, 11, 25, 4, 29, 0, tzinfo=UTC),
    )
    waiting = router_app(FakeStore(), whatsapp_mode="twilio_poll", last_poll=lambda: None)
    off = router_app(FakeStore(), whatsapp_mode="twilio_poll")
    webhook = router_app(FakeStore(), whatsapp_mode="twilio")

    def foot(client: TestClient) -> str:
        return client.get("/overview").text.split('class="wb-side-foot"')[1].split("</aside>")[0]

    assert 'data-state="live"' in foot(polled) and "09:59" in foot(polled)  # shown in IST
    assert 'data-state="wait"' in foot(waiting) and "first poll" in foot(waiting)
    assert 'data-state="off"' in foot(off) and "not polling" in foot(off).lower()
    assert "webhook" in foot(webhook).lower()


def test_values_are_escaped():
    bad = Invoice(
        invoice_id="INV-<i>9",
        customer_name="<script>alert(1)</script>",
        amount_due=100,
        due_date=date(2026, 1, 1),
        credit_term_days=0,
    )
    store = FakeStore()
    store.upsert_invoices(BIZ, [bad])
    store.log.append(log(T0, "<b>step</b>", invoice="INV-<i>9"))
    client = router_app(store)

    for url in ("/overview", "/invoices"):
        html = client.get(url).text
        assert "<script>alert" not in html and "<b>step" not in html and "INV-<i>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in client.get("/invoices").text
    assert "&lt;b&gt;step&lt;/b&gt;" in client.get("/overview").text


def rows(html: str) -> list[str]:
    table = html.split('id="open-invoices"')[1].split("</table>")[0]
    return re.findall(r"<td[^>]*>(INV-[^<]+)</td>", table)


def test_invoices_table_sorted_most_overdue_first_with_days_and_balances():
    w = World()

    html = w.page("/invoices")

    assert rows(html) == ["INV-4001", "INV-2234", "INV-3001"]
    assert "शर्मा ट्रेडर्स" in html and "+919833333333" in html
    assert "70 days" in html and "25 days" in html
    assert "₹20,000" in html and "₹5,000" in html and "₹15,000" in html
    assert "2026-09-01" in html


def test_invoices_filter_links_overdue_and_partial():
    w = World()

    assert rows(w.page("/invoices?show=overdue")) == ["INV-4001", "INV-2234"]
    assert rows(w.page("/invoices?show=partial")) == ["INV-3001"]
    assert rows(w.page("/invoices?show=nonsense")) == ["INV-4001", "INV-2234", "INV-3001"]
    html = w.page("/invoices?show=partial")
    assert '<a href="/invoices?show=partial" aria-current="page"' in html
    for show in ("all", "overdue", "partial"):
        assert f'href="/invoices?show={show}"' in html
    assert "<form" not in html  # filters are plain links


def test_recently_paid_comes_from_payment_applied_records():
    w = World()
    empty = w.page("/invoices")
    assert "No payments recorded yet" in empty

    w.approve(w.upload_statement())
    html = w.page("/invoices")

    assert rows(html) == ["INV-4001", "INV-3001"]  # INV-2234 is paid now
    paid = html.split('id="recently-paid"')[1].split("</section>")[0]
    assert "INV-2234" in paid and "Rajesh Traders" in paid and "₹15,000" in paid and "Paid" in paid


def test_invoices_empty_state():
    w = World(invoices=[])

    assert "No open invoices" in w.page("/invoices")
