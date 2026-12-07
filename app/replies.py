"""Customer and owner message text. Fixed templates per (Action, Language, Tone); no model writes these."""

from __future__ import annotations

from app.domain import Action, Decision, ExtractedPayment, Invoice, Language, Tone


def format_inr(amount: float) -> str:
    """Indian digit grouping: 150000 -> ₹1,50,000, 1234.5 -> ₹1,234.50."""
    rupees, paise = divmod(round(abs(amount) * 100), 100)
    digits = str(rupees)
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    text = ",".join([*groups, tail])
    sign = "-" if amount < 0 else ""
    return f"{sign}₹{text}" + (f".{paise:02d}" if paise else "")


GREETING = {
    Language.ENGLISH: ("Hi {name},", "Hi,"),
    Language.HINDI: ("नमस्ते {name} जी,", "नमस्ते,"),
    Language.HINGLISH: ("Namaste {name} ji,", "Namaste,"),
}

# How a payment is named, with and without a known amount. `PAYMENT` is the subject of "... was received";
# `PAYMENT_ABOUT` is the oblique form after "about" ("₹500 के पेमेंट के बारे में").
PAYMENT = {
    Language.ENGLISH: ("{amount}", "your payment"),
    Language.HINDI: ("{amount} का पेमेंट", "आपका पेमेंट"),
    Language.HINGLISH: ("{amount} ka payment", "aapka payment"),
}
PAYMENT_ABOUT = {
    Language.ENGLISH: ("your payment of {amount}", "your payment"),
    Language.HINDI: ("{amount} के पेमेंट", "आपके पेमेंट"),
    Language.HINGLISH: ("{amount} ke payment", "aapke payment"),
}

# Only MARK_PAID / MARK_PARTIAL, sent after the owner approves, may say money was received; only MARK_PAID may
# say the invoice is closed. Every other reply goes out before approval: it thanks the customer for telling us
# about the payment and never says it arrived. "pending" is the "got your message, checking" reply.
TEMPLATES = {
    Language.ENGLISH: {
        Action.MARK_PAID: "{greet} we have received {payment} for invoice {inv}. "
        "This invoice is now fully paid and closed. Thank you for your business!",
        Action.MARK_PARTIAL: "{greet} we have received {payment} for invoice {inv}. "
        "A balance of {balance} is still pending on this invoice. {tone}",
        Action.ASK_CLARIFICATION: "{greet} thank you for letting us know about {about}. "
        "You have more than one open invoice with us ({ids}). "
        "Could you please tell us which invoice this payment is for?",
        "ask_one_candidate": "{greet} thank you for letting us know about {about}. Is this payment for invoice {ids}?",
        "ask_no_candidates": "{greet} thank you for letting us know about {about}. "
        "Could you please share the invoice number this payment is for, so we can update the right one?",
        Action.FLAG_MISMATCH: "{greet} thank you for letting us know about {about}. "
        "The amount does not match our records exactly, so we are checking it and will get back to you shortly.",
        Action.ACKNOWLEDGE: "{greet} thank you for your message. Could you please share the payment amount "
        "and the invoice number or UPI reference, so we can update the right invoice?",
        "pending": "{greet} thank you for your message. We are checking the details and will confirm shortly.",
        "voice_unavailable": "{greet} we could not open your voice note. Could you please type the payment amount "
        "and the invoice number or UPI reference?",
    },
    Language.HINDI: {
        Action.MARK_PAID: "{greet} बिल {inv} के लिए {payment} मिल गया है। "
        "इस बिल का पूरा हिसाब चुकता हो गया है और बिल बंद कर दिया गया है। धन्यवाद!",
        Action.MARK_PARTIAL: "{greet} बिल {inv} के लिए {payment} मिल गया है। इस बिल पर अभी {balance} बाकी है। {tone}",
        Action.ASK_CLARIFICATION: "{greet} {about} के बारे में बताने के लिए धन्यवाद। "
        "आपके नाम पर एक से ज़्यादा बिल बाकी हैं ({ids})। कृपया बताइए यह पेमेंट किस बिल का है?",
        "ask_one_candidate": "{greet} {about} के बारे में बताने के लिए धन्यवाद। क्या यह पेमेंट बिल {ids} का है?",
        "ask_no_candidates": "{greet} {about} के बारे में बताने के लिए धन्यवाद। "
        "कृपया बिल नंबर बता दीजिए, ताकि हम सही बिल में एंट्री कर सकें।",
        Action.FLAG_MISMATCH: "{greet} {about} के बारे में बताने के लिए धन्यवाद। "
        "यह रकम हमारे हिसाब से मेल नहीं खा रही, इसलिए हम इसकी जाँच कर रहे हैं। जल्द ही आपको बताएँगे।",
        Action.ACKNOWLEDGE: "{greet} मैसेज के लिए धन्यवाद। कृपया पेमेंट की रकम और बिल नंबर या UPI रेफ़रेंस नंबर भेज दीजिए, "
        "ताकि हम सही बिल में एंट्री कर सकें।",
        "pending": "{greet} आपके मैसेज के लिए धन्यवाद। हम डिटेल की जाँच कर रहे हैं और जल्द ही कन्फ़र्म कर देंगे।",
        "voice_unavailable": "{greet} माफ़ कीजिए, आपका वॉइस नोट हम सुन नहीं पाए। कृपया पेमेंट की रकम और बिल नंबर "
        "या UPI रेफ़रेंस नंबर लिखकर भेज दीजिए।",
    },
    Language.HINGLISH: {
        Action.MARK_PAID: "{greet} bill {inv} ke liye {payment} mil gaya hai. "
        "Yeh bill ab poora clear ho gaya hai aur close kar diya gaya hai. Dhanyavaad!",
        Action.MARK_PARTIAL: "{greet} bill {inv} ke liye {payment} mil gaya hai. "
        "Is bill par abhi {balance} baaki hai. {tone}",
        Action.ASK_CLARIFICATION: "{greet} {about} ke baare mein batane ke liye dhanyavaad. "
        "Aapke naam par ek se zyada bill open hain ({ids}). Kripya bataiye yeh payment kis bill ka hai?",
        "ask_one_candidate": "{greet} {about} ke baare mein batane ke liye dhanyavaad. "
        "Kya yeh payment bill {ids} ka hai?",
        "ask_no_candidates": "{greet} {about} ke baare mein batane ke liye dhanyavaad. "
        "Kripya bill number bata dijiye, taaki hum sahi bill mein entry kar sakein.",
        Action.FLAG_MISMATCH: "{greet} {about} ke baare mein batane ke liye dhanyavaad. "
        "Amount hamare hisaab se match nahi ho raha, isliye hum ise check kar rahe hain. Jaldi hi aapko batayenge.",
        Action.ACKNOWLEDGE: "{greet} message ke liye dhanyavaad. Kripya payment ka amount aur bill number "
        "ya UPI reference number bhej dijiye, taaki hum sahi bill mein entry kar sakein.",
        "pending": "{greet} aapke message ke liye dhanyavaad. "
        "Hum details check kar rahe hain aur jaldi hi confirm kar denge.",
        "voice_unavailable": "{greet} maaf kijiye, aapka voice note hum sun nahi paaye. Kripya payment ka amount aur "
        "bill number ya UPI reference number likh kar bhej dijiye.",
    },
}

# Closing line on a partial payment, escalating with the reminder tone the rules picked.
TONE_LINE = {
    Language.ENGLISH: {
        Tone.FRIENDLY: "Please clear it whenever convenient. Thank you!",
        Tone.FIRM: "Please clear the balance by the due date.",
        Tone.ESCALATED: "This balance is now overdue. Please arrange the payment at the earliest.",
        Tone.FINAL: "This is a final reminder. Please clear the balance immediately to avoid any further action.",
    },
    Language.HINDI: {
        Tone.FRIENDLY: "जब सुविधा हो, बाकी रकम जमा कर दीजिए। धन्यवाद!",
        Tone.FIRM: "कृपया बाकी रकम तय तारीख तक जमा कर दीजिए।",
        Tone.ESCALATED: "इस रकम की तारीख निकल चुकी है, कृपया जल्द से जल्द पेमेंट कर दीजिए।",
        Tone.FINAL: "यह आखिरी रिमाइंडर है। कृपया बाकी रकम तुरंत जमा कर दीजिए, ताकि आगे कोई कार्रवाई न करनी पड़े।",
    },
    Language.HINGLISH: {
        Tone.FRIENDLY: "Jab suvidha ho, baaki amount bhej dijiye. Dhanyavaad!",
        Tone.FIRM: "Kripya baaki amount due date tak bhej dijiye.",
        Tone.ESCALATED: "Yeh amount ab overdue ho chuka hai, kripya jaldi se jaldi payment kar dijiye.",
        Tone.FINAL: "Yeh final reminder hai. "
        "Kripya baaki amount turant bhej dijiye, taaki aage koi action na lena pade.",
    },
}


class Replies:
    """Production `ports.ReplyWriter`."""

    def customer_reply(
        self,
        decision: Decision,
        language: Language,
        invoice: Invoice | None,
        candidates: list[str] | None = None,
    ) -> str:
        """Reply in the customer's language.

        MARK_PAID / MARK_PARTIAL are confirmations sent after the owner approves; `invoice` is the
        invoice after the payment was applied, so its balance is what is still owed.
        `candidates` are the invoice ids to offer on ASK_CLARIFICATION.
        """
        action = decision.action
        if action in (Action.MARK_PAID, Action.MARK_PARTIAL) and invoice is None:
            raise ValueError(f"{action} confirmation needs the invoice")
        key = _template_key(action, candidates or [])
        return TEMPLATES[language][key].format(
            greet=_greeting(language, invoice),
            payment=_payment_name(PAYMENT[language], decision.amount),
            about=_payment_name(PAYMENT_ABOUT[language], decision.amount),
            inv=decision.invoice_id or (invoice.invoice_id if invoice else ""),
            balance=format_inr(invoice.balance) if invoice else "",
            ids=", ".join(candidates or []),
            tone=_tone_line(language, decision) if action == Action.MARK_PARTIAL else "",
        )

    def pending_acknowledgement(self, language: Language, invoice: Invoice | None = None) -> str:
        """The 'got your message, checking' reply while owner approval is pending. Never says the invoice is closed."""
        return TEMPLATES[language]["pending"].format(greet=_greeting(language, invoice))

    def voice_unavailable(self, language: Language) -> str:
        """The voice note's audio could not be fetched: ask for the payment in text. Promises nothing."""
        return TEMPLATES[language]["voice_unavailable"].format(greet=_greeting(language, None))

    def owner_approval_prompt(self, decision: Decision, payment: ExtractedPayment, invoice: Invoice | None) -> str:
        amount = decision.amount if decision.amount is not None else payment.amount
        customer = invoice.customer_name if invoice else payment.payer_name
        invoice_line = decision.invoice_id or (invoice.invoice_id if invoice else None) or "not matched"
        if invoice:
            invoice_line += f" (balance {format_inr(invoice.balance)}, due {invoice.due_date:%d %b %Y})"
        lines = [
            f"Approval needed: {decision.action.value.replace('_', ' ').capitalize()}",
            f"Customer: {customer or 'unknown'}",
            f"Invoice: {invoice_line}",
            f"Amount: {format_inr(amount) if amount is not None else 'not stated'}",
            f"Rule applied: {decision.rule_applied}",
            f"Reason: {decision.reason}",
        ]
        if payment.statement_amount is not None:
            lines.append(f"Bank statement: {format_inr(payment.statement_amount)} (verified)")
            if payment.amount is not None and round(payment.amount, 2) != round(payment.statement_amount, 2):
                lines.append(f"Customer said {format_inr(payment.amount)}")
        if decision.reminder_tone and decision.action not in (Action.MARK_PAID, Action.FLAG_MISMATCH):
            lines.append(f"Reminder tone: {decision.reminder_tone.value}")
        if payment.raw_text:
            lines.append(f'Customer said: "{payment.raw_text}"')
        lines.append("Reply Approve, Reject or Needs info.")
        return "\n".join(lines)


def _payment_name(forms: tuple[str, str], amount: float | None) -> str:
    with_amount, without_amount = forms
    return with_amount.format(amount=format_inr(amount)) if amount else without_amount


def _template_key(action: Action, candidates: list[str]) -> Action | str:
    if action != Action.ASK_CLARIFICATION or len(candidates) > 1:
        return action
    return "ask_one_candidate" if candidates else "ask_no_candidates"


def _tone_line(language: Language, decision: Decision) -> str:
    """Only partial payments carry a reminder; the rules may leave the tone unset, which reads as friendly."""
    return TONE_LINE[language][decision.reminder_tone or Tone.FRIENDLY]


def _greeting(language: Language, invoice: Invoice | None) -> str:
    named, anonymous = GREETING[language]
    return named.format(name=invoice.customer_name) if invoice else anonymous
