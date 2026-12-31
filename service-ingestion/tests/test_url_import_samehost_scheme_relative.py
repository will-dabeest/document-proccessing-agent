"""A same-host protocol-relative Location inherits the scheme and replaces authority.

`Location: //samescheme.lookup.invalid/path` stays on the original host, keeps
the current scheme, and drops caller userinfo and the original port. A
cross-host protocol-relative Location changes host. A same-host absolute
Location already includes a scheme. This hop is the remaining case: the host
matches, so a change that reuses the original netloc would keep the caller
token and port, and a change that treats `//host/path` as a path would fetch
the wrong document.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_HOST = "samescheme.lookup.invalid"
_PUBLIC = "93.184.216.34"
_USER = "samescheme-user"
_TOKEN = "DOC_MARKER_samescheme_token"
_HTTPS_PORT = 8443
_HTTP_PORT = 8080

_MARKER_OLD = "DOC_MARKER_samescheme_old"
_MARKER_NEXT = "DOC_MARKER_samescheme_next"
_FRAG = "DOC_MARKER_samescheme_frag"
_MARKER_Q_OLD = "DOC_MARKER_samescheme_q_old"
_MARKER_Q_NEW = "DOC_MARKER_samescheme_q_new"
_MARKER_Q_NEXT = "DOC_MARKER_samescheme_q_next"
_FRAG_Q = "DOC_MARKER_samescheme_q_frag"
_MARKER_HTTP_OLD = "DOC_MARKER_samescheme_http_old"
_MARKER_HTTP_NEXT = "DOC_MARKER_samescheme_http_next"
_FRAG_HTTP = "DOC_MARKER_samescheme_http_frag"

_URL_HTTPS_START = (
    f"https://{_USER}:{_TOKEN}@{_HOST}:{_HTTPS_PORT}"
    f"/docs/page?id={_MARKER_OLD}&name=a%2Fb#{_FRAG}"
)
_LOCATION_HTTPS = f"//{_HOST}/landed/{_MARKER_NEXT}"
_URL_HTTPS_NEXT = f"https://{_HOST}/landed/{_MARKER_NEXT}"
_URL_HTTPS_Q_START = (
    f"https://{_USER}:{_TOKEN}@{_HOST}:{_HTTPS_PORT}"
    f"/docs/dir/page?id={_MARKER_Q_OLD}&name=a%2Fb#{_FRAG_Q}"
)
_LOCATION_HTTPS_Q = f"//{_HOST}/landed/file.txt?id={_MARKER_Q_NEW}"
_URL_HTTPS_Q_NEXT = f"https://{_HOST}/landed/file.txt?id={_MARKER_Q_NEW}"
_URL_HTTP_START = (
    f"http://{_USER}:{_TOKEN}@{_HOST}:{_HTTP_PORT}"
    f"/docs/page?id={_MARKER_HTTP_OLD}&name=a%2Fb#{_FRAG_HTTP}"
)
_LOCATION_HTTP = f"//{_HOST}/landed/{_MARKER_HTTP_NEXT}"
_URL_HTTP_NEXT = f"http://{_HOST}/landed/{_MARKER_HTTP_NEXT}"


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
    assert s3.upload_fileobj.call_count == 1
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == marker.encode("ascii")
    idx.assert_called_once()
    assert idx.call_args.args[2] == marker
    assert _TOKEN not in idx.call_args.args[2]
    pub.assert_called_once()


def _assert_samehost_scheme_relative(
    *,
    start_url: str,
    location: str,
    next_url: str,
    next_marker: str,
    old_body: str,
    start_scheme: str,
    start_port: int,
    required_in_next: tuple[str, ...],
    forbidden_in_next: tuple[str, ...],
) -> None:
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        start_url,
        [
            _Response(
                old_body.encode("ascii"),
                status_code=302,
                headers={"location": location},
            ),
            _Response(next_marker.encode("ascii")),
        ],
    )

    _assert_imported_text(response, s3, idx, pub, next_marker)
    assert old_body not in idx.call_args.args[2]
    assert dns_calls == [(_HOST, None), (_HOST, None)]
    assert gai.call_count == 2
    for host, port in dns_calls:
        blob = str(host)
        assert host == _HOST
        assert port is None
        assert _TOKEN not in blob
        assert _USER not in blob
        assert str(start_port) not in blob
        assert not blob.startswith("//")
        assert "@" not in blob
        assert "?" not in blob
        assert "#" not in blob
    assert client is not None
    assert client.requests == [("GET", start_url), ("GET", next_url)]

    first = urlparse(client.requests[0][1])
    followed = urlparse(client.requests[1][1])
    expected = urlparse(next_url)
    assert first.scheme == start_scheme
    assert first.hostname == _HOST
    assert first.username == _USER
    assert first.password == _TOKEN
    assert first.port == start_port
    assert followed.scheme == start_scheme
    assert followed.hostname == _HOST
    assert followed.port is None
    assert followed.username is None
    assert followed.password is None
    assert followed.path == expected.path
    assert followed.query == expected.query
    assert followed.fragment == ""
    assert client.requests[1][1].startswith(f"{start_scheme}://")
    assert not client.requests[1][1].startswith("//")
    assert f"//{_HOST}" not in client.requests[1][1].split("://", 1)[-1]
    for token in required_in_next:
        assert token in client.requests[1][1]
    for token in forbidden_in_next:
        assert token not in client.requests[1][1]
        assert token not in idx.call_args.args[2]


def test_import_url_https_samehost_protocol_relative_drops_userinfo_and_port():
    """`//host/path` after an https document stays https, same host, and drops authority extras."""
    _assert_samehost_scheme_relative(
        start_url=_URL_HTTPS_START,
        location=_LOCATION_HTTPS,
        next_url=_URL_HTTPS_NEXT,
        next_marker=_MARKER_NEXT,
        old_body=f"{_MARKER_OLD}_body",
        start_scheme="https",
        start_port=_HTTPS_PORT,
        required_in_next=(_HOST, f"/landed/{_MARKER_NEXT}"),
        forbidden_in_next=(
            _USER,
            _TOKEN,
            f":{_HTTPS_PORT}",
            _MARKER_OLD,
            "a%2Fb",
            "%2F",
            _FRAG,
            "/docs/page",
            "http://",
        ),
    )


def test_import_url_https_samehost_protocol_relative_keeps_location_query():
    """The Location query is fetched; the original userinfo, port, and query are not."""
    _assert_samehost_scheme_relative(
        start_url=_URL_HTTPS_Q_START,
        location=_LOCATION_HTTPS_Q,
        next_url=_URL_HTTPS_Q_NEXT,
        next_marker=_MARKER_Q_NEXT,
        old_body=f"{_MARKER_Q_OLD}_body",
        start_scheme="https",
        start_port=_HTTPS_PORT,
        required_in_next=(_HOST, "/landed/file.txt", f"id={_MARKER_Q_NEW}"),
        forbidden_in_next=(
            _USER,
            _TOKEN,
            f":{_HTTPS_PORT}",
            _MARKER_Q_OLD,
            "a%2Fb",
            "%2F",
            _FRAG_Q,
            "/docs/dir/page",
            "http://",
        ),
    )


def test_import_url_http_samehost_protocol_relative_stays_http():
    """`//host/path` after an http document stays http and drops caller userinfo and port."""
    _assert_samehost_scheme_relative(
        start_url=_URL_HTTP_START,
        location=_LOCATION_HTTP,
        next_url=_URL_HTTP_NEXT,
        next_marker=_MARKER_HTTP_NEXT,
        old_body=f"{_MARKER_HTTP_OLD}_body",
        start_scheme="http",
        start_port=_HTTP_PORT,
        required_in_next=(_HOST, f"/landed/{_MARKER_HTTP_NEXT}"),
        forbidden_in_next=(
            _USER,
            _TOKEN,
            f":{_HTTP_PORT}",
            _MARKER_HTTP_OLD,
            "a%2Fb",
            "%2F",
            _FRAG_HTTP,
            "/docs/page",
            "https://",
        ),
    )
