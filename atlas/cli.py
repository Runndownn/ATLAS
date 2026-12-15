"""ATLAS CLI — Adaptive Task Lifecycle Engine for Staged Artifact Processing.

Usage:
    atlas run <pipeline.yaml>          Run a pipeline
    atlas database inspect <state.sqlite3>
    atlas database backup <state.sqlite3> <backup.sqlite3>
    atlas database verify <backup.sqlite3>
    atlas database migrate <state.sqlite3> <backup.sqlite3>
    atlas database restore <backup.sqlite3> <restored.sqlite3>
    atlas content verify <state.sqlite3> <store_root> <sha256:id>
    atlas content reconcile <state.sqlite3> <store_root>
    atlas publication status <state.sqlite3> <request_id>
    atlas publication submit <state.sqlite3> <store_root> <destination_root> <staging_root> [options]
    atlas publication reconcile <state.sqlite3> <store_root> <destination_root> <staging_root> <request_id> [options]
    atlas publication forward-lineage <state.sqlite3> <sha256:id> [--limit <n>]
    atlas publication reverse-lineage <state.sqlite3> <publication_id>
    atlas jobs list                    List all jobs
    atlas job <id> status              Show job status
    atlas job <id> pause               Pause a running job
    atlas job <id> resume              Resume a paused job
    atlas job <id> cancel              Cancel a job
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from atlas.artifacts import ContentStoreError, ContentStoreReconciler, LocalContentStore
from atlas.config.legacy import LegacyMigrationResult, LegacyPipelineLoader
from atlas.config.loader import ConfigurationError, ConfigurationResolver, load_raw_document
from atlas.core.orchestrator import (
    PipelineConfig,
)
from atlas.core.runtime import AtlasRuntime
from atlas.models.commands import CommandTarget, CommandTargetScope
from atlas.persistence.backup import (
    backup_database,
    inspect_database,
    migrate_database,
    restore_database,
    scan_recovery_artifacts,
    verify_backup,
)
from atlas.persistence.errors import PersistenceError, PersistenceErrorCode
from atlas.persistence.sqlite import SQLiteStateStore
from atlas.models.publication import PublicationIntegrityError
from atlas.diagnostics import DiagnosticBundleBuilder, DiagnosticBundleError, verify_diagnostic_bundle
from atlas.review.adapters import LocalFilePublicationAdapter, PublicationAdapterError
from atlas.review.policy import ReviewPolicy
from atlas.review.publication import PublicationCoordinator, PublicationResult
from atlas.review.service import ReviewService
from atlas.safety.destination_access import DestinationAccessPolicy, DestinationAccessService
from atlas.service.commands import CommandExecutionPending, CommandService
from atlas.plugin_sdk.validation import fixture_contract_report, validate_descriptor_file, validate_module_file
from atlas.provenance import build_provenance_report
from atlas.status.health import HealthEvaluator
from atlas.status.service import StatusReadError, StatusService


def _load_pipeline(path: str) -> dict[str, Any]:
    """Load a pipeline YAML/JSON definition."""
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Pipeline file not found: {path}")
    return dict(load_raw_document(file_path))


def _build_pipeline_config(pipeline_def: dict[str, Any]) -> PipelineConfig:
    """Build the compatibility facade from one legacy mapping.

    Keeping this helper preserves the public/internal import surface while
    routing all legacy semantics through the same migration boundary used by
    the CLI.
    """

    result = LegacyPipelineLoader().normalize(pipeline_def, source_path="<mapping>", operation="python_api")
    return _legacy_compatibility_config(result)


def _legacy_compatibility_config(result: LegacyMigrationResult) -> PipelineConfig:
    """Keep legacy execution shape while using the validated typed adapter."""

    definition = result.definition
    abort_on_error = definition.failure_policy.value == "abort"
    metadata = dict(definition.metadata)
    metadata.update(
        {
            "abort_on_error": abort_on_error,
            "continue_on_phase_error": not abort_on_error,
            "legacy_compatibility": {
                "input_version": result.input_version,
                "target_schema_version": definition.schema_version,
                "target_digest_recorded": True,
                "sensitive_values_logged": False,
            },
        }
    )
    return PipelineConfig(
        pipeline_id=definition.pipeline_id or str(uuid.uuid4()),
        name=definition.name,
        phases=list(result.legacy_phases),
        source_path=definition.source_ref,
        metadata=metadata,
        phase_configs=definition.phase_configs,
    )


async def _run_pipeline(args: list[str]) -> int:
    """Execute the 'atlas run' command."""
    if not args:
        print("Usage: atlas run <pipeline.yaml>")
        return 1

    pipeline_path = args[0]
    db_path = args[1] if len(args) > 1 else "atlas_jobs.db"

    pipeline_def = _load_pipeline(pipeline_path)
    if pipeline_def.get("schema_version"):
        resolved = ConfigurationResolver(environment=dict(os.environ)).resolve(pipeline_path)
        config = PipelineConfig.from_definition(resolved.definition)
    else:
        migrated = LegacyPipelineLoader(environment=dict(os.environ)).normalize(
            pipeline_def,
            source_path=pipeline_path,
            operation="run",
        )
        config = _legacy_compatibility_config(migrated)

    # Use AtlasRuntime to ensure all phase handlers are wired
    runtime = AtlasRuntime(db_path=db_path)
    await runtime.connect()
    orchestrator = runtime.orchestrator

    try:
        payload_digest = runtime.command_service.digest_payload(
            {
                "pipeline_id": config.pipeline_id,
                "name": config.name,
                "phases": [getattr(phase, "value", phase) for phase in config.phases],
                "metadata": config.metadata,
                "source_ref": config.source_path,
            }
        )
        try:
            command = await runtime.command_service.submit_pipeline(
                payload_digest=payload_digest,
                actor="cli.run",
                reason="foreground pipeline submission",
                idempotency_key=f"submit:{config.pipeline_id}",
                executor=lambda: orchestrator.start_pipeline(config),
            )
        except CommandExecutionPending as exc:
            print(f"Submission command {exc.command_id} remains pending for reconciliation", file=sys.stderr)
            return 2
        if command.result_ref is None:
            print(f"Submission command {command.command_id} has no job reference", file=sys.stderr)
            return 2
        job_id = command.result_ref
        print(f"Started pipeline '{config.name}' with job_id={job_id}")

        status_service = StatusService(runtime.job_store.state_store)
        while True:
            status = await status_service.get_job(job_id)
            if status is None:
                print("Job not found")
                return 1
            if status.status in ("completed", "error", "cancelled"):
                print(f"Pipeline {status.status}: job_id={job_id}")
                return 0 if status.status == "completed" else 1
            await asyncio.sleep(0.5)
    finally:
        await runtime.close()


async def _preflight_pipeline(args: list[str]) -> int:
    """Validate a legacy or v1 definition without creating a job/workspace."""

    if not args:
        print("Usage: atlas pipeline preflight <pipeline.yaml|pipeline.json>", file=sys.stderr)
        return 2
    try:
        raw = _load_pipeline(args[0])
        if raw.get("schema_version"):
            resolved = ConfigurationResolver(environment=dict(os.environ)).resolve(args[0])
            report = {
                "valid": True,
                "input_version": resolved.definition.schema_version,
                "legacy": False,
                "digest": resolved.digest,
                "source_path": resolved.source_path,
                "definition": resolved.canonical,
            }
        else:
            migrated = LegacyPipelineLoader(environment=dict(os.environ)).normalize(
                raw,
                source_path=args[0],
                operation="preflight",
            )
            report = migrated.report()
    except ConfigurationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(
        json.dumps(report, ensure_ascii=False, sort_keys=True)
    )
    return 0


def _migration_usage() -> str:
    return "Usage: atlas pipeline migrate <legacy.yaml|legacy.json> [--output <v1.json>] [--force]"


async def _migrate_pipeline(args: list[str]) -> int:
    """Dry-run legacy conversion, optionally writing a new canonical file."""

    if not args or args[0] in {"-h", "--help"}:
        print(_migration_usage())
        return 0 if args else 2
    input_path = args[0]
    output_path: str | None = None
    force = False
    index = 1
    while index < len(args):
        option = args[index]
        if option == "--force":
            force = True
            index += 1
            continue
        if option == "--output" and index + 1 < len(args):
            output_path = args[index + 1]
            index += 2
            continue
        print(f"Unknown or incomplete migration option: {option}\n{_migration_usage()}", file=sys.stderr)
        return 2

    loader = LegacyPipelineLoader(environment=dict(os.environ))
    try:
        result = loader.load_file(input_path, operation="migrate")
        written_to = None
        if output_path is not None:
            written_to = str(loader.write(result, output_path, force=force))
    except ConfigurationError as exc:
        report: dict[str, Any] = {
            "valid": False,
            "source_path": input_path,
            "error": {
                "code": exc.code,
                "message": str(exc),
                "unsupported_keys": list(getattr(exc, "unsupported_keys", ())),
            },
        }
        print(json.dumps(report, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2

    report = result.report()
    report["dry_run"] = output_path is None
    if written_to is not None:
        report["written_to"] = written_to
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _database_usage() -> str:
    return (
        "Usage: atlas database <inspect|backup|verify|migrate|restore> ...\n"
        "  inspect <state.sqlite3>\n"
        "  backup <state.sqlite3> <backup.sqlite3> [--source-root <dir>]\n"
        "  verify <backup.sqlite3> [--manifest <manifest.json>]\n"
        "  migrate <state.sqlite3> <backup.sqlite3> [--source-root <dir>] [--dry-run]\n"
        "  restore <backup.sqlite3> <restored.sqlite3> [--manifest <manifest.json>] [--source-root <dir>] [--dry-run]"
    )


def _content_usage() -> str:
    return (
        "Usage: atlas content <verify|reconcile> ...\n"
        "  verify <state.sqlite3> <store_root> <sha256:id> [--apply]\n"
        "  reconcile <state.sqlite3> <store_root> [--cursor <token>] [--limit <n>] [--apply] [--manifest <path>]"
    )


def _content_value_option(args: list[str], option: str) -> tuple[str | None, list[str], str | None]:
    """Extract one content option while rejecting duplicates and omissions."""

    remaining: list[str] = []
    value: str | None = None
    index = 0
    while index < len(args):
        item = args[index]
        if item == option:
            if value is not None or index + 1 >= len(args):
                return None, [], f"Unknown or incomplete content option: {option}"
            value = args[index + 1]
            index += 2
            continue
        remaining.append(item)
        index += 1
    return value, remaining, None


async def _content_command(args: list[str]) -> int:
    """Verify or reconcile managed bytes through the typed CAS boundary."""

    if not args or args[0] in {"-h", "--help"}:
        print(_content_usage())
        return 0 if args else 2
    action = args[0]
    raw = args[1:]
    if action not in {"verify", "reconcile"}:
        print(_content_usage(), file=sys.stderr)
        return 2
    apply_repairs = "--apply" in raw
    remaining = [item for item in raw if item != "--apply"]
    if raw.count("--apply") > 1:
        print("Duplicate content option: --apply", file=sys.stderr)
        return 2
    manifest_path: str | None = None
    cursor: str | None = None
    limit = 100
    if action == "reconcile":
        manifest_path, remaining, error = _content_value_option(remaining, "--manifest")
        if error:
            print(error, file=sys.stderr)
            return 2
        cursor, remaining, error = _content_value_option(remaining, "--cursor")
        if error:
            print(error, file=sys.stderr)
            return 2
        raw_limit, remaining, error = _content_value_option(remaining, "--limit")
        if error:
            print(error, file=sys.stderr)
            return 2
        if raw_limit is not None:
            try:
                limit = int(raw_limit)
            except ValueError:
                print("--limit must be an integer", file=sys.stderr)
                return 2
    elif any(item.startswith("--") for item in remaining):
        print(_content_usage(), file=sys.stderr)
        return 2

    expected = 3 if action == "verify" else 2
    if len(remaining) != expected:
        print(_content_usage(), file=sys.stderr)
        return 2
    database_path, store_root = remaining[0], remaining[1]
    if not Path(store_root).is_dir():
        print("content store root must be an existing directory", file=sys.stderr)
        return 2
    state = SQLiteStateStore(database_path)
    try:
        await state.connect()
        provider = LocalContentStore(store_root)
        reconciler = ContentStoreReconciler(state, provider)
        if action == "verify":
            report = await reconciler.verify(remaining[2], apply_repairs=apply_repairs)
        else:
            report = await reconciler.reconcile(
                cursor=cursor,
                limit=limit,
                apply_repairs=apply_repairs,
            )
        output = report.to_dict()
        if manifest_path is not None:
            written = reconciler.write_manifest(report, manifest_path)
            output["manifest_path"] = str(written)
    except (ContentStoreError, OSError, ValueError, PersistenceError) as exc:
        print(json.dumps({"valid": False, "error": f"{type(exc).__name__}: content operation failed"}, sort_keys=True), file=sys.stderr)
        return 2
    finally:
        await state.close()
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0


def _publication_usage() -> str:
    return (
        "Usage: atlas publication <submit|status|reconcile|forward-lineage|reverse-lineage> ...\n"
        "  status <state.sqlite3> <request_id>\n"
        "  submit <state.sqlite3> <store_root> <destination_root> <staging_root> "
        "--policy-file <policy.json> --job-id <id> --subject-kind <kind> --subject-ref <ref> "
        "--policy-scope <scope> --content-id <sha256:id> --target <relative-path> "
        "--evidence-id <id> [--evidence-id <id> ...] [--request-id <id>]\n"
        "  reconcile <state.sqlite3> <store_root> <destination_root> <staging_root> <request_id> "
        "--policy-file <policy.json>\n"
        "  forward-lineage <state.sqlite3> <sha256:id> [--limit <n>]\n"
        "  reverse-lineage <state.sqlite3> <publication_id>"
    )


def _publication_value_option(
    args: list[str],
    option: str,
) -> tuple[str | None, list[str], str | None]:
    """Extract a publication option and reject duplicates or missing values."""

    remaining: list[str] = []
    value: str | None = None
    index = 0
    while index < len(args):
        item = args[index]
        if item == option:
            if value is not None or index + 1 >= len(args) or args[index + 1].startswith("--"):
                return None, [], f"Unknown or incomplete publication option: {option}"
            value = args[index + 1]
            index += 2
            continue
        remaining.append(item)
        index += 1
    return value, remaining, None


def _publication_repeated_option(
    args: list[str],
    option: str,
) -> tuple[tuple[str, ...], list[str], str | None]:
    """Extract repeated publication identities without accepting empty values."""

    remaining: list[str] = []
    values: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == option:
            if index + 1 >= len(args) or args[index + 1].startswith("--"):
                return (), [], f"Unknown or incomplete publication option: {option}"
            values.append(args[index + 1])
            index += 2
            continue
        remaining.append(item)
        index += 1
    return tuple(values), remaining, None


def _load_review_policy(path: str) -> ReviewPolicy:
    """Load one explicit policy document and verify its optional digest."""

    raw = dict(load_raw_document(Path(path)))
    supplied_digest = raw.pop("policy_digest", None)
    allowed = {
        "policy_id",
        "policy_version",
        "local_policy_scopes",
        "human_scopes",
        "external_scopes",
        "publication_enabled",
        "schema_version",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError("policy file contains unsupported fields")
    policy = ReviewPolicy(**raw)
    if supplied_digest is not None and supplied_digest != policy.policy_digest:
        raise ValueError("policy file digest does not match its canonical contents")
    return policy


def _publication_result_payload(result: PublicationResult) -> dict[str, Any]:
    return {
        "request": result.request.to_dict(),
        "attempt": result.attempt.to_dict(),
        "publication": None if result.publication is None else result.publication.to_dict(),
        "status": result.status,
        "replayed": result.replayed,
        "reconciled": result.reconciled,
    }


async def _publication_command(args: list[str]) -> int:
    """Expose publication lifecycle and lineage only through canonical services."""

    if not args or args[0] in {"-h", "--help"}:
        print(_publication_usage())
        return 0 if args else 2
    action = args[0]
    raw = args[1:]
    state: SQLiteStateStore | None = None
    output: dict[str, Any] | list[dict[str, Any]] | None = None
    try:
        if action == "status":
            if len(raw) != 2:
                print(_publication_usage(), file=sys.stderr)
                return 2
            state = SQLiteStateStore(raw[0])
            await state.connect()
            request = await state.publications.get_request(raw[1])
            if request is None:
                raise PublicationIntegrityError("publication request does not exist")
            attempts = await state.publications.list_attempts(request.request_id)
            publication = await state.publications.get_publication_by_idempotency(request.idempotency_key)
            if not attempts:
                raise PublicationIntegrityError("publication request has no durable attempt")
            output = {
                "request": request.to_dict(),
                "attempt": attempts[-1].to_dict(),
                "publication": None if publication is None else publication.to_dict(),
            }
        elif action in {"forward-lineage", "reverse-lineage"}:
            if action == "forward-lineage":
                limit, positional, error = _publication_value_option(raw, "--limit")
                if error or len(positional) != 2:
                    print(error or _publication_usage(), file=sys.stderr)
                    return 2
                try:
                    parsed_limit = int(limit) if limit is not None else 100
                except ValueError:
                    print("--limit must be an integer", file=sys.stderr)
                    return 2
                state = SQLiteStateStore(positional[0])
                await state.connect()
                output = [
                    dict(item)
                    for item in await state.publications.forward_lineage(positional[1], limit=parsed_limit)
                ]
            else:
                if len(raw) != 2:
                    print(_publication_usage(), file=sys.stderr)
                    return 2
                state = SQLiteStateStore(raw[0])
                await state.connect()
                lineage = await state.publications.reverse_lineage(raw[1])
                if lineage is None:
                    raise PublicationIntegrityError("publication effect does not exist")
                output = lineage
        elif action in {"submit", "reconcile"}:
            if action == "submit":
                if len(raw) < 4:
                    print(_publication_usage(), file=sys.stderr)
                    return 2
                state_path, store_root, destination_root, staging_root = raw[:4]
                option_args = raw[4:]
            else:
                if len(raw) < 5:
                    print(_publication_usage(), file=sys.stderr)
                    return 2
                state_path, store_root, destination_root, staging_root, request_id = raw[:5]
                option_args = raw[5:]
            policy_file, option_args, error = _publication_value_option(option_args, "--policy-file")
            if error or policy_file is None:
                print(error or "--policy-file is required\n" + _publication_usage(), file=sys.stderr)
                return 2
            policy = _load_review_policy(policy_file)
            state = SQLiteStateStore(state_path)
            await state.connect()
            content_store = LocalContentStore(store_root)
            destination = DestinationAccessService(DestinationAccessPolicy(destination_root))
            adapter = LocalFilePublicationAdapter(destination, staging_root)
            review = ReviewService(state, policy=policy)
            coordinator = PublicationCoordinator(
                state,
                review=review,
                content_store=content_store,
                adapters={adapter.adapter_id: adapter},
                policy=policy,
            )
            if action == "submit":
                job_id, option_args, error = _publication_value_option(option_args, "--job-id")
                subject_kind, option_args, error = _publication_value_option(option_args, "--subject-kind") if not error else (None, [], error)
                subject_ref, option_args, error = _publication_value_option(option_args, "--subject-ref") if not error else (None, [], error)
                policy_scope, option_args, error = _publication_value_option(option_args, "--policy-scope") if not error else (None, [], error)
                content_id, option_args, error = _publication_value_option(option_args, "--content-id") if not error else (None, [], error)
                target, option_args, error = _publication_value_option(option_args, "--target") if not error else (None, [], error)
                request_id, option_args, error = _publication_value_option(option_args, "--request-id") if not error else (None, [], error)
                evidence_ids, option_args, evidence_error = _publication_repeated_option(option_args, "--evidence-id") if not error else ((), [], error)
                error = error or evidence_error
                if error or any(value is None for value in (job_id, subject_kind, subject_ref, policy_scope, content_id, target)) or not evidence_ids or option_args:
                    print(error or _publication_usage(), file=sys.stderr)
                    return 2
                result = await coordinator.submit(
                    job_id=job_id or "",
                    subject_kind=subject_kind or "",
                    subject_ref=subject_ref or "",
                    policy_scope=policy_scope or "",
                    evidence_ids=evidence_ids,
                    content_id=content_id or "",
                    adapter_id=adapter.adapter_id,
                    destination_id=adapter.destination_id,
                    target_relative_path=target or "",
                    request_id=request_id,
                )
            else:
                if option_args:
                    print(_publication_usage(), file=sys.stderr)
                    return 2
                result = await coordinator.reconcile(request_id)
            output = _publication_result_payload(result)
        else:
            print(_publication_usage(), file=sys.stderr)
            return 2
    except (ContentStoreError, OSError, PersistenceError, PublicationAdapterError, PublicationIntegrityError, ValueError) as exc:
        print(
            json.dumps(
                {"valid": False, "error": {"type": type(exc).__name__, "reason": "publication operation rejected"}},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if state is not None:
            await state.close()
    assert output is not None
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    return 0


def _database_option(args: list[str], option: str) -> tuple[str | None, list[str], str | None]:
    """Extract one optional value-bearing flag while rejecting duplicates."""

    remaining: list[str] = []
    value: str | None = None
    index = 0
    while index < len(args):
        item = args[index]
        if item == option:
            if value is not None or index + 1 >= len(args):
                return None, [], f"Unknown or incomplete database option: {option}"
            value = args[index + 1]
            index += 2
            continue
        remaining.append(item)
        index += 1
    return value, remaining, None


def _database_error(exc: PersistenceError) -> dict[str, Any]:
    if exc.code in {PersistenceErrorCode.BACKUP, PersistenceErrorCode.STORAGE_EXHAUSTED}:
        next_action = "preserve the source, check destination permissions/free space, then retry backup"
    elif exc.code is PersistenceErrorCode.VERIFICATION:
        next_action = "preserve the artifacts and run read-only inspect/verify; do not migrate or overwrite"
    elif exc.code is PersistenceErrorCode.SCHEMA_MISMATCH:
        next_action = "preserve the original and use the matching binary or restore a verified backup"
    else:
        next_action = "preserve the original and verified artifacts for operator review"
    return {
        "valid": False,
        "error": {
            "code": exc.code.value,
            "operation": exc.operation,
            "reason": exc.reason,
            "retryable": exc.retryable,
            "next_action": next_action,
        },
    }


async def _database_command(args: list[str]) -> int:
    """Inspect and operate on SQLite state only through verified workflows."""

    if not args or args[0] in {"-h", "--help"}:
        print(_database_usage())
        return 0 if args else 2
    action = args[0]
    raw = args[1:]
    try:
        if action == "inspect":
            if len(raw) != 1:
                print(_database_usage(), file=sys.stderr)
                return 2
            inspection = inspect_database(raw[0])
            report = inspection.to_dict()
            report["recovery_artifacts"] = [
                dict(item) for item in scan_recovery_artifacts(Path(raw[0]).expanduser().resolve().parent)
            ]
        elif action == "backup":
            source_root, positional, error = _database_option(raw, "--source-root")
            if error or len(positional) != 2:
                print(error or _database_usage(), file=sys.stderr)
                return 2
            report = backup_database(positional[0], positional[1], source_root=source_root).to_dict()
        elif action == "verify":
            manifest, positional, error = _database_option(raw, "--manifest")
            if error or len(positional) != 1:
                print(error or _database_usage(), file=sys.stderr)
                return 2
            report = verify_backup(positional[0], manifest).to_dict()
        elif action == "migrate":
            dry_run = "--dry-run" in raw
            remaining = [item for item in raw if item != "--dry-run"]
            source_root, positional, error = _database_option(remaining, "--source-root")
            if error or len(positional) != 2:
                print(error or _database_usage(), file=sys.stderr)
                return 2
            report = (
                await migrate_database(positional[0], positional[1], source_root=source_root, dry_run=dry_run)
            ).to_dict()
        elif action == "restore":
            dry_run = "--dry-run" in raw
            remaining = [item for item in raw if item != "--dry-run"]
            manifest, remaining, error = _database_option(remaining, "--manifest")
            if error:
                print(error, file=sys.stderr)
                return 2
            source_root, positional, error = _database_option(remaining, "--source-root")
            if error or len(positional) != 2:
                print(error or _database_usage(), file=sys.stderr)
                return 2
            report = restore_database(
                positional[0],
                positional[1],
                manifest_path=manifest,
                source_root=source_root,
                dry_run=dry_run,
            ).to_dict()
        else:
            print(_database_usage(), file=sys.stderr)
            return 2
    except PersistenceError as exc:
        print(json.dumps(_database_error(exc), ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


def _health_options(args: list[str]) -> tuple[str | None, bool, str | None]:
    """Parse health/readiness options without exposing database paths."""

    db_path: str | None = None
    as_json = False
    for item in args:
        if item == "--json":
            if as_json:
                return None, False, "duplicate health option: --json"
            as_json = True
            continue
        if item.startswith("--"):
            return None, False, f"unsupported health option: {item}"
        if db_path is not None:
            return None, False, "health command accepts at most one database path"
        db_path = item
    return db_path or "atlas_jobs.db", as_json, None


def _print_health(report: Any, *, readiness_only: bool) -> None:
    selected = "ready" if readiness_only else "live"
    print(f"Liveness:  {'ok' if report.liveness else 'failed'}")
    print(f"Readiness: {'ok' if report.readiness else 'failed'}")
    print(f"Selected:  {selected}")
    for check in report.checks:
        requirement = "required" if check.required else "optional"
        print(f"  {check.name:<24} {check.status.value:<8} {requirement:<8} {check.reason_code}")
        if check.status.value != "healthy":
            print(f"    action: {check.recovery_action}")


async def _health_command(args: list[str], *, readiness_only: bool) -> int:
    """Evaluate local health or readiness through read-only probes."""

    if not args or args[0] in {"-h", "--help"}:
        print(_health_usage())
        return 0 if args else 2
    db_path, as_json, error = _health_options(args)
    if error:
        print(error, file=sys.stderr)
        return 2
    state_store = SQLiteStateStore(db_path)
    try:
        await state_store.connect()
        report = await HealthEvaluator(state_store).evaluate()
        if as_json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True))
        else:
            _print_health(report, readiness_only=readiness_only)
        return 0 if (report.readiness if readiness_only else report.liveness) else 1
    except (OSError, PersistenceError, ValueError) as exc:
        payload = {
            "valid": False,
            "error": {
                "type": type(exc).__name__,
                "reason": "health evaluation failed before a report could be produced",
            },
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    finally:
        await state_store.close()


def _health_usage() -> str:
    return (
        "Usage: atlas health [state.sqlite3] [--json]\n"
        "       atlas readiness [state.sqlite3] [--json]"
    )


def _diagnostics_usage() -> str:
    return (
        "Usage: atlas diagnostics <bundle|verify> ...\n"
        "  bundle <state.sqlite3> <output.zip> [--job-id <id>] [--json]\n"
        "  verify <bundle.zip> [--json]"
    )


def _diagnostics_options(args: list[str]) -> tuple[list[str], str | None, bool, str | None]:
    positional: list[str] = []
    job_id: str | None = None
    as_json = False
    index = 0
    while index < len(args):
        item = args[index]
        if item == "--json":
            if as_json:
                return [], None, False, "duplicate diagnostics option: --json"
            as_json = True
            index += 1
            continue
        if item == "--job-id":
            if job_id is not None or index + 1 >= len(args) or args[index + 1].startswith("--"):
                return [], None, False, "missing or duplicate diagnostics option: --job-id"
            job_id = args[index + 1]
            index += 2
            continue
        if item.startswith("--"):
            return [], None, False, f"unsupported diagnostics option: {item}"
        positional.append(item)
        index += 1
    return positional, job_id, as_json, None


async def _diagnostics_command(args: list[str]) -> int:
    """Build or verify a sanitized diagnostic bundle."""

    if not args or args[0] in {"-h", "--help"}:
        print(_diagnostics_usage())
        return 0 if args else 2
    action = args[0]
    if action == "verify":
        positional, _, as_json, error = _diagnostics_options(args[1:])
        if error or len(positional) != 1:
            print(error or _diagnostics_usage(), file=sys.stderr)
            return 2
        verification = verify_diagnostic_bundle(positional[0])
        print(json.dumps(verification.to_dict(), ensure_ascii=False, sort_keys=True) if as_json else verification.reason_code)
        return 0 if verification.valid else 1
    if action != "bundle":
        print(_diagnostics_usage(), file=sys.stderr)
        return 2
    positional, job_id, as_json, error = _diagnostics_options(args[1:])
    if error or len(positional) != 2:
        print(error or _diagnostics_usage(), file=sys.stderr)
        return 2
    state_store = SQLiteStateStore(positional[0])
    try:
        await state_store.connect()
        result = await DiagnosticBundleBuilder(state_store).build(positional[1], job_id=job_id)
        print(json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True) if as_json else result.path)
        return 0
    except DiagnosticBundleError as exc:
        payload = {"valid": False, "error": {"code": exc.code, "reason": "diagnostic bundle was not published"}}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    except (OSError, PersistenceError, StatusReadError, ValueError) as exc:
        payload = {"valid": False, "error": {"type": type(exc).__name__, "reason": "diagnostic bundle collection failed"}}
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    finally:
        await state_store.close()


def _status_options(args: list[str], *, allow_filters: bool) -> tuple[str | None, dict[str, Any], str | None]:
    """Parse bounded status options while preserving the optional db path."""

    db_path: str | None = None
    options: dict[str, Any] = {
        "json": False,
        "include_sensitive": False,
        "limit": None,
        "cursor": None,
        "state": None,
        "phase": None,
    }
    value_options = {"--limit": "limit", "--cursor": "cursor", "--state": "state", "--phase": "phase"}
    index = 0
    while index < len(args):
        item = args[index]
        if item in {"--json", "--include-sensitive"}:
            key = item[2:].replace("-", "_")
            if options[key]:
                return None, {}, f"duplicate status option: {item}"
            options[key] = True
            index += 1
            continue
        if item in value_options:
            if not allow_filters and item not in {"--json", "--include-sensitive"}:
                return None, {}, f"unsupported status option: {item}"
            key = value_options[item]
            if options[key] is not None:
                return None, {}, f"duplicate status option: {item}"
            if index + 1 >= len(args) or args[index + 1].startswith("--"):
                return None, {}, f"missing value for status option: {item}"
            options[key] = args[index + 1]
            index += 2
            continue
        if item.startswith("--"):
            return None, {}, f"unsupported status option: {item}"
        if db_path is not None:
            return None, {}, "status command accepts at most one database path"
        db_path = item
        index += 1
    if not allow_filters and any(options[key] is not None for key in ("limit", "cursor", "state", "phase")):
        return None, {}, "status action does not accept list filters"
    if allow_filters and options["limit"] is None:
        options["limit"] = 100
    if options["limit"] is not None:
        try:
            options["limit"] = int(options["limit"])
        except (TypeError, ValueError):
            return None, {}, "--limit must be an integer"
    return db_path or "atlas_jobs.db", options, None


async def _list_jobs(args: list[str]) -> int:
    """Execute the 'atlas jobs list' command."""
    db_path, options, error = _status_options(args, allow_filters=True)
    if error:
        print(error, file=sys.stderr)
        return 2
    state_store = SQLiteStateStore(db_path)
    try:
        await state_store.connect()
        page = await StatusService(state_store).list_jobs_page(
            limit=options["limit"],
            cursor=options["cursor"],
            state=options["state"],
            phase=options["phase"],
            include_sensitive=options["include_sensitive"],
        )
        if options["json"]:
            print(json.dumps(page.to_dict(), ensure_ascii=False, sort_keys=True))
            return 0

        jobs = page.items
        if not jobs:
            print("No jobs found.")
            return 0

        print(f"{'Job ID':<36} {'Status':<12} {'Phase':<24} {'Progress':>8}  Source")
        print("-" * 100)
        for job in jobs:
            progress = f"{job.progress_percent:.0f}%"
            source = "[available; redacted]" if job.source_available else "[missing]"
            print(f"{job.job_id:<36} {job.status:<12} {job.phase:<24} {progress:>8}  {source}")
        if page.next_cursor:
            print(f"Next cursor: {page.next_cursor}")
        return 0
    except (StatusReadError, ValueError) as exc:
        print(f"status query failed: {type(exc).__name__}", file=sys.stderr)
        return 2
    finally:
        await state_store.close()


async def _job_action(action: str, args: list[str]) -> int:
    """Read status or submit a durable command for the active owner."""
    if not args:
        print(f"Usage: atlas job <id> {action}")
        return 1

    job_id = args[0]
    db_path, options, error = _status_options(args[1:], allow_filters=False)
    if error:
        print(error, file=sys.stderr)
        return 2

    # --- Status: use the read-only status service ---
    if action == "status":
        state_store = SQLiteStateStore(db_path)
        try:
            await state_store.connect()
            status = await StatusService(state_store).get_job(
                job_id,
                include_sensitive=options["include_sensitive"],
            )
            if status is None:
                if options["json"]:
                    print(json.dumps({"found": False, "job_id": job_id}, sort_keys=True))
                else:
                    print(f"Job {job_id} not found")
                return 1
            if options["json"]:
                print(json.dumps(status.to_dict(), ensure_ascii=False, sort_keys=True))
                return 0
            print(f"Job ID:    {status.job_id}")
            print(f"Status:    {status.status}")
            print(f"Phase:     {status.phase}")
            print(f"Progress:  {status.progress_percent:.1f}%")
            print(f"Availability: {status.availability}")
            print(f"Source:    {'[available; redacted]' if status.source_available else '[missing]'}")
            print(f"State version: {status.state_version}")
            print(f"Current attempt: {status.current_attempt_id or '[none]'}")
            checkpoint_id = status.current_checkpoint.value.get("checkpoint_id")
            print(f"Checkpoint: {checkpoint_id or '[none]'} ({status.current_checkpoint.state})")
            print(f"Pending control: {status.pending_control.value.get('count', 0)}")
            print(f"Blockers: {status.blockers.value.get('count', 0)}")
            print(f"Provenance: {status.provenance.state}")
            if status.degradations:
                print(f"Degradations: {', '.join(status.degradations)}")
            if status.phases:
                print("\nPhases:")
                for phase in status.phases:
                    print(f"  {phase.phase:<24} {phase.state:<16} {phase.progress_percent:.0f}%")
            return 0
        except (StatusReadError, ValueError) as exc:
            print(f"status query failed: {type(exc).__name__}", file=sys.stderr)
            return 2
        finally:
            await state_store.close()

    # --- Commands: submit a durable request for the active owner ---
    state_store = SQLiteStateStore(db_path)
    await state_store.connect()
    try:
        command = await CommandService(state_store).submit(
            action=action,
            actor="cli.operator",
            reason=f"CLI requested {action} at the canonical lifecycle boundary",
            target=CommandTarget(job_id=job_id, scope=CommandTargetScope.JOB),
            idempotency_key=f"cli:{action}:{job_id}",
        )
        if command.state in {"pending", "applied"}:
            print(f"Accepted {action} command {command.command_id} (state={command.state})")
            return 0
        print(
            f"Rejected {action} command {command.command_id}: {command.decision_reason}",
            file=sys.stderr,
        )
        return 1
    finally:
        await state_store.close()


def _plugin_usage() -> str:
    return "Usage: atlas plugin <inspect|validate|test> <descriptor.json> [--module <plugin.py>] [--json]"


def _plugin_option_value(args: list[str], option: str) -> tuple[str | None, list[str], str | None]:
    value: str | None = None
    remaining: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item == option:
            if value is not None or index + 1 >= len(args):
                return None, [], f"{option} requires exactly one value"
            value = args[index + 1]
            index += 2
            continue
        remaining.append(item)
        index += 1
    return value, remaining, None


async def _plugin_command(args: list[str]) -> int:
    """Inspect/validate/test a descriptor without importing plugin code."""

    if not args or args[0] not in {"inspect", "validate", "test"}:
        print(_plugin_usage(), file=sys.stderr)
        return 2
    action = args[0]
    if len(args) < 2:
        print(_plugin_usage(), file=sys.stderr)
        return 2
    descriptor_path = args[1]
    module_path, options, error = _plugin_option_value(args[2:], "--module")
    if error or any(item not in {"--json"} for item in options):
        print(error or _plugin_usage(), file=sys.stderr)
        return 2
    if module_path is not None:
        report = validate_module_file(descriptor_path, module_path)
    else:
        report = validate_descriptor_file(descriptor_path)
    result: dict[str, Any] = {
        "command": f"plugin.{action}",
        "execution": "static_only",
        "descriptor_path": str(Path(descriptor_path).name),
        "report": report.to_dict(),
    }
    if action == "test":
        result["fixtures"] = fixture_contract_report()
        result["valid"] = report.valid and bool(result["fixtures"]["valid"])
    else:
        result["valid"] = report.valid
    if "--json" in options or action in {"validate", "test", "inspect"}:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["valid"] else 2


def _provenance_command(args: list[str]) -> int:
    """Emit an application-internal, machine-readable provenance diagnostic."""

    expected_path: str | None = None
    options = list(args)
    index = 0
    while index < len(options):
        option = options[index]
        if option in {"--json", "-j"}:
            index += 1
            continue
        if option in {"--manifest", "--expected-identity"} and index + 1 < len(options):
            expected_path = options[index + 1]
            index += 2
            continue
        print(
            "Usage: atlas provenance --json [--manifest <expected-identity.json>]",
            file=sys.stderr,
        )
        return 64
    report = build_provenance_report(expected_path=expected_path)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["status"] == "verified" else 2


async def _amain() -> int:
    """Main async entry point."""
    args = sys.argv[1:]

    # Handle --help and -h
    if not args or args[0] in ("--help", "-h"):
        print("ATLAS — Adaptive Task Lifecycle Engine")
        print("")
        print("Usage: atlas <command> [args...]")
        print("")
        print("Commands:")
        print("  run <pipeline.yaml> [db_path]    Run a pipeline")
        print("  pipeline preflight <pipeline.yaml>  Validate without creating a job")
        print("  pipeline migrate <legacy.yaml> [--output <v1.json>]  Convert legacy config")
        print("  database inspect <state.sqlite3>    Read-only state diagnostics")
        print("  database backup <state.sqlite3> <backup.sqlite3>")
        print("  database verify <backup.sqlite3>   Verify backup and manifest")
        print("  database migrate <state.sqlite3> <backup.sqlite3> [--dry-run]")
        print("  database restore <backup.sqlite3> <restored.sqlite3> [--dry-run]")
        print("  health [state.sqlite3] [--json]")
        print("  readiness [state.sqlite3] [--json]")
        print("  provenance --json [--manifest <expected-identity.json>]  Report execution identity")
        print("  diagnostics bundle <state.sqlite3> <output.zip> [--job-id <id>] [--json]")
        print("  diagnostics verify <bundle.zip> [--json]")
        print("  content verify <state.sqlite3> <store_root> <sha256:id> [--apply]")
        print("  content reconcile <state.sqlite3> <store_root> [--cursor <token>] [--limit <n>] [--apply] [--manifest <path>]")
        print("  publication status <state.sqlite3> <request_id>")
        print("  publication submit <state.sqlite3> <store_root> <destination_root> <staging_root> [options]")
        print("  publication reconcile <state.sqlite3> <store_root> <destination_root> <staging_root> <request_id> [options]")
        print("  publication forward-lineage <state.sqlite3> <sha256:id> [--limit <n>]")
        print("  publication reverse-lineage <state.sqlite3> <publication_id>")
        print("  plugin inspect|validate|test <descriptor.json> [--module <plugin.py>] [--json]")
        print("  jobs list [db_path] [--limit n] [--cursor c] [--state s] [--phase p] [--json]")
        print("  job <id> status [db_path] [--json] [--include-sensitive]")
        print("  job <id> pause [db_path]         Pause a running job")
        print("  job <id> resume [db_path]        Resume a paused job")
        print("  job <id> cancel [db_path]        Cancel a job")
        print("  job <id> retry|reconcile|review [db_path]  Submit an owner command")
        print("")
        return 0

    command = args[0]
    rest = args[1:]

    if command == "run":
        return await _run_pipeline(rest)
    elif command == "pipeline":
        if rest and rest[0] == "preflight":
            return await _preflight_pipeline(rest[1:])
        if rest and rest[0] == "migrate":
            return await _migrate_pipeline(rest[1:])
        print("Usage: atlas pipeline <preflight|migrate> ...")
        return 2
    elif command == "database":
        return await _database_command(rest)
    elif command == "health":
        return await _health_command(rest, readiness_only=False)
    elif command == "readiness":
        return await _health_command(rest, readiness_only=True)
    elif command == "provenance":
        return _provenance_command(rest)
    elif command in {"diagnostics", "diagnostic"}:
        return await _diagnostics_command(rest)
    elif command == "content":
        return await _content_command(rest)
    elif command == "publication":
        return await _publication_command(rest)
    elif command == "plugin":
        return await _plugin_command(rest)
    elif command == "jobs":
        if len(rest) >= 1 and rest[0] == "list":
            return await _list_jobs(rest[1:])
        print("Usage: atlas jobs list [db_path] [--limit n] [--cursor c] [--state s] [--phase p] [--json]")
        return 1
    elif command == "job":
        if len(rest) < 2:
            print("Usage: atlas job <id> <status|pause|resume|cancel|retry|reconcile|review> [db_path] [--json]")
            return 1
        job_id, action = rest[0], rest[1]
        return await _job_action(action, [job_id] + rest[2:])
    else:
        print(f"Unknown command: {command}")
        return 1


def app() -> None:
    """CLI entry point (sync wrapper)."""
    exit_code = asyncio.run(_amain())
    sys.exit(exit_code)
