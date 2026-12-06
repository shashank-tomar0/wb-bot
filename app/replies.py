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

# How a received payment is named, with and without a known amount.
PAYMENT = {
    Language.ENGLISH: ("{amount}", "your payment"),
    Language.HINDI: ("{amount} का भुगतान", "आपका भुगतान"),
    Language.HINGLISH: ("{amount} ka payment", "aapka payment"),
}

# Only MARK_PAID may say the invoice is closed. The pipeline sends it after the owner approves.
TEMPLATES = {
    Language.ENGLISH: {
        Action.MARK_PAID: "{greet} we have received {payment} for invoice {inv}. "
        "This invoice is now fully paid and closed. Thank you for your business!",
        Action.MARK_PARTIAL: "{greet} we have received {payment} for invoice {inv}. "
        "A balance of {balance} is still pending on this invoice. {tone}",
        Action.ASK_CLARIFICATION: "{greet} we have received {payment}, thank you. "
        "You have more than one open invoice with us ({ids}). "
        "Could you please tell us which invoice this payment is for?",
        "ask_no_candidates": "{greet} we have received {payment}, thank you. "
        "Could you please share the invoice number this payment is for, so we can update the right one?",
        Action.FLAG_MISMATCH: "{greet} we have received {payment}, thank you. "
        "The amount does not match our records exactly, so we are checking it and will get back to you shortly.",
        Action.ACKNOWLEDGE: "{greet} thank you for your message. We are checking the details and will confirm shortly.",
    },
    Language.HINDI: {
        Action.MARK_PAID: "{greet} बिल {inv} के लिए {payment} मिल गया है। "
        "यह बिल अब पूरा चुकता हो गया है और बंद कर दिया गया है। धन्यवाद!",
        Action.MARK_PARTIAL: "{greet} बिल {inv} के लिए {payment} मिल गया है। इस बिल पर अभी {balance} बाकी है। {tone}",
        Action.ASK_CLARIFICATION: "{greet} {payment} मिल गया है, धन्यवाद। "
        "आपके नाम पर एक से ज़्यादा बिल बाकी हैं ({ids})। कृपया बताइए यह भुगतान किस बिल के लिए है?",
        "ask_no_candidates": "{greet} {payment} मिल गया है, धन्यवाद। "
        "कृपया बिल नंबर बता दीजिए ताकि हम सही बिल में एंट्री कर सकें।",
        Action.FLAG_MISMATCH: "{greet} {payment} मिल गया है, धन्यवाद। "
        "यह राशि हमारे रिकॉर्ड से मेल नहीं खा रही, इसलिए हम इसे जाँच रहे हैं। जल्द ही आपको बताते हैं।",
        Action.ACKNOWLEDGE: "{greet} आपका मैसेज मिल गया है, धन्यवाद। हम जानकारी जाँच रहे हैं और जल्द ही आपको कन्फ़र्म कर देंगे।",
    },
    Language.HINGLISH: {
        Action.MARK_PAID: "{greet} bill {inv} ke liye {payment} mil gaya hai. "
        "Yeh bill ab poora clear ho gaya hai aur close kar diya gaya hai. Dhanyavaad!",
        Action.MARK_PARTIAL: "{greet} bill {inv} ke liye {payment} mil gaya hai. "
        "Is bill par abhi {balance} baaki hai. {tone}",
        Action.ASK_CLARIFICATION: "{greet} {payment} mil gaya hai, dhanyavaad. "
        "Aapke naam par ek se zyada bill open hain ({ids}). Kripya bataiye yeh payment kis bill ke liye hai?",
        "ask_no_candidates": "{greet} {payment} mil gaya hai, dhanyavaad. "
        "Kripya bill number bata dijiye taaki hum sahi bill mein entry kar sakein.",
        Action.FLAG_MISMATCH: "{greet} {payment} mil gaya hai, dhanyavaad. "
        "Amount hamare records se match nahi ho raha, isliye hum ise check kar rahe hain. Jaldi hi aapko batate hain.",
        Action.ACKNOWLEDGE: "{greet} aapka message mil gaya hai, dhanyavaad. "
        "Hum details check kar rahe hain aur jaldi confirm karte hain.",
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
        Tone.FRIENDLY: "सुविधा अनुसार बाकी राशि जमा कर दीजिए। धन्यवाद!",
        Tone.FIRM: "कृपया बाकी राशि नियत तारीख तक जमा कर दें।",
        Tone.ESCALATED: "यह राशि अब बकाया हो चुकी है, कृपया जल्द से जल्द भुगतान करें।",
        Tone.FINAL: "यह अंतिम रिमाइंडर है। कृपया बाकी राशि तुरंत जमा करें ताकि आगे कोई दिक्कत न हो।",
    },
    Language.HINGLISH: {
        Tone.FRIENDLY: "Jab suvidha ho, baaki amount bhej dijiye. Dhanyavaad!",
        Tone.FIRM: "Kripya baaki amount due date tak bhej dein.",
        Tone.ESCALATED: "Yeh amount ab overdue ho chuka hai, kripya jaldi se jaldi payment kar dein.",
        Tone.FINAL: "Yeh final reminder hai. Kripya baaki amount turant bhej dein taaki aage koi dikkat na ho.",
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
        key = "ask_no_candidates" if action == Action.ASK_CLARIFICATION and not candidates else action
        with_amount, without_amount = PAYMENT[language]
        return TEMPLATES[language][key].format(
            greet=_greeting(language, invoice),
            payment=with_amount.format(amount=format_inr(decision.amount)) if decision.amount else without_amount,
            inv=decision.invoice_id or (invoice.invoice_id if invoice else ""),
            balance=format_inr(invoice.balance) if invoice else "",
            ids=", ".join(candidates or []),
            tone=TONE_LINE[language][decision.reminder_tone or Tone.FRIENDLY],
        )

    def pending_acknowledgement(self, language: Language, invoice: Invoice | None = None) -> str:
        """The 'got your message, checking' reply while owner approval is pending. Never says the invoice is closed."""
        return TEMPLATES[language][Action.ACKNOWLEDGE].format(greet=_greeting(language, invoice))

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
        if decision.reminder_tone:
            lines.append(f"Reminder tone: {decision.reminder_tone.value}")
        if payment.raw_text:
            lines.append(f'Customer said: "{payment.raw_text}"')
        lines.append("Reply Approve, Reject or Needs info.")
        return "\n".join(lines)


def _greeting(language: Language, invoice: Invoice | None) -> str:
    named, anonymous = GREETING[language]
    return named.format(name=invoice.customer_name) if invoice else anonymous
