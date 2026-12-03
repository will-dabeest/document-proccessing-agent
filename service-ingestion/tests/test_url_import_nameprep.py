"""IDNA nameprep drops characters mapped to nothing before the SSRF check.

RFC 3491 nameprep removes characters in Stringprep table B.1, including
soft hyphen (U+00AD) and zero-width space (U+200B). A loopback address
with one of those characters inserted must be rejected before DNS. A
public hostname that only differs by a soft hyphen is looked up and
stored without that character.
"""

import socket
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

_SOFT_HYPHEN = "\u00ad"
_ZWSP = "\u200b"
_LOOPBACK_SOFT = f"127{_SOFT_HYPHEN}.0.0.1"
_LOOPBACK_ZWSP = f"127{_ZWSP}.0.0.1"
_PUBLIC_HOST = f"nameprep{_SOFT_HYPHEN}map.lookup.invalid"
_PUBLIC_LOOKUP = "nameprepmap.lookup.invalid"
_PUBLIC_MARKER = "DOC_MARKER_nameprep_soft_hyphen_public"


def mock_s3():
    return MagicMock()


class _NameprepResponse:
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


class _NameprepClient:
    """Records GETs. Rejected hosts must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _NameprepResponse:
        self.requests.append((method, url))
        return _NameprepResponse(_PUBLIC_MARKER.encode("ascii"))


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

    holder: dict[str, _NameprepClient] = {}

    def _client(*args, **kwargs):
        client = _NameprepClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_public_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


def test_import_url_soft_hyphen_loopback_rejects_before_dns():
    """U+00AD inside 127.0.0.1 is still loopback and never reaches DNS."""
    s3 = mock_s3()
    url = f"https://{_LOOPBACK_SOFT}/DOC_MARKER_nameprep_soft_hyphen_loopback"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_zero_width_space_loopback_rejects_before_dns():
    """U+200B inside 127.0.0.1 is still loopback and never reaches DNS."""
    s3 = mock_s3()
    url = f"https://{_LOOPBACK_ZWSP}/DOC_MARKER_nameprep_zwsp_loopback"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_soft_hyphen_public_host_is_stripped_and_stored():
    """A public label containing U+00AD is looked up and stored without it."""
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
    assert _SOFT_HYPHEN not in gai.call_args.args[0]
    assert client.requests == [("GET", url)]
    assert _SOFT_HYPHEN in client.requests[0][1]
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == _PUBLIC_MARKER.encode("ascii")
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == _PUBLIC_MARKER
