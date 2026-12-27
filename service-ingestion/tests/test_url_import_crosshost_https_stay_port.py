"""A cross-host absolute Location can stay on https and name a port.

`Location: https://crosshttpsport-cdn.lookup.invalid:9443/...` changes the host
and the port while keeping https. The caller userinfo and original port must
not be copied onto that hop, the Location port must be kept, and the next host
must be resolved on its own. A cross-host https Location that omits the port
and a cross-host http-to-https upgrade that names a port are different cases.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_HOST = "crosshttpsport.lookup.invalid"
_NEXT_HOST = "crosshttpsport-cdn.lookup.invalid"
_PUBLIC = "93.184.216.34"
_USER = "crosshttpsport-user"
_TOKEN = "DOC_MARKER_crosshttpsport_token"
_PORT = 8443
_NEXT_PORT = 9443

_MARKER_OLD = "DOC_MARKER_crosshttpsport_old"
_MARKER_NEXT = "DOC_MARKER_crosshttpsport_next"
_FRAG = "DOC_MARKER_crosshttpsport_frag"
_MARKER_Q_OLD = "DOC_MARKER_crosshttpsport_q_old"
_MARKER_Q_NEW = "DOC_MARKER_crosshttpsport_q_new"
_MARKER_Q_NEXT = "DOC_MARKER_crosshttpsport_q_next"
_FRAG_Q = "DOC_MARKER_crosshttpsport_q_frag"

_URL_START = (
    f"https://{_USER}:{_TOKEN}@{_HOST}:{_PORT}"
    f"/docs/page?id={_MARKER_OLD}&name=a%2Fb#{_FRAG}"
)
_URL_NEXT = f"https://{_NEXT_HOST}:{_NEXT_PORT}/landed/{_MARKER_NEXT}"
_URL_Q_START = (
    f"https://{_USER}:{_TOKEN}@{_HOST}:{_PORT}"
    f"/docs/dir/page?id={_MARKER_Q_OLD}&name=a%2Fb#{_FRAG_Q}"
)
_URL_Q_NEXT = f"https://{_NEXT_HOST}:{_NEXT_PORT}/landed/file.txt?id={_MARKER_Q_NEW}"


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


def _assert_crosshost_https_stay_port(
    *,
    start_url: str,
    location: str,
    next_url: str,
    next_marker: str,
    old_body: str,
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
    assert dns_calls == [(_HOST, None), (_NEXT_HOST, None)]
    assert gai.call_count == 2
    for host, port in dns_calls:
        blob = str(host)
        assert host in (_HOST, _NEXT_HOST)
        assert port is None
        assert _TOKEN not in blob
        assert _USER not in blob
        assert str(_PORT) not in blob
        assert str(_NEXT_PORT) not in blob
        assert "?" not in blob
        assert "#" not in blob
    assert client is not None
    assert client.requests == [("GET", start_url), ("GET", next_url)]

    first = urlparse(client.requests[0][1])
    followed = urlparse(client.requests[1][1])
    expected = urlparse(next_url)
    assert first.scheme == "https"
    assert first.hostname == _HOST
    assert first.username == _USER
    assert first.password == _TOKEN
    assert first.port == _PORT
    assert followed.scheme == "https"
    assert followed.hostname == _NEXT_HOST
    assert followed.port == _NEXT_PORT
    assert followed.username is None
    assert followed.password is None
    assert followed.path == expected.path
    assert followed.query == expected.query
    assert followed.fragment == ""
    assert client.requests[1][1].startswith("https://")
    assert f":{_NEXT_PORT}" in client.requests[1][1]
    for token in forbidden_in_next:
        assert token not in client.requests[1][1]
        assert token not in idx.call_args.args[2]


def test_import_url_crosshost_https_keeps_location_port():
    """A cross-host https Location keeps its port and drops the original authority."""
    _assert_crosshost_https_stay_port(
        start_url=_URL_START,
        location=_URL_NEXT,
        next_url=_URL_NEXT,
        next_marker=_MARKER_NEXT,
        old_body=f"{_MARKER_OLD}_body",
        forbidden_in_next=(
            _TOKEN,
            _USER,
            _HOST,
            f":{_PORT}",
            _MARKER_OLD,
            "a%2Fb",
            "%2F",
            _FRAG,
            "/docs/page",
            "http://",
        ),
    )


def test_import_url_crosshost_https_port_keeps_location_query():
    """The Location query and port are fetched; the original https host and query are not."""
    _assert_crosshost_https_stay_port(
        start_url=_URL_Q_START,
        location=_URL_Q_NEXT,
        next_url=_URL_Q_NEXT,
        next_marker=_MARKER_Q_NEXT,
        old_body=f"{_MARKER_Q_OLD}_body",
        forbidden_in_next=(
            _TOKEN,
            _USER,
            _HOST,
            f":{_PORT}",
            _MARKER_Q_OLD,
            "a%2Fb",
            "%2F",
            _FRAG_Q,
            "/docs/dir/page",
            "http://",
        ),
    )
