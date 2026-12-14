"""Protocol-relative redirects inherit the current scheme and are fetched on the new host.

`Location: //host/path` is not a path on the original host. https stays https and
http stays http. The new host is resolved again. This is not a rejection of
`//127.0.0.1`, and it is not an absolute `https://other-host/...` Location.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_START_HOST = "scheme.lookup.invalid"
_NEXT_HOST = "scheme-next.lookup.invalid"
_PUBLIC = "93.184.216.34"

_MARKER_HTTPS = "DOC_MARKER_scheme_relative_https"
_MARKER_HTTP = "DOC_MARKER_scheme_relative_http"
_MARKER_HTTPS_OLD = "DOC_MARKER_scheme_relative_https_old"
_MARKER_HTTP_OLD = "DOC_MARKER_scheme_relative_http_old"

_URL_HTTPS_START = f"https://{_START_HOST}/docs/page"
_URL_HTTP_START = f"http://{_START_HOST}/docs/page"
_URL_HTTPS_NEXT = f"https://{_NEXT_HOST}/landed/{_MARKER_HTTPS}"
_URL_HTTP_NEXT = f"http://{_NEXT_HOST}/landed/{_MARKER_HTTP}"
_LOCATION_HTTPS = f"//{_NEXT_HOST}/landed/{_MARKER_HTTPS}"
_LOCATION_HTTP = f"//{_NEXT_HOST}/landed/{_MARKER_HTTP}"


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

    return response, gai, dns_calls, holder.get("client"), pub, idx


def _assert_imported_text(response, s3, idx, pub, marker: str) -> None:
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == marker.encode("ascii")
    idx.assert_called_once()
    assert idx.call_args.args[2] == marker
    pub.assert_called_once()


def _assert_scheme_relative_redirect(
    *,
    start_url: str,
    location: str,
    next_url: str,
    old_marker: str,
    marker: str,
) -> None:
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        start_url,
        [
            _Response(
                old_marker.encode("ascii"),
                status_code=302,
                headers={"location": location},
            ),
            _Response(marker.encode("ascii")),
        ],
    )

    _assert_imported_text(response, s3, idx, pub, marker)
    assert old_marker not in idx.call_args.args[2]
    assert dns_calls == [(_START_HOST, None), (_NEXT_HOST, None)]
    assert gai.call_count == 2
    for host, port in dns_calls:
        assert port is None
        assert not str(host).startswith("//")
        assert marker not in str(host)
    assert client is not None
    assert client.requests == [("GET", start_url), ("GET", next_url)]
    parsed = urlparse(client.requests[1][1])
    assert parsed.scheme == urlparse(start_url).scheme
    assert parsed.hostname == _NEXT_HOST
    assert parsed.port is None
    assert parsed.username is None
    assert parsed.path == f"/landed/{marker}"


def test_import_url_https_protocol_relative_redirect_keeps_https():
    """`//host/path` after an https document inherits https and is resolved on that host."""
    _assert_scheme_relative_redirect(
        start_url=_URL_HTTPS_START,
        location=_LOCATION_HTTPS,
        next_url=_URL_HTTPS_NEXT,
        old_marker=_MARKER_HTTPS_OLD,
        marker=_MARKER_HTTPS,
    )


def test_import_url_http_protocol_relative_redirect_stays_http():
    """`//host/path` after an http document stays http and is not upgraded to https."""
    _assert_scheme_relative_redirect(
        start_url=_URL_HTTP_START,
        location=_LOCATION_HTTP,
        next_url=_URL_HTTP_NEXT,
        old_marker=_MARKER_HTTP_OLD,
        marker=_MARKER_HTTP,
    )
