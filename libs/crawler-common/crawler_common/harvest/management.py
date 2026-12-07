"""Optional best-effort management-backend metrics."""

from __future__ import annotations

import asyncio
import logging
import os
from urllib.parse import quote

from crawler_common.http_client import HttpClient

logger = logging.getLogger(__name__)


def report_management(manifest: dict[str, object]) -> None:
    """Report one snapshot when all identity/config variables are present."""

    base_url = os.getenv("MANAGEMENT_BACKEND_URL")
    api_key = os.getenv("API_KEY") or os.getenv("MANAGEMENT_API_KEY")
    run_name = os.getenv("CRAWLER_RUN_NAME")
    namespace = os.getenv("CRAWLER_RUN_NAMESPACE") or os.getenv("NAMESPACE")
    if not all((base_url, api_key, run_name, namespace)):
        return
    try:
        asyncio.run(
            _send(
                base_url=str(base_url),
                api_key=str(api_key),
                run_name=str(run_name),
                namespace=str(namespace),
                manifest=manifest,
            )
        )
    except Exception:
        logger.warning("management metrics could not be reported", exc_info=True)


async def _send(
    *,
    base_url: str,
    api_key: str,
    run_name: str,
    namespace: str,
    manifest: dict[str, object],
) -> None:
    jobs = list(manifest.get("jobs", []))
    selected = [
        job for job in jobs if not str(job.get("status", "")).startswith("skipped_")
    ]
    completed = [job for job in selected if job.get("status") == "completed"]
    total_bytes = sum(int(job.get("expected_size") or 0) for job in selected)
    downloaded_bytes = sum(int(job.get("actual_size") or 0) for job in completed)
    progress = round(100 * len(completed) / len(selected)) if selected else 100
    started_at = manifest.get("started_at") or manifest.get("created_at")
    root = (
        f"/api/v1/crawler-runs/{quote(namespace, safe='')}/{quote(run_name, safe='')}"
    )
    client = HttpClient(timeout=10)
    await client.call_api_endpoint(
        base_url=base_url,
        endpoint=f"{root}/metrics",
        api_key=api_key,
        method="POST",
        json_body={
            "progress": progress,
            "crawledDataSets": len(completed),
            "cacheHits": 0,
            "runStartedAt": started_at,
        },
    )
    await client.call_api_endpoint(
        base_url=base_url,
        endpoint=f"{root}/download-metrics",
        api_key=api_key,
        method="POST",
        json_body={
            "totalDatasetsToDownload": len(selected),
            "downloadedDatasets": len(completed),
            "totalGBToDownload": total_bytes / 1_000_000_000,
            "downloadedGB": downloaded_bytes / 1_000_000_000,
            "runStartedAt": started_at,
        },
    )
