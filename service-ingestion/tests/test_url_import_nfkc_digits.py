"""IDNA nameprep maps compatibility digits before the SSRF check.

RFC 3491 nameprep applies NFKC, so fullwidth digits (U+FF10–U+FF19) and
the superscript one (U+00B9) become ASCII digits. A loopback address
written with those characters must be rejected before DNS. A public
hostname that only uses a fullwidth digit is looked up and stored as the
ASCII form.
"""

import socket
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

_FULLWIDTH_LOOPBACK = "\uff11\uff12\uff17.\uff10.\uff10.\uff11"
_SUPERSCRIPT_LOOPBACK = "127.0.0.\u00b9"
_PUBLIC_HOST = "nfkc.\uff11.lookup.invalid"
_PUBLIC_LOOKUP = "nfkc.1.lookup.invalid"
_PUBLIC_MARKER = "DOC_MARKER_nfkc_fullwidth_public"
_FULLWIDTH_DIGIT = "\uff11"


def mock_s3():
    return MagicMock()


class _NfkcResponse:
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


class _NfkcClient:
    """Records GETs. Rejected hosts must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _NfkcResponse:
        self.requests.append((method, url))
        return _NfkcResponse(_PUBLIC_MARKER.encode("ascii"))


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

    holder: dict[str, _NfkcClient] = {}

    def _client(*args, **kwargs):
        client = _NfkcClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_public_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


def test_import_url_fullwidth_digit_loopback_rejects_before_dns():
    """U+FF11/U+FF12/U+FF17/U+FF10 inside 127.0.0.1 never reach DNS."""
    s3 = mock_s3()
    url = f"https://{_FULLWIDTH_LOOPBACK}/DOC_MARKER_nfkc_fullwidth_loopback"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_superscript_digit_loopback_rejects_before_dns():
    """U+00B9 in the last octet of 127.0.0.1 never reaches DNS."""
    s3 = mock_s3()
    url = f"https://{_SUPERSCRIPT_LOOPBACK}/DOC_MARKER_nfkc_superscript_loopback"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_fullwidth_digit_public_host_is_mapped_and_stored():
    """A public label containing U+FF11 is looked up and stored as ASCII 1."""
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
    assert _FULLWIDTH_DIGIT not in gai.call_args.args[0]
    assert client.requests == [("GET", url)]
    assert _FULLWIDTH_DIGIT in client.requests[0][1]
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == _PUBLIC_MARKER.encode("ascii")
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == _PUBLIC_MARKER
