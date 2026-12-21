"""Environment and CLI configuration for harvesting."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace

from sqlalchemy.engine import URL

from crawler_common.database.database import get_database_url_from_env


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return value


@dataclass(frozen=True, slots=True)
class HarvestConfig:
    database_url: str | URL
    source_base_url: str = "https://data.wikipathways.org/current"
    queue_name: str = "harvest-downloads.v1"
    rabbitmq_url: str | None = None
    s3_endpoint_url: str | None = None
    s3_bucket: str = "biomed"
    s3_prefix: str = "harvest"
    max_file_bytes: int = 1_048_576
    max_total_bytes: int = 20_971_520
    max_attempts: int = 5
    request_timeout: int = 30
    lease_seconds: int = 300

    @classmethod
    def from_env(cls, **overrides: object) -> HarvestConfig:
        database_url: str | URL = (
            os.getenv("HARVEST_DATABASE_URL") or get_database_url_from_env()
        )
        config = cls(
            database_url=database_url,
            source_base_url=os.getenv(
                "WIKIPATHWAYS_BASE_URL", "https://data.wikipathways.org/current"
            ).rstrip("/"),
            queue_name=os.getenv("HARVEST_QUEUE", "harvest-downloads.v1"),
            rabbitmq_url=os.getenv("RABBITMQ_URL"),
            s3_endpoint_url=os.getenv("S3_ENDPOINT_URL"),
            s3_bucket=os.getenv("S3_BUCKET", "biomed"),
            s3_prefix=os.getenv("S3_UPLOAD_PREFIX", "harvest").strip("/"),
            max_file_bytes=_positive_int("HARVEST_MAX_FILE_BYTES", 1_048_576),
            max_total_bytes=_positive_int("HARVEST_MAX_TOTAL_BYTES", 20_971_520),
            max_attempts=_positive_int("HARVEST_MAX_ATTEMPTS", 5),
            request_timeout=_positive_int("HARVEST_HTTP_TIMEOUT", 30),
            lease_seconds=_positive_int("HARVEST_LEASE_SECONDS", 300),
        )
        supplied = {key: value for key, value in overrides.items() if value is not None}
        return replace(config, **supplied)
