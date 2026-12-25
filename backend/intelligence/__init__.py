"""SignalRadar 2.0 intelligence package (Phase 2: versioned scoring & evidence)."""

from backend.intelligence.schema import (
    AnalysisRunRecord,
    AnalysisRunStatus,
    BudgetExceededError,
    DimensionAssessment,
    EvidenceDimension,
    EvidenceQuality,
    EvidenceRef,
    RawLLMScoringPayload,
    RetryableScoringError,
    SignalCategoryV2,
    SignalScoreRecord,
    TerminalScoringError,
    build_source_text,
    locate_verbatim_span,
)
from backend.intelligence.scorer_v2 import (
    DEFAULT_MODEL_V2,
    DEFAULT_TARGET_QUESTION,
    DEFAULT_TARGET_SEGMENT,
    PROMPT_VERSION,
    GroqScorerV2,
    ground_and_build_score,
)
from backend.intelligence.score_store import (
    InMemoryScoreStore,
    ScoreStore,
    SupabaseScoreStore,
)
from backend.intelligence.pipeline import run_classification_batch

__all__ = [
    "AnalysisRunRecord",
    "AnalysisRunStatus",
    "BudgetExceededError",
    "DEFAULT_MODEL_V2",
    "DEFAULT_TARGET_QUESTION",
    "DEFAULT_TARGET_SEGMENT",
    "DimensionAssessment",
    "EvidenceDimension",
    "EvidenceQuality",
    "EvidenceRef",
    "GroqScorerV2",
    "InMemoryScoreStore",
    "PROMPT_VERSION",
    "RawLLMScoringPayload",
    "RetryableScoringError",
    "ScoreStore",
    "SignalCategoryV2",
    "SignalScoreRecord",
    "SupabaseScoreStore",
    "TerminalScoringError",
    "build_source_text",
    "ground_and_build_score",
    "locate_verbatim_span",
    "run_classification_batch",
]
