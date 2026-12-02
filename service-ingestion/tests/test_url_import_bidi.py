"""IDNA BIDI checks reject mixed-direction host labels before DNS.

Stdlib IDNA (RFC 3491 nameprep) refuses a right-to-left label that also
contains a left-to-right letter, and a right-to-left label that does not
both start and end with a right-to-left character. A label that starts and
ends with the same right-to-left letter is punycode-encoded and fetched.
"""

import socket
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# Arabic letter alef (U+0627) is RandALCat. Latin "a" is LCat.
_ALEF = "\u0627"
_REQ2_HOST = f"{_ALEF}a.example"
_REQ3_HOST = f"1{_ALEF}.example"
_ENCODED_HOST = f"{_ALEF}1{_ALEF}.example"
_PUNYCODE_HOST = "xn--1-ymcb.example"


@pytest.fixture
def mock_s3():
    return MagicMock()


class _BidiResponse:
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


class _BidiClient:
    """Records GETs. Rejected hosts must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _BidiResponse:
        self.requests.append((method, url))
        return _BidiResponse(b"DOC_MARKER_bidi_encoded")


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


def _post_import(mock_s3, url: str, dns):
    from app.main import app

    holder: dict[str, _BidiClient] = {}

    def _client(*args, **kwargs):
        client = _BidiClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


def test_import_url_bidi_requirement_2_rejects_before_dns(mock_s3):
    """Alef plus a Latin letter is an invalid hostname and never reaches DNS."""
    url = f"https://{_REQ2_HOST}/DOC_MARKER_bidi_req2"
    response, gai, client, pub, idx = _post_import(mock_s3, url, _public_dns)

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid hostname"
    gai.assert_not_called()
    assert client.requests == []
    mock_s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_bidi_requirement_3_rejects_before_dns(mock_s3):
    """A digit followed by alef does not end on a right-to-left character."""
    url = f"https://{_REQ3_HOST}/DOC_MARKER_bidi_req3"
    response, gai, client, pub, idx = _post_import(mock_s3, url, _public_dns)

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid hostname"
    gai.assert_not_called()
    assert client.requests == []
    mock_s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_bidi_label_bounded_by_alef_is_punycoded_and_stored(mock_s3):
    """Alef, a digit, alef encodes to punycode, then is fetched and stored."""
    url = f"https://{_ENCODED_HOST}/DOC_MARKER_bidi_encoded"
    response, gai, client, pub, idx = _post_import(mock_s3, url, _public_dns)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert gai.call_count == 1
    assert gai.call_args.args[:2] == (_PUNYCODE_HOST, None)
    assert _ALEF not in gai.call_args.args[0]
    assert client.requests == [("GET", url)]
    stored = mock_s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == b"DOC_MARKER_bidi_encoded"
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == "DOC_MARKER_bidi_encoded"
