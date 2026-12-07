"""Characterize the existing downloader contract before adding a new entrypoint.

Some legacy behavior (notably error markers) is deliberately preserved here;
new harvest workers must not silently change existing callers' behavior.
"""

import importlib
import io
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest
from crawler_common.models.db import Base, FTPDiscoveryEntry, FTPDiscoveryRun
from crawler_common.queue import rabbitmq
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

legacy = importlib.import_module("downloader_general.src.main")


@pytest.fixture
def legacy_runtime(monkeypatch, tmp_path):
    for key in (
        "DRY_RUN_URLS",
        "DRY_RUN_FILE",
        "CRAWL_DB_NAME",
        "RABBITMQ_QUEUE",
        "DOWNLOAD_DEBUG_LARGE_FILE_MODE",
        "DOWNLOAD_DEBUG_MAX_FILES_PER_FOLDER",
        "DOWNLOAD_DEBUG_LARGE_FILE_THRESHOLD_MB",
        "S3_UPLOAD_PREFIX",
        "S3_DEBUG_PREFIX",
        "DOWNLOAD_CHUNK_SIZE_BYTES",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DOWNLOAD_DESTINATION_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("S3_BUCKET", "legacy-data")
    monkeypatch.setenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
    monkeypatch.setenv("DOWNLOAD_TIMEOUT_SECONDS", "30")
    monkeypatch.setattr(legacy, "load_dotenv", lambda *args, **kwargs: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(legacy, "get_database_url_from_env", lambda *args: "sqlite://")
    monkeypatch.setattr(legacy, "init_database", lambda *args, **kwargs: engine)
    objects = []

    def put_object(**kwargs):
        body = kwargs["Body"]
        objects.append(
            {**kwargs, "Body": body.read() if hasattr(body, "read") else body}
        )

    monkeypatch.setattr(
        legacy,
        "create_s3_client",
        lambda **kwargs: SimpleNamespace(put_object=put_object),
    )
    requests = []
    consume_options = {}
    runtime = SimpleNamespace(
        engine=engine,
        objects=objects,
        requests=requests,
        messages=[],
        response=b"legacy data",
        advertised_size=None,
        failure=None,
        consume_options=consume_options,
        download_dir=tmp_path / "downloads",
    )

    class Response(io.BytesIO):
        @property
        def headers(self):
            size = runtime.advertised_size
            return {
                "Content-Length": str(
                    size if size is not None else len(runtime.response)
                )
            }

    def urlopen(url, timeout):
        requests.append((url, timeout))
        if runtime.failure:
            raise runtime.failure
        return Response(runtime.response)

    def consume(**kwargs):
        consume_options.update(kwargs)
        for url, run_id in runtime.messages:
            kwargs["on_download_url"](url, run_id)

    monkeypatch.setattr(legacy, "urlopen", urlopen)
    monkeypatch.setattr(legacy, "consume_download_urls", consume)
    yield runtime
    engine.dispose()


def add_legacy_file(runtime, path="/archive/file.xml", db_name="existing-source"):
    with Session(runtime.engine) as session:
        run = FTPDiscoveryRun(ftp_url="ftp://example.test", db_name=db_name)
        session.add(run)
        session.flush()
        entry = FTPDiscoveryEntry(run_id=run.id, path=path, is_dir=False, depth=1)
        session.add(entry)
        session.commit()
        return run.id, entry.id


@pytest.mark.parametrize("scheme", ["ftp", "https"])
def test_legacy_url_run_identity_paths_and_database_marking(legacy_runtime, scheme):
    rt = legacy_runtime
    run_id, entry_id = add_legacy_file(rt)
    url = f"{scheme}://example.test/archive/file.xml"
    rt.messages = [(url, str(run_id))]
    legacy.main()
    assert rt.consume_options["queue_name"] == "download-urls"
    assert rt.requests == [(url, 30)]
    assert rt.objects == [
        {
            "Bucket": "legacy-data",
            "Key": "downloader-files/existing-source/archive/file.xml",
            "Body": b"legacy data",
            "ContentType": "application/octet-stream",
        }
    ]
    assert not (rt.download_dir / "file.xml").exists()
    with Session(rt.engine) as session:
        assert session.get(FTPDiscoveryEntry, entry_id).downloaded


def test_legacy_message_without_run_id_uses_configured_prefix(
    legacy_runtime, monkeypatch
):
    rt = legacy_runtime
    _, entry_id = add_legacy_file(rt, path="archive/file.xml")
    monkeypatch.setenv("CRAWL_DB_NAME", "archive")
    monkeypatch.setenv("S3_UPLOAD_PREFIX", "custom")
    monkeypatch.setenv("RABBITMQ_QUEUE", "custom-existing-queue")
    rt.messages = [("https://example.test/archive/file.xml", None)]
    legacy.main()
    assert rt.objects[0]["Key"] == "custom/archive/file.xml"
    assert rt.consume_options["queue_name"] == "custom-existing-queue"
    with Session(rt.engine) as session:
        assert session.get(FTPDiscoveryEntry, entry_id).downloaded


@pytest.mark.parametrize("code", [401, 403, 404])
def test_legacy_client_error_marker_behavior_is_preserved(legacy_runtime, code):
    rt = legacy_runtime
    run_id, entry_id = add_legacy_file(rt)
    url = "https://example.test/archive/file.xml"
    rt.messages = [(url, run_id)]
    rt.failure = HTTPError(url, code, "fixture error", {}, None)
    legacy.main()
    assert (
        rt.objects[0]["Key"] == "downloader-debug/existing-source/archive/file.xml.txt"
    )
    assert b"size_bytes=0" in rt.objects[0]["Body"]
    with Session(rt.engine) as session:
        assert session.get(FTPDiscoveryEntry, entry_id).downloaded


@pytest.mark.parametrize(
    "failure",
    [
        URLError("fixture network failure"),
        HTTPError(
            "https://example.test/archive/file.xml", 503, "unavailable", {}, None
        ),
    ],
)
def test_legacy_retryable_error_does_not_mark_downloaded(legacy_runtime, failure):
    rt = legacy_runtime
    run_id, entry_id = add_legacy_file(rt)
    rt.messages = [("https://example.test/archive/file.xml", run_id)]
    rt.failure = failure
    with pytest.raises(SystemExit) as error:
        legacy.main()
    assert error.value.code == 1
    assert rt.objects == []
    with Session(rt.engine) as session:
        assert not session.get(FTPDiscoveryEntry, entry_id).downloaded


def test_legacy_large_file_debug_marker_is_opt_in(legacy_runtime, monkeypatch):
    rt = legacy_runtime
    monkeypatch.setenv("DOWNLOAD_DEBUG_LARGE_FILE_MODE", "true")
    monkeypatch.setenv("DOWNLOAD_DEBUG_LARGE_FILE_THRESHOLD_MB", "1")
    rt.advertised_size = 2 * 1024 * 1024
    rt.messages = [("https://example.test/archive/large.xml", None)]
    legacy.main()
    assert rt.objects[0]["Key"] == "downloader-debug/archive/large.xml.txt"
    assert not (rt.download_dir / "large.xml").exists()


def test_legacy_direct_url_mode_does_not_consume_rabbitmq(legacy_runtime, monkeypatch):
    rt = legacy_runtime
    monkeypatch.setenv("DRY_RUN_URLS", "https://example.test/small.xml")
    legacy.main()
    assert rt.consume_options == {}
    assert rt.objects[0]["Key"] == "downloader-files/small.xml"


def test_legacy_queue_accepts_original_messages_and_preserves_ack_contract(monkeypatch):
    messages = [
        b'{"url":"ftp://example.test/a","ftp_run_id":42}',
        b'{"url":"https://example.test/b"}',
        b'{"url":"https://example.test/fail"}',
        b'{"unrelated":"field"}',
        b"not-json",
    ]
    acks, nacks, calls = [], [], []
    options = {}

    class Channel:
        def queue_declare(self, **kwargs):
            options["declare"] = kwargs

        def basic_qos(self, **kwargs):
            options["qos"] = kwargs

        def basic_consume(self, **kwargs):
            self.callback = kwargs["on_message_callback"]

        def start_consuming(self):
            for index, body in enumerate(messages):
                self.callback(self, SimpleNamespace(delivery_tag=index), None, body)

        def basic_ack(self, **kwargs):
            acks.append(kwargs)

        def basic_nack(self, **kwargs):
            nacks.append(kwargs)

    channel = Channel()
    monkeypatch.setattr(
        rabbitmq.pika,
        "BlockingConnection",
        lambda config: SimpleNamespace(channel=lambda: channel),
    )

    def download(url, run_id):
        calls.append((url, run_id))
        if url.endswith("fail"):
            raise RuntimeError("fixture failure")

    rabbitmq.consume_download_urls(
        "amqp://guest:guest@localhost/", "download-urls", download
    )
    assert calls[:2] == [("ftp://example.test/a", 42), ("https://example.test/b", None)]
    assert options == {
        "declare": {"queue": "download-urls", "durable": True},
        "qos": {"prefetch_count": 1},
    }
    assert acks == [{"delivery_tag": i} for i in (0, 1, 3)]
    assert nacks == [
        {"delivery_tag": 2, "requeue": True},
        {"delivery_tag": 4, "requeue": False},
    ]
