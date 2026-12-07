import inspect
import re
from datetime import date

import pytest

from app import ports
from app.domain import Action, Decision, ExtractedPayment, Invoice, InvoiceStatus, Language, Tone
from app.replies import GREETING, TEMPLATES, TONE_LINE, Replies, format_inr

DEVANAGARI = re.compile(r"[\u0900-\u097F]")
REPLIES = Replies()


def invoice(**kw) -> Invoice:
    base = dict(
        invoice_id="INV-1042",
        customer_name="Sharma Traders",
        amount_due=150000,
        due_date=date(2025, 1, 31),
        credit_term_days=30,
    )
    return Invoice(**(base | kw))


def decision(action: Action, amount: float | None = 150000, tone: Tone | None = None, **kw) -> Decision:
    base = dict(
        action=action,
        invoice_id="INV-1042",
        amount=amount,
        requires_approval=action in (Action.MARK_PAID, Action.MARK_PARTIAL),
        rule_applied="exact_match_full",
        reason="amount equals balance",
        reminder_tone=tone,
    )
    return Decision(**(base | kw))


def paid_invoice() -> Invoice:
    return invoice(amount_paid=150000, status=InvoiceStatus.PAID)


def partial_invoice() -> Invoice:
    return invoice(amount_paid=50000, status=InvoiceStatus.PARTIAL)


def render(action: Action, language: Language, tone: Tone | None = None) -> str:
    inv = paid_invoice() if action == Action.MARK_PAID else partial_invoice()
    amount = 50000 if action == Action.MARK_PARTIAL else 150000
    return REPLIES.customer_reply(decision(action, amount=amount, tone=tone), language, inv)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (150000, "₹1,50,000"),
        (999, "₹999"),
        (1000, "₹1,000"),
        (10000000, "₹1,00,00,000"),
        (1234.5, "₹1,234.50"),
        (0, "₹0"),
    ],
)
def test_amounts_use_indian_grouping(amount, expected):
    assert format_inr(amount) == expected


PORT_METHODS = [m for m, f in vars(ports.ReplyWriter).items() if not m.startswith("_") and callable(f)]


def test_reply_writer_port_has_methods_to_check():
    assert set(PORT_METHODS) == {
        "customer_reply",
        "pending_acknowledgement",
        "owner_approval_prompt",
        "voice_unavailable",
    }


@pytest.mark.parametrize("method", PORT_METHODS)
def test_replies_matches_reply_writer_signature(method):
    """Same parameter names, order, kinds and defaults as the Protocol, so keyword and positional calls both work."""
    assert hasattr(Replies, method)
    want = inspect.signature(getattr(ports.ReplyWriter, method)).parameters.values()
    got = inspect.signature(getattr(Replies, method)).parameters.values()
    assert [(p.name, p.kind, p.default) for p in got] == [(p.name, p.kind, p.default) for p in want]


@pytest.mark.parametrize("tone", [None, *Tone])
@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("action", list(Action))
def test_every_action_language_and_tone_renders(action, language, tone):
    text = render(action, language, tone)
    assert text.strip()
    assert "{" not in text and "}" not in text


@pytest.mark.parametrize("action", list(Action))
def test_hindi_reply_is_devanagari_and_not_the_english_text(action):
    hi = render(action, Language.HINDI)
    en = render(action, Language.ENGLISH)
    assert DEVANAGARI.search(hi)
    english_words = set(re.findall(r"[a-z]{4,}", en.lower())) - {"sharma", "traders"}
    assert not english_words & set(re.findall(r"[a-z]{4,}", hi.lower()))


@pytest.mark.parametrize("action", list(Action))
def test_hinglish_is_romanised_and_differs_from_english(action):
    hinglish = render(action, Language.HINGLISH)
    assert not DEVANAGARI.search(hinglish)
    assert hinglish != render(action, Language.ENGLISH)


@pytest.mark.parametrize("action", list(Action))
def test_english_reply_has_no_devanagari(action):
    assert not DEVANAGARI.search(render(action, Language.ENGLISH))


def test_paid_confirmation_names_invoice_amount_and_closes_it():
    text = REPLIES.customer_reply(decision(Action.MARK_PAID), Language.ENGLISH, paid_invoice())
    assert "INV-1042" in text
    assert "₹1,50,000" in text
    assert "Sharma Traders" in text
    assert "closed" in text


CLOSING_WORDS = {
    Language.ENGLISH: ["closed", "fully paid"],
    Language.HINDI: ["बंद", "चुकता"],
    Language.HINGLISH: ["close", "clear ho gaya"],
}


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("action", [a for a in Action if a != Action.MARK_PAID])
def test_only_mark_paid_claims_the_invoice_is_closed(action, language):
    text = render(action, language).lower()
    assert not [w for w in CLOSING_WORDS[language] if w in text]


@pytest.mark.parametrize("language", list(Language))
def test_mark_paid_does_claim_closed_in_every_language(language):
    text = render(Action.MARK_PAID, language).lower()
    assert [w for w in CLOSING_WORDS[language] if w in text]


@pytest.mark.parametrize("language", list(Language))
def test_partial_reply_states_amount_received_and_balance_left(language):
    text = REPLIES.customer_reply(decision(Action.MARK_PARTIAL, amount=50000), language, partial_invoice())
    assert "₹50,000" in text
    assert "₹1,00,000" in text


@pytest.mark.parametrize("language", list(Language))
def test_partial_reply_wording_changes_with_tone(language):
    texts = {render(Action.MARK_PARTIAL, language, tone) for tone in Tone}
    assert len(texts) == len(Tone)


@pytest.mark.parametrize("language", list(Language))
def test_mark_paid_text_never_depends_on_tone(language):
    texts = {render(Action.MARK_PAID, language, tone) for tone in [None, *Tone]}
    assert len(texts) == 1
    (text,) = texts
    assert not [line for line in TONE_LINE[language].values() if line in text]


def test_missing_tone_reads_as_friendly():
    assert render(Action.MARK_PARTIAL, Language.ENGLISH, None) == render(
        Action.MARK_PARTIAL, Language.ENGLISH, Tone.FRIENDLY
    )


@pytest.mark.parametrize("language", list(Language))
def test_clarification_lists_candidate_invoice_ids(language):
    d = decision(Action.ASK_CLARIFICATION, amount=25000, invoice_id=None)
    text = REPLIES.customer_reply(d, language, None, candidates=["INV-7", "INV-9"])
    assert "INV-7" in text and "INV-9" in text
    assert "₹25,000" in text


@pytest.mark.parametrize("language", list(Language))
def test_clarification_without_candidates_asks_for_invoice_number(language):
    d = decision(Action.ASK_CLARIFICATION, amount=None, invoice_id=None)
    text = REPLIES.customer_reply(d, language, None)
    assert text != REPLIES.customer_reply(d, language, None, candidates=["INV-7", "INV-9"])
    assert "INV-" not in text


@pytest.mark.parametrize("language", list(Language))
def test_reply_without_amount_or_name_still_reads_cleanly(language):
    d = decision(Action.FLAG_MISMATCH, amount=None, invoice_id=None)
    text = REPLIES.customer_reply(d, language, None)
    assert "None" not in text and "₹" not in text


@pytest.mark.parametrize("action", [Action.MARK_PAID, Action.MARK_PARTIAL])
def test_confirmation_without_an_invoice_is_refused(action):
    with pytest.raises(ValueError):
        REPLIES.customer_reply(decision(action), Language.ENGLISH, None)


@pytest.mark.parametrize("language", list(Language))
def test_pending_acknowledgement_says_checking_and_never_closed(language):
    text = REPLIES.pending_acknowledgement(language, invoice())
    assert "Sharma Traders" in text
    assert not [w for w in CLOSING_WORDS[language] if w in text.lower()]
    checking = {Language.ENGLISH: "checking", Language.HINDI: "जाँच", Language.HINGLISH: "check"}
    assert checking[language] in text


# ACKNOWLEDGE goes out when nothing in the message could be matched yet: it asks for the details, it confirms nothing.
RECEIVED_WORDS = {
    Language.ENGLISH: ["received", "got your payment", "paid"],
    Language.HINDI: ["मिल गया", "मिल गई", "प्राप्त", "जमा हो"],
    Language.HINGLISH: ["mil gaya", "mil gayi", "receive", "jama ho"],
}
ASKS_FOR_DETAILS = {
    Language.ENGLISH: ["amount", "invoice number", "UPI reference"],
    Language.HINDI: ["रकम", "बिल नंबर", "UPI"],
    Language.HINGLISH: ["amount", "bill number", "UPI reference"],
}


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("inv", [None, invoice()], ids=["anonymous", "named"])
def test_acknowledge_greets_and_asks_for_payment_details(language, inv):
    d = decision(Action.ACKNOWLEDGE, amount=None, invoice_id=None, requires_approval=False)
    text = REPLIES.customer_reply(d, language, inv)
    assert text.startswith(GREETING[language][1].rstrip(","))
    assert [w for w in ASKS_FOR_DETAILS[language] if w not in text] == []
    assert "?" in text or "कृपया" in text or "kripya" in text.lower()


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("amount", [None, 150000])
def test_acknowledge_never_says_a_payment_was_received(language, amount):
    d = decision(Action.ACKNOWLEDGE, amount=amount, requires_approval=False)
    text = REPLIES.customer_reply(d, language, invoice()).lower()
    assert [w for w in RECEIVED_WORDS[language] if w.lower() in text] == []
    assert "₹" not in text
    assert not [w for w in CLOSING_WORDS[language] if w in text]


# WB-50: before the owner approves, a reply may thank the customer for telling us about a payment, never say it arrived.
ARRIVED_WORDS = {
    Language.ENGLISH: RECEIVED_WORDS[Language.ENGLISH],
    Language.HINDI: [*RECEIVED_WORDS[Language.HINDI], "आ गया", "आ गई"],
    Language.HINGLISH: [*RECEIVED_WORDS[Language.HINGLISH], "aa gaya", "aa gayi"],
}
PRE_APPROVAL_CASES = [
    (Action.ASK_CLARIFICATION, ["INV-7", "INV-9"]),
    (Action.ASK_CLARIFICATION, ["INV-7"]),
    (Action.ASK_CLARIFICATION, []),
    (Action.FLAG_MISMATCH, []),
    (Action.ACKNOWLEDGE, []),
]


def arrived_words_in(text: str, language: Language) -> list[str]:
    return [w for w in ARRIVED_WORDS[language] if w.lower() in text.lower()]


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("inv", [None, invoice()], ids=["anonymous", "named"])
@pytest.mark.parametrize("amount", [None, 500])
@pytest.mark.parametrize(("action", "candidates"), PRE_APPROVAL_CASES, ids=lambda c: str(c))
def test_pre_approval_reply_never_says_the_payment_was_received(action, candidates, amount, inv, language):
    d = decision(action, amount=amount, invoice_id=None, requires_approval=False)
    text = REPLIES.customer_reply(d, language, inv, candidates=candidates)
    assert arrived_words_in(text, language) == []


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("inv", [None, invoice()], ids=["anonymous", "named"])
def test_pending_checking_reply_never_says_anything_was_received(language, inv):
    assert arrived_words_in(REPLIES.pending_acknowledgement(language, inv), language) == []


THANKS = {Language.ENGLISH: "thank you", Language.HINDI: "धन्यवाद", Language.HINGLISH: "dhanyavaad"}


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize(("action", "candidates"), PRE_APPROVAL_CASES[:4], ids=lambda c: str(c))
def test_pre_approval_reply_still_thanks_and_names_the_stated_amount(action, candidates, language):
    d = decision(action, amount=500, invoice_id=None, requires_approval=False)
    text = REPLIES.customer_reply(d, language, None, candidates=candidates)
    assert "₹500" in text
    assert THANKS[language] in text.lower()


@pytest.mark.parametrize("language", list(Language))
@pytest.mark.parametrize("action", [Action.MARK_PAID, Action.MARK_PARTIAL])
def test_confirmations_after_approval_do_say_received(action, language):
    assert arrived_words_in(render(action, language), language)


@pytest.mark.parametrize("language", list(Language))
def test_acknowledge_differs_from_the_pending_checking_reply(language):
    d = decision(Action.ACKNOWLEDGE, amount=None, invoice_id=None, requires_approval=False)
    assert REPLIES.customer_reply(d, language, invoice()) != REPLIES.pending_acknowledgement(language, invoice())


def test_owner_prompt_is_english_and_states_every_field():
    payment = ExtractedPayment(amount=150000, payer_name="Sharma", raw_text="1.5 lakh bhej diya 1042 ka")
    d = decision(Action.MARK_PAID, rule_applied="exact_match_full", reason="amount equals open balance")
    text = REPLIES.owner_approval_prompt(d, payment, invoice())
    for part in [
        "Mark paid",
        "INV-1042",
        "₹1,50,000",
        "Sharma Traders",
        "exact_match_full",
        "amount equals open balance",
    ]:
        assert part in text
    assert "1.5 lakh bhej diya 1042 ka" in text
    assert not DEVANAGARI.search(text.replace(payment.raw_text, ""))


def test_owner_prompt_without_invoice_falls_back_to_payment_details():
    payment = ExtractedPayment(amount=42000, payer_name="Gupta")
    d = decision(Action.FLAG_MISMATCH, amount=None, invoice_id=None, rule_applied="no_match", reason="no invoice fits")
    text = REPLIES.owner_approval_prompt(d, payment, None)
    assert "Flag mismatch" in text
    assert "Gupta" in text
    assert "₹42,000" in text
    assert "None" not in text


# A shopkeeper writing to a customer keeps one polite register: "dijiye", not a mix with the curt "dein" / "dें".
CURT = {
    Language.HINDI: re.compile(r"(?<!\S)(?:दें|करें)(?=[\s।,?!]|$)"),
    Language.HINGLISH: re.compile(r"\b(?:dein|karen)\b", re.I),
}


@pytest.mark.parametrize("language", [Language.HINDI, Language.HINGLISH])
def test_customer_templates_use_one_polite_register(language):
    lines = [t for t in TEMPLATES[language].values()] + list(TONE_LINE[language].values())
    assert not [t for t in lines if CURT[language].search(t)]


def test_hindi_uses_everyday_words_not_formal_ones():
    """Words a Delhi shopkeeper would not type to a customer."""
    stiff = ["भुगतान", "राशि", "नियत", "अंतिम"]
    lines = [*TEMPLATES[Language.HINDI].values(), *TONE_LINE[Language.HINDI].values()]
    assert not [(w, t) for t in lines for w in stiff if w in t]


def test_owner_prompt_shows_verified_bank_amount():
    payment = ExtractedPayment(amount=150000, statement_amount=150000, upi_ref="412345678901")
    text = REPLIES.owner_approval_prompt(decision(Action.MARK_PAID), payment, invoice())
    assert "Bank statement: ₹1,50,000 (verified)" in text
    assert "Customer said ₹" not in text


def test_owner_prompt_on_statement_conflict_shows_both_amounts():
    payment = ExtractedPayment(amount=150000, statement_amount=50000, raw_text="1.5 lakh bhej diya")
    d = decision(Action.FLAG_MISMATCH, amount=50000, rule_applied="statement_amount_conflict", reason="differs")
    text = REPLIES.owner_approval_prompt(d, payment, invoice())
    assert "Amount: ₹50,000" in text
    assert "Bank statement: ₹50,000 (verified)" in text
    assert "Customer said ₹1,50,000" in text
    assert '"1.5 lakh bhej diya"' in text


def test_owner_prompt_without_statement_has_no_bank_line():
    payment = ExtractedPayment(amount=150000)
    text = REPLIES.owner_approval_prompt(decision(Action.MARK_PAID), payment, invoice())
    assert "Bank statement" not in text


ONE_CANDIDATE_QUESTION = {
    Language.ENGLISH: "Is this payment for invoice INV-7?",
    Language.HINDI: "क्या यह पेमेंट बिल INV-7 का है?",
    Language.HINGLISH: "Kya yeh payment bill INV-7 ka hai?",
}
MANY_INVOICES = {
    Language.ENGLISH: "more than one",
    Language.HINDI: "एक से ज़्यादा",
    Language.HINGLISH: "ek se zyada",
}


@pytest.mark.parametrize("language", list(Language))
def test_clarification_with_one_candidate_asks_about_that_invoice(language):
    d = decision(Action.ASK_CLARIFICATION, amount=25000, invoice_id=None)
    text = REPLIES.customer_reply(d, language, None, candidates=["INV-7"])
    assert ONE_CANDIDATE_QUESTION[language] in text
    assert "₹25,000" in text
    assert MANY_INVOICES[language] not in text


@pytest.mark.parametrize("language", list(Language))
def test_clarification_with_several_candidates_says_there_are_several(language):
    d = decision(Action.ASK_CLARIFICATION, amount=25000, invoice_id=None)
    text = REPLIES.customer_reply(d, language, None, candidates=["INV-7", "INV-9"])
    assert MANY_INVOICES[language] in text


@pytest.mark.parametrize("action", [Action.MARK_PAID, Action.FLAG_MISMATCH])
def test_owner_prompt_omits_reminder_tone_where_no_reminder_goes_out(action):
    text = REPLIES.owner_approval_prompt(decision(action, tone=Tone.FINAL), ExtractedPayment(amount=150000), invoice())
    assert "Reminder tone" not in text


def test_owner_prompt_keeps_reminder_tone_on_partial_payment():
    d = decision(Action.MARK_PARTIAL, amount=50000, tone=Tone.FIRM)
    text = REPLIES.owner_approval_prompt(d, ExtractedPayment(amount=50000), partial_invoice())
    assert "Reminder tone: firm" in text


@pytest.mark.parametrize("language", list(Language))
def test_voice_unavailable_asks_for_text_and_never_says_received(language):
    text = Replies().voice_unavailable(language)
    assert text and "{" not in text
    for claim in ("received", "मिल गया", "mil gaya", "closed", "बंद"):
        assert claim not in text
