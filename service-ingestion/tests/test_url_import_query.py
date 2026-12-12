"""Query strings choose which document a URL import fetches and stores.

The initial GET must keep the caller's query and percent-encoding. A later
query-only redirect replaces that query and keeps the path. This is not the
redirect that adds ``?download=1`` onto a path that had no query.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_HOST = "query.lookup.invalid"
_PUBLIC = "93.184.216.34"
_MARKER_KEPT = "DOC_MARKER_query_kept"
_MARKER_OLD = "DOC_MARKER_query_old"
_MARKER_NEW = "DOC_MARKER_query_replaced"
_URL_KEPT = f"https://{_HOST}/docs/page?id={_MARKER_KEPT}&name=a%2Fb"
_URL_OLD = f"https://{_HOST}/docs/page?id={_MARKER_OLD}&name=a%2Fb"
_URL_NEW = f"https://{_HOST}/docs/page?id={_MARKER_NEW}"


def mock_s3():
    return MagicMock()


class _Response:
    def __init__(self, body: bytes, *, status_code: int = 200, headers: dict | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/plain; charset=utf-8"}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def raise_for_status(self) -> None:
        return None

    async def aread(self) -> bytes:
        return self._body

    async def aiter_bytes(self):
        yield self._body


class _Client:
    def __init__(self, responses: list[_Response]) -> None:
        self.requests: list[tuple[str, str]] = []
        self._responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _Response:
        self.requests.append((method, url))
        return self._responses.pop(0)


def _dns_factory(calls: list[tuple[object, object]]):
    def _dns(host, port, *_args, **_kwargs):
        calls.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC, 0))]

    return _dns


def _post_import(s3, url: str, responses: list[_Response]):
    from app.main import app

    holder: dict[str, _Client] = {}
    dns_calls: list[tuple[object, object]] = []

    def _client(*_args, **_kwargs):
        client = _Client(responses)
        holder["client"] = client
        return client

    with patch(
        "app.url_import.socket.getaddrinfo", side_effect=_dns_factory(dns_calls)
    ) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, dns_calls, holder["client"], pub, idx


def _assert_stored_text(s3, idx, marker: str) -> None:
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == marker.encode("ascii")
    idx.assert_called_once()
    assert idx.call_args.args[2] == marker


def test_import_url_keeps_query_and_percent_encoding_on_the_get():
    """The fetched document is the one selected by the original query."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_KEPT,
        [_Response(_MARKER_KEPT.encode("ascii"))],
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert dns_calls == [(_HOST, None)]
    assert gai.call_count == 1
    assert client.requests == [("GET", _URL_KEPT)]
    parsed = urlparse(client.requests[0][1])
    assert parsed.query == f"id={_MARKER_KEPT}&name=a%2Fb"
    assert "%2F" in parsed.query
    _assert_stored_text(s3, idx, _MARKER_KEPT)
    pub.assert_called_once()


def test_import_url_query_redirect_replaces_the_original_query():
    """A query-only Location replaces the caller's query and keeps the path."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_OLD,
        [
            _Response(
                b"DOC_MARKER_query_old_body",
                status_code=302,
                headers={"location": f"?id={_MARKER_NEW}"},
            ),
            _Response(_MARKER_NEW.encode("ascii")),
        ],
    )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert dns_calls == [(_HOST, None), (_HOST, None)]
    assert gai.call_count == 2
    assert client.requests == [("GET", _URL_OLD), ("GET", _URL_NEW)]
    assert _MARKER_OLD not in urlparse(client.requests[1][1]).query
    assert "a%2Fb" not in client.requests[1][1]
    _assert_stored_text(s3, idx, _MARKER_NEW)
    pub.assert_called_once()
