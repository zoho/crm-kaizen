"""Source-independent primitives for duplicate-detection analysis."""

from .candidate_matching import (
    CandidatePair,
    ComparisonStatus,
    FieldComparison,
    SimilarityEvidence,
    generate_candidates,
)
from .classification import (
    DEFAULT_CLASSIFICATION_THRESHOLDS,
    Classification,
    ClassificationError,
    ClassificationResult,
    ClassificationThresholds,
    classify_candidate_pair,
)
from .config import ConfigError, DedupeConfig, load_config
from .inputs import Dataset, InputValidationError, Record, load_csv
from .grouping import (
    DuplicateGroup,
    GroupingError,
    GroupingResult,
    ReviewLink,
    group_classified_pairs,
)
from .reporting import (
    REPORT_SCHEMA_VERSION,
    ReportingError,
    build_report,
    export_csv_report,
    report_to_json,
)
from .resource_limits import ResourceLimitError
from .scoring import CandidateScore, RoleScore, ScoringError, score_candidate_pair

__all__ = [
    "CandidatePair",
    "CandidateScore",
    "Classification",
    "ClassificationError",
    "ClassificationResult",
    "ClassificationThresholds",
    "ConfigError",
    "ComparisonStatus",
    "Dataset",
    "DEFAULT_CLASSIFICATION_THRESHOLDS",
    "DedupeConfig",
    "DuplicateGroup",
    "FieldComparison",
    "GroupingError",
    "GroupingResult",
    "InputValidationError",
    "Record",
    "REPORT_SCHEMA_VERSION",
    "ReportingError",
    "ResourceLimitError",
    "RoleScore",
    "ReviewLink",
    "ScoringError",
    "SimilarityEvidence",
    "generate_candidates",
    "classify_candidate_pair",
    "build_report",
    "export_csv_report",
    "group_classified_pairs",
    "load_config",
    "load_csv",
    "report_to_json",
    "score_candidate_pair",
]
