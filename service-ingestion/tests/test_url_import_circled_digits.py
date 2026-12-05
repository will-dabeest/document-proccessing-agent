"""IDNA nameprep maps circled digits before the SSRF check.

RFC 3491 nameprep applies NFKC. Enclosed digits U+2460–U+2468 (①–⑨)
and U+24EA (⓪) become ASCII digits, so a loopback address written with
them is the same address as 127.0.0.1. That host must be rejected before
DNS. A public label that only uses a circled digit is looked up and
stored as the ASCII form.
"""

import socket
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

# ①②⑦.⓪.⓪.① — NFKC and IDNA both yield 127.0.0.1
_CIRCLED_LOOPBACK = "\u2460\u2461\u2466.\u24ea.\u24ea.\u2460"
_PUBLIC_HOST = "circled\u2460.lookup.invalid"
_PUBLIC_LOOKUP = "circled1.lookup.invalid"
_PUBLIC_MARKER = "DOC_MARKER_circled_digit_public"
_CIRCLED_ONE = "\u2460"


def mock_s3():
    return MagicMock()


class _CircledResponse:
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


class _CircledClient:
    """Records GETs. Rejected hosts must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _CircledResponse:
        self.requests.append((method, url))
        return _CircledResponse(_PUBLIC_MARKER.encode("ascii"))


def _public_dns(_host, _port, **_kwargs):
    return [
        (
            socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            ("93.184.216.34", 0),
        )
    ]


def _post_import(s3, url: str):
    from app.main import app

    holder: dict[str, _CircledClient] = {}

    def _client(*args, **kwargs):
        client = _CircledClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_public_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


def test_import_url_circled_digit_loopback_rejects_before_dns():
    """①②⑦.⓪.⓪.① is 127.0.0.1 and must not reach DNS or storage."""
    s3 = mock_s3()
    url = f"https://{_CIRCLED_LOOPBACK}/DOC_MARKER_circled_digit_loopback"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_circled_digit_public_host_is_mapped_and_stored():
    """A public label containing U+2460 is looked up and stored as ASCII 1."""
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
    assert _CIRCLED_ONE not in gai.call_args.args[0]
    assert client.requests == [("GET", url)]
    assert _CIRCLED_ONE in client.requests[0][1]
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == _PUBLIC_MARKER.encode("ascii")
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == _PUBLIC_MARKER
