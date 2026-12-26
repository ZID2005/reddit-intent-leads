"""Deterministic semantic-rule clustering & Opportunity Card builder (Phase 3).

Groups scored observations into evidence-backed clusters WITHOUT needing heavy
ML/GPU dependencies (pluggable later for local embeddings + pgvector).

Core guarantees:
  * Duplicate copies (`is_duplicate_content=True`) never inflate independent counts.
  * Nullable dimension scores stay excluded from averages (never coerced to 0).
  * Counterexamples, alternatives, freshness, and explicit unknowns are surfaced.
  * Every opportunity card carries a non-extrapolation disclosure.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from backend.intelligence.schema import EvidenceRef, SignalScoreRecord
from backend.sources.schema import CanonicalObservation, utc_now

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was",
        "were", "have", "has", "had", "not", "but", "you", "your", "our",
        "can", "will", "just", "about", "into", "their", "them", "they",
        "when", "what", "which", "who", "how", "would", "could", "should",
        "been", "being", "also", "very", "more", "some", "than", "then",
        "only", "over", "each", "like", "need", "want", "using", "tool",
        "tools", "software", "app", "apps", "team", "teams", "work",
    }
)
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")

DEFAULT_SIMILARITY_THRESHOLD = 0.22
FRESHNESS_DAYS = 14
MIN_RELEVANCE_FOR_CLUSTER = 35

NON_EXTRAPOLATION_NOTE = (
    "Research signal counts reflect permitted sample observations only; "
    "do not extrapolate counts to total market size."
)


class ClusterMemberRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cluster_id: str
    observation_id: str
    workspace_id: str = "default"
    membership_source: str = "auto"
    is_duplicate_content: bool = False
    is_counterevidence: bool = False
    added_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "observation_id": self.observation_id,
            "workspace_id": self.workspace_id,
            "membership_source": self.membership_source,
            "is_duplicate_content": self.is_duplicate_content,
            "is_counterevidence": self.is_counterevidence,
            "added_at": self.added_at.isoformat(),
        }


class ProblemClusterRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    id: str = Field(default_factory=lambda: str(uuid4()))
    workspace_id: str = "default"
    project_id: str = "default"
    cluster_key: str
    issue_statement: str
    affected_segment: str | None = None
    independent_count: int = Field(default=0, ge=0)
    duplicate_count: int = Field(default=0, ge=0)
    counterevidence_count: int = Field(default=0, ge=0)
    source_breakdown: dict[str, int] = Field(default_factory=dict)
    mentioned_alternatives: list[str] = Field(default_factory=list)
    avg_relevance: int | None = Field(default=None, ge=0, le=100)
    avg_pain_severity: int | None = Field(default=None, ge=0, le=100)
    avg_urgency: int | None = Field(default=None, ge=0, le=100)
    avg_purchase_intent: int | None = Field(default=None, ge=0, le=100)
    evidence_strength: str = "weak"
    evidence_disclosure: str = NON_EXTRAPOLATION_NOTE
    open_assumptions: list[str] = Field(default_factory=list)
    freshness_status: str = "fresh"
    is_saved: bool = False
    latest_observation_at: datetime | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "cluster_key": self.cluster_key,
            "issue_statement": self.issue_statement,
            "affected_segment": self.affected_segment,
            "independent_count": self.independent_count,
            "duplicate_count": self.duplicate_count,
            "counterevidence_count": self.counterevidence_count,
            "source_breakdown": self.source_breakdown,
            "mentioned_alternatives": self.mentioned_alternatives,
            "avg_relevance": self.avg_relevance,
            "avg_pain_severity": self.avg_pain_severity,
            "avg_urgency": self.avg_urgency,
            "avg_purchase_intent": self.avg_purchase_intent,
            "evidence_strength": self.evidence_strength,
            "evidence_disclosure": self.evidence_disclosure,
            "open_assumptions": self.open_assumptions,
            "freshness_status": self.freshness_status,
            "is_saved": self.is_saved,
            "latest_observation_at": (
                self.latest_observation_at.isoformat() if self.latest_observation_at else None
            ),
            "history": self.history,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class ScoredObservationBundle:
    observation: CanonicalObservation
    score: SignalScoreRecord
    evidence_refs: list[EvidenceRef]


def _tokenize(text: str) -> set[str]:
    return {t for t in _TOKEN_RE.findall((text or "").lower()) if t not in _STOPWORDS}


def jaccard_similarity(tokens_a: set[str], tokens_b: set[str]) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    union = tokens_a | tokens_b
    return len(tokens_a & tokens_b) / len(union) if union else 0.0


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug[:64] or "cluster"


def _mean_non_null(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return round(sum(present) / len(present))


def compute_cluster_rank_score(cluster: ProblemClusterRecord) -> float:
    """Evidence-aware ranking balancing pain, intent, independence, and counterevidence."""
    strength_bonus = {"strong": 30.0, "moderate": 15.0, "weak": 0.0}.get(
        cluster.evidence_strength, 0.0
    )
    pain = float(cluster.avg_pain_severity or 0) * 0.35
    intent = float(cluster.avg_purchase_intent or 0) * 0.35
    rel = float(cluster.avg_relevance or 0) * 0.20
    diversity = min(len(cluster.source_breakdown), 4) * 5.0
    stale_penalty = -10.0 if cluster.freshness_status == "stale" else 0.0
    counter_penalty = min(cluster.counterevidence_count, 3) * -4.0
    return round(strength_bonus + pain + intent + rel + diversity + stale_penalty + counter_penalty, 2)


def summarize_cluster(
    cluster: ProblemClusterRecord,
    bundles: list[ScoredObservationBundle],
    *,
    now: datetime | None = None,
    event: str = "rebuild",
    event_note: str | None = None,
) -> tuple[ProblemClusterRecord, list[ClusterMemberRecord]]:
    """Compute all opportunity-card metrics from member bundles deterministically."""
    ref_time = now or utc_now()
    independent = [b for b in bundles if not b.observation.is_duplicate_content]
    duplicates = [b for b in bundles if b.observation.is_duplicate_content]
    counter_ind = [b for b in independent if b.score.is_counterevidence]
    supporting_ind = [b for b in independent if not b.score.is_counterevidence]

    source_counts: Counter[str] = Counter(b.observation.source_type.value for b in independent)

    # Deduplicate mentioned alternatives case-insensitively while preserving display casing
    alts_seen: set[str] = set()
    alternatives: list[str] = []
    for b in independent:
        for alt in b.score.mentioned_alternatives:
            key = alt.strip().lower()
            if key and key not in alts_seen:
                alts_seen.add(key)
                alternatives.append(alt.strip())

    # Averages are calculated over non-null independent supporting observations only
    metric_pool = supporting_ind or independent
    avg_rel = _mean_non_null([b.score.relevance_score for b in metric_pool])
    avg_pain = _mean_non_null([b.score.pain_severity_score for b in metric_pool])
    avg_urg = _mean_non_null([b.score.urgency_score for b in metric_pool])
    avg_pi = _mean_non_null([b.score.purchase_intent_score for b in metric_pool])

    ind_count = len(independent)
    dup_count = len(duplicates)
    ce_count = len(counter_ind)
    distinct_sources = len(source_counts)

    if ind_count >= 3 and distinct_sources >= 2:
        strength = "strong"
    elif ind_count >= 2:
        strength = "moderate"
    else:
        strength = "weak"

    obs_dates = [
        b.observation.published_at or b.observation.retrieved_at
        for b in independent
    ]
    latest_at = max(obs_dates) if obs_dates else None
    freshness = (
        "fresh"
        if latest_at is not None and latest_at >= (ref_time - timedelta(days=FRESHNESS_DAYS))
        else "stale"
    )

    # Segment hint from most common metadata segment_hint
    seg_hints = [
        str(b.observation.raw_metadata.get("segment_hint")).strip()
        for b in independent
        if b.observation.raw_metadata.get("segment_hint")
    ]
    affected_segment = (
        Counter(seg_hints).most_common(1)[0][0].replace("_", " ")
        if seg_hints
        else cluster.affected_segment
    )

    # Surface explicit open assumptions & unknowns
    assumptions: list[str] = []
    null_urg = sum(1 for b in supporting_ind if b.score.urgency_score is None)
    null_pi = sum(1 for b in supporting_ind if b.score.purchase_intent_score is None)
    if null_urg > 0:
        assumptions.append(f"Urgency unknown on {null_urg} of {len(supporting_ind)} supporting observation(s).")
    if null_pi > 0:
        assumptions.append(f"Purchase intent unknown on {null_pi} of {len(supporting_ind)} supporting observation(s).")
    if distinct_sources <= 1:
        assumptions.append("Single-source sample — corroborate across independent channels.")
    if ce_count > 0:
        assumptions.append(f"Counterevidence present ({ce_count} observation(s)) — validate willingness to pay.")
    if dup_count > 0:
        assumptions.append(f"{dup_count} near-duplicate copy/copies excluded from independent count.")
    if freshness == "stale":
        assumptions.append(f"Latest observation is older than {FRESHNESS_DAYS} days (stale signal).")
    assumptions.append(NON_EXTRAPOLATION_NOTE)

    disclosure = (
        f"Based on {ind_count} independent observation(s) across {distinct_sources} source type(s)"
        f" ({dup_count} copy/copies excluded, {ce_count} counterexample(s) included). "
        f"{NON_EXTRAPOLATION_NOTE}"
    )

    updated = cluster.model_copy(deep=True)
    updated.affected_segment = affected_segment
    updated.independent_count = ind_count
    updated.duplicate_count = dup_count
    updated.counterevidence_count = ce_count
    updated.source_breakdown = dict(sorted(source_counts.items()))
    updated.mentioned_alternatives = alternatives
    updated.avg_relevance = avg_rel
    updated.avg_pain_severity = avg_pain
    updated.avg_urgency = avg_urg
    updated.avg_purchase_intent = avg_pi
    updated.evidence_strength = strength
    updated.evidence_disclosure = disclosure
    updated.open_assumptions = assumptions
    updated.freshness_status = freshness
    updated.latest_observation_at = latest_at
    updated.updated_at = ref_time

    history_entry = {
        "event": event,
        "at": ref_time.isoformat(),
        "independent_count": ind_count,
        "duplicate_count": dup_count,
        "counterevidence_count": ce_count,
    }
    if event_note:
        history_entry["note"] = event_note
    updated.history = (list(updated.history) + [history_entry])[-25:]

    members = [
        ClusterMemberRecord(
            cluster_id=updated.id,
            observation_id=b.observation.id,
            workspace_id=updated.workspace_id,
            membership_source="auto",
            is_duplicate_content=b.observation.is_duplicate_content,
            is_counterevidence=b.score.is_counterevidence,
            added_at=ref_time,
        )
        for b in bundles
    ]
    return updated, members


def _derive_issue_statement(
    bundles: list[ScoredObservationBundle],
    topic_label: str | None,
    project_label: str | None = None,
    project_id: str | None = None,
) -> str:
    """Pick a concise, grounded issue statement from topic, project label, or top observation."""
    generic = {"", "general_discussion", "unknown", "default"}
    norm_topic = (topic_label or "").strip().lower()
    norm_proj_slug = _slugify(project_id) if project_id else ""
    if project_label and (norm_topic in generic or norm_topic == norm_proj_slug):
        return f"Recurring friction around {project_label.strip().lower()}"
    if norm_topic not in generic:
        pretty = norm_topic.replace("_", " ").strip().capitalize()
        return f"Recurring friction around {pretty.lower()}"
    supporting = [b for b in bundles if not b.observation.is_duplicate_content and not b.score.is_counterevidence]
    ranked = sorted(
        supporting or bundles,
        key=lambda b: (b.score.purchase_intent_score or 0) + (b.score.pain_severity_score or 0),
        reverse=True,
    )
    if ranked and ranked[0].observation.title:
        return ranked[0].observation.title
    if project_label:
        return f"Recurring friction around {project_label.strip().lower()}"
    return "Emerging recurring customer issue"


def build_clusters(
    bundles: list[ScoredObservationBundle],
    *,
    workspace_id: str = "default",
    project_id: str = "default",
    project_label: str | None = None,
    existing_clusters: dict[str, ProblemClusterRecord] | None = None,
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD,
    min_relevance: int = MIN_RELEVANCE_FOR_CLUSTER,
    now: datetime | None = None,
) -> list[tuple[ProblemClusterRecord, list[ClusterMemberRecord]]]:
    """Deterministically group scored observations into opportunity-card clusters."""
    ref_time = now or utc_now()
    existing_by_key = existing_clusters or {}

    # Filter out clearly off-topic items (still visible in Signals tab!)
    eligible = [
        b for b in bundles
        if (b.score.relevance_score is None or b.score.relevance_score >= min_relevance)
        and str(b.observation.raw_metadata.get("topic") or "").lower() != "general_discussion"
    ]

    groups: dict[str, list[ScoredObservationBundle]] = {}
    group_tokens: dict[str, set[str]] = {}
    group_topics: dict[str, str | None] = {}

    for bundle in sorted(eligible, key=lambda b: b.observation.created_at):
        topic_raw = str(bundle.observation.raw_metadata.get("topic") or "").strip().lower()
        if topic_raw:
            key = f"topic:{_slugify(topic_raw)}"
            groups.setdefault(key, []).append(bundle)
            group_topics[key] = topic_raw
            continue

        # No explicit topic metadata — fall back to token Jaccard similarity
        tokens = _tokenize(f"{bundle.observation.title or ''} {bundle.observation.body}")
        best_key: str | None = None
        best_sim = 0.0
        for g_key, g_tokens in group_tokens.items():
            sim = jaccard_similarity(tokens, g_tokens)
            if sim >= similarity_threshold and sim > best_sim:
                best_sim = sim
                best_key = g_key

        if best_key is not None:
            groups[best_key].append(bundle)
            group_tokens[best_key] |= tokens
        else:
            key = f"sim:{_slugify(bundle.observation.title or bundle.observation.external_id)}"
            groups[key] = [bundle]
            group_tokens[key] = set(tokens)
            group_topics[key] = None

    results: list[tuple[ProblemClusterRecord, list[ClusterMemberRecord]]] = []
    for key, member_bundles in groups.items():
        prior = existing_by_key.get(key)
        base = (
            prior.model_copy(deep=True)
            if prior is not None
            else ProblemClusterRecord(
                workspace_id=workspace_id,
                project_id=project_id,
                cluster_key=key,
                issue_statement=_derive_issue_statement(
                    member_bundles,
                    group_topics.get(key),
                    project_label=project_label,
                    project_id=project_id,
                ),
                created_at=ref_time,
                updated_at=ref_time,
            )
        )
        updated, members = summarize_cluster(
            base,
            member_bundles,
            now=ref_time,
            event="rebuild",
        )
        results.append((updated, members))

    results.sort(key=lambda pair: compute_cluster_rank_score(pair[0]), reverse=True)
    return results


def build_alternatives_summary(
    clusters: list[ProblemClusterRecord],
    bundles: list[ScoredObservationBundle],
) -> list[dict[str, Any]]:
    """Build competitor/alternative gap view separating user claims from verified features."""
    cluster_by_obs: dict[str, list[str]] = {}
    for c in clusters:
        for alt in c.mentioned_alternatives:
            cluster_by_obs.setdefault(alt.lower(), [])
            if c.id not in cluster_by_obs[alt.lower()]:
                cluster_by_obs[alt.lower()].append(c.id)

    alt_data: dict[str, dict[str, Any]] = {}
    for b in bundles:
        if b.observation.is_duplicate_content:
            continue
        for alt_raw in b.score.mentioned_alternatives:
            name = alt_raw.strip()
            key = name.lower()
            if not key:
                continue
            entry = alt_data.setdefault(
                key,
                {
                    "name": name,
                    "mention_count": 0,
                    "sources": set(),
                    "cluster_ids": list(cluster_by_obs.get(key, [])),
                    "claim_label": "user_reported_claim",
                    "verified_feature_note": "Unverified — reflects user-reported claims in observations only.",
                    "evidence_quotes": [],
                    "observation_ids": [],
                },
            )
            entry["mention_count"] += 1
            entry["sources"].add(b.observation.source_type.value)
            entry["observation_ids"].append(b.observation.id)

            # Attach verbatim quote(s) (prefer pain/alternative/counterevidence spans)
            for ref in b.evidence_refs:
                if ref.dimension.value in ("pain_severity", "alternative", "counterevidence"):
                    quote_obj = {
                        "observation_id": b.observation.id,
                        "external_id": b.observation.external_id,
                        "source_type": b.observation.source_type.value,
                        "dimension": ref.dimension.value,
                        "quote_text": ref.quote_text,
                        "is_counterevidence": b.score.is_counterevidence,
                    }
                    if quote_obj not in entry["evidence_quotes"]:
                        entry["evidence_quotes"].append(quote_obj)

    output = []
    for entry in alt_data.values():
        entry["sources"] = sorted(entry["sources"])
        output.append(entry)
    output.sort(key=lambda e: e["mention_count"], reverse=True)
    return output
