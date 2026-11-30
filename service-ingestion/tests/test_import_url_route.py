import socket
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def mock_s3():
    return MagicMock()


async def _fetch_text(*_a, **_kw):
    return (b"hello from url", ".txt")


async def _fetch_pdf(*_a, **_kw):
    return (b"%PDF-1.4 fake binary \xff", ".pdf")


def test_import_url_success(mock_s3):
    from app.main import app

    with patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.fetch_url_document", new=_fetch_text
    ), patch("app.main.publish_job_safe") as pub, patch("app.main.index_document") as idx:
        client = TestClient(app)
        response = client.post("/import-url", json={"url": "https://example.com/doc"})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert "job_id" in data
    pub.assert_called_once()
    idx.assert_called_once()
    mock_s3.upload_fileobj.assert_called_once()


def test_import_url_pdf_skips_sync_index(mock_s3):
    from app.main import app

    with patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.fetch_url_document", new=_fetch_pdf
    ), patch("app.main.publish_job_safe"), patch("app.main.index_document") as idx:
        client = TestClient(app)
        response = client.post("/import-url", json={"url": "https://example.com/a.pdf"})

    assert response.status_code == 200
    assert response.json()["file"].endswith(".pdf")
    idx.assert_not_called()


def test_import_url_publish_failure_returns_502(mock_s3):
    from app.main import app

    with patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.fetch_url_document", new=_fetch_text
    ), patch("app.main.publish_job_safe", side_effect=RuntimeError("sqs down")), patch(
        "app.main.index_document"
    ):
        client = TestClient(app)
        response = client.post("/import-url", json={"url": "https://example.com/x"})

    assert response.status_code == 502


def test_import_url_propagates_url_import_error(mock_s3):
    from app.main import app
    from app.url_import import UrlImportError

    async def _raise(*_a, **_kw):
        raise UrlImportError(415, "Unsupported content type")

    with patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.fetch_url_document", new=_raise
    ):
        client = TestClient(app)
        response = client.post("/import-url", json={"url": "https://example.com/x"})

    assert response.status_code == 415
    assert response.json()["detail"] == "Unsupported content type"


class _DnsLabelResponse:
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


class _DnsLabelClient:
    """Records GETs. The 64-octet case must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _DnsLabelResponse:
        self.requests.append((method, url))
        return _DnsLabelResponse(b"DOC_MARKER_dns_label_63")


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


def test_import_url_sixty_three_octet_dns_label_is_looked_up(mock_s3):
    """A 63-octet label is the DNS maximum and must be resolved, fetched, and stored."""
    from app.main import app

    label = "b" * 63
    host = f"{label}.label63.invalid"
    url = f"https://{host}/DOC_MARKER_dns_label_63"
    holder: dict[str, _DnsLabelClient] = {}

    def _client(*args, **kwargs):
        client = _DnsLabelClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_public_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        client = TestClient(app)
        response = client.post("/import-url", json={"url": url})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert gai.call_count == 1
    assert gai.call_args.args[:2] == (host, None)
    assert len(gai.call_args.args[0].split(".")[0]) == 63
    assert holder["client"].requests == [("GET", url)]
    stored = mock_s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == b"DOC_MARKER_dns_label_63"
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == "DOC_MARKER_dns_label_63"


def test_import_url_sixty_four_octet_dns_label_is_400_before_lookup(mock_s3):
    """A 64-octet label fails IDNA before DNS, fetch, or storage."""
    from app.main import app

    label = "c" * 64
    host = f"{label}.label64.invalid"
    url = f"https://{host}/DOC_MARKER_dns_label_64"
    holder: dict[str, _DnsLabelClient] = {}

    def _client(*args, **kwargs):
        client = _DnsLabelClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo") as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=mock_s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        client = TestClient(app)
        response = client.post("/import-url", json={"url": url})

    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid hostname"
    gai.assert_not_called()
    assert holder["client"].requests == []
    mock_s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


def test_import_url_disabled_returns_403(mock_s3):
    from app import config
    from app.main import app

    with patch.object(config.settings, "url_import_enabled", False), patch(
        "app.main.get_s3_client", return_value=mock_s3
    ), patch("app.main.publish_job_safe"), patch("app.main.index_document"):
        client = TestClient(app)
        response = client.post("/import-url", json={"url": "https://example.com/x"})

    assert response.status_code == 403
