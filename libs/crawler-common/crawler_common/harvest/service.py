"""Harvest planning, durable claims, retries, and manifest finalization."""

from __future__ import annotations

import hashlib
import json
import socket
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import httpx
from sqlalchemy import Engine, and_, func, insert, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .config import HarvestConfig
from .db import (
    SCHEMA_VERSION,
    HarvestArtifact,
    HarvestBase,
    HarvestBlob,
    HarvestJob,
    HarvestManifest,
    HarvestOutbox,
    HarvestRun,
    HarvestSchemaVersion,
    HarvestSourceLock,
    new_id,
    utcnow,
)
from .discovery import DiscoveredFile, discover_wikipathways
from .management import report_management
from .storage import (
    PermanentDownloadError,
    RetryableDownloadError,
    download_bounded,
    object_key,
    put_manifest_immutable,
    upload_immutable,
)

TERMINAL_JOB_STATUSES = {
    "completed",
    "failed",
    "skipped_large",
    "skipped_unknown",
    "skipped_total",
}
SKIPPED_JOB_STATUSES = {"skipped_large", "skipped_unknown", "skipped_total"}


class Publisher(Protocol):
    def publish(self, message: dict[str, object], *, message_id: str) -> None: ...


class SchemaError(RuntimeError):
    pass


class SourceLocked(RuntimeError):
    pass


def init_schema(engine: Engine) -> None:
    """Create only harvest tables and establish their exact schema version."""

    def initialize(connection: object) -> None:
        HarvestBase.metadata.create_all(connection)
        version = connection.scalar(
            select(HarvestSchemaVersion.version).where(HarvestSchemaVersion.id == 1)
        )
        if version is None:
            connection.execute(
                insert(HarvestSchemaVersion).values(id=1, version=SCHEMA_VERSION)
            )
        elif version != SCHEMA_VERSION:
            raise SchemaError(
                f"harvest schema is version {version}; expected {SCHEMA_VERSION}"
            )

    if engine.dialect.name == "sqlite":
        # SQLite's deferred transactions do not serialize the check-first DDL.
        # Acquire the writer lock before inspecting any table.
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                initialize(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return

    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Serialize check-first DDL across concurrently starting init jobs.
            connection.execute(
                text(
                    "SELECT pg_advisory_xact_lock("
                    "hashtext('crawler_common.harvest.schema'))"
                )
            )
        initialize(connection)


def check_schema(engine: Engine) -> None:
    try:
        with Session(engine) as session:
            row = session.get(HarvestSchemaVersion, 1)
    except Exception as exc:
        raise SchemaError("harvest schema is not initialized; run init-db") from exc
    if row is None or row.version != SCHEMA_VERSION:
        actual = "missing" if row is None else str(row.version)
        raise SchemaError(
            f"harvest schema version is {actual}; expected {SCHEMA_VERSION}"
        )


class HarvestService:
    def __init__(
        self,
        engine: Engine,
        config: HarvestConfig,
        *,
        http_client: httpx.Client | None = None,
        s3_client: object | None = None,
    ) -> None:
        self.engine = engine
        self.config = config
        self.http_client = http_client or httpx.Client(
            timeout=config.request_timeout, headers={"User-Agent": "biomed-harvest/1"}
        )
        self.s3_client = s3_client
        self.sessions = sessionmaker(engine, expire_on_commit=False)

    def plan(self, files: list[DiscoveredFile] | None = None) -> str:
        """Persist an immutable discovery snapshot and all explicit skips."""

        check_schema(self.engine)
        discovered = (
            files
            if files is not None
            else discover_wikipathways(
                self.config.source_base_url,
                client=self.http_client,
                timeout=self.config.request_timeout,
            )
        )
        run = HarvestRun(
            source="wikipathways",
            source_base_url=self.config.source_base_url,
            status="planned",
            max_file_bytes=self.config.max_file_bytes,
            max_total_bytes=self.config.max_total_bytes,
        )
        selected_bytes = 0
        with self.sessions.begin() as session:
            session.add(run)
            session.flush()
            for item in sorted(
                discovered,
                key=lambda value: (
                    value.product,
                    value.version,
                    value.organism,
                    value.url,
                ),
            ):
                status = "queued"
                reason = None
                if item.size is None:
                    status, reason = (
                        "skipped_unknown",
                        "HEAD did not provide an exact Content-Length",
                    )
                elif item.size > run.max_file_bytes:
                    status, reason = "skipped_large", "file exceeds max_file_bytes"
                elif selected_bytes + item.size > run.max_total_bytes:
                    status, reason = (
                        "skipped_total",
                        "file would exceed max_total_bytes",
                    )
                else:
                    selected_bytes += item.size
                job = HarvestJob(
                    run_id=run.id,
                    source=item.source,
                    product=item.product,
                    version=item.version,
                    organism=item.organism,
                    filename=item.filename,
                    url=item.url,
                    expected_size=item.size,
                    etag=item.etag,
                    last_modified=item.last_modified,
                    status=status,
                    skip_reason=reason,
                    max_attempts=self.config.max_attempts,
                )
                session.add(job)
                session.flush()
                if status == "queued":
                    session.add(HarvestOutbox(job_id=job.id))
            run.selected_bytes = selected_bytes
            run.updated_at = utcnow()
        return run.id

    def mark_running(self, run_id: str) -> None:
        with self.sessions.begin() as session:
            run = self._run(session, run_id)
            if run.status == "planned":
                run.status = "running"
                run.started_at = utcnow()
                run.updated_at = utcnow()

    def acquire_source_lock(self, run_id: str, owner: str | None = None) -> str:
        owner = owner or f"{socket.gethostname()}:{new_id()}"
        now = utcnow()
        expires = now + timedelta(seconds=self.config.lease_seconds)
        with self.sessions.begin() as session:
            result = session.execute(
                update(HarvestSourceLock)
                .where(
                    HarvestSourceLock.source == "wikipathways",
                    or_(
                        HarvestSourceLock.lease_expires_at <= now,
                        HarvestSourceLock.owner == owner,
                    ),
                )
                .values(run_id=run_id, owner=owner, lease_expires_at=expires)
            )
            if result.rowcount == 1:
                return owner
        try:
            with self.sessions.begin() as session:
                session.add(
                    HarvestSourceLock(
                        source="wikipathways",
                        run_id=run_id,
                        owner=owner,
                        lease_expires_at=expires,
                    )
                )
        except IntegrityError as exc:
            raise SourceLocked(
                "source is already coordinated by another owner"
            ) from exc
        return owner

    def refresh_source_lock(self, run_id: str, owner: str) -> None:
        with self.sessions.begin() as session:
            result = session.execute(
                update(HarvestSourceLock)
                .where(
                    HarvestSourceLock.source == "wikipathways",
                    HarvestSourceLock.run_id == run_id,
                    HarvestSourceLock.owner == owner,
                )
                .values(
                    lease_expires_at=utcnow()
                    + timedelta(seconds=self.config.lease_seconds)
                )
            )
            if result.rowcount != 1:
                raise SourceLocked("source lock was lost")

    def release_source_lock(self, run_id: str, owner: str) -> None:
        with self.sessions.begin() as session:
            lock = session.get(HarvestSourceLock, "wikipathways")
            if lock and lock.run_id == run_id and lock.owner == owner:
                session.delete(lock)

    def dispatch_ready(self, publisher: Publisher, *, limit: int = 100) -> int:
        """Publish ready outbox rows with confirms, then record success."""

        now = utcnow()
        with self.sessions() as session:
            rows = list(
                session.scalars(
                    select(HarvestOutbox)
                    .join(HarvestJob, HarvestJob.id == HarvestOutbox.job_id)
                    .join(HarvestRun, HarvestRun.id == HarvestJob.run_id)
                    .where(
                        HarvestOutbox.status == "pending",
                        HarvestOutbox.available_at <= now,
                        HarvestRun.status == "running",
                        HarvestJob.status == "queued",
                    )
                    .order_by(HarvestOutbox.created_at)
                    .limit(limit)
                )
            )
        published = 0
        for row in rows:
            try:
                publisher.publish(
                    {"schema": 1, "job_id": row.job_id},
                    message_id=row.id,
                )
            except Exception as exc:  # noqa: BLE001 - the outbox must retain any publish failure
                with self.sessions.begin() as session:
                    current = session.get(HarvestOutbox, row.id)
                    if current and current.status == "pending":
                        current.publish_attempts += 1
                        current.error = str(exc)[:2000]
                continue
            with self.sessions.begin() as session:
                current = session.get(HarvestOutbox, row.id)
                if current and current.status == "pending":
                    current.status = "published"
                    current.published_at = utcnow()
                    current.publish_attempts += 1
                    current.error = None
                    job = session.get(HarvestJob, current.job_id)
                    if job and job.status == "queued":
                        job.status = "dispatched"
                        job.updated_at = utcnow()
            published += 1
        return published

    def claim_job(self, job_id: str, worker_id: str) -> HarvestJob | None:
        now = utcnow()
        lease = now + timedelta(seconds=self.config.lease_seconds)
        with self.sessions.begin() as session:
            result = session.execute(
                update(HarvestJob)
                .where(
                    HarvestJob.id == job_id,
                    HarvestJob.status.in_(("queued", "dispatched")),
                    HarvestJob.run.has(HarvestRun.status == "running"),
                    or_(
                        HarvestJob.next_attempt_at.is_(None),
                        HarvestJob.next_attempt_at <= now,
                    ),
                    HarvestJob.attempts < HarvestJob.max_attempts,
                )
                .values(
                    status="in_progress",
                    attempts=HarvestJob.attempts + 1,
                    lease_owner=worker_id,
                    lease_expires_at=lease,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                return None
            return session.get(HarvestJob, job_id)

    def refresh_job_lease(self, job_id: str, worker_id: str) -> bool:
        with self.sessions.begin() as session:
            result = session.execute(
                update(HarvestJob)
                .where(
                    HarvestJob.id == job_id,
                    HarvestJob.status == "in_progress",
                    HarvestJob.lease_owner == worker_id,
                )
                .values(
                    lease_expires_at=utcnow()
                    + timedelta(seconds=self.config.lease_seconds),
                    updated_at=utcnow(),
                )
            )
            return result.rowcount == 1

    def process_job(
        self,
        job_id: str,
        *,
        worker_id: str,
        heartbeat: Callable[[], None] | None = None,
    ) -> str:
        """Idempotently download, hash, store, and catalog one claimed job."""

        job = self.claim_job(job_id, worker_id)
        if job is None:
            with self.sessions() as session:
                existing = session.get(HarvestJob, job_id)
                return "missing" if existing is None else existing.status
        try:
            with self.sessions() as session:
                run = self._run(session, job.run_id)
                completed_bytes = (
                    session.scalar(
                        select(
                            func.coalesce(func.sum(HarvestJob.actual_size), 0)
                        ).where(
                            HarvestJob.run_id == run.id,
                            HarvestJob.status == "completed",
                        )
                    )
                    or 0
                )
            allowed = min(
                run.max_file_bytes, run.max_total_bytes - int(completed_bytes)
            )
            if allowed <= 0:
                raise RuntimeError("run byte limit is exhausted")
            body = download_bounded(
                self.http_client,
                job.url,
                max_bytes=allowed,
                etag=job.etag,
                last_modified=job.last_modified,
                heartbeat=heartbeat,
            )
            try:
                if job.expected_size is not None and body.size != job.expected_size:
                    raise RuntimeError(
                        f"body size {body.size} differs from planned Content-Length {job.expected_size}"
                    )
                self._store_completed(job, body)
            finally:
                body.close()
            return "completed"
        except Exception as exc:  # noqa: BLE001 - job failures are durably retried
            return self._record_failure(job.id, worker_id, exc)

    def _store_completed(self, claimed: HarvestJob, body: object) -> None:
        if self.s3_client is None:
            raise RuntimeError("S3 client is required to process downloads")
        sha256 = body.sha256  # type: ignore[attr-defined]
        size = body.size  # type: ignore[attr-defined]
        with self.sessions() as session:
            blob = session.scalar(
                select(HarvestBlob).where(
                    HarvestBlob.source == claimed.source,
                    HarvestBlob.product == claimed.product,
                    HarvestBlob.sha256 == sha256,
                )
            )
        if blob is None:
            key = object_key(
                self.config.s3_prefix,
                claimed.source,
                claimed.product,
                claimed.version,
                claimed.organism,
                claimed.filename,
                sha256,
            )
            upload_immutable(
                self.s3_client, bucket=self.config.s3_bucket, key=key, body=body
            )  # type: ignore[arg-type]
            blob_id = new_id()
        else:
            key, blob_id = blob.object_key, blob.id
            # The catalog is not enough evidence for a cache hit: verify the
            # object by cryptographic metadata, restoring it if it was deleted.
            upload_immutable(
                self.s3_client,
                bucket=blob.bucket,
                key=key,
                body=body,  # type: ignore[arg-type]
            )

        with self.sessions.begin() as session:
            job = session.get(HarvestJob, claimed.id)
            if job is None or job.status == "completed":
                return
            if job.status != "in_progress" or job.lease_owner != claimed.lease_owner:
                raise RuntimeError("job lease was lost before catalog update")
            db_blob = session.scalar(
                select(HarvestBlob).where(
                    HarvestBlob.source == job.source,
                    HarvestBlob.product == job.product,
                    HarvestBlob.sha256 == sha256,
                )
            )
            if db_blob is None:
                db_blob = HarvestBlob(
                    id=blob_id,
                    source=job.source,
                    product=job.product,
                    sha256=sha256,
                    size=size,
                    bucket=self.config.s3_bucket,
                    object_key=key,
                )
                session.add(db_blob)
                session.flush()
            artifact = session.scalar(
                select(HarvestArtifact).where(
                    HarvestArtifact.source == job.source,
                    HarvestArtifact.product == job.product,
                    HarvestArtifact.version == job.version,
                    HarvestArtifact.organism == job.organism,
                    HarvestArtifact.filename == job.filename,
                    HarvestArtifact.sha256 == sha256,
                )
            )
            if artifact is None:
                artifact = HarvestArtifact(
                    blob_id=db_blob.id,
                    source=job.source,
                    product=job.product,
                    version=job.version,
                    organism=job.organism,
                    filename=job.filename,
                    source_url=job.url,
                    expected_size=job.expected_size,
                    etag=job.etag,
                    last_modified=job.last_modified,
                    sha256=sha256,
                    size=size,
                )
                session.add(artifact)
                session.flush()
            job.status = "completed"
            job.actual_size = size
            job.sha256 = sha256
            job.artifact_id = artifact.id
            job.error = None
            job.lease_owner = None
            job.lease_expires_at = None
            job.completed_at = utcnow()
            job.updated_at = utcnow()

    def _record_failure(self, job_id: str, worker_id: str, exc: Exception) -> str:
        with self.sessions.begin() as session:
            job = session.get(HarvestJob, job_id)
            if job is None or job.status == "completed":
                return "completed" if job else "missing"
            if job.status != "in_progress" or job.lease_owner != worker_id:
                return job.status
            job.error = f"{type(exc).__name__}: {exc}"[:4000]
            job.lease_owner = None
            job.lease_expires_at = None
            job.updated_at = utcnow()
            if (
                isinstance(exc, PermanentDownloadError)
                or job.attempts >= job.max_attempts
            ):
                job.status = "failed"
                job.completed_at = utcnow()
            else:
                retry_after = (
                    exc.retry_after if isinstance(exc, RetryableDownloadError) else None
                )
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(300, 2 ** max(0, job.attempts - 1))
                )
                job.status = "queued"
                job.next_attempt_at = utcnow() + timedelta(seconds=delay)
                session.add(
                    HarvestOutbox(job_id=job.id, available_at=job.next_attempt_at)
                )
            return job.status

    def recover_stale(self, run_id: str | None = None) -> int:
        now = utcnow()
        dispatched_before = now - timedelta(seconds=self.config.lease_seconds)
        with self.sessions.begin() as session:
            query = select(HarvestJob).where(
                or_(
                    and_(
                        HarvestJob.status == "in_progress",
                        HarvestJob.lease_expires_at < now,
                    ),
                    and_(
                        HarvestJob.status == "dispatched",
                        HarvestJob.updated_at < dispatched_before,
                    ),
                )
            )
            if run_id:
                query = query.where(HarvestJob.run_id == run_id)
            stale = list(session.scalars(query))
            for job in stale:
                job.lease_owner = None
                job.lease_expires_at = None
                job.error = "worker lease expired"
                job.updated_at = now
                if job.status == "in_progress" and job.attempts >= job.max_attempts:
                    job.status = "failed"
                    job.completed_at = now
                else:
                    job.status = "queued"
                    job.next_attempt_at = now
                    session.add(HarvestOutbox(job_id=job.id, available_at=now))
            return len(stale)

    def resume(self, run_id: str) -> int:
        """Reset only failed jobs and recover expired in-flight jobs."""

        now = utcnow()
        with self.sessions.begin() as session:
            jobs = list(
                session.scalars(
                    select(HarvestJob).where(
                        HarvestJob.run_id == run_id,
                        or_(
                            HarvestJob.status == "failed",
                            and_(
                                HarvestJob.status == "in_progress",
                                HarvestJob.lease_expires_at < now,
                            ),
                            and_(
                                HarvestJob.status == "dispatched",
                                HarvestJob.updated_at
                                < now - timedelta(seconds=self.config.lease_seconds),
                            ),
                        ),
                    )
                )
            )
            for job in jobs:
                job.status = "queued"
                job.attempts = 0
                job.error = None
                job.completed_at = None
                job.lease_owner = None
                job.lease_expires_at = None
                job.next_attempt_at = now
                job.updated_at = now
                session.add(HarvestOutbox(job_id=job.id, available_at=now))
            run = self._run(session, run_id)
            if jobs:
                run.status = "running"
                run.completed_at = None
                run.error = None
                run.manifest_bucket = None
                run.manifest_key = None
                run.manifest_sha256 = None
                run.updated_at = now
            return len(jobs)

    def finalize_if_terminal(self, run_id: str) -> str:
        with self.sessions() as session:
            jobs = list(
                session.scalars(select(HarvestJob).where(HarvestJob.run_id == run_id))
            )
            run = self._run(session, run_id)
            if (
                run.status in {"completed", "completed_with_skips", "failed"}
                and run.manifest_key
            ):
                return run.status
            if not jobs or any(job.status not in TERMINAL_JOB_STATUSES for job in jobs):
                return run.status
            if any(job.status == "failed" for job in jobs):
                final = "failed"
            elif any(job.status in SKIPPED_JOB_STATUSES for job in jobs):
                final = "completed_with_skips"
            else:
                final = "completed"
        completed_at = utcnow()
        manifest = self.manifest(
            run_id, status_override=final, completed_at_override=completed_at
        )
        payload = (
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()
        digest = hashlib.sha256(payload).hexdigest()
        if self.s3_client is None:
            raise RuntimeError("S3 client is required to finalize a run")
        key = f"{self.config.s3_prefix.strip('/')}/manifests/{run_id}/{digest}.json"
        put_manifest_immutable(
            self.s3_client,
            bucket=self.config.s3_bucket,
            key=key,
            payload=payload,
            sha256=digest,
        )
        with self.sessions.begin() as session:
            run = self._run(session, run_id)
            run.status = final
            run.completed_at = completed_at
            run.updated_at = utcnow()
            run.manifest_bucket = self.config.s3_bucket
            run.manifest_key = key
            run.manifest_sha256 = digest
            revision = session.scalar(
                select(HarvestManifest).where(
                    HarvestManifest.run_id == run_id,
                    HarvestManifest.sha256 == digest,
                )
            )
            if revision is None:
                session.add(
                    HarvestManifest(
                        run_id=run_id,
                        status=final,
                        bucket=self.config.s3_bucket,
                        object_key=key,
                        sha256=digest,
                    )
                )
            run.error = next(
                (job.error for job in run.jobs if job.status == "failed"), None
            )
        return final

    def manifest(
        self,
        run_id: str,
        *,
        status_override: str | None = None,
        completed_at_override: datetime | None = None,
    ) -> dict[str, object]:
        with self.sessions() as session:
            run = self._run(session, run_id)
            jobs = list(
                session.scalars(
                    select(HarvestJob)
                    .where(HarvestJob.run_id == run_id)
                    .order_by(HarvestJob.product, HarvestJob.filename)
                )
            )
            counts = Counter(job.status for job in jobs)
            revisions = list(
                session.scalars(
                    select(HarvestManifest)
                    .where(HarvestManifest.run_id == run_id)
                    .order_by(HarvestManifest.created_at)
                )
            )
            rows: list[dict[str, object]] = []
            for job in jobs:
                artifact = (
                    session.get(HarvestArtifact, job.artifact_id)
                    if job.artifact_id
                    else None
                )
                blob = session.get(HarvestBlob, artifact.blob_id) if artifact else None
                rows.append(
                    {
                        "job_id": job.id,
                        "source": job.source,
                        "product": job.product,
                        "version": job.version,
                        "organism": job.organism,
                        "filename": job.filename,
                        "url": job.url,
                        "expected_size": job.expected_size,
                        "etag": job.etag,
                        "last_modified": job.last_modified,
                        "status": job.status,
                        "skip_reason": job.skip_reason,
                        "attempts": job.attempts,
                        "actual_size": job.actual_size,
                        "sha256": job.sha256,
                        "error": job.error,
                        "artifact": (
                            {"bucket": blob.bucket, "key": blob.object_key}
                            if blob
                            else None
                        ),
                    }
                )
            return {
                "schema": 1,
                "run_id": run.id,
                "source": run.source,
                "source_base_url": run.source_base_url,
                "status": status_override or run.status,
                "limits": {
                    "max_file_bytes": run.max_file_bytes,
                    "max_total_bytes": run.max_total_bytes,
                },
                "selected_bytes": run.selected_bytes,
                "counts": dict(sorted(counts.items())),
                "created_at": self._iso(run.created_at),
                "started_at": self._iso(run.started_at),
                "completed_at": self._iso(completed_at_override or run.completed_at),
                "manifest": (
                    {
                        "bucket": run.manifest_bucket,
                        "key": run.manifest_key,
                        "sha256": run.manifest_sha256,
                    }
                    if run.manifest_key
                    else None
                ),
                "manifest_history": [
                    {
                        "status": revision.status,
                        "bucket": revision.bucket,
                        "key": revision.object_key,
                        "sha256": revision.sha256,
                        "created_at": self._iso(revision.created_at),
                    }
                    for revision in revisions
                ],
                "jobs": rows,
            }

    def write_manifest(self, run_id: str, output: str | Path) -> None:
        Path(output).write_text(
            json.dumps(self.manifest(run_id), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def coordinate(
        self,
        run_id: str,
        publisher: Publisher,
        *,
        resume_failed: bool = False,
        poll_seconds: float = 1,
        timeout: float | None = None,
    ) -> str:
        owner = self.acquire_source_lock(run_id)
        started = time.monotonic()
        next_metrics = started + 10
        try:
            if resume_failed:
                self.resume(run_id)
            else:
                self.mark_running(run_id)
            report_management(self.manifest(run_id))
            while True:
                tick = getattr(publisher, "tick", None)
                if tick:
                    tick()
                self.recover_stale(run_id)
                self.dispatch_ready(publisher)
                state = self.finalize_if_terminal(run_id)
                if state in {"completed", "completed_with_skips", "failed"}:
                    report_management(self.manifest(run_id))
                    return state
                if time.monotonic() >= next_metrics:
                    report_management(self.manifest(run_id))
                    next_metrics = time.monotonic() + 10
                self.refresh_source_lock(run_id, owner)
                if timeout is not None and time.monotonic() - started >= timeout:
                    report_management(self.manifest(run_id))
                    return state
                time.sleep(poll_seconds)
        finally:
            self.release_source_lock(run_id, owner)

    @staticmethod
    def _run(session: Session, run_id: str) -> HarvestRun:
        run = session.get(HarvestRun, run_id)
        if run is None:
            raise KeyError(f"unknown harvest run {run_id}")
        return run

    @staticmethod
    def _expired(value: datetime, now: datetime) -> bool:
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value <= now

    @staticmethod
    def _iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat()
