"""Offline unit tests for SignalRadar 2.0 Phase 3 clustering & API router."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.intelligence_router as intel_router
from backend.intelligence.cluster_store import (
    InMemoryClusterStore,
    merge_clusters,
    split_cluster,
)
from backend.intelligence.clustering import (
    NON_EXTRAPOLATION_NOTE,
    ScoredObservationBundle,
    build_alternatives_summary,
    build_clusters,
)
from backend.intelligence.schema import (
    EvidenceDimension,
    EvidenceQuality,
    EvidenceRef,
    SignalCategoryV2,
    SignalScoreRecord,
)
from backend.sources.schema import CanonicalObservation, SourceType


def _bundle(
    ext_id: str,
    title: str,
    body: str,
    *,
    source_type: SourceType = SourceType.SYNTHETIC,
    topic: str | None = "client_approvals",
    segment_hint: str = "small_design_team",
    is_duplicate: bool = False,
    is_counterevidence: bool = False,
    rel: int | None = 90,
    pain: int | None = 80,
    urg: int | None = None,
    pi: int | None = None,
    alternatives: list[str] | None = None,
    published_at: datetime | None = None,
    quote: str | None = None,
) -> ScoredObservationBundle:
    now = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
    obs = CanonicalObservation(
        workspace_id="ws-3",
        project_id="proj-3",
        source_type=source_type,
        external_id=ext_id,
        title=title,
        body=body,
        is_duplicate_content=is_duplicate,
        published_at=published_at or (now - timedelta(days=2)),
        raw_metadata={
            **({"topic": topic} if topic else {}),
            "segment_hint": segment_hint,
        },
    )
    score = SignalScoreRecord(
        observation_id=obs.id,
        workspace_id="ws-3",
        model_name="qwen/qwen3.8-27b",
        prompt_version="v2.0.0",
        primary_category=SignalCategoryV2.COUNTEREXAMPLE if is_counterevidence else SignalCategoryV2.PAIN_POINT,
        relevance_score=rel,
        pain_severity_score=pain,
        urgency_score=urg,
        purchase_intent_score=pi,
        evidence_quality=EvidenceQuality.HIGH,
        confidence=0.9,
        is_counterevidence=is_counterevidence,
        mentioned_alternatives=alternatives or [],
        rationale="Test score rationale.",
    )
    refs = []
    if quote:
        refs.append(
            EvidenceRef(
                signal_score_id=score.id,
                observation_id=obs.id,
                workspace_id="ws-3",
                dimension=EvidenceDimension.COUNTEREVIDENCE if is_counterevidence else EvidenceDimension.PAIN_SEVERITY,
                quote_text=quote,
                char_start=0,
                char_end=len(quote),
                verified_substring=True,
            )
        )
    return ScoredObservationBundle(observation=obs, score=score, evidence_refs=refs)


class TestPhase3Clustering(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        self.b1 = _bundle(
            "o-1",
            "Client approval delays",
            "Lose 4 hours weekly chasing sign-off; need Figma tool.",
            source_type=SourceType.SYNTHETIC,
            urg=70,
            pi=90,
            alternatives=["Figma"],
            quote="Lose 4 hours weekly chasing sign-off",
        )
        self.b2 = _bundle(
            "o-2",
            "Outdated PDF approvals",
            "Tried Asana but clients refused login.",
            source_type=SourceType.INTERVIEW,
            urg=None,
            pi=None,
            alternatives=["Asana"],
            quote="Tried Asana but clients refused login.",
        )
        self.b3 = _bundle(
            "o-3",
            "Email works fine",
            "We would not pay for another review portal.",
            source_type=SourceType.SURVEY,
            is_counterevidence=True,
            pain=10,
            urg=None,
            pi=0,
            alternatives=["email"],
            quote="We would not pay for another review portal.",
        )
        self.b_dup = _bundle(
            "o-4",
            "Client approval delays!",
            "Lose 4 hours weekly chasing sign-off; need Figma tool!",
            source_type=SourceType.SYNTHETIC,
            is_duplicate=True,
            urg=70,
            pi=90,
            alternatives=["Figma"],
        )
        self.b_noise = _bundle(
            "o-noise",
            "Keyboard shortcuts?",
            "Swapping general design tips.",
            topic="general_discussion",
            rel=10,
            pain=None,
        )

    def test_build_clusters_excludes_duplicates_and_surfaces_unknowns(self):
        results = build_clusters(
            [self.b1, self.b2, self.b3, self.b_dup, self.b_noise],
            workspace_id="ws-3",
            project_id="proj-3",
            now=self.now,
        )
        # Noise skipped -> 1 cluster containing b1, b2, b3, b_dup
        self.assertEqual(len(results), 1)
        cluster, members = results[0]
        self.assertEqual(len(members), 4)
        self.assertEqual(cluster.independent_count, 3)  # b_dup excluded!
        self.assertEqual(cluster.duplicate_count, 1)
        self.assertEqual(cluster.counterevidence_count, 1)
        self.assertEqual(cluster.evidence_strength, "strong")
        self.assertEqual(cluster.freshness_status, "fresh")
        self.assertEqual(
            cluster.source_breakdown,
            {"interview": 1, "survey": 1, "synthetic": 1},
        )
        # Non-null averages over supporting independent items (b1, b2)
        self.assertEqual(cluster.avg_urgency, 70)
        self.assertEqual(cluster.avg_purchase_intent, 90)
        self.assertIn("Figma", cluster.mentioned_alternatives)
        self.assertIn("Asana", cluster.mentioned_alternatives)
        self.assertIn(NON_EXTRAPOLATION_NOTE, cluster.evidence_disclosure)
        self.assertTrue(any("Counterevidence present" in a for a in cluster.open_assumptions))
        self.assertTrue(any("near-duplicate copy" in a for a in cluster.open_assumptions))

    def test_stale_detection(self):
        old = _bundle(
            "old-1",
            "Legacy bottleneck",
            "Client review thread got messy.",
            published_at=self.now - timedelta(days=30),
        )
        cluster, _ = build_clusters([old], workspace_id="ws-3", project_id="proj-3", now=self.now)[0]
        self.assertEqual(cluster.freshness_status, "stale")
        self.assertEqual(cluster.evidence_strength, "weak")

    def test_manual_split_and_merge_record_history(self):
        store = InMemoryClusterStore()
        bundles = [self.b1, self.b2, self.b3]
        bundles_by_id = {b.observation.id: b for b in bundles}
        cluster, members = build_clusters(bundles, workspace_id="ws-3", project_id="proj-3", now=self.now)[0]
        saved = store.upsert_cluster_with_members(cluster, members)

        orig_after, new_cluster = split_cluster(
            store,
            saved.id,
            [self.b3.observation.id],
            "Email works fine counterexamples",
            bundles_by_id,
            now=self.now,
        )
        self.assertEqual(orig_after.independent_count, 2)
        self.assertEqual(new_cluster.independent_count, 1)
        self.assertEqual(orig_after.history[-1]["event"], "manual_split")
        self.assertEqual(new_cluster.history[-1]["event"], "manual_split")

        merged = merge_clusters(store, new_cluster.id, orig_after.id, bundles_by_id, now=self.now)
        self.assertEqual(merged.independent_count, 3)
        self.assertEqual(merged.history[-1]["event"], "manual_merge")
        self.assertIsNone(store.get_cluster(new_cluster.id))

    def test_alternatives_summary_labels_user_claims(self):
        cluster, _ = build_clusters([self.b1, self.b2, self.b3], workspace_id="ws-3", project_id="proj-3", now=self.now)[0]
        alts = build_alternatives_summary([cluster], [self.b1, self.b2, self.b3, self.b_dup])
        by_name = {a["name"]: a for a in alts}
        self.assertEqual(by_name["Figma"]["mention_count"], 1)  # b_dup excluded!
        self.assertEqual(by_name["Asana"]["claim_label"], "user_reported_claim")
        self.assertTrue(len(by_name["Asana"]["evidence_quotes"]) >= 1)

    def test_intelligence_router_endpoints_end_to_end(self):
        import backend.auth_deps as auth_deps

        store = InMemoryClusterStore()
        bundles = [self.b1, self.b2, self.b3, self.b_dup]
        obs_list = [b.observation for b in bundles]
        scores_by_obs = {b.observation.id: b.score for b in bundles}
        refs_by_score = {b.score.id: b.evidence_refs for b in bundles}

        app = FastAPI()
        app.include_router(intel_router.router)

        orig_store = intel_router._cluster_store_override
        orig_loader = intel_router._bundle_loader_override
        orig_ver = auth_deps._token_verifier_override
        orig_mem = auth_deps._membership_checker_override
        intel_router._cluster_store_override = store
        intel_router._bundle_loader_override = lambda ws, proj: (obs_list, scores_by_obs, refs_by_score)
        auth_deps._token_verifier_override = lambda tok: "user-3" if tok == "valid-tok" else None
        auth_deps._membership_checker_override = lambda uid, ws: uid == "user-3" and ws == "ws-3"
        try:
            client = TestClient(app, headers={"Authorization": "Bearer valid-tok"})
            # Rebuild
            r_reb = client.post(
                "/api/intelligence/clusters/rebuild",
                json={"workspace_id": "ws-3", "project_id": "proj-3"},
            )
            self.assertEqual(r_reb.status_code, 200)
            self.assertEqual(r_reb.json()["clusters_rebuilt"], 1)
            cid = r_reb.json()["cluster_ids"][0]

            # Opportunities
            r_opp = client.get("/api/intelligence/opportunities?workspace_id=ws-3&project_id=proj-3")
            self.assertEqual(r_opp.status_code, 200)
            card = r_opp.json()["items"][0]
            self.assertEqual(card["independent_count"], 3)
            self.assertEqual(card["duplicate_count"], 1)
            self.assertEqual(len(card["counterexamples"]), 1)

            # Save toggle + saved_only filter
            r_save = client.post(f"/api/intelligence/clusters/{cid}/save", json={"is_saved": True})
            self.assertEqual(r_save.status_code, 200)
            self.assertTrue(r_save.json()["is_saved"])
            r_saved = client.get("/api/intelligence/opportunities?workspace_id=ws-3&project_id=proj-3&saved_only=true")
            self.assertEqual(r_saved.json()["count"], 1)

            # Signals duplicate filter
            r_sig_no_dup = client.get("/api/intelligence/signals?workspace_id=ws-3&project_id=proj-3&include_duplicates=false")
            self.assertEqual(r_sig_no_dup.json()["count"], 3)

            # Alternatives
            r_alt = client.get("/api/intelligence/alternatives?workspace_id=ws-3&project_id=proj-3")
            self.assertEqual(r_alt.status_code, 200)
            self.assertGreaterEqual(r_alt.json()["count"], 3)
        finally:
            intel_router._cluster_store_override = orig_store
            intel_router._bundle_loader_override = orig_loader
            auth_deps._token_verifier_override = orig_ver
            auth_deps._membership_checker_override = orig_mem


if __name__ == "__main__":
    unittest.main()
