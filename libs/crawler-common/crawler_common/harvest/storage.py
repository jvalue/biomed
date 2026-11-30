"""Bounded HTTP streaming and immutable S3 object storage."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import BinaryIO
from urllib.parse import quote

import httpx


class DownloadError(RuntimeError):
    pass


class DownloadLimitExceeded(DownloadError):
    pass


class PermanentDownloadError(DownloadError):
    pass


class RetryableDownloadError(DownloadError):
    def __init__(self, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(slots=True)
class DownloadedBody:
    file: BinaryIO
    size: int
    sha256: str

    def close(self) -> None:
        self.file.close()


def download_bounded(
    client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
    etag: str | None = None,
    last_modified: str | None = None,
    heartbeat: Callable[[], None] | None = None,
) -> DownloadedBody:
    """Stream one response into a temporary file and enforce the cap twice."""

    # Ownership transfers to DownloadedBody and the caller closes it.
    temporary = tempfile.TemporaryFile(mode="w+b")  # noqa: SIM115
    digest = hashlib.sha256()
    size = 0
    headers = {"Accept-Encoding": "identity"}
    strong_etag = etag if etag and not etag.strip().upper().startswith("W/") else None
    if strong_etag:
        headers["If-Match"] = strong_etag
    elif last_modified:
        headers["If-Unmodified-Since"] = last_modified
    try:
        with client.stream(
            "GET", url, headers=headers, follow_redirects=False
        ) as response:
            if response.status_code in {401, 403, 404, 412}:
                raise PermanentDownloadError(f"HTTP {response.status_code} for {url}")
            if response.status_code in {429, 503}:
                raise RetryableDownloadError(
                    f"HTTP {response.status_code} for {url}",
                    retry_after=_retry_after_seconds(
                        response.headers.get("retry-after")
                    ),
                )
            response.raise_for_status()
            content_encoding = response.headers.get(
                "content-encoding", "identity"
            ).lower()
            if content_encoding not in {"", "identity"}:
                raise PermanentDownloadError(
                    f"server ignored Accept-Encoding identity (got {content_encoding})"
                )
            response_etag = response.headers.get("etag")
            if etag and response_etag != etag:
                raise PermanentDownloadError("GET ETag differs from the planned ETag")
            response_modified = response.headers.get("last-modified")
            if not strong_etag and last_modified and response_modified != last_modified:
                raise PermanentDownloadError(
                    "GET Last-Modified differs from the planned validator"
                )
            header = response.headers.get("content-length")
            if header and header.isdigit() and int(header) > max_bytes:
                raise DownloadLimitExceeded(
                    f"Content-Length {header} exceeds {max_bytes}"
                )
            for chunk in response.iter_raw():
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise DownloadLimitExceeded(
                        f"response body exceeds {max_bytes} bytes"
                    )
                temporary.write(chunk)
                digest.update(chunk)
                if heartbeat:
                    heartbeat()
        temporary.seek(0)
        return DownloadedBody(temporary, size, digest.hexdigest())
    except Exception:
        temporary.close()
        raise


def _retry_after_seconds(value: str | None) -> int | None:
    if not value:
        return None
    if value.isdigit():
        return min(3600, int(value))
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return min(3600, max(0, int((parsed - datetime.now(UTC)).total_seconds())))
    except (TypeError, ValueError, OverflowError):
        return None


def object_key(
    prefix: str,
    source: str,
    product: str,
    version: str,
    organism: str,
    filename: str,
    sha256: str,
) -> str:
    parts = [
        prefix.strip("/"),
        source,
        product,
        version,
        quote(organism, safe="._-"),
        f"{sha256}-{quote(filename, safe='._-')}",
    ]
    return "/".join(part for part in parts if part)


def _is_missing(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    status = (response or {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = (response or {}).get("Error", {}).get("Code")
    return status == 404 or code in {"404", "NoSuchKey", "NotFound"}


def upload_immutable(
    client: object,
    *,
    bucket: str,
    key: str,
    body: DownloadedBody,
    content_type: str = "application/octet-stream",
) -> bool:
    """Upload unless an object with the same cryptographic identity exists.

    Returns ``True`` for a new upload and ``False`` for a verified cache hit.
    An object at the deterministic key without matching SHA metadata is treated
    as corruption and is never overwritten.
    """

    try:
        head = client.head_object(Bucket=bucket, Key=key)  # type: ignore[attr-defined]
    except Exception as exc:
        if not _is_missing(exc):
            raise
    else:
        metadata = {str(k).lower(): str(v) for k, v in head.get("Metadata", {}).items()}
        if (
            metadata.get("sha256") == body.sha256
            and int(head.get("ContentLength", -1)) == body.size
        ):
            return False
        raise DownloadError(f"immutable object collision at s3://{bucket}/{key}")

    body.file.seek(0)
    client.upload_fileobj(  # type: ignore[attr-defined]
        body.file,
        bucket,
        key,
        ExtraArgs={"Metadata": {"sha256": body.sha256}, "ContentType": content_type},
    )
    return True


def put_manifest_immutable(
    client: object, *, bucket: str, key: str, payload: bytes, sha256: str
) -> bool:
    try:
        head = client.head_object(Bucket=bucket, Key=key)  # type: ignore[attr-defined]
    except Exception as exc:
        if not _is_missing(exc):
            raise
    else:
        metadata = {str(k).lower(): str(v) for k, v in head.get("Metadata", {}).items()}
        if metadata.get("sha256") == sha256 and int(
            head.get("ContentLength", -1)
        ) == len(payload):
            return False
        raise DownloadError(f"immutable manifest collision at s3://{bucket}/{key}")
    client.put_object(  # type: ignore[attr-defined]
        Bucket=bucket,
        Key=key,
        Body=payload,
        ContentType="application/json",
        Metadata={"sha256": sha256},
    )
    return True
