from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from botocore.exceptions import ClientError
from crawler_common.harvest.config import HarvestConfig
from crawler_common.harvest.db import (
    HarvestArtifact,
    HarvestBlob,
    HarvestJob,
    HarvestOutbox,
    HarvestRun,
)
from crawler_common.harvest.discovery import DiscoveredFile
from crawler_common.harvest.service import (
    HarvestService,
    SchemaError,
    SourceLocked,
    check_schema,
    init_schema,
)
from crawler_common.harvest.storage import (
    DownloadLimitExceeded,
    PermanentDownloadError,
    RetryableDownloadError,
    download_bounded,
    object_key,
    upload_immutable,
)
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, str], str]] = {}
        self.uploads = 0

    def head_object(self, *, Bucket: str, Key: str):
        try:
            body, metadata, _content_type = self.objects[(Bucket, Key)]
        except KeyError:
            raise ClientError(
                {
                    "Error": {"Code": "NoSuchKey"},
                    "ResponseMetadata": {"HTTPStatusCode": 404},
                },
                "HeadObject",
            )
        return {"ContentLength": len(body), "Metadata": metadata}

    def upload_fileobj(self, fileobj, bucket: str, key: str, ExtraArgs):
        self.uploads += 1
        self.objects[(bucket, key)] = (
            fileobj.read(),
            ExtraArgs["Metadata"],
            ExtraArgs["ContentType"],
        )

    def put_object(
        self, *, Bucket: str, Key: str, Body: bytes, ContentType: str, Metadata
    ):
        self.uploads += 1
        self.objects[(Bucket, Key)] = (bytes(Body), Metadata, ContentType)


class Publisher:
    def __init__(self, fail: bool = False) -> None:
        self.messages: list[tuple[dict[str, object], str]] = []
        self.fail = fail

    def publish(self, message: dict[str, object], *, message_id: str) -> None:
        if self.fail:
            raise RuntimeError("broker down")
        self.messages.append((message, message_id))


@pytest.fixture
def engine():
    value = create_engine("sqlite+pysqlite:///:memory:")
    init_schema(value)
    return value


def config(**overrides) -> HarvestConfig:
    values = {
        "database_url": "sqlite+pysqlite:///:memory:",
        "source_base_url": "http://fixture/current",
        "s3_endpoint_url": "http://s3",
        "s3_bucket": "test",
        "max_file_bytes": 10,
        "max_total_bytes": 15,
        "max_attempts": 2,
    }
    values.update(overrides)
    return HarvestConfig(**values)


def item(
    name: str,
    *,
    product: str = "gmt",
    version: str = "20260920",
    size: int | None = 4,
    source: str = "wikipathways",
) -> DiscoveredFile:
    extension = "zip" if product == "gpml" else "gmt"
    filename = f"wikipathways-{version}-{product}-{name}.{extension}"
    return DiscoveredFile(
        source,
        product,
        version,
        name,
        filename,
        f"http://fixture/{filename}",
        size,
        '"etag"',
        "date",
    )


def client_for(content: bytes, status: int = 200) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status,
                stream=httpx.ByteStream(content),
                headers={
                    "Content-Length": str(len(content)),
                    "ETag": '"etag"',
                    "Last-Modified": "date",
                },
            )
        )
    )


def test_schema_requires_explicit_initialization() -> None:
    with pytest.raises(SchemaError):
        check_schema(create_engine("sqlite+pysqlite:///:memory:"))


def test_schema_initialization_is_concurrent_and_idempotent(tmp_path) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'harvest.db'}"

    def initialize() -> None:
        local_engine = create_engine(database_url, connect_args={"timeout": 10})
        try:
            init_schema(local_engine)
        finally:
            local_engine.dispose()

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(initialize) for _ in range(4)]
        for future in futures:
            future.result()
    final_engine = create_engine(database_url)
    check_schema(final_engine)
    final_engine.dispose()


def test_plan_records_every_skip_and_durable_outbox(engine) -> None:
    service = HarvestService(engine, config(max_file_bytes=10, max_total_bytes=12))
    run_id = service.plan(
        [
            item("selected", size=7),
            item("large", size=11),
            item("unknown", size=None),
            item("total", size=7),
        ]
    )
    manifest = service.manifest(run_id)
    assert manifest["status"] == "planned"
    assert manifest["limits"] == {"max_file_bytes": 10, "max_total_bytes": 12}
    assert manifest["counts"] == {
        "queued": 1,
        "skipped_large": 1,
        "skipped_total": 1,
        "skipped_unknown": 1,
    }
    with Session(engine) as session:
        assert (
            session.scalar(
                select(HarvestRun).where(HarvestRun.id == run_id)
            ).selected_bytes
            == 7
        )
        assert len(list(session.scalars(select(HarvestOutbox)))) == 1


def test_dispatch_confirms_before_marking_and_duplicate_messages_are_idempotent(
    engine,
) -> None:
    s3 = FakeS3()
    service = HarvestService(
        engine, config(), http_client=client_for(b"data"), s3_client=s3
    )
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    failed = Publisher(fail=True)
    assert service.dispatch_ready(failed) == 0
    with Session(engine) as session:
        assert session.scalar(select(HarvestOutbox)).status == "pending"
    publisher = Publisher()
    assert service.dispatch_ready(publisher) == 1
    job_id = publisher.messages[0][0]["job_id"]
    assert service.process_job(str(job_id), worker_id="one") == "completed"
    assert service.process_job(str(job_id), worker_id="two") == "completed"
    service.finalize_if_terminal(run_id)
    assert service.manifest(run_id)["status"] == "completed"
    with Session(engine) as session:
        assert len(list(session.scalars(select(HarvestArtifact)))) == 1


def test_content_deduplicates_within_source_product_but_paths_include_source(
    engine,
) -> None:
    s3 = FakeS3()
    service = HarvestService(
        engine,
        config(max_total_bytes=20),
        http_client=client_for(b"same"),
        s3_client=s3,
    )
    first = service.plan([item("Human", version="20260919")])
    service.mark_running(first)
    first_job = service.manifest(first)["jobs"][0]["job_id"]
    service.process_job(first_job, worker_id="one")
    service.finalize_if_terminal(first)
    second = service.plan([item("Human", version="20260920")])
    service.mark_running(second)
    second_job = service.manifest(second)["jobs"][0]["job_id"]
    service.process_job(second_job, worker_id="two")
    service.finalize_if_terminal(second)
    with Session(engine) as session:
        assert len(list(session.scalars(select(HarvestBlob)))) == 1
        assert len(list(session.scalars(select(HarvestArtifact)))) == 2
    # One blob plus two per-run manifests. The second body reused the blob.
    assert s3.uploads == 3
    assert object_key(
        "harvest", "a", "gmt", "1", "Human", "x.gmt", "0" * 64
    ).startswith("harvest/a/")
    assert object_key(
        "harvest", "b", "gmt", "1", "Human", "x.gmt", "0" * 64
    ).startswith("harvest/b/")


def test_dedup_catalog_restores_a_missing_s3_blob(engine) -> None:
    s3 = FakeS3()
    service = HarvestService(
        engine,
        config(),
        http_client=client_for(b"data"),
        s3_client=s3,
    )
    first = service.plan([item("Human")])
    service.mark_running(first)
    service.process_job(service.manifest(first)["jobs"][0]["job_id"], worker_id="one")
    artifact = service.manifest(first)["jobs"][0]["artifact"]
    del s3.objects[(artifact["bucket"], artifact["key"])]

    second = service.plan([item("Human")])
    service.mark_running(second)
    service.process_job(service.manifest(second)["jobs"][0]["job_id"], worker_id="two")
    assert (artifact["bucket"], artifact["key"]) in s3.objects


def test_header_and_streaming_body_limits() -> None:
    header_client = client_for(b"0123456789")
    with pytest.raises(DownloadLimitExceeded):
        download_bounded(header_client, "http://fixture/file", max_bytes=5)

    class NoLength(httpx.SyncByteStream):
        def __iter__(self):
            yield b"123"
            yield b"456"

    streaming = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=NoLength())
        )
    )
    with pytest.raises(DownloadLimitExceeded):
        download_bounded(streaming, "http://fixture/file", max_bytes=5)


def test_retry_failure_then_resume_resets_only_failed(engine) -> None:
    s3 = FakeS3()
    service = HarvestService(
        engine, config(), http_client=client_for(b"bad", status=500), s3_client=s3
    )
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    job_id = service.manifest(run_id)["jobs"][0]["job_id"]
    assert service.process_job(job_id, worker_id="one") == "queued"
    with Session(engine) as session:
        job = session.get(HarvestJob, job_id)
        job.next_attempt_at = datetime.now(UTC)
        session.commit()
    assert service.process_job(job_id, worker_id="two") == "failed"
    service.finalize_if_terminal(run_id)
    assert service.manifest(run_id)["status"] == "failed"
    assert service.resume(run_id) == 1
    current = service.manifest(run_id)["jobs"][0]
    assert current["status"] == "queued" and current["attempts"] == 0


def test_unknown_size_is_never_downloaded_and_finishes_with_skips(engine) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("GET must not occur for skipped unknown size")

    service = HarvestService(
        engine,
        config(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        s3_client=FakeS3(),
    )
    run_id = service.plan([item("Unknown", size=None)])
    service.mark_running(run_id)
    assert service.finalize_if_terminal(run_id) == "completed_with_skips"
    assert calls == 0


def test_planned_runs_cannot_dispatch_or_claim(engine) -> None:
    service = HarvestService(engine, config())
    run_id = service.plan([item("Unapproved")])
    job_id = service.manifest(run_id)["jobs"][0]["job_id"]
    publisher = Publisher()
    assert service.dispatch_ready(publisher) == 0
    assert service.claim_job(job_id, "worker") is None
    service.mark_running(run_id)
    assert service.dispatch_ready(publisher) == 1
    assert service.claim_job(job_id, "worker") is not None


def test_source_lock_cannot_be_stolen_even_for_same_run(engine) -> None:
    service = HarvestService(engine, config())
    run_id = service.plan([item("Human")])
    service.acquire_source_lock(run_id, "owner-one")
    with pytest.raises(SourceLocked):
        service.acquire_source_lock(run_id, "owner-two")


def test_stale_dispatched_job_gets_a_new_outbox_message(engine) -> None:
    service = HarvestService(engine, config(lease_seconds=2))
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    publisher = Publisher()
    service.dispatch_ready(publisher)
    with Session(engine) as session:
        job = session.scalar(select(HarvestJob).where(HarvestJob.run_id == run_id))
        job.updated_at = datetime.now(UTC) - timedelta(seconds=3)
        session.commit()
    assert service.recover_stale(run_id) == 1
    with Session(engine) as session:
        job = session.scalar(select(HarvestJob).where(HarvestJob.run_id == run_id))
        assert job.status == "queued"
        assert len(list(session.scalars(select(HarvestOutbox)))) == 2


def test_stale_worker_cannot_record_failure_over_new_owner(engine) -> None:
    service = HarvestService(engine, config())
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    job_id = service.manifest(run_id)["jobs"][0]["job_id"]
    assert service.claim_job(job_id, "old-owner") is not None
    with Session(engine) as session:
        job = session.get(HarvestJob, job_id)
        job.lease_owner = "replacement-owner"
        session.commit()
    assert (
        service._record_failure(job_id, "old-owner", RuntimeError("late"))
        == "in_progress"
    )
    assert service.manifest(run_id)["jobs"][0]["error"] is None


def test_conditional_raw_download_and_retry_classification() -> None:
    observed: dict[str, str] = {}

    def good(request: httpx.Request) -> httpx.Response:
        observed.update(request.headers)
        return httpx.Response(
            200,
            headers={"Content-Length": "4", "ETag": '"etag"'},
            stream=httpx.ByteStream(b"data"),
        )

    client = httpx.Client(transport=httpx.MockTransport(good))
    body = download_bounded(client, "http://fixture/file", max_bytes=4, etag='"etag"')
    assert body.file.read() == b"data"
    body.close()
    assert observed["if-match"] == '"etag"'
    assert observed["accept-encoding"] == "identity"

    changed = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"Content-Length": "4", "ETag": '"different"'},
                stream=httpx.ByteStream(b"data"),
            )
        )
    )
    with pytest.raises(PermanentDownloadError):
        download_bounded(changed, "http://fixture/file", max_bytes=4, etag='"etag"')

    throttled = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                503, headers={"Retry-After": "17"}, stream=httpx.ByteStream(b"")
            )
        )
    )
    with pytest.raises(RetryableDownloadError) as raised:
        download_bounded(throttled, "http://fixture/file", max_bytes=4)
    assert raised.value.retry_after == 17


def test_uploaded_object_is_reused_after_crash_before_catalog_update() -> None:
    s3 = FakeS3()
    first = download_bounded(client_for(b"data"), "http://fixture/file", max_bytes=4)
    key = object_key(
        "harvest",
        "wikipathways",
        "gmt",
        "20260920",
        "Human",
        "x.gmt",
        first.sha256,
    )
    assert upload_immutable(s3, bucket="test", key=key, body=first) is True
    first.close()

    retry = download_bounded(client_for(b"data"), "http://fixture/file", max_bytes=4)
    assert upload_immutable(s3, bucket="test", key=key, body=retry) is False
    retry.close()
    assert s3.uploads == 1


def test_resume_writes_new_immutable_manifest_revision(engine) -> None:
    state = {"status": 404}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["status"] == 404:
            return httpx.Response(404, stream=httpx.ByteStream(b""))
        return httpx.Response(
            200,
            headers={"Content-Length": "4", "ETag": '"etag"'},
            stream=httpx.ByteStream(b"data"),
        )

    s3 = FakeS3()
    service = HarvestService(
        engine,
        config(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        s3_client=s3,
    )
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    job_id = service.manifest(run_id)["jobs"][0]["job_id"]
    assert service.process_job(job_id, worker_id="one") == "failed"
    assert service.finalize_if_terminal(run_id) == "failed"
    failed_key = service.manifest(run_id)["manifest"]["key"]

    state["status"] = 200
    assert service.resume(run_id) == 1
    assert service.process_job(job_id, worker_id="two") == "completed"
    assert service.finalize_if_terminal(run_id) == "completed"
    final = service.manifest(run_id)
    assert final["manifest"]["key"] != failed_key
    assert [revision["status"] for revision in final["manifest_history"]] == [
        "failed",
        "completed",
    ]


def test_resume_does_not_reset_jobs_before_source_lock(engine) -> None:
    s3 = FakeS3()
    service = HarvestService(
        engine,
        config(),
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(404, stream=httpx.ByteStream(b""))
            )
        ),
        s3_client=s3,
    )
    run_id = service.plan([item("Human")])
    service.mark_running(run_id)
    job_id = service.manifest(run_id)["jobs"][0]["job_id"]
    service.process_job(job_id, worker_id="worker")
    service.finalize_if_terminal(run_id)
    service.acquire_source_lock(run_id, "blocker")

    with pytest.raises(SourceLocked):
        service.coordinate(run_id, Publisher(), resume_failed=True, timeout=0)
    manifest = service.manifest(run_id)
    assert manifest["status"] == "failed"
    assert manifest["jobs"][0]["status"] == "failed"
