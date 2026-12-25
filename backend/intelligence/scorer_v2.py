"""Versioned evidence-based Groq scorer (v2) with strict Pydantic grounding.

Key guarantees vs. legacy `app/scorer.py`:
  * Separate relevance, pain_severity, urgency, purchase_intent (nullable!).
  * Verbatim quote grounding: hallucinated quotes are dropped and any numeric
    score lacking grounded support is nulled instead of guessed.
  * Never turns API/JSON failures into `intent_score=0, category='discussion'`.
  * Raises RetryableScoringError vs TerminalScoringError cleanly.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any

import requests
from pydantic import ValidationError

from backend.intelligence.schema import (
    DimensionAssessment,
    EvidenceDimension,
    EvidenceQuality,
    EvidenceRef,
    RawLLMScoringPayload,
    RetryableScoringError,
    SignalScoreRecord,
    TerminalScoringError,
    build_source_text,
    locate_verbatim_span,
)
from backend.sources.schema import CanonicalObservation

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_API_URL = os.getenv("LLM_BASE_URL", "").strip()
DEFAULT_MODEL_V2 = (
    os.getenv("LLM_MODEL", "").strip()
    or os.getenv("GROQ_MODEL_V2", "").strip()
    or "qwen/qwen3.8-27b"
)
PROMPT_VERSION = "v2.0.0"


def resolve_chat_completions_url(base_or_full_url: str | None = None) -> str:
    """Resolve an OpenAI-compatible base URL (or full endpoint) to chat/completions."""
    raw = (base_or_full_url or DEFAULT_API_URL or GROQ_API_URL).strip().rstrip("/")
    if raw.endswith("/chat/completions"):
        return raw
    return f"{raw}/chat/completions"


def _parse_retry_after_seconds(headers: Any) -> int | None:
    if not headers or not hasattr(headers, "get"):
        return None
    val = headers.get("Retry-After") or headers.get("retry-after")
    if val is None:
        return None
    try:
        secs = int(float(str(val).strip()))
        return max(1, min(3600, secs))
    except (TypeError, ValueError):
        return None

DEFAULT_TARGET_SEGMENT = "Independent founders and small product/design teams"
DEFAULT_TARGET_QUESTION = (
    "What recurring workflow bottlenecks, tool gaps, or active buying needs "
    "exist around client approvals and project coordination?"
)

_MAX_TITLE_CHARS = 300
_MAX_BODY_CHARS = 1800
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$")


@dataclass(frozen=True)
class ScoringResult:
    score: SignalScoreRecord
    evidence_refs: list[EvidenceRef]
    prompt_tokens: int = 0
    completion_tokens: int = 0


def build_messages(
    observation: CanonicalObservation,
    *,
    target_segment: str = DEFAULT_TARGET_SEGMENT,
    target_question: str = DEFAULT_TARGET_QUESTION,
) -> list[dict[str, str]]:
    """Construct strict JSON-mode system + user messages."""
    title = (observation.title or "").strip()[:_MAX_TITLE_CHARS]
    body = (observation.body or "").strip()[:_MAX_BODY_CHARS]

    system_prompt = (
        "You are an evidence-based market research classifier. "
        "Return a single valid JSON object only — no markdown, no extra commentary. "
        "Rules:\n"
        "1. Score each dimension independently from 0 to 100, OR return null when the text "
        "does not explicitly support that dimension. Never guess.\n"
        "2. Do NOT infer urgency from frustration alone; urgency requires a deadline or active decision window.\n"
        "3. Do NOT infer purchase_intent without explicit solution search, budget, pricing, or switching intent.\n"
        "4. For every non-null score, copy an exact verbatim substring from the Title or Body as evidence_quote.\n"
        "5. If the author says existing free/manual methods work fine and they would not pay, mark is_counterevidence=true.\n"
        "6. List specific product/tool names mentioned as alternatives (or empty list)."
    )

    user_prompt = (
        f"Target segment: {target_segment}\n"
        f"Research question: {target_question}\n"
        f"Source type: {observation.source_type.value}\n\n"
        "Return this exact JSON structure:\n"
        "{\n"
        '  "primary_category": "buying_intent"|"pain_point"|"comparison"|"competitor_gap"|"counterexample"|"research"|"discussion"|"unknown",\n'
        '  "relevance": {"score": 0-100|null, "evidence_quote": "exact quote"|null, "rationale": "short note"},\n'
        '  "pain_severity": {"score": 0-100|null, "evidence_quote": "exact quote"|null, "rationale": "short note"},\n'
        '  "urgency": {"score": 0-100|null, "evidence_quote": "exact quote"|null, "rationale": "short note"},\n'
        '  "purchase_intent": {"score": 0-100|null, "evidence_quote": "exact quote"|null, "rationale": "short note"},\n'
        '  "evidence_quality": "low"|"medium"|"high",\n'
        '  "confidence": 0.0-1.0,\n'
        '  "is_counterevidence": true|false,\n'
        '  "counterevidence_quote": "exact quote"|null,\n'
        '  "mentioned_alternatives": ["ToolA"],\n'
        '  "rationale": "concise summary explaining scores and unknowns",\n'
        '  "uncertainty_notes": "what is still unknown or missing"|null\n'
        "}\n\n"
        f"Title: {title or '[none]'}\n"
        f"Body: {body}"
    )

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def parse_llm_json(content_text: str) -> RawLLMScoringPayload:
    """Strictly parse and validate LLM JSON without regex-guessing fallback values."""
    if not isinstance(content_text, str) or not content_text.strip():
        raise RetryableScoringError("Empty content returned by model.")

    cleaned = _CODE_FENCE_RE.sub("", content_text.strip()).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise RetryableScoringError("Model response did not contain a JSON object.")
    cleaned = cleaned[start : end + 1]

    try:
        raw_obj = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RetryableScoringError(f"Malformed JSON from model: {exc.msg}") from exc

    if not isinstance(raw_obj, dict):
        raise RetryableScoringError("Model JSON root must be an object.")

    try:
        return RawLLMScoringPayload.model_validate(raw_obj)
    except ValidationError as exc:
        raise RetryableScoringError(f"Schema validation failed: {exc.error_count()} error(s)") from exc


def _ground_dimension(
    dim: EvidenceDimension,
    assessment: DimensionAssessment,
    source_text: str,
    *,
    score_id: str,
    observation: CanonicalObservation,
    require_quote_for_score: bool = True,
) -> tuple[int | None, EvidenceRef | None, bool]:
    """Verify quote grounding for one dimension.

    Returns:
        (final_score, evidence_ref_or_none, was_ungrounded)
    """
    score = assessment.score
    quote = (assessment.evidence_quote or "").strip()

    if quote:
        span = locate_verbatim_span(source_text, quote)
        if span is not None:
            ref = EvidenceRef(
                signal_score_id=score_id,
                observation_id=observation.id,
                workspace_id=observation.workspace_id,
                dimension=dim,
                quote_text=source_text[span[0] : span[1]],
                char_start=span[0],
                char_end=span[1],
                verified_substring=True,
            )
            return score, ref, False
        # Quote was hallucinated/ungrounded — drop quote and null out guessed score.
        return None, None, True

    if score is not None and require_quote_for_score and score >= 40:
        # High/moderate score without supporting quote violates grounding rule.
        return None, None, True

    return score, None, False


def ground_and_build_score(
    observation: CanonicalObservation,
    payload: RawLLMScoringPayload,
    *,
    model_name: str,
    prompt_version: str = PROMPT_VERSION,
    analysis_run_id: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> ScoringResult:
    """Validate evidence quotes verbatim against source text and build DB records."""
    source_text = build_source_text(observation.title, observation.body)
    score_record = SignalScoreRecord(
        observation_id=observation.id,
        analysis_run_id=analysis_run_id,
        workspace_id=observation.workspace_id,
        model_name=model_name,
        prompt_version=prompt_version,
        primary_category=payload.primary_category,
        evidence_quality=payload.evidence_quality,
        confidence=payload.confidence,
        is_counterevidence=payload.is_counterevidence,
        mentioned_alternatives=payload.mentioned_alternatives,
        rationale=payload.rationale,
        uncertainty_notes=payload.uncertainty_notes,
    )

    refs: list[EvidenceRef] = []
    ungrounded = 0

    dim_specs = [
        (EvidenceDimension.RELEVANCE, payload.relevance, "relevance_score"),
        (EvidenceDimension.PAIN_SEVERITY, payload.pain_severity, "pain_severity_score"),
        (EvidenceDimension.URGENCY, payload.urgency, "urgency_score"),
        (EvidenceDimension.PURCHASE_INTENT, payload.purchase_intent, "purchase_intent_score"),
    ]
    for dim, assessment, attr_name in dim_specs:
        final_score, ref, dropped = _ground_dimension(
            dim,
            assessment,
            source_text,
            score_id=score_record.id,
            observation=observation,
            require_quote_for_score=True,
        )
        setattr(score_record, attr_name, final_score)
        if ref is not None:
            refs.append(ref)
        if dropped:
            ungrounded += 1

    # Ground optional counterevidence quote
    if payload.counterevidence_quote:
        span = locate_verbatim_span(source_text, payload.counterevidence_quote)
        if span is not None:
            refs.append(
                EvidenceRef(
                    signal_score_id=score_record.id,
                    observation_id=observation.id,
                    workspace_id=observation.workspace_id,
                    dimension=EvidenceDimension.COUNTEREVIDENCE,
                    quote_text=source_text[span[0] : span[1]],
                    char_start=span[0],
                    char_end=span[1],
                    verified_substring=True,
                )
            )
        else:
            ungrounded += 1

    # Link verified alternative product mentions back to their exact source spans
    for alt in payload.mentioned_alternatives:
        span = locate_verbatim_span(source_text, alt)
        if span is not None:
            refs.append(
                EvidenceRef(
                    signal_score_id=score_record.id,
                    observation_id=observation.id,
                    workspace_id=observation.workspace_id,
                    dimension=EvidenceDimension.ALTERNATIVE,
                    quote_text=source_text[span[0] : span[1]],
                    char_start=span[0],
                    char_end=span[1],
                    verified_substring=True,
                )
            )

    score_record.ungrounded_count = ungrounded
    if ungrounded > 0 and score_record.evidence_quality == EvidenceQuality.HIGH:
        score_record.evidence_quality = EvidenceQuality.MEDIUM
    if ungrounded > 0:
        note = f"Dropped {ungrounded} ungrounded claim(s)/score(s)."
        score_record.uncertainty_notes = (
            f"{score_record.uncertainty_notes} {note}".strip()
            if score_record.uncertainty_notes
            else note
        )

    return ScoringResult(
        score=score_record,
        evidence_refs=refs,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


class GroqScorerV2:
    """Thin Groq REST client returning grounded v2 ScoringResult objects."""

    def __init__(
        self,
        api_key: str,
        *,
        model_name: str = DEFAULT_MODEL_V2,
        prompt_version: str = PROMPT_VERSION,
        api_url: str | None = None,
        max_tokens: int = 900,
        timeout: float = 25.0,
        post_fn: Any | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise TerminalScoringError("LLM API key (GROQ_API_KEY / LLM_API_KEY) is missing or empty.")
        self.api_key = api_key.strip()
        self.model_name = model_name
        self.prompt_version = prompt_version
        self.api_url = resolve_chat_completions_url(api_url)
        self.max_tokens = max(128, min(1500, max_tokens))
        self.timeout = timeout
        self._post = post_fn or requests.post

    def score_observation(
        self,
        observation: CanonicalObservation,
        *,
        analysis_run_id: str | None = None,
        target_segment: str = DEFAULT_TARGET_SEGMENT,
        target_question: str = DEFAULT_TARGET_QUESTION,
    ) -> ScoringResult:
        messages = build_messages(
            observation,
            target_segment=target_segment,
            target_question=target_question,
        )
        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        try:
            response = self._post(
                self.api_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            raise RetryableScoringError(f"LLM network error: {type(exc).__name__}") from exc
        except requests.exceptions.RequestException as exc:
            raise RetryableScoringError(f"LLM request error: {type(exc).__name__}") from exc

        status = int(getattr(response, "status_code", 0))
        if status in _RETRYABLE_STATUS_CODES:
            retry_after = _parse_retry_after_seconds(getattr(response, "headers", None))
            suffix = f" (retry_after={retry_after}s)" if retry_after is not None else ""
            raise RetryableScoringError(
                f"LLM transient HTTP {status}{suffix}",
                retry_after_seconds=retry_after,
            )
        if 400 <= status < 500:
            raise TerminalScoringError(f"LLM non-retryable HTTP {status}")
        if status >= 500 or status == 0:
            raise RetryableScoringError(f"LLM unexpected HTTP {status}")

        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except Exception as exc:
            raise RetryableScoringError("Invalid response envelope from LLM provider.") from exc

        usage = body.get("usage") if isinstance(body, dict) else None
        prompt_tokens = int(usage.get("prompt_tokens", 0)) if isinstance(usage, dict) else 0
        completion_tokens = int(usage.get("completion_tokens", 0)) if isinstance(usage, dict) else 0

        parsed = parse_llm_json(content)
        return ground_and_build_score(
            observation,
            parsed,
            model_name=self.model_name,
            prompt_version=self.prompt_version,
            analysis_run_id=analysis_run_id,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
