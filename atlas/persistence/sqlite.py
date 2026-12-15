"""Reference SQLite StateStore backend with explicit startup policy."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import stat
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from atlas.persistence.base import (
    AttemptRepository,
    BlobRepository,
    CheckpointRepository,
    ContentRepository,
    ControlRequestRepository,
    DeterministicResultRepository,
    DurableEventRepository,
    EvidenceRepository,
    ExtractionRepository,
    EventRepository,
    FindingRepository,
    IntakeRepository,
    JobRepository,
    PhaseRepository,
    PhaseRunRepository,
    PublicationRepository,
    WebhookRepository,
    StateStore,
    StoreCapabilities,
    StructuralRepository,
    TransitionRepository,
    ResourceBudgetRepository,
    ReviewRepository,
    WorkspaceRepository,
    WorkItemRepository,
    IdempotencyRepository,
    RetryScheduleRepository,
    RecoveryDecisionRepository,
    ClaimRepository,
    CommandRepository,
    RetentionRepository,
)
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode, classify_persistence_error
from atlas.persistence.migrations import DEFAULT_MIGRATION_RUNNER
from atlas.persistence.sqlite_repositories import (
    SQLiteEventRepository,
    SQLiteJobRepository,
    SQLitePhaseRepository,
    SQLiteTransaction,
)
from atlas.persistence.repositories.attempts import SQLiteAttemptRepository, SQLitePhaseRunRepository
from atlas.persistence.repositories.content import SQLiteContentRepository
from atlas.persistence.repositories.blobs import SQLiteBlobRepository
from atlas.persistence.repositories.derivations import SQLiteDerivationRepository
from atlas.persistence.repositories.extractions import SQLiteExtractionRepository
from atlas.persistence.repositories.structures import SQLiteStructuralRepository
from atlas.persistence.repositories.reuses import SQLiteStructuralReuseRepository
from atlas.persistence.repositories.events import SQLiteDurableEventRepository
from atlas.persistence.repositories.intake import SQLiteIntakeRepository
from atlas.persistence.repositories.progress import SQLiteProgressRepository
from atlas.persistence.repositories.controls import SQLiteControlRequestRepository
from atlas.persistence.repositories.checkpoints import SQLiteCheckpointRepository
from atlas.persistence.repositories.transitions import SQLiteTransitionRepository
from atlas.persistence.repositories.workspaces import SQLiteWorkspaceRepository
from atlas.persistence.repositories.work_results import SQLiteWorkResultRepository
from atlas.persistence.repositories.work_items import SQLiteWorkItemRepository
from atlas.persistence.repositories.deterministic_reuse import SQLiteDeterministicResultRepository
from atlas.persistence.repositories.resource_budgets import SQLiteResourceBudgetRepository
from atlas.persistence.repositories.findings import SQLiteFindingRepository
from atlas.persistence.repositories.evidence import SQLiteEvidenceRepository
from atlas.persistence.repositories.review import SQLiteReviewRepository
from atlas.persistence.repositories.publications import SQLitePublicationRepository
from atlas.persistence.repositories.webhooks import SQLiteWebhookRepository
from atlas.persistence.repositories.recovery import SQLiteIdempotencyRepository, SQLiteRetryScheduleRepository
from atlas.persistence.repositories.recovery_decisions import SQLiteRecoveryDecisionRepository
from atlas.persistence.repositories.claims import SQLiteClaimRepository
from atlas.persistence.repositories.commands import SQLiteCommandRepository
from atlas.persistence.repositories.retention import SQLiteRetentionRepository


DEFAULT_BUSY_TIMEOUT_MS = 2_000
DEFAULT_BEGIN_MODE = "IMMEDIATE"


@dataclass
class SQLiteMetrics:
    transactions_started: int = 0
    commits: int = 0
    rollbacks: int = 0
    rollback_failures: int = 0
    contention_errors: int = 0
    schema_errors: int = 0
    constraint_errors: int = 0
    total_lock_wait_seconds: float = 0.0
    max_lock_wait_seconds: float = 0.0


@dataclass(frozen=True)
class SQLiteHealth:
    """Bounded startup/runtime report suitable for diagnostics."""

    connected: bool
    database_path: str
    capabilities: StoreCapabilities
    metrics: SQLiteMetrics
    writable: bool

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["capabilities"] = asdict(self.capabilities)
        result["metrics"] = asdict(self.metrics)
        return result


class SQLiteStateStore(StateStore):
    """Single-owner SQLite backend implementing the StateStore contract.

    One connection is owned by one store instance. Writes use ``BEGIN
    IMMEDIATE`` and a store-level async lock, so lock acquisition order is
    deterministic: caller enters the store lock, SQLite acquires the write
    reservation, repositories issue parameterized statements, and the
    transaction context commits or rolls back. There is no implicit retry
    loop; SQLite's finite busy timeout is the bounded contention policy.
    """

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        journal_mode: str = "WAL",
        synchronous: str = "NORMAL",
        begin_mode: str = DEFAULT_BEGIN_MODE,
    ) -> None:
        if isinstance(busy_timeout_ms, bool) or not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be a non-negative integer")
        if journal_mode.upper() not in {"WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF"}:
            raise ValueError("unsupported SQLite journal mode")
        if synchronous.upper() not in {"OFF", "NORMAL", "FULL", "EXTRA"}:
            raise ValueError("unsupported SQLite synchronous level")
        if begin_mode.upper() not in {"DEFERRED", "IMMEDIATE", "EXCLUSIVE"}:
            raise ValueError("unsupported SQLite transaction mode")
        self._requested_journal_mode = journal_mode.upper()
        self._requested_synchronous = synchronous.upper()
        self._begin_mode = begin_mode.upper()
        self._busy_timeout_ms = busy_timeout_ms
        self._db_path = self._canonical_db_path(db_path)
        self._connection: sqlite3.Connection | None = None
        self._connected = False
        self._write_lock = asyncio.Lock()
        self._active_transaction: SQLiteTransaction | None = None
        self._metrics = SQLiteMetrics()
        self._capabilities = StoreCapabilities(
            backend="sqlite",
            schema_version="unknown",
            supports_transactions=True,
            supports_savepoints=False,
            isolation="serializable",
            foreign_keys=True,
            journal_mode="unknown",
            synchronous="unknown",
            busy_timeout_ms=busy_timeout_ms,
            schema_fingerprint="unknown",
        )
        self._jobs: SQLiteJobRepository | None = None
        self._phases: SQLitePhaseRepository | None = None
        self._events: SQLiteEventRepository | None = None
        self._durable_events: SQLiteDurableEventRepository | None = None
        self._phase_runs: SQLitePhaseRunRepository | None = None
        self._attempts: SQLiteAttemptRepository | None = None
        self._work_results: SQLiteWorkResultRepository | None = None
        self._work_items: SQLiteWorkItemRepository | None = None
        self._intake: SQLiteIntakeRepository | None = None
        self._content: SQLiteContentRepository | None = None
        self._blobs: SQLiteBlobRepository | None = None
        self._transitions: SQLiteTransitionRepository | None = None
        self._progress: SQLiteProgressRepository | None = None
        self._controls: SQLiteControlRequestRepository | None = None
        self._checkpoints: SQLiteCheckpointRepository | None = None
        self._workspaces: SQLiteWorkspaceRepository | None = None
        self._derivations: SQLiteDerivationRepository | None = None
        self._structures: SQLiteStructuralRepository | None = None
        self._extractions: SQLiteExtractionRepository | None = None
        self._reuses: SQLiteStructuralReuseRepository | None = None
        self._deterministic_results: SQLiteDeterministicResultRepository | None = None
        self._resource_budgets: SQLiteResourceBudgetRepository | None = None
        self._findings: SQLiteFindingRepository | None = None
        self._evidence: SQLiteEvidenceRepository | None = None
        self._reviews: SQLiteReviewRepository | None = None
        self._publications: SQLitePublicationRepository | None = None
        self._webhooks: SQLiteWebhookRepository | None = None
        self._idempotency: SQLiteIdempotencyRepository | None = None
        self._retry_schedules: SQLiteRetryScheduleRepository | None = None
        self._recovery_decisions: SQLiteRecoveryDecisionRepository | None = None
        self._claims: SQLiteClaimRepository | None = None
        self._commands: SQLiteCommandRepository | None = None
        self._retention: SQLiteRetentionRepository | None = None

    @staticmethod
    def _canonical_db_path(db_path: str | Path) -> str:
        if str(db_path) == ":memory:":
            return ":memory:"
        value = Path(db_path).expanduser().resolve(strict=False)
        if value.exists() and value.is_dir():
            raise ValueError("SQLite database path must be a file, not a directory")
        if not value.parent.exists():
            raise ValueError("SQLite database parent directory must already exist")
        return str(value)

    @property
    def capabilities(self) -> StoreCapabilities:
        return self._capabilities

    @property
    def jobs(self) -> JobRepository:
        if self._jobs is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.jobs", reason="StateStore is not connected")
        return self._jobs

    @property
    def phases(self) -> PhaseRepository:
        if self._phases is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.phases", reason="StateStore is not connected")
        return self._phases

    @property
    def events(self) -> EventRepository:
        if self._events is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.events", reason="StateStore is not connected")
        return self._events

    @property
    def durable_events(self) -> DurableEventRepository:
        if self._durable_events is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.durable_events", reason="StateStore is not connected")
        return self._durable_events

    @property
    def phase_runs(self) -> PhaseRunRepository:
        if self._phase_runs is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.phase_runs", reason="StateStore is not connected")
        return self._phase_runs

    @property
    def attempts(self) -> AttemptRepository:
        if self._attempts is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.attempts", reason="StateStore is not connected")
        return self._attempts

    @property
    def work_results(self):
        if self._work_results is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.work_results", reason="StateStore is not connected")
        return self._work_results

    @property
    def work_items(self) -> WorkItemRepository:
        if self._work_items is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.work_items", reason="StateStore is not connected")
        return self._work_items

    @property
    def intake(self) -> IntakeRepository:
        if self._intake is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.intake", reason="StateStore is not connected")
        return self._intake

    @property
    def content(self) -> ContentRepository:
        if self._content is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.content", reason="StateStore is not connected")
        return self._content

    @property
    def blobs(self) -> BlobRepository:
        if self._blobs is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.blobs", reason="StateStore is not connected")
        return self._blobs

    @property
    def transitions(self) -> TransitionRepository:
        if self._transitions is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.transitions", reason="StateStore is not connected")
        return self._transitions

    @property
    def progress(self):
        if self._progress is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.progress", reason="StateStore is not connected")
        return self._progress

    @property
    def controls(self) -> ControlRequestRepository:
        if self._controls is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.controls", reason="StateStore is not connected")
        return self._controls

    @property
    def checkpoints(self) -> CheckpointRepository:
        if self._checkpoints is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.checkpoints", reason="StateStore is not connected")
        return self._checkpoints

    @property
    def workspaces(self) -> WorkspaceRepository:
        if self._workspaces is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.workspaces", reason="StateStore is not connected")
        return self._workspaces

    @property
    def derivations(self):
        if self._derivations is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.derivations", reason="StateStore is not connected")
        return self._derivations

    @property
    def structures(self) -> StructuralRepository:
        if self._structures is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.structures", reason="StateStore is not connected")
        return self._structures

    @property
    def extractions(self) -> ExtractionRepository:
        if self._extractions is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.extractions", reason="StateStore is not connected")
        return self._extractions

    @property
    def reuses(self):
        if self._reuses is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.reuses", reason="StateStore is not connected")
        return self._reuses

    @property
    def deterministic_results(self) -> DeterministicResultRepository:
        if self._deterministic_results is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.deterministic_results", reason="StateStore is not connected")
        return self._deterministic_results

    @property
    def resource_budgets(self) -> ResourceBudgetRepository:
        if self._resource_budgets is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.resource_budgets", reason="StateStore is not connected")
        return self._resource_budgets

    @property
    def findings(self) -> FindingRepository:
        if self._findings is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.findings", reason="StateStore is not connected")
        return self._findings

    @property
    def evidence(self) -> EvidenceRepository:
        if self._evidence is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.evidence", reason="StateStore is not connected")
        return self._evidence

    @property
    def reviews(self) -> ReviewRepository:
        if self._reviews is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.reviews", reason="StateStore is not connected")
        return self._reviews

    @property
    def publications(self) -> PublicationRepository:
        if self._publications is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.publications", reason="StateStore is not connected")
        return self._publications

    @property
    def webhooks(self) -> WebhookRepository:
        if self._webhooks is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.webhooks", reason="StateStore is not connected")
        return self._webhooks

    @property
    def idempotency(self) -> IdempotencyRepository:
        if self._idempotency is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.idempotency", reason="StateStore is not connected")
        return self._idempotency

    @property
    def retry_schedules(self) -> RetryScheduleRepository:
        if self._retry_schedules is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.retry_schedules", reason="StateStore is not connected")
        return self._retry_schedules

    @property
    def recovery_decisions(self) -> RecoveryDecisionRepository:
        if self._recovery_decisions is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.recovery_decisions", reason="StateStore is not connected")
        return self._recovery_decisions

    @property
    def claims(self) -> ClaimRepository:
        if self._claims is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.claims", reason="StateStore is not connected")
        return self._claims

    @property
    def commands(self) -> CommandRepository:
        if self._commands is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.commands", reason="StateStore is not connected")
        return self._commands

    @property
    def retention(self) -> RetentionRepository:
        if self._retention is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.retention", reason="StateStore is not connected")
        return self._retention

    async def connect(self) -> None:
        if self._connected:
            return
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                self._db_path,
                timeout=self._busy_timeout_ms / 1000,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            foreign_keys = int(connection.execute("PRAGMA foreign_keys").fetchone()[0])
            if foreign_keys != 0:
                # Reset before enabling to ensure this is an explicit startup
                # action rather than a connection default.
                connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("PRAGMA foreign_keys = ON")
            if int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) != 1:
                raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.startup", retryable=False, reason="foreign-key enforcement could not be enabled")

            actual_journal = str(connection.execute(f"PRAGMA journal_mode = {self._requested_journal_mode}").fetchone()[0]).upper()
            if self._db_path != ":memory:" and self._requested_journal_mode == "WAL" and actual_journal != "WAL":
                raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.startup", retryable=False, reason="requested WAL journal mode was not accepted")
            connection.execute(f"PRAGMA synchronous = {self._requested_synchronous}")
            actual_synchronous_value = connection.execute("PRAGMA synchronous").fetchone()[0]
            actual_synchronous = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}.get(int(actual_synchronous_value), "UNKNOWN")
            if actual_synchronous == "UNKNOWN":
                raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.startup", retryable=False, reason="SQLite returned an unknown synchronous level")
            migration_report = DEFAULT_MIGRATION_RUNNER.apply(connection)
            self._verify_schema(connection)
            self._harden_file_permissions()
        except BaseException as exc:
            if connection is not None:
                connection.close()
            if isinstance(exc, PersistenceError):
                raise
            classified = self._classify(exc, operation="sqlite.connect")
            self._record_failure(classified, wait_seconds=0.0)
            raise classified from exc

        self._connection = connection
        self._capabilities = StoreCapabilities(
            backend="sqlite",
            schema_version=str(migration_report.schema_version),
            supports_transactions=True,
            supports_savepoints=False,
            isolation="serializable",
            foreign_keys=True,
            journal_mode=actual_journal,
            synchronous=actual_synchronous,
            busy_timeout_ms=self._busy_timeout_ms,
            schema_fingerprint=migration_report.schema_fingerprint,
        )
        self._jobs = SQLiteJobRepository(self)
        self._phases = SQLitePhaseRepository(self)
        self._events = SQLiteEventRepository(self)
        self._durable_events = SQLiteDurableEventRepository(self)
        self._phase_runs = SQLitePhaseRunRepository(self)
        self._attempts = SQLiteAttemptRepository(self)
        self._work_results = SQLiteWorkResultRepository(self)
        self._work_items = SQLiteWorkItemRepository(self)
        self._intake = SQLiteIntakeRepository(self)
        self._content = SQLiteContentRepository(self)
        self._blobs = SQLiteBlobRepository(self)
        self._transitions = SQLiteTransitionRepository(self)
        self._progress = SQLiteProgressRepository(self)
        self._controls = SQLiteControlRequestRepository(self)
        self._checkpoints = SQLiteCheckpointRepository(self)
        self._workspaces = SQLiteWorkspaceRepository(self)
        self._derivations = SQLiteDerivationRepository(self)
        self._structures = SQLiteStructuralRepository(self)
        self._extractions = SQLiteExtractionRepository(self)
        self._reuses = SQLiteStructuralReuseRepository(self)
        self._deterministic_results = SQLiteDeterministicResultRepository(self)
        self._resource_budgets = SQLiteResourceBudgetRepository(self)
        self._findings = SQLiteFindingRepository(self)
        self._evidence = SQLiteEvidenceRepository(self)
        self._reviews = SQLiteReviewRepository(self)
        self._publications = SQLitePublicationRepository(self)
        self._webhooks = SQLiteWebhookRepository(self)
        self._idempotency = SQLiteIdempotencyRepository(self)
        self._retry_schedules = SQLiteRetryScheduleRepository(self)
        self._recovery_decisions = SQLiteRecoveryDecisionRepository(self)
        self._claims = SQLiteClaimRepository(self)
        self._commands = SQLiteCommandRepository(self)
        self._retention = SQLiteRetentionRepository(self)
        self._connected = True

    async def close(self) -> None:
        if self._active_transaction is not None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.close", retryable=False, reason="cannot close while a transaction is active")
        connection = self._connection
        self._connection = None
        self._connected = False
        self._jobs = None
        self._phases = None
        self._events = None
        self._durable_events = None
        self._phase_runs = None
        self._attempts = None
        self._work_results = None
        self._work_items = None
        self._intake = None
        self._content = None
        self._blobs = None
        self._transitions = None
        self._progress = None
        self._controls = None
        self._checkpoints = None
        self._workspaces = None
        self._derivations = None
        self._structures = None
        self._extractions = None
        self._reuses = None
        self._deterministic_results = None
        self._resource_budgets = None
        self._findings = None
        self._evidence = None
        self._reviews = None
        self._publications = None
        self._webhooks = None
        self._idempotency = None
        self._retry_schedules = None
        self._recovery_decisions = None
        self._claims = None
        self._commands = None
        self._retention = None
        if connection is not None:
            try:
                connection.close()
            except BaseException as exc:
                classified = self._classify(exc, operation="sqlite.close")
                self._record_failure(classified, wait_seconds=0.0)
                raise classified from exc

    def transaction(self) -> SQLiteTransaction:
        if not self._connected or self._connection is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.transaction", reason="StateStore is not connected")
        return SQLiteTransaction(self, self._connection, begin_mode=self._begin_mode)

    async def health(self) -> SQLiteHealth:
        writable = False
        if self._db_path == ":memory:":
            writable = self._connected
        else:
            path = Path(self._db_path)
            writable = path.exists() and os.access(path, os.W_OK) and os.access(path.parent, os.W_OK)
        return SQLiteHealth(
            connected=self._connected,
            database_path=self._db_path,
            capabilities=self._capabilities,
            metrics=SQLiteMetrics(**asdict(self._metrics)),
            writable=writable,
        )

    async def diagnostic_snapshot(self) -> dict[str, Any]:
        """Return bounded read-only integrity facts for health diagnostics.

        This deliberately performs the bounded SQLite ``integrity_check(1)``
        probe and records only whether a foreign-key violation exists.  It
        never serializes rows, SQL text, database paths, or error messages.
        """

        connection = self._read_connection()
        integrity_rows = connection.execute("PRAGMA integrity_check(1)").fetchall()
        foreign_key_row = connection.execute("PRAGMA foreign_key_check").fetchone()
        integrity_ok = len(integrity_rows) == 1 and str(integrity_rows[0][0]).lower() == "ok"
        return {
            "integrity_ok": integrity_ok,
            "foreign_key_violation_present": foreign_key_row is not None,
            "schema_version": self._capabilities.schema_version,
            "schema_fingerprint": self._capabilities.schema_fingerprint,
        }

    def _read_connection(self) -> sqlite3.Connection:
        if not self._connected or self._connection is None:
            raise PersistenceError(PersistenceErrorCode.CONNECTION, operation="sqlite.read", reason="StateStore is not connected")
        return self._connection

    def _verify_schema(self, connection: sqlite3.Connection) -> None:
        required = {
            "schema_migrations",
            "atlas_jobs",
            "atlas_phases",
            "atlas_events",
            "atlas_phase_runs",
            "atlas_attempts",
            "atlas_attempt_outcomes",
            "atlas_work_result_evidence",
            "atlas_work_item_plans",
            "atlas_work_items",
            "atlas_work_item_dependencies",
            "atlas_transition_events",
            "atlas_source_roots",
            "atlas_intake_generations",
            "atlas_artifact_occurrences",
            "atlas_content_identities",
            "atlas_occurrence_content_links",
            "atlas_durable_events",
            "atlas_event_outbox",
            "atlas_event_delivery_attempts",
            "atlas_event_retention_actions",
            "atlas_progress_current",
            "atlas_control_requests",
            "atlas_checkpoints",
            "atlas_checkpoint_supersessions",
            "atlas_checkpoint_decisions",
            "atlas_workspaces",
            "atlas_derivation_records",
            "atlas_blob_records",
            "atlas_blob_references",
            "atlas_blob_leases",
            "atlas_blob_quota_policies",
            "atlas_blob_quota_reservations",
            "atlas_blob_integrity_events",
            "atlas_structural_reports",
            "atlas_structural_members",
            "atlas_extraction_records",
            "atlas_extraction_outputs",
            "atlas_structural_reuse_records",
            "atlas_deterministic_result_index",
            "atlas_deterministic_reuse_decisions",
            "atlas_resource_budget_policies",
            "atlas_resource_budget_state",
            "atlas_resource_budget_reservations",
            "atlas_analysis_findings",
            "atlas_analysis_finding_relationships",
            "atlas_evidence_records",
            "atlas_evidence_citations",
            "atlas_promotion_decisions",
            "atlas_promotion_decision_heads",
            "atlas_publication_requests",
            "atlas_publication_attempts",
            "atlas_publication_attempt_events",
            "atlas_destination_publications",
            "atlas_webhook_subscriptions",
            "atlas_webhook_deliveries",
            "atlas_webhook_delivery_attempts",
            "atlas_idempotency_records",
            "atlas_retry_schedules",
            "atlas_recovery_decisions",
            "atlas_claims",
            "atlas_claim_heartbeats",
            "atlas_commands",
            "atlas_retention_policies",
            "atlas_retention_objects",
            "atlas_retention_holds",
            "atlas_retention_plans",
            "atlas_retention_plan_items",
            "atlas_retention_cleanup_attempts",
            "atlas_retention_tombstones",
        }
        rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        actual = {str(row[0]) for row in rows}
        if not required.issubset(actual):
            raise PersistenceError(PersistenceErrorCode.SCHEMA_MISMATCH, operation="sqlite.startup", retryable=False, reason="baseline schema is incomplete")

    def _harden_file_permissions(self) -> None:
        if self._db_path == ":memory:":
            return
        path = Path(self._db_path)
        try:
            path.touch(exist_ok=True)
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        except OSError as exc:
            classified = self._classify(exc, operation="sqlite.permissions")
            raise classified from exc

    def _clock(self) -> float:
        return time.monotonic()

    def _classify(self, exc: BaseException, *, operation: str) -> PersistenceError:
        return classify_persistence_error(exc, operation=operation)

    def _record_wait(self, wait_seconds: float) -> None:
        self._metrics.total_lock_wait_seconds += max(0.0, wait_seconds)
        self._metrics.max_lock_wait_seconds = max(self._metrics.max_lock_wait_seconds, max(0.0, wait_seconds))

    def _record_failure(self, error: PersistenceError, *, wait_seconds: float) -> None:
        self._record_wait(wait_seconds)
        if error.code is PersistenceErrorCode.CONTENTION:
            self._metrics.contention_errors += 1
        elif error.code is PersistenceErrorCode.SCHEMA_MISMATCH:
            self._metrics.schema_errors += 1
        elif error.code is PersistenceErrorCode.CONSTRAINT:
            self._metrics.constraint_errors += 1


__all__ = ["SQLiteHealth", "SQLiteMetrics", "SQLiteStateStore"]
