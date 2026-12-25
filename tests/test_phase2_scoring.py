"""Offline unit tests for SignalRadar 2.0 Phase 2 scoring, grounding, and budgets."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import requests

from backend.intelligence.evaluator import evaluate_results
from backend.intelligence.pipeline import run_classification_batch
from backend.intelligence.schema import (
    AnalysisRunStatus,
    EvidenceDimension,
    EvidenceQuality,
    RawLLMScoringPayload,
    RetryableScoringError,
    SignalCategoryV2,
    TerminalScoringError,
)
from backend.intelligence.score_store import InMemoryScoreStore, SupabaseScoreStore
from backend.intelligence.scorer_v2 import (
    GroqScorerV2,
    ground_and_build_score,
    parse_llm_json,
)
from backend.sources.observation_store import InMemoryObservationStore
from backend.sources.schema import (
    CanonicalObservation,
    ClassificationStatus,
    SourceType,
)

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "backend" / "fixtures"


def _make_obs(ext_id: str, title: str, body: str, source_type: SourceType = SourceType.SYNTHETIC):
    return CanonicalObservation(
        workspace_id="ws-eval",
        project_id="proj-eval",
        source_type=source_type,
        external_id=ext_id,
        title=title,
        body=body,
    )


def _mock_response(status_code: int, content: str, prompt_tokens: int = 120, completion_tokens: int = 80):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {
        "choices": [{"message": {"content": content}}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        },
    }
    return resp


class TestPhase2Scoring(unittest.TestCase):
    def test_grounding_keeps_verbatim_spans_and_links_alternatives(self):
        obs = _make_obs(
            "g-1",
            "Design agency feedback bottlenecks",
            "Approvals slip past Friday deadlines because clients reply to outdated PDFs in email. We tried Asana but clients refused to log in.",
            SourceType.INTERVIEW,
        )
        raw = RawLLMScoringPayload.model_validate(
            {
                "primary_category": "competitor_gap",
                "relevance": {
                    "score": 88,
                    "evidence_quote": "Design agency feedback bottlenecks",
                    "rationale": "Exact match for small design teams.",
                },
                "pain_severity": {
                    "score": 76,
                    "evidence_quote": "Approvals slip past Friday deadlines",
                    "rationale": "Missed deadlines due to outdated feedback.",
                },
                "urgency": {
                    "score": None,
                    "evidence_quote": None,
                    "rationale": "No explicit purchase deadline stated.",
                },
                "purchase_intent": {
                    "score": None,
                    "evidence_quote": None,
                    "rationale": "No budget or tool search mentioned.",
                },
                "evidence_quality": "high",
                "confidence": 85,  # normalizes 0-100 -> 0.85
                "is_counterevidence": False,
                "mentioned_alternatives": ["Asana", "asana", "NonexistentTool"],
                "rationale": "Clear pain and Asana adoption gap; buying intent unknown.",
                "uncertainty_notes": "Unknown budget or timeline.",
            }
        )

        res = ground_and_build_score(obs, raw, model_name="test-model", prompt_version="v2.0.0")
        self.assertEqual(res.score.confidence, 0.85)
        self.assertEqual(res.score.relevance_score, 88)
        self.assertEqual(res.score.pain_severity_score, 76)
        self.assertIsNone(res.score.urgency_score)
        self.assertIsNone(res.score.purchase_intent_score)
        self.assertEqual(res.score.mentioned_alternatives, ["Asana", "NonexistentTool"])
        self.assertEqual(res.score.ungrounded_count, 0)
        self.assertEqual(res.score.evidence_quality, EvidenceQuality.HIGH)

        dims = [r.dimension for r in res.evidence_refs]
        self.assertIn(EvidenceDimension.RELEVANCE, dims)
        self.assertIn(EvidenceDimension.PAIN_SEVERITY, dims)
        self.assertIn(EvidenceDimension.ALTERNATIVE, dims)
        for ref in res.evidence_refs:
            self.assertTrue(ref.verified_substring)
            self.assertIsNotNone(ref.char_start)
            self.assertIsNotNone(ref.char_end)

    def test_hallucinated_quote_is_dropped_and_score_is_nulled(self):
        obs = _make_obs(
            "g-2",
            "Workflow note",
            "We sometimes lose track of review feedback in email.",
        )
        raw = RawLLMScoringPayload.model_validate(
            {
                "primary_category": "buying_intent",
                "relevance": {
                    "score": 80,
                    "evidence_quote": "review feedback in email",
                    "rationale": "Relevant topic.",
                },
                "pain_severity": {
                    "score": 90,
                    "evidence_quote": "we lose $50,000 every quarter",  # hallucinated!
                    "rationale": "Claimed cost not in text.",
                },
                "urgency": {
                    "score": 70,
                    "evidence_quote": None,  # >=40 with no quote!
                    "rationale": "Guessed urgency.",
                },
                "purchase_intent": {
                    "score": 85,
                    "evidence_quote": "ready to buy today with corporate card",  # hallucinated!
                    "rationale": "Fabricated intent.",
                },
                "evidence_quality": "high",
                "confidence": 0.9,
                "rationale": "Testing grounding enforcement.",
            }
        )

        res = ground_and_build_score(obs, raw, model_name="test-model")
        self.assertEqual(res.score.relevance_score, 80)
        self.assertIsNone(res.score.pain_severity_score)
        self.assertIsNone(res.score.urgency_score)
        self.assertIsNone(res.score.purchase_intent_score)
        self.assertEqual(res.score.ungrounded_count, 3)
        self.assertEqual(res.score.evidence_quality, EvidenceQuality.MEDIUM)
        self.assertIn("Dropped 3 ungrounded", res.score.uncertainty_notes or "")

    def test_parse_llm_json_rejects_garbage_as_retryable(self):
        with self.assertRaises(RetryableScoringError):
            parse_llm_json("not json at all")

        with self.assertRaises(RetryableScoringError):
            parse_llm_json('{"primary_category": "buying_intent"}')

    def test_groq_scorer_classifies_http_and_network_errors(self):
        obs = _make_obs("e-1", "Title", "Body text with approval issue.")

        s_429 = GroqScorerV2("k", post_fn=lambda *a, **kw: _mock_response(429, ""))
        with self.assertRaises(RetryableScoringError):
            s_429.score_observation(obs)

        s_503 = GroqScorerV2("k", post_fn=lambda *a, **kw: _mock_response(503, ""))
        with self.assertRaises(RetryableScoringError):
            s_503.score_observation(obs)

        def _timeout(*a, **kw):
            raise requests.exceptions.Timeout("timed out")

        s_timeout = GroqScorerV2("k", post_fn=_timeout)
        with self.assertRaises(RetryableScoringError):
            s_timeout.score_observation(obs)

        s_400 = GroqScorerV2("k", post_fn=lambda *a, **kw: _mock_response(400, ""))
        with self.assertRaises(TerminalScoringError):
            s_400.score_observation(obs)

    def test_pipeline_retry_recovery_and_terminal_never_saves_fake_zero(self):
        obs_store = InMemoryObservationStore()
        score_store = InMemoryScoreStore()
        obs_retry = _make_obs("r-1", "Approval tool search", "Looking for a client approval tool with budget.")
        obs_term = _make_obs("t-1", "Bad payload", "Some text triggering 400 error.")
        obs_store.ingest_observations([obs_retry, obs_term])

        t0 = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        valid_payload = json.dumps(
            {
                "primary_category": "buying_intent",
                "relevance": {"score": 90, "evidence_quote": "client approval tool", "rationale": "Fit"},
                "pain_severity": {"score": None, "evidence_quote": None, "rationale": "Not stated"},
                "urgency": {"score": None, "evidence_quote": None, "rationale": "Not stated"},
                "purchase_intent": {"score": 82, "evidence_quote": "with budget", "rationale": "Budget stated"},
                "evidence_quality": "high",
                "confidence": 0.88,
                "rationale": "Clear solution search with budget.",
            }
        )

        # Pass 1: r-1 hits transient 429, t-1 hits permanent 400
        def _post_pass1(*args, **kwargs):
            content = kwargs["json"]["messages"][1]["content"]
            if "Approval tool search" in content:
                return _mock_response(429, "")
            return _mock_response(400, "")

        scorer1 = GroqScorerV2("mock-key", post_fn=_post_pass1)
        run1 = run_classification_batch(
            obs_store,
            score_store,
            lambda obs, rid: scorer1.score_observation(obs, analysis_run_id=rid),
            workspace_id="ws-eval",
            project_id="proj-eval",
            now=t0,
        )
        self.assertEqual(run1.status, AnalysisRunStatus.FAILED)
        self.assertEqual(run1.scored_count, 0)
        self.assertEqual(run1.failed_retryable_count, 1)
        self.assertEqual(run1.failed_terminal_count, 1)
        self.assertEqual(score_store.list_scores_for_observation(obs_retry.id), [])
        self.assertEqual(score_store.list_scores_for_observation(obs_term.id), [])
        self.assertEqual(obs_store.get_by_id(obs_retry.id).classification_status, ClassificationStatus.FAILED_RETRYABLE)
        self.assertEqual(obs_store.get_by_id(obs_term.id).classification_status, ClassificationStatus.FAILED_TERMINAL)

        # Pass 2 (after 30s backoff): r-1 succeeds, t-1 stays terminal
        scorer2 = GroqScorerV2("mock-key", post_fn=lambda *a, **kw: _mock_response(200, valid_payload))
        run2 = run_classification_batch(
            obs_store,
            score_store,
            lambda obs, rid: scorer2.score_observation(obs, analysis_run_id=rid),
            workspace_id="ws-eval",
            project_id="proj-eval",
            now=t0 + timedelta(seconds=31),
        )
        self.assertEqual(run2.status, AnalysisRunStatus.COMPLETED)
        self.assertEqual(run2.claimed_count, 1)
        self.assertEqual(run2.scored_count, 1)
        self.assertEqual(run2.prompt_tokens, 120)
        self.assertEqual(run2.completion_tokens, 80)
        self.assertEqual(obs_store.get_by_id(obs_retry.id).classification_status, ClassificationStatus.SCORED)
        saved_scores = score_store.list_scores_for_observation(obs_retry.id)
        self.assertEqual(len(saved_scores), 1)
        self.assertEqual(saved_scores[0].purchase_intent_score, 82)
        self.assertIsNone(saved_scores[0].urgency_score)

    def test_token_budget_stops_cleanly_leaving_rest_queued(self):
        obs_store = InMemoryObservationStore()
        score_store = InMemoryScoreStore()
        obs_list = [_make_obs(f"b-{i}", f"Post {i}", "Client approval pain point text.") for i in range(3)]
        obs_store.ingest_observations(obs_list)

        payload = json.dumps(
            {
                "primary_category": "pain_point",
                "relevance": {"score": 75, "evidence_quote": "Client approval", "rationale": "Fit"},
                "pain_severity": {"score": 60, "evidence_quote": "pain point", "rationale": "Pain"},
                "urgency": {"score": None, "evidence_quote": None, "rationale": "None"},
                "purchase_intent": {"score": None, "evidence_quote": None, "rationale": "None"},
                "evidence_quality": "medium",
                "confidence": 0.7,
                "rationale": "Pain only.",
            }
        )
        scorer = GroqScorerV2("mock-key", post_fn=lambda *a, **kw: _mock_response(200, payload, 100, 50))
        run = run_classification_batch(
            obs_store,
            score_store,
            lambda obs, rid: scorer.score_observation(obs, analysis_run_id=rid),
            workspace_id="ws-eval",
            max_total_tokens=150,  # stops right after first observation consumes 150 tokens
        )
        self.assertEqual(run.status, AnalysisRunStatus.BUDGET_STOPPED)
        self.assertEqual(run.scored_count, 1)
        self.assertEqual(len(obs_store.list_claimable_for_classification(workspace_id="ws-eval")), 2)

    def test_versioned_scores_do_not_overwrite_prior_version(self):
        score_store = InMemoryScoreStore()
        obs = _make_obs("v-1", "Budget note", "We have budget for a client approval tool.")
        p1 = RawLLMScoringPayload.model_validate(
            {
                "primary_category": "buying_intent",
                "relevance": {"score": 80, "evidence_quote": "client approval tool"},
                "pain_severity": {"score": None},
                "urgency": {"score": None},
                "purchase_intent": {"score": 75, "evidence_quote": "have budget"},
                "evidence_quality": "medium",
                "confidence": 0.75,
                "rationale": "v2.0.0 assessment",
            }
        )
        r1 = ground_and_build_score(obs, p1, model_name="m1", prompt_version="v2.0.0")
        r1_dup = ground_and_build_score(obs, p1, model_name="m1", prompt_version="v2.0.0")
        r2 = ground_and_build_score(obs, p1, model_name="m1", prompt_version="v2.1.0")

        _, created1 = score_store.save_score_with_evidence(r1.score, r1.evidence_refs)
        _, created_dup = score_store.save_score_with_evidence(r1_dup.score, r1_dup.evidence_refs)
        _, created2 = score_store.save_score_with_evidence(r2.score, r2.evidence_refs)

        self.assertTrue(created1)
        self.assertFalse(created_dup)
        self.assertTrue(created2)
        versions = [s.prompt_version for s in score_store.list_scores_for_observation(obs.id)]
        self.assertEqual(versions, ["v2.0.0", "v2.1.0"])

    def test_supabase_score_store_handles_duplicate_23505(self):
        mock_client = MagicMock()
        obs = _make_obs("s-1", "Title", "Body with budget for approval tool.")
        p = RawLLMScoringPayload.model_validate(
            {
                "primary_category": "buying_intent",
                "relevance": {"score": 80, "evidence_quote": "approval tool"},
                "pain_severity": {"score": None},
                "urgency": {"score": None},
                "purchase_intent": {"score": 70, "evidence_quote": "with budget"},
                "evidence_quality": "medium",
                "confidence": 0.8,
                "rationale": "Test",
            }
        )
        res = ground_and_build_score(obs, p, model_name="m1", prompt_version="v2.0.0")
        mock_client.table.return_value.insert.return_value.execute.side_effect = Exception(
            "23505: duplicate key value violates unique constraint"
        )
        sel = mock_client.table.return_value.select.return_value
        sel.eq.return_value = sel
        sel.limit.return_value.execute.return_value = MagicMock(data=[res.score.to_db_row()])

        store = SupabaseScoreStore(client=mock_client)
        stored, created = store.save_score_with_evidence(res.score, res.evidence_refs)
        self.assertFalse(created)
        self.assertEqual(stored.id, res.score.id)

    def test_evaluator_metrics_on_eval_fixture(self):
        annotations = json.loads((FIXTURES_DIR / "eval_observations.json").read_text(encoding="utf-8"))
        # Build grounded scoring results matching each annotation
        results = []
        for ann in annotations:
            obs = _make_obs(ann["external_id"], ann["title"], ann["body"], SourceType(ann["source_type"]))
            is_bi = ann["expected_buying_intent"]
            is_ce = ann["expected_counterevidence"]
            nulls = set(ann["expected_null_dimensions"])
            raw = RawLLMScoringPayload.model_validate(
                {
                    "primary_category": (
                        "buying_intent"
                        if is_bi
                        else ("counterexample" if is_ce else "pain_point")
                    ),
                    "relevance": {"score": 80 if "pain_severity" not in nulls or is_bi or is_ce else 15, "evidence_quote": ann["title"]},
                    "pain_severity": {"score": None if "pain_severity" in nulls else 70, "evidence_quote": None if "pain_severity" in nulls else ann["body"][:40]},
                    "urgency": {"score": None if "urgency" in nulls else 75, "evidence_quote": None if "urgency" in nulls else ann["body"][:40]},
                    "purchase_intent": {"score": 85 if is_bi else None, "evidence_quote": ann["body"][:40] if is_bi else None},
                    "evidence_quality": "high",
                    "confidence": 0.9,
                    "is_counterevidence": is_ce,
                    "counterevidence_quote": ann["body"][:40] if is_ce else None,
                    "rationale": "Fixture eval check.",
                }
            )
            results.append(ground_and_build_score(obs, raw, model_name="eval-model"))

        summary = evaluate_results(annotations, results)
        self.assertEqual(summary.total, 8)
        self.assertEqual(summary.buying_intent.f1, 1.0)
        self.assertEqual(summary.counterevidence.f1, 1.0)
        self.assertEqual(summary.null_discipline_rate, 1.0)
        self.assertEqual(summary.quote_grounding_rate, 1.0)
        self.assertEqual(summary.ungrounded_claims, 0)

    def test_custom_openai_compatible_url_and_retry_after_header(self):
        captured_urls = []
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {"Retry-After": "12"}

        def _fake_post(url, **kwargs):
            captured_urls.append(url)
            return resp_429

        scorer = GroqScorerV2(
            "alt-key",
            model_name="openrouter/free-model",
            api_url="https://openrouter.ai/api/v1",
            post_fn=_fake_post,
        )
        obs = _make_obs("pa-1", "Title", "Body text.")
        with self.assertRaises(RetryableScoringError) as ctx:
            scorer.score_observation(obs)

        self.assertEqual(captured_urls, ["https://openrouter.ai/api/v1/chat/completions"])
        self.assertEqual(ctx.exception.retry_after_seconds, 12)
        self.assertIn("retry_after=12s", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
