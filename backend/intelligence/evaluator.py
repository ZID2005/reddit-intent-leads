"""Offline evaluation metrics comparing SignalRadar v2 scoring against annotations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from backend.intelligence.scorer_v2 import ScoringResult


@dataclass(frozen=True)
class BinaryMetrics:
    tp: int
    fp: int
    fn: int
    tn: int

    @property
    def precision(self) -> float:
        denom = self.tp + self.fp
        return round(self.tp / denom, 4) if denom else 0.0

    @property
    def recall(self) -> float:
        denom = self.tp + self.fn
        return round(self.tp / denom, 4) if denom else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return round((2 * p * r) / (p + r), 4) if (p + r) else 0.0


@dataclass(frozen=True)
class EvaluationSummary:
    total: int
    buying_intent: BinaryMetrics
    counterevidence: BinaryMetrics
    null_discipline_rate: float
    quote_grounding_rate: float
    ungrounded_claims: int


def _update_binary(counts: list[int], expected: bool, predicted: bool) -> None:
    if expected and predicted:
        counts[0] += 1  # tp
    elif not expected and predicted:
        counts[1] += 1  # fp
    elif expected and not predicted:
        counts[2] += 1  # fn
    else:
        counts[3] += 1  # tn


def evaluate_results(
    annotations: Sequence[dict],
    results: Sequence[ScoringResult],
    *,
    buying_intent_threshold: int = 60,
) -> EvaluationSummary:
    """Compute precision/recall/F1, null discipline, and quote-grounding metrics."""
    if len(annotations) != len(results):
        raise ValueError("annotations and results must have equal length.")

    bi = [0, 0, 0, 0]
    ce = [0, 0, 0, 0]
    null_checks_total = 0
    null_checks_passed = 0
    grounded_quotes = 0
    ungrounded_claims = 0

    for ann, res in zip(annotations, results):
        exp_bi = bool(ann.get("expected_buying_intent", False))
        pred_bi = (
            res.score.purchase_intent_score is not None
            and res.score.purchase_intent_score >= buying_intent_threshold
        )
        _update_binary(bi, exp_bi, pred_bi)

        exp_ce = bool(ann.get("expected_counterevidence", False))
        _update_binary(ce, exp_ce, res.score.is_counterevidence)

        for field_name in ann.get("expected_null_dimensions", []):
            null_checks_total += 1
            if getattr(res.score, f"{field_name}_score") is None:
                null_checks_passed += 1

        grounded_quotes += sum(1 for r in res.evidence_refs if r.verified_substring)
        ungrounded_claims += res.score.ungrounded_count

    total_claims = grounded_quotes + ungrounded_claims
    return EvaluationSummary(
        total=len(annotations),
        buying_intent=BinaryMetrics(*bi),
        counterevidence=BinaryMetrics(*ce),
        null_discipline_rate=(
            round(null_checks_passed / null_checks_total, 4) if null_checks_total else 1.0
        ),
        quote_grounding_rate=(
            round(grounded_quotes / total_claims, 4) if total_claims else 1.0
        ),
        ungrounded_claims=ungrounded_claims,
    )
