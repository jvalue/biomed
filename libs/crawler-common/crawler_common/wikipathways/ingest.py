"""Import one verified WikiPathways GMT snapshot into the query database."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from contextlib import closing
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Engine, delete, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.schema import CreateSchema

from crawler_common.database.database import get_database_url_from_env, init_database
from crawler_common.s3.client import create_s3_client

from .gmt import normalize_organism, read_gmt
from .tables import SCHEMA, gmt_import, metadata, pathway, pathway_gene

MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_GMT_BYTES = 20 * 1024 * 1024


def _read_verified(
    s3: Any, reference: dict[str, str], max_bytes: int, expected_size: int | None = None
) -> bytes:
    digest = reference["sha256"]
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Object reference must have a SHA-256 digest")
    if expected_size is not None and not 0 < expected_size <= max_bytes:
        raise ValueError("GMT size is outside the import limit")
    result = s3.get_object(Bucket=reference["bucket"], Key=reference["key"])
    with closing(result["Body"]) as body:
        size = result["ContentLength"]
        if not 0 < size <= max_bytes or (
            expected_size is not None and size != expected_size
        ):
            raise ValueError("Object size is outside the expected bounds")
        data = body.read(size + 1)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Object bytes do not match the harvest digest")
    return data


def import_manifest(
    engine: Engine, s3: Any, manifest_ref: dict[str, str], requested_organism: str
) -> dict[str, object]:
    organism = normalize_organism(requested_organism)
    if not organism:
        raise ValueError("An organism must be selected for GMT import")
    manifest = json.loads(_read_verified(s3, manifest_ref, MAX_MANIFEST_BYTES))
    if (
        manifest["schema"] != 1
        or manifest["source"] != "wikipathways"
        or manifest["status"] not in {"completed", "completed_with_skips"}
    ):
        raise ValueError("Expected a finalized WikiPathways manifest")
    matching = [
        job
        for job in manifest["jobs"]
        if job["product"] == "gmt" and normalize_organism(job["organism"]) == organism
    ]
    if len(matching) != 1 or matching[0]["status"] != "completed":
        raise ValueError(f"Expected exactly one completed GMT artifact for {organism}")
    job = matching[0]
    ref = job["artifact"]
    if ref["bucket"] != manifest_ref["bucket"]:
        raise ValueError("GMT and manifest must belong to the same bucket")
    if not re.fullmatch(r"[0-9]{8}", job["version"]):
        raise ValueError("Expected an eight-digit WikiPathways release date")
    release = date.fromisoformat(job["version"])
    completed_at = datetime.fromisoformat(manifest["completed_at"])
    if completed_at.tzinfo is None:
        raise ValueError("Harvest completion timestamp must include a time zone")
    run_id = str(UUID(manifest["run_id"]))
    data = _read_verified(
        s3, {**ref, "sha256": job["sha256"]}, MAX_GMT_BYTES, job["actual_size"]
    )
    entries = read_gmt(data, organism)

    snapshot = insert(gmt_import).values(
        organism=organism,
        release=release,
        completed_at=completed_at,
        run_id=run_id,
        bucket=ref["bucket"],
        object_key=ref["key"],
        sha256=job["sha256"],
    )
    upsert = snapshot.on_conflict_do_update(
        index_elements=[gmt_import.c.organism],
        set_={
            name: snapshot.excluded[name]
            for name in (
                "release",
                "completed_at",
                "run_id",
                "bucket",
                "object_key",
                "sha256",
            )
        },
        where=tuple_(gmt_import.c.release, gmt_import.c.completed_at)
        < tuple_(snapshot.excluded.release, snapshot.excluded.completed_at),
    ).returning(gmt_import.c.organism)

    with engine.begin() as conn:
        # Serialize first-time DDL before PostgreSQL checks for existing tables.
        conn.exec_driver_sql(
            "SELECT pg_advisory_xact_lock(hashtext('crawler_common.wikipathways'))"
        )
        conn.execute(CreateSchema(SCHEMA, if_not_exists=True))
        metadata.create_all(conn)
        applied = conn.execute(upsert).scalar_one_or_none() is not None
        if applied:
            # The FK cascades removal of memberships. Readers see the previous
            # or new snapshot because all changes commit in the same transaction.
            conn.execute(delete(pathway).where(pathway.c.organism == organism))
            conn.execute(
                pathway.insert(),
                [
                    {
                        "organism": organism,
                        "wpid": entry.wpid,
                        "name": entry.name,
                        "revision": entry.revision,
                    }
                    for entry in entries
                ],
            )
            members = [
                {"organism": organism, "wpid": entry.wpid, "gene_id": gene_id}
                for entry in entries
                for gene_id in entry.gene_ids
            ]
            if members:
                conn.execute(pathway_gene.insert(), members)

    return {
        "status": "imported" if applied else "unchanged_or_stale",
        "organism": organism,
        "release": release.isoformat(),
        "run_id": run_id,
        "pathway_count": len(entries),
        "membership_count": sum(len(entry.gene_ids) for entry in entries),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest-ref", required=True, help="JSON with bucket, key and sha256"
    )
    parser.add_argument("--organism", required=True)
    args = parser.parse_args()
    try:
        ref = json.loads(args.manifest_ref)
        if not isinstance(ref, dict) or not all(
            isinstance(ref.get(name), str) and ref[name]
            for name in ("bucket", "key", "sha256")
        ):
            raise ValueError(
                "Expected bucket, key and sha256 in the manifest reference"
            )
        endpoint = os.environ["S3_ENDPOINT_URL"]
        engine = init_database(get_database_url_from_env())
        try:
            result = import_manifest(
                engine,
                create_s3_client(endpoint, timeout_seconds=30),
                ref,
                args.organism,
            )
        finally:
            engine.dispose()
    except (ValueError, KeyError) as exc:
        parser.exit(2, f"WikiPathways import failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
