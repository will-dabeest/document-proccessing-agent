"""Path-relative redirects replace the path and drop the previous query.

`Location: next.txt` from a file URL joins to the parent path and must not
carry `?id=...&name=a%2Fb`. `Location: file.txt` from a trailing-slash
directory stays inside that directory and also drops the query. This is not
the query-only `?id=` redirect, which keeps the path, and it is not a direct
GET, which must keep its query.
"""

import socket
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

from fastapi.testclient import TestClient


_HOST = "relpath.lookup.invalid"
_PUBLIC = "93.184.216.34"

_MARKER_OLD = "DOC_MARKER_relpath_query_old"
_MARKER_NEXT = "DOC_MARKER_relpath_query_next"
_MARKER_DIR_OLD = "DOC_MARKER_dir_relpath_old"
_MARKER_DIR_NEXT = "DOC_MARKER_dir_relpath_next"

_URL_FILE = f"https://{_HOST}/docs/page?id={_MARKER_OLD}&name=a%2Fb"
_URL_FILE_NEXT = f"https://{_HOST}/docs/next.txt"
_URL_DIR = f"https://{_HOST}/docs/dir/?id={_MARKER_DIR_OLD}"
_URL_DIR_NEXT = f"https://{_HOST}/docs/dir/file.txt"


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
    pub.assert_called_once()


def _assert_relpath_redirect(
    *,
    start_url: str,
    location: str,
    next_url: str,
    old_marker: str,
    next_marker: str,
    old_body: str,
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
    assert old_marker not in idx.call_args.args[2]
    assert dns_calls == [(_HOST, None), (_HOST, None)]
    assert gai.call_count == 2
    for host, port in dns_calls:
        assert host == _HOST
        assert port is None
        assert old_marker not in str(host)
        assert "a%2Fb" not in str(host)
    assert client is not None
    assert client.requests == [("GET", start_url), ("GET", next_url)]
    parsed = urlparse(client.requests[1][1])
    assert parsed.scheme == "https"
    assert parsed.hostname == _HOST
    assert parsed.port is None
    assert parsed.username is None
    assert parsed.query == ""
    assert parsed.fragment == ""
    assert old_marker not in client.requests[1][1]
    assert "a%2Fb" not in client.requests[1][1]
    assert parsed.path == urlparse(next_url).path


def test_import_url_file_relative_redirect_drops_query():
    """`next.txt` replaces the last path segment and does not keep the original query."""
    _assert_relpath_redirect(
        start_url=_URL_FILE,
        location="next.txt",
        next_url=_URL_FILE_NEXT,
        old_marker=_MARKER_OLD,
        next_marker=_MARKER_NEXT,
        old_body=f"{_MARKER_OLD}_body",
    )


def test_import_url_directory_relative_redirect_drops_query():
    """A trailing-slash directory keeps the directory and still drops the query."""
    _assert_relpath_redirect(
        start_url=_URL_DIR,
        location="file.txt",
        next_url=_URL_DIR_NEXT,
        old_marker=_MARKER_DIR_OLD,
        next_marker=_MARKER_DIR_NEXT,
        old_body=f"{_MARKER_DIR_OLD}_body",
    )
