"""IDNA nameprep maps fullwidth Latin letters before the SSRF check.

RFC 3491 nameprep applies NFKC. Fullwidth Latin letters U+FF21–U+FF3A and
U+FF41–U+FF5A become ASCII letters, so a hostname written entirely in
fullwidth Latin is the same name as localhost. That name is not an IP
literal: it must be resolved as ASCII localhost, and a loopback answer
must be rejected before any fetch or storage. A public label that only
uses a fullwidth letter is looked up and stored as the ASCII form.
"""

import socket
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

# ｌｏｃａｌｈｏｓｔ — NFKC and IDNA both yield localhost
_FULLWIDTH_LOCALHOST = "\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54"
_FULLWIDTH_L = "\uff4c"
_PUBLIC_HOST = "fw\uff4catin.lookup.invalid"
_PUBLIC_LOOKUP = "fwlatin.lookup.invalid"
_PUBLIC_MARKER = "DOC_MARKER_fullwidth_latin_public"
_LOOPBACK_MARKER = "DOC_MARKER_fullwidth_latin_localhost"


def mock_s3():
    return MagicMock()


class _FullwidthResponse:
    def __init__(self, body: bytes) -> None:
        self.status_code = 200
        self.headers = {"content-type": "text/plain; charset=utf-8"}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self):
        yield self._body


class _FullwidthClient:
    """Records GETs. Rejected hosts must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _FullwidthResponse:
        self.requests.append((method, url))
        return _FullwidthResponse(_PUBLIC_MARKER.encode("ascii"))


def _dns(host, _port, **_kwargs):
    if host == "localhost":
        addr = "127.0.0.1"
    elif host == _PUBLIC_LOOKUP:
        addr = "93.184.216.34"
    else:
        raise AssertionError(f"unexpected DNS host: {host!r}")
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (addr, 0),
        )
    ]


def _post_import(s3, url: str):
    from app.main import app

    holder: dict[str, _FullwidthClient] = {}

    def _client(*args, **kwargs):
        client = _FullwidthClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


def test_import_url_fullwidth_latin_localhost_rejects_loopback_answer():
    """ｌｏｃａｌｈｏｓｔ is resolved as ASCII localhost and must not be stored."""
    s3 = mock_s3()
    url = f"https://{_FULLWIDTH_LOCALHOST}/{_LOOPBACK_MARKER}"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    assert gai.call_count == 1
    assert gai.call_args.args[:2] == ("localhost", None)
    assert _FULLWIDTH_L not in gai.call_args.args[0]
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_fullwidth_latin_public_host_is_mapped_and_stored():
    """A public label containing U+FF4C is looked up and stored as ASCII l."""
    s3 = mock_s3()
    url = f"https://{_PUBLIC_HOST}/{_PUBLIC_MARKER}"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert gai.call_count == 1
    assert gai.call_args.args[:2] == (_PUBLIC_LOOKUP, None)
    assert _FULLWIDTH_L not in gai.call_args.args[0]
    assert client.requests == [("GET", url)]
    assert _FULLWIDTH_L in client.requests[0][1]
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == _PUBLIC_MARKER.encode("ascii")
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == _PUBLIC_MARKER
