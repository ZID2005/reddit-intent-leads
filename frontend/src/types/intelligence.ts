export interface EvidenceRefItem {
  id: string;
  signal_score_id: string;
  observation_id: string;
  dimension: 'relevance' | 'pain_severity' | 'urgency' | 'purchase_intent' | 'counterevidence' | 'alternative';
  quote_text: string;
  char_start: number | null;
  char_end: number | null;
  verified_substring: boolean;
}

export interface SignalScoreItem {
  id: string;
  model_name: string;
  prompt_version: string;
  primary_category: string;
  relevance_score: number | null;
  pain_severity_score: number | null;
  urgency_score: number | null;
  purchase_intent_score: number | null;
  evidence_quality: 'low' | 'medium' | 'high';
  confidence: number;
  is_counterevidence: boolean;
  mentioned_alternatives: string[];
  rationale: string;
  uncertainty_notes: string | null;
  ungrounded_count: number;
}

export interface SignalItem {
  id: string;
  external_id: string;
  source_type: string;
  source_url_or_ref: string | null;
  title: string | null;
  body: string;
  published_at: string | null;
  retrieved_at: string;
  classification_status: string;
  attempt_count: number;
  last_error: string | null;
  is_duplicate_content: boolean;
  duplicate_of_id: string | null;
  topic: string | null;
  segment_hint: string | null;
  score: SignalScoreItem | null;
  evidence_refs: EvidenceRefItem[];
}

export interface OpportunityEvidenceItem {
  observation_id: string;
  external_id: string;
  source_type: string;
  title: string | null;
  published_at: string | null;
  is_duplicate_content: boolean;
  is_counterevidence: boolean;
  quotes: { dimension: string; quote_text: string }[];
}

export interface OpportunityCard {
  id: string;
  cluster_key: string;
  issue_statement: string;
  affected_segment: string | null;
  independent_count: number;
  duplicate_count: number;
  counterevidence_count: number;
  source_breakdown: Record<string, number>;
  mentioned_alternatives: string[];
  avg_relevance: number | null;
  avg_pain_severity: number | null;
  avg_urgency: number | null;
  avg_purchase_intent: number | null;
  evidence_strength: 'weak' | 'moderate' | 'strong';
  evidence_disclosure: string;
  open_assumptions: string[];
  freshness_status: 'fresh' | 'stale';
  is_saved: boolean;
  rank_score: number;
  sample_evidence: OpportunityEvidenceItem[];
  counterexamples: OpportunityEvidenceItem[];
  history: { event: string; at: string; independent_count: number; note?: string }[];
}

export interface AlternativeItem {
  name: string;
  mention_count: number;
  sources: string[];
  cluster_ids: string[];
  claim_label: string;
  verified_feature_note: string;
  evidence_quotes: {
    observation_id: string;
    external_id: string;
    source_type: string;
    dimension: string;
    quote_text: string;
    is_counterevidence: boolean;
  }[];
}
