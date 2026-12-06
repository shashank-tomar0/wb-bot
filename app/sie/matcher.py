import numpy as np
from sie_sdk import SIEClient

from app.domain import BusinessRules, ExtractedPayment, Invoice, MatchCandidate, MatchResult


def _query_text(payment: ExtractedPayment) -> str:
    """Structured fields, else the customer's own words. Empty means there is nothing to match on."""
    parts = [payment.payer_name, payment.invoice_ref, payment.upi_ref, payment.amount]
    return " | ".join(str(p) for p in parts if p is not None) or payment.raw_text.strip()


def _doc_text(inv: Invoice) -> str:
    return f"{inv.invoice_id} | {inv.customer_name} | {inv.balance} | {inv.due_date.isoformat()}"


class SieMatcher:
    """InvoiceMatcher on SIE: exact ref, else `encode` shortlist by cosine, then `score` rerank."""

    def __init__(self, client: SIEClient, embed_model: str, rerank_model: str, top_k: int = 5):
        self.client = client
        self.embed_model = embed_model
        self.rerank_model = rerank_model
        self.top_k = top_k

    def match(self, payment: ExtractedPayment, open_invoices: list[Invoice], rules: BusinessRules) -> MatchResult:
        if not open_invoices:
            return MatchResult(best=None, candidates=[], confident=False)
        ref = (payment.invoice_ref or "").strip().casefold()
        exact = next((i for i in open_invoices if ref and i.invoice_id.casefold() == ref), None)
        if exact:
            candidates = [MatchCandidate(invoice_id=exact.invoice_id, score=1.0)]
        else:
            query = _query_text(payment)
            if not query:  # SIE rerankers reject empty text; no match lets the pipeline ask the customer.
                return MatchResult(best=None, candidates=[], confident=False)
            candidates = self._rerank(query, self._shortlist(query, open_invoices))
        return MatchResult(best=candidates[0], candidates=candidates, confident=self._confident(candidates, rules))

    def _shortlist(self, query: str, invoices: list[Invoice]) -> list[Invoice]:
        q = self.client.encode(self.embed_model, {"text": query}, is_query=True)["dense"]
        docs = self.client.encode(self.embed_model, [{"id": i.invoice_id, "text": _doc_text(i)} for i in invoices])
        matrix = np.stack([d["dense"] for d in docs])
        sims = matrix @ q / (np.linalg.norm(matrix, axis=1) * np.linalg.norm(q) + 1e-12)
        return [invoices[i] for i in np.argsort(-sims)[: self.top_k]]

    def _rerank(self, query: str, invoices: list[Invoice]) -> list[MatchCandidate]:
        items = [{"id": i.invoice_id, "text": _doc_text(i)} for i in invoices]
        result = self.client.score(self.rerank_model, {"text": query}, items)
        candidates = [
            MatchCandidate(invoice_id=s["item_id"], score=min(1.0, max(0.0, float(s["score"]))))
            for s in result["scores"]
        ]
        return sorted(candidates, key=lambda c: -c.score)

    @staticmethod
    def _confident(candidates: list[MatchCandidate], rules: BusinessRules) -> bool:
        best = candidates[0].score
        second = candidates[1].score if len(candidates) > 1 else 0.0
        return best >= rules.match_confidence_threshold and best - second >= rules.ambiguity_margin
