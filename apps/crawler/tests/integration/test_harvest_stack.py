"""Opt-in checks against the isolated compose.harvest.yaml services.

Set HARVEST_INTEGRATION=1 after starting the infrastructure and building images.
No public dataset downloads occur in this test.
"""

import hashlib
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import boto3
import httpx
import pika
import pytest
from crawler_common.models.db import Base, FTPDiscoveryEntry, FTPDiscoveryRun
from crawler_common.wikipathways.ingest import import_manifest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

pytestmark = pytest.mark.skipif(
    os.getenv("HARVEST_INTEGRATION") != "1",
    reason="requires explicit opt-in and the isolated local Compose stack",
)
ROOT = Path(__file__).resolve().parents[4]
SOURCE = "http://127.0.0.1:18081"
DATABASE = "postgresql+psycopg2://harvest:local-harvest@127.0.0.1:15436/harvest"
RABBIT = "amqp://harvest:local-harvest@127.0.0.1:15673/"
GRAPHQL = "http://127.0.0.1:18083/graphql"


def cli(*args):
    command = [
        "docker",
        "compose",
        "-f",
        "compose.harvest.yaml",
        "run",
        "--rm",
        "--no-deps",
        "crawler",
        *args,
    ]
    result = subprocess.run(
        command, cwd=ROOT, capture_output=True, text=True, timeout=90, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def object_identities(manifest):
    return {
        row["filename"]: (row["artifact"]["key"], row["sha256"])
        for row in manifest["jobs"]
        if row["status"] == "completed"
    }


def pathways_by_gene(gene_id):
    response = (
        httpx.post(
            GRAPHQL,
            json={
                "query": """
                query ($geneId: String!) {
                    wikiPathways(organism: "Small species", geneId: $geneId) {
                        wpid name revision release runId
                    }
                }
            """,
                "variables": {"geneId": gene_id},
            },
        )
        .raise_for_status()
        .json()
    )
    assert not response.get("errors"), response
    return response["data"]["wikiPathways"]


def verify_gmt_import(s3, first, changed):
    engine = create_engine(DATABASE)
    try:
        assert (
            import_manifest(engine, s3, first["manifest"], "Small_species")["status"]
            == "imported"
        )
        assert pathways_by_gene("201") == [
            {
                "wpid": "WP1",
                "name": "Example Pathway",
                "revision": "1",
                "release": "2026-09-10",
                "runId": first["run_id"],
            }
        ]
        assert (
            import_manifest(engine, s3, first["manifest"], "Small species")["status"]
            == "unchanged_or_stale"
        )
        assert (
            import_manifest(engine, s3, changed["manifest"], "Small species")["status"]
            == "imported"
        )
        assert (
            import_manifest(engine, s3, first["manifest"], "Small species")["status"]
            == "unchanged_or_stale"
        )
        assert pathways_by_gene("201") == []
        hits = pathways_by_gene("202")
        assert [(hit["wpid"], hit["revision"], hit["runId"]) for hit in hits] == [
            ("WP1", "2", changed["run_id"])
        ]
        with pytest.raises(ValueError, match="exactly one completed GMT"):
            import_manifest(engine, s3, changed["manifest"], "Missing species")
        assert pathways_by_gene("202") == hits
    finally:
        engine.dispose()


def test_container_pipeline_versioning_skips_and_legacy_entrypoint(tmp_path):
    httpx.post(f"{SOURCE}/_version/1").raise_for_status()
    cli("init-db")
    cli("init-db")
    s3 = boto3.client(
        "s3",
        endpoint_url="http://127.0.0.1:19010",
        aws_access_key_id="local-harvest",
        aws_secret_access_key="local-harvest-secret",
        region_name="eu-central-1",
    )
    planned = cli("plan")
    untouched = cli("plan")
    assert planned["status"] == "planned"
    log_path = tmp_path / "worker.log"
    worker_name = f"biomed-wikipathways-check-{uuid.uuid4().hex[:12]}"
    with log_path.open("w+") as log:
        worker = subprocess.Popen(
            [
                "docker",
                "compose",
                "-f",
                "compose.harvest.yaml",
                "run",
                "--rm",
                "--no-deps",
                "--name",
                worker_name,
                "worker",
                "worker",
            ],
            cwd=ROOT,
            stdout=log,
            stderr=log,
            text=True,
        )
        try:
            first = cli("run", "--run-id", planned["run_id"], "--wait-seconds", "30")
            assert first["status"] == "completed_with_skips"
            assert first["counts"] == {"completed": 2, "skipped_large": 1}
            assert cli("status", "--run-id", untouched["run_id"])["status"] == "planned"
            assert (
                cli("status", "--run-id", untouched["run_id"])["counts"]["queued"] == 2
            )
            for row in first["jobs"]:
                if row["status"] == "completed":
                    stored = s3.get_object(
                        Bucket="harvest-local", Key=row["artifact"]["key"]
                    )["Body"].read()
                    assert hashlib.sha256(stored).hexdigest() == row["sha256"]
                else:
                    assert row["artifact"] is None
                    assert row["sha256"] is None
            stored_manifest = json.loads(
                s3.get_object(Bucket="harvest-local", Key=first["manifest"]["key"])[
                    "Body"
                ].read()
            )
            assert stored_manifest["status"] == "completed_with_skips"
            repeat = cli("run", "--wait-seconds", "30")
            assert object_identities(repeat) == object_identities(first)
            httpx.post(f"{SOURCE}/_version/2").raise_for_status()
            changed = cli("run", "--wait-seconds", "30")
            assert set(object_identities(first).values()).isdisjoint(
                object_identities(changed).values()
            )
            # Old versions remain readable after the changed snapshot.
            for key, digest in object_identities(first).values():
                stored = s3.get_object(Bucket="harvest-local", Key=key)["Body"].read()
                assert hashlib.sha256(stored).hexdigest() == digest
            requests = httpx.get(f"{SOURCE}/_requests").json()
            assert not any(
                item["method"] == "GET" and "Large_species" in item["path"]
                for item in requests
            )
            verify_gmt_import(s3, first, changed)

            # The same built downloader image must still process original jobs
            # through its original module and legacy tables/S3 path rules.
            engine = create_engine(DATABASE)
            Base.metadata.create_all(engine)
            filename = "wikipathways-20260910-gmt-Small_species.gmt"
            path = f"current/gmt/{filename}"
            with Session(engine) as session:
                run = FTPDiscoveryRun(
                    ftp_url="http://source:8080", db_name="compatibility"
                )
                session.add(run)
                session.flush()
                entry = FTPDiscoveryEntry(
                    run_id=run.id, path=path, is_dir=False, depth=1
                )
                session.add(entry)
                session.commit()
                run_id, entry_id = run.id, entry.id
            connection = pika.BlockingConnection(pika.URLParameters(RABBIT))
            channel = connection.channel()
            channel.queue_declare(queue="download-urls", durable=True)
            channel.basic_publish(
                "",
                "download-urls",
                json.dumps(
                    {
                        "url": f"http://source:8080/{path}",
                        "ftp_run_id": run_id,
                    }
                ),
                properties=pika.BasicProperties(delivery_mode=2),
            )
            connection.close()
            legacy = subprocess.Popen(
                [
                    "docker",
                    "compose",
                    "-f",
                    "compose.harvest.yaml",
                    "run",
                    "--rm",
                    "--no-deps",
                    "--name",
                    "biomed-wikipathways-legacy-check",
                    "--entrypoint",
                    "python",
                    "-e",
                    "S3_UPLOAD_PREFIX=legacy-compat",
                    "worker",
                    "-m",
                    "src.main",
                ],
                cwd=ROOT,
                stdout=log,
                stderr=log,
                text=True,
            )
            try:
                deadline = time.monotonic() + 30
                downloaded = False
                while time.monotonic() < deadline:
                    with Session(engine) as session:
                        downloaded = session.get(FTPDiscoveryEntry, entry_id).downloaded
                    if downloaded:
                        break
                    time.sleep(0.2)
                assert downloaded, (
                    "new downloader image did not complete original queue message"
                )
                s3.head_object(
                    Bucket="harvest-local", Key=f"legacy-compat/compatibility/{path}"
                )
            finally:
                subprocess.run(
                    ["docker", "stop", "-t", "2", "biomed-wikipathways-legacy-check"],
                    capture_output=True,
                    check=False,
                )
                legacy.wait(timeout=15)
                engine.dispose()
            assert worker.poll() is None, log_path.read_text()
        finally:
            # Keep the consumer alive across slow container startup, then stop
            # only this test's named container, including when an assertion fails.
            subprocess.run(
                ["docker", "stop", "-t", "2", worker_name],
                capture_output=True,
                check=False,
                timeout=15,
            )
            worker.wait(timeout=15)
            log.flush()
