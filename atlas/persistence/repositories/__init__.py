"""Canonical persistence repositories beyond the v0.1 compatibility facade."""

from .attempts import SQLiteAttemptRepository, SQLitePhaseRunRepository
from .content import SQLiteContentRepository
from .derivations import SQLiteDerivationRepository
from .extractions import SQLiteExtractionRepository
from .structures import SQLiteStructuralRepository
from .reuses import SQLiteStructuralReuseRepository
from .events import SQLiteDurableEventRepository
from .intake import SQLiteIntakeRepository
from .transitions import SQLiteTransitionRepository
from .workspaces import SQLiteWorkspaceRepository
from .work_results import SQLiteWorkResultRepository
from .work_items import SQLiteWorkItemRepository, WorkItemRecord
from .deterministic_reuse import SQLiteDeterministicResultRepository
from .resource_budgets import SQLiteResourceBudgetRepository
from .findings import SQLiteFindingRepository
from .evidence import SQLiteEvidenceRepository
from .review import SQLiteReviewRepository
from .publications import SQLitePublicationRepository
from .recovery import SQLiteIdempotencyRepository, SQLiteRetryScheduleRepository
from .recovery_decisions import SQLiteRecoveryDecisionRepository
from .claims import SQLiteClaimRepository
from .commands import SQLiteCommandRepository
from .retention import SQLiteRetentionRepository

__all__ = [
    "SQLiteAttemptRepository",
    "SQLiteContentRepository",
    "SQLiteDerivationRepository",
    "SQLiteExtractionRepository",
    "SQLiteStructuralRepository",
    "SQLiteStructuralReuseRepository",
    "SQLiteDurableEventRepository",
    "SQLiteIntakeRepository",
    "SQLitePhaseRunRepository",
    "SQLiteTransitionRepository",
    "SQLiteWorkspaceRepository",
    "SQLiteWorkResultRepository",
    "SQLiteWorkItemRepository",
    "WorkItemRecord",
    "SQLiteDeterministicResultRepository",
    "SQLiteResourceBudgetRepository",
    "SQLiteFindingRepository",
    "SQLiteEvidenceRepository",
    "SQLiteReviewRepository",
    "SQLitePublicationRepository",
    "SQLiteIdempotencyRepository",
    "SQLiteRetryScheduleRepository",
    "SQLiteRecoveryDecisionRepository",
    "SQLiteClaimRepository",
    "SQLiteCommandRepository",
    "SQLiteRetentionRepository",
]
