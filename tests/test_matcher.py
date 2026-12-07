from datetime import date

import numpy as np
import pytest

from app.config import get_settings
from app.domain import BusinessRules, ExtractedPayment, Invoice
from app.sie.matcher import SieMatcher

RULES = BusinessRules(business_id="biz_001", owner_phone="+910000000000")


def invoice(invoice_id: str, customer: str, amount: float = 5000.0) -> Invoice:
    return Invoice(
        invoice_id=invoice_id,
        customer_name=customer,
        amount_due=amount,
        due_date=date(2025, 1, 31),
        credit_term_days=30,
    )


class StubClient:
    """Mimics sie_sdk.SIEClient: dense vectors chosen by a keyword in the text, rerank probabilities keyed by item id.

    The SIE server already applies sigmoid for single-label cross-encoders, so `score` returns 0..1 values.
    """

    def __init__(self, vectors: dict[str, list[float]], scores: dict[str, float]):
        self.vectors = vectors
        self.scores = scores
        self.scored_ids: list[str] = []
        self.scored_texts: list[str] = []

    def _vector(self, text: str) -> np.ndarray:
        return np.array(next(v for k, v in self.vectors.items() if k in text), dtype=np.float32)

    def encode(self, model, items, **kwargs):
        if isinstance(items, dict):
            return {"model": model, "dense": self._vector(items["text"])}
        return [{"model": model, "id": i.get("id"), "dense": self._vector(i["text"])} for i in items]

    def score(self, model, query, items, **kwargs):
        self.scored_ids = [i["id"] for i in items]
        self.scored_texts = [i["text"] for i in items]
        ranked = sorted(self.scored_ids, key=lambda i: -self.scores[i])
        return {
            "model": model,
            "scores": [{"item_id": i, "score": self.scores[i], "rank": r} for r, i in enumerate(ranked)],
        }


class ExplodingClient:
    def encode(self, *args, **kwargs):
        raise AssertionError("encode must not be called")

    def score(self, *args, **kwargs):
        raise AssertionError("score must not be called")


def matcher(client) -> SieMatcher:
    return SieMatcher(client, embed_model="embed", rerank_model="rerank")


def test_exact_invoice_ref_on_open_invoice_short_circuits_to_full_score():
    invoices = [invoice("INV-1042", "Sharma Traders"), invoice("INV-1043", "Gupta Stores")]
    payment = ExtractedPayment(invoice_ref="inv-1042", amount=5000.0)

    result = matcher(ExplodingClient()).match(payment, invoices, RULES)

    assert result.best.invoice_id == "INV-1042"
    assert result.best.score == 1.0
    assert result.confident


def test_clear_winner_is_confident_with_scores_in_unit_range():
    invoices = [invoice("INV-1", "Sharma Traders"), invoice("INV-2", "Gupta Stores")]
    client = StubClient(
        vectors={"Sharma": [1.0, 0.0], "Gupta": [0.6, 0.8]},
        scores={"INV-1": 0.91, "INV-2": 0.05},
    )

    result = matcher(client).match(ExtractedPayment(payer_name="Sharma", amount=5000.0), invoices, RULES)

    assert result.best.invoice_id == "INV-1"
    assert [c.invoice_id for c in result.candidates] == ["INV-1", "INV-2"]
    assert all(0.0 <= c.score <= 1.0 for c in result.candidates)
    assert [c.score for c in result.candidates] == [0.91, 0.05]
    assert result.confident


def test_rerank_scores_are_used_as_returned_and_clamped_to_unit_range():
    invoices = [invoice("INV-1", "Sharma Traders"), invoice("INV-2", "Gupta Stores")]
    client = StubClient(vectors={"Sharma": [1.0, 0.0], "Gupta": [0.6, 0.8]}, scores={"INV-1": 1.2, "INV-2": -0.1})

    result = matcher(client).match(ExtractedPayment(payer_name="Sharma"), invoices, RULES)

    assert [(c.invoice_id, c.score) for c in result.candidates] == [("INV-1", 1.0), ("INV-2", 0.0)]


def test_reranked_doc_text_uses_invoice_id_as_is():
    client = StubClient(vectors={"Sharma": [1.0, 0.0]}, scores={"INV-1042": 0.9})

    matcher(client).match(ExtractedPayment(payer_name="Sharma"), [invoice("INV-1042", "Sharma Traders")], RULES)

    assert client.scored_texts == ["INV-1042 | Sharma Traders | 5000.0 | 2025-01-31"]


def test_two_near_equal_candidates_are_not_confident():
    invoices = [invoice("INV-1", "Sharma Traders"), invoice("INV-2", "Sharma Textiles")]
    client = StubClient(vectors={"Sharma": [1.0, 0.0]}, scores={"INV-1": 0.88, "INV-2": 0.85})

    result = matcher(client).match(ExtractedPayment(payer_name="Sharma", amount=5000.0), invoices, RULES)

    assert {c.invoice_id for c in result.candidates} == {"INV-1", "INV-2"}
    assert result.best.score >= RULES.match_confidence_threshold
    assert not result.confident


def test_single_weak_candidate_is_not_confident():
    client = StubClient(vectors={"Sharma": [1.0, 0.0]}, scores={"INV-1": 0.3})

    result = matcher(client).match(ExtractedPayment(payer_name="Sharma"), [invoice("INV-1", "Sharma Traders")], RULES)

    assert result.best.invoice_id == "INV-1"
    assert result.best.score < RULES.match_confidence_threshold
    assert not result.confident


def test_only_top_k_by_embedding_similarity_are_reranked():
    invoices = [
        invoice("INV-1", "Sharma Traders"),
        invoice("INV-2", "Sharma Textiles"),
        invoice("INV-3", "Gupta Stores"),
    ]
    client = StubClient(
        vectors={"Traders": [1.0, 0.0], "Textiles": [0.9, 0.1], "Gupta": [0.0, 1.0], "Sharma": [1.0, 0.0]},
        scores={"INV-1": 0.9, "INV-2": 0.4, "INV-3": 0.99},
    )

    result = SieMatcher(client, "embed", "rerank", top_k=2).match(
        ExtractedPayment(payer_name="Sharma"), invoices, RULES
    )

    assert sorted(client.scored_ids) == ["INV-1", "INV-2"]
    assert [c.invoice_id for c in result.candidates] == ["INV-1", "INV-2"]


def test_empty_invoice_list_has_no_match():
    result = matcher(ExplodingClient()).match(ExtractedPayment(payer_name="Sharma", amount=100.0), [], RULES)

    assert result.best is None
    assert result.candidates == []
    assert not result.confident


@pytest.mark.parametrize("raw_text", ["", "   "])
def test_payment_with_no_fields_and_no_text_makes_no_sie_call_and_has_no_match(raw_text):
    invoices = [invoice("INV-1", "Sharma Traders")]

    result = matcher(ExplodingClient()).match(ExtractedPayment(raw_text=raw_text), invoices, RULES)

    assert result.best is None
    assert result.candidates == []
    assert not result.confident


def test_payment_with_only_raw_text_uses_it_as_the_query():
    invoices = [invoice("INV-1", "Sharma Traders"), invoice("INV-2", "Gupta Stores")]
    client = StubClient(vectors={"Sharma": [1.0, 0.0], "Gupta": [0.0, 1.0]}, scores={"INV-1": 0.9, "INV-2": 0.1})
    queries = []
    original = client.score
    client.score = lambda model, query, items, **kw: queries.append(query["text"]) or original(model, query, items)

    result = matcher(client).match(ExtractedPayment(raw_text="paisa bhej diya Sharma ji"), invoices, RULES)

    assert queries == ["paisa bhej diya Sharma ji"]
    assert result.best.invoice_id == "INV-1"


@pytest.mark.live
@pytest.mark.skipif(not get_settings().sie_api_key, reason="SIE_API_KEY not set")
def test_live_matcher_picks_the_named_customer():
    from app.sie.client import make_client

    settings = get_settings()
    live = SieMatcher(make_client(settings), settings.sie_embed_model, settings.sie_rerank_model)
    invoices = [
        invoice("INV-2001", "Sharma Traders", 12000.0),
        invoice("INV-2002", "Gupta General Stores", 4500.0),
        invoice("INV-2003", "Patel Electronics", 30000.0),
    ]

    result = live.match(ExtractedPayment(payer_name="Gupta General Store", amount=4500.0), invoices, RULES)

    assert result.best.invoice_id == "INV-2002"
    assert all(0.0 <= c.score <= 1.0 for c in result.candidates)
    assert result.confident


@pytest.mark.live
@pytest.mark.skipif(not get_settings().sie_api_key, reason="SIE_API_KEY not set")
def test_live_matcher_empty_query_asks_instead_of_erroring():
    from app.sie.client import make_client

    settings = get_settings()
    live = SieMatcher(make_client(settings), settings.sie_embed_model, settings.sie_rerank_model)
    invoices = [invoice("INV-2001", "Sharma Traders", 12000.0), invoice("INV-2002", "Gupta General Stores", 4500.0)]

    result = live.match(ExtractedPayment(raw_text=""), invoices, RULES)

    assert result.best is None
    assert result.candidates == []
    assert not result.confident
