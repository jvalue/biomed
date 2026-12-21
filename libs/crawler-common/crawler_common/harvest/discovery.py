"""Strict WikiPathways release discovery."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import unquote, urljoin, urlparse

import httpx

_FILENAME = re.compile(
    r"^wikipathways-(?P<version>\d{8})-(?P<product>gpml|gmt)-(?P<organism>[^/]+)\.(?P<extension>zip|gmt)$"
)
_EXTENSIONS = {"gpml": "zip", "gmt": "gmt"}


class DiscoveryError(RuntimeError):
    """The upstream listing could not be interpreted safely."""


@dataclass(frozen=True, slots=True)
class DiscoveredFile:
    source: str
    product: str
    version: str
    organism: str
    filename: str
    url: str
    size: int | None
    etag: str | None = None
    last_modified: str | None = None


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if name.lower() == "href" and value:
                self.hrefs.append(value)


def _same_listing_directory(listing_url: str, candidate_url: str) -> bool:
    listing = urlparse(listing_url)
    candidate = urlparse(candidate_url)
    if candidate.scheme not in {"http", "https"}:
        return False
    if (candidate.scheme, candidate.netloc) != (listing.scheme, listing.netloc):
        return False
    expected_directory = listing.path.rstrip("/") + "/"
    return (
        str(PurePosixPath(candidate.path).parent).rstrip("/") + "/"
        == expected_directory
    )


def _head_metadata(
    client: httpx.Client, url: str
) -> tuple[int | None, str | None, str | None]:
    try:
        response = client.head(
            url, headers={"Accept-Encoding": "identity"}, follow_redirects=False
        )
        if response.status_code < 200 or response.status_code >= 300:
            return None, None, None
        if response.headers.get("content-encoding", "identity").lower() not in {
            "",
            "identity",
        }:
            return (
                None,
                response.headers.get("etag"),
                response.headers.get("last-modified"),
            )
        raw_size = response.headers.get("content-length")
        size = int(raw_size) if raw_size is not None and raw_size.isdigit() else None
        return size, response.headers.get("etag"), response.headers.get("last-modified")
    except (httpx.HTTPError, ValueError):
        return None, None, None


def discover_wikipathways(
    base_url: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 30,
) -> list[DiscoveredFile]:
    """Discover exact GPML ZIP and GMT files from their current listings.

    Each format keeps the version encoded by its own observed filename.  The
    function never manufactures a corresponding version for the other format.
    """

    owned_client = client is None
    http = client or httpx.Client(
        timeout=timeout, headers={"User-Agent": "biomed-harvest/1"}
    )
    found: dict[str, DiscoveredFile] = {}
    try:
        for product in ("gpml", "gmt"):
            listing_url = f"{base_url.rstrip('/')}/{product}/"
            try:
                response = http.get(listing_url, follow_redirects=False)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise DiscoveryError(
                    f"could not read {product} listing: {exc}"
                ) from exc

            parser = _Links()
            try:
                parser.feed(response.text)
            except Exception as exc:
                raise DiscoveryError(f"malformed {product} listing") from exc

            valid_in_listing = 0
            for href in parser.hrefs:
                raw = urlparse(href)
                # Relative links must name a file directly.  Do not normalize
                # path traversal into an apparently safe directory.
                if not raw.scheme and not raw.netloc and "/" in raw.path:
                    continue
                exact_url = urljoin(listing_url, href)
                if not _same_listing_directory(listing_url, exact_url):
                    continue
                parsed = urlparse(exact_url)
                if parsed.query or parsed.fragment:
                    continue
                filename = unquote(PurePosixPath(parsed.path).name)
                match = _FILENAME.fullmatch(filename)
                if not match or match["product"] != product:
                    continue
                if match["extension"] != _EXTENSIONS[product]:
                    continue
                try:
                    version = match["version"]
                    date(int(version[:4]), int(version[4:6]), int(version[6:]))
                except ValueError:
                    continue
                valid_in_listing += 1
                size, etag, last_modified = _head_metadata(http, exact_url)
                found[exact_url] = DiscoveredFile(
                    source="wikipathways",
                    product=product,
                    version=match["version"],
                    organism=match["organism"],
                    filename=filename,
                    url=exact_url,
                    size=size,
                    etag=etag,
                    last_modified=last_modified,
                )
            if valid_in_listing == 0:
                raise DiscoveryError(
                    f"{product} listing contained no valid release files"
                )
    finally:
        if owned_client:
            http.close()

    return sorted(
        found.values(),
        key=lambda item: (item.product, item.version, item.organism, item.url),
    )
