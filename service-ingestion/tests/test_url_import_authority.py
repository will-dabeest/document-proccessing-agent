"""URL authority is split before fetch: userinfo and port stay on the GET, not in DNS.

A public IPv6 literal with a non-default port is fetched as written and is not
resolved. This is not the parse-only userinfo checks, the loopback userinfo
redirect, or a bracketed IPv6 host with no port.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_AUTH_HOST = "auth.lookup.invalid"
_OTHER_HOST = "other.lookup.invalid"
_PUBLIC = "93.184.216.34"
_USER = "doc-user"
_TOKEN = "DOC_MARKER_userinfo_token"
_PORT = 8443

_MARKER_DIRECT = "DOC_MARKER_userinfo_port"
_MARKER_KEPT = "DOC_MARKER_userinfo_kept"
_MARKER_OLD = "DOC_MARKER_userinfo_old_body"
_MARKER_DROPPED = "DOC_MARKER_userinfo_drop"
_MARKER_V6 = "DOC_MARKER_ipv6_port"

_URL_DIRECT = (
    f"https://{_USER}:{_TOKEN}@{_AUTH_HOST}:{_PORT}/docs/{_MARKER_DIRECT}"
)
_URL_REDIRECT_START = (
    f"https://{_USER}:{_TOKEN}@{_AUTH_HOST}:{_PORT}/docs/page"
)
_URL_REDIRECT_KEPT = (
    f"https://{_USER}:{_TOKEN}@{_AUTH_HOST}:{_PORT}/docs/next.txt"
)
_URL_CROSS_HOST = f"https://{_OTHER_HOST}/landed/{_MARKER_DROPPED}"
_V6_HOST = "2001:4860:4860::8888"
_URL_V6 = f"http://[{_V6_HOST}]:{_PORT}/{_MARKER_V6}"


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
    assert _TOKEN not in idx.call_args.args[2]
    pub.assert_called_once()


def _assert_dns_has_no_credentials(dns_calls: list[tuple[object, object]]) -> None:
    assert dns_calls
    for host, port in dns_calls:
        assert port is None
        blob = str(host)
        assert _TOKEN not in blob
        assert _USER not in blob
        assert str(_PORT) not in blob


def test_import_url_keeps_userinfo_and_port_on_the_get_and_off_dns():
    """Authenticated fetches keep the caller userinfo and port; DNS sees only the host."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_DIRECT,
        [_Response(_MARKER_DIRECT.encode("ascii"))],
    )

    _assert_imported_text(response, s3, idx, pub, _MARKER_DIRECT)
    assert dns_calls == [(_AUTH_HOST, None)]
    assert gai.call_count == 1
    _assert_dns_has_no_credentials(dns_calls)
    assert client is not None
    assert client.requests == [("GET", _URL_DIRECT)]
    parsed = urlparse(client.requests[0][1])
    assert parsed.hostname == _AUTH_HOST
    assert parsed.port == _PORT
    assert parsed.username == _USER
    assert parsed.password == _TOKEN


def test_import_url_relative_redirect_keeps_userinfo_and_port():
    """A same-origin relative Location keeps userinfo and port, and still hides them from DNS."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_REDIRECT_START,
        [
            _Response(
                _MARKER_OLD.encode("ascii"),
                status_code=302,
                headers={"location": "next.txt"},
            ),
            _Response(_MARKER_KEPT.encode("ascii")),
        ],
    )

    _assert_imported_text(response, s3, idx, pub, _MARKER_KEPT)
    assert dns_calls == [(_AUTH_HOST, None), (_AUTH_HOST, None)]
    assert gai.call_count == 2
    _assert_dns_has_no_credentials(dns_calls)
    assert client is not None
    assert client.requests == [("GET", _URL_REDIRECT_START), ("GET", _URL_REDIRECT_KEPT)]
    parsed = urlparse(client.requests[1][1])
    assert parsed.username == _USER
    assert parsed.password == _TOKEN
    assert parsed.port == _PORT
    assert parsed.hostname == _AUTH_HOST
    assert _MARKER_OLD not in idx.call_args.args[2]


def test_import_url_cross_host_redirect_drops_userinfo():
    """A redirect to another host must not copy the caller userinfo or port onto that GET."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_REDIRECT_START,
        [
            _Response(
                _MARKER_OLD.encode("ascii"),
                status_code=302,
                headers={"location": _URL_CROSS_HOST},
            ),
            _Response(_MARKER_DROPPED.encode("ascii")),
        ],
    )

    _assert_imported_text(response, s3, idx, pub, _MARKER_DROPPED)
    assert dns_calls == [(_AUTH_HOST, None), (_OTHER_HOST, None)]
    assert gai.call_count == 2
    _assert_dns_has_no_credentials(dns_calls)
    assert client is not None
    assert client.requests == [("GET", _URL_REDIRECT_START), ("GET", _URL_CROSS_HOST)]
    second = client.requests[1][1]
    assert _TOKEN not in second
    assert _USER not in second
    assert f":{_PORT}" not in second
    assert _MARKER_OLD not in idx.call_args.args[2]


def test_import_url_ipv6_literal_with_port_skips_dns():
    """A public IPv6 literal is fetched with its brackets and port, and is not resolved."""
    s3 = mock_s3()
    response, gai, dns_calls, client, pub, idx = _post_import(
        s3,
        _URL_V6,
        [_Response(_MARKER_V6.encode("ascii"))],
    )

    _assert_imported_text(response, s3, idx, pub, _MARKER_V6)
    assert dns_calls == []
    assert gai.call_count == 0
    assert client is not None
    assert client.requests == [("GET", _URL_V6)]
    parsed = urlparse(client.requests[0][1])
    assert parsed.hostname == _V6_HOST
    assert parsed.port == _PORT
    assert f"[{_V6_HOST}]:{_PORT}" in client.requests[0][1]
