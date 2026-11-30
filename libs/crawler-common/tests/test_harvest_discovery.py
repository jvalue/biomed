from __future__ import annotations

import httpx
import pytest
from crawler_common.harvest.discovery import DiscoveryError, discover_wikipathways


def test_discovery_keeps_each_formats_observed_release_and_filters_links() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        if request.method == "GET" and request.url.path == "/current/gpml/":
            return httpx.Response(
                200,
                text="""
                <a href="wikipathways-20260920-gpml-Homo_sapiens.zip">human</a>
                <a href="https://evil.invalid/wikipathways-20260920-gpml-Evil.zip">external</a>
                <a href="../gpml/wikipathways-20260920-gpml-Wrong.zip">other path</a>
                <a href="wikipathways-20260920-gmt-Wrong.gmt">wrong product</a>
                <a href="wikipathways-20261340-gpml-Bad_date.zip">bad date</a>
            """,
            )
        if request.method == "GET" and request.url.path == "/current/gmt/":
            return httpx.Response(
                200,
                text="""
                <a href="wikipathways-20260919-gmt-Mus_musculus.gmt">mouse</a>
                <a href="wikipathways-20260919-gmt-Bad.gmt?download=1">query</a>
            """,
            )
        if request.method == "HEAD":
            assert request.headers["accept-encoding"] == "identity"
            return httpx.Response(
                200,
                headers={
                    "Content-Length": "321",
                    "ETag": '"strong"',
                    "Last-Modified": "Sun, 20 Sep 2026 00:00:00 GMT",
                },
            )
        raise AssertionError(request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        files = discover_wikipathways("https://data.test/current", client=client)

    assert [(item.product, item.version, item.organism) for item in files] == [
        ("gmt", "20260919", "Mus_musculus"),
        ("gpml", "20260920", "Homo_sapiens"),
    ]
    assert all(item.size == 321 and item.etag == '"strong"' for item in files)
    assert len([entry for entry in seen if entry[0] == "HEAD"]) == 2


def test_discovery_marks_size_unknown_when_head_is_not_exact() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            product = request.url.path.rstrip("/").split("/")[-1]
            extension = "zip" if product == "gpml" else "gmt"
            return httpx.Response(
                200,
                text=f'<a href="wikipathways-20260920-{product}-Human.{extension}">x</a>',
            )
        return httpx.Response(405, headers={"Content-Length": "10"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        files = discover_wikipathways("http://fixture/current", client=client)
    assert [item.size for item in files] == [None, None]


def test_discovery_does_not_use_compressed_head_size() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            product = request.url.path.rstrip("/").split("/")[-1]
            extension = "zip" if product == "gpml" else "gmt"
            return httpx.Response(
                200,
                text=f'<a href="wikipathways-20260920-{product}-Human.{extension}">x</a>',
            )
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={"Content-Length": "1057", "Content-Encoding": "gzip"},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        files = discover_wikipathways("http://fixture/current", client=client)
    assert [item.size for item in files] == [None, None]


@pytest.mark.parametrize("failure", ["missing", "malformed"])
def test_discovery_rejects_missing_or_unusable_listings(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "missing":
            return httpx.Response(404)
        return httpx.Response(200, text="<html><a href='latest.zip'>latest</html>")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as client,
        pytest.raises(DiscoveryError),
    ):
        discover_wikipathways("http://fixture/current", client=client)
