"""IDNA delimiter folding is part of the URL-import SSRF check.

U+3002, U+FF0E, and U+FF61 are not ASCII dots. The idna codec folds them
before the literal-IP check, so a disguised loopback never reaches DNS.
A public host that uses one of those dots is looked up under the folded name.
"""

import socket
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# IDNA section 3.1 delimiters.
_IDNA_DOTS = (
    ("ideographic", "\u3002"),
    ("fullwidth", "\uff0e"),
    ("halfwidth", "\uff61"),
)


@pytest.fixture
def mock_s3():
    return MagicMock()


class _FoldResponse:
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


class _FoldClient:
    """Records GETs. The loopback cases must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _FoldResponse:
        self.requests.append((method, url))
        return _FoldResponse(b"DOC_MARKER_idna_dot_public")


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


@pytest.mark.parametrize(
    ("dot_name", "dot"),
    _IDNA_DOTS,
    ids=[name for name, _dot in _IDNA_DOTS],
)
def test_import_url_idna_dot_loopback_is_blocked_before_dns(mock_s3, dot_name, dot):
    """A loopback written with an IDNA dot is rejected before lookup or storage."""
    from app.main import app

    host = f"127{dot}0{dot}0{dot}1"
    url = f"https://{host}/DOC_MARKER_idna_dot_loopback_{dot_name}"
    holder: dict[str, _FoldClient] = {}

    def _client(*args, **kwargs):
        client = _FoldClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo") as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    gai.assert_not_called()
    assert holder["client"].requests == []
    mock_s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_fullwidth_dot_public_host_is_looked_up_and_stored(mock_s3):
    """A fullwidth dot in a public host is folded to ASCII, then fetched and stored."""
    from app.main import app

    host = "idna-dot\uff0elookup.invalid"
    url = f"https://{host}/DOC_MARKER_idna_dot_public"
    holder: dict[str, _FoldClient] = {}

    def _client(*args, **kwargs):
        client = _FoldClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_public_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert gai.call_count == 1
    assert gai.call_args.args[:2] == ("idna-dot.lookup.invalid", None)
    assert "\uff0e" not in gai.call_args.args[0]
    assert holder["client"].requests == [("GET", url)]
    stored = mock_s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == b"DOC_MARKER_idna_dot_public"
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == "DOC_MARKER_idna_dot_public"
