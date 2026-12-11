"""IPv6 IETF assignments in 2001::/23 are not one block.

IANA marks 2001::/23 as not globally reachable, with two /128 holes that
are: Port Control Protocol anycast 2001:1::1 and TURN anycast 2001:1::2.
Those literals must be fetched and stored. The addresses on either side
of the holes must be rejected before DNS, the GET, or storage.
"""

from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient


_BEFORE = "2001:1::"
_PCP = "2001:1::1"
_TURN = "2001:1::2"
_AFTER = "2001:1::3"
_MARKER_BEFORE = "DOC_MARKER_ipv6_ietf_before_pcp"
_MARKER_PCP = "DOC_MARKER_ipv6_pcp_anycast"
_MARKER_TURN = "DOC_MARKER_ipv6_turn_anycast"
_MARKER_AFTER = "DOC_MARKER_ipv6_ietf_after_turn"


def mock_s3():
    return MagicMock()


class _LiteralResponse:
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


class _LiteralClient:
    """Records GETs. A rejected literal must leave `requests` empty."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.requests: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def stream(self, method: str, url: str) -> _LiteralResponse:
        self.requests.append((method, url))
        marker = urlparse(url).path.lstrip("/")
        return _LiteralResponse(marker.encode("ascii"))


def _dns(host, _port, **_kwargs):
    raise AssertionError(f"IP literal must not be resolved: {host!r}")


def _post_import(s3, url: str):
    from app.main import app

    holder: dict[str, _LiteralClient] = {}

    def _client(*args, **kwargs):
        client = _LiteralClient(*args, **kwargs)
        holder["client"] = client
        return client

    with patch("app.url_import.socket.getaddrinfo", side_effect=_dns) as gai, patch(
        "app.url_import.httpx.AsyncClient", side_effect=_client
    ), patch("app.main.get_s3_client", return_value=s3), patch(
        "app.main.publish_job_safe"
    ) as pub, patch("app.main.index_document") as idx:
        response = TestClient(app).post("/import-url", json={"url": url})

    return response, gai, holder["client"], pub, idx


@pytest.mark.parametrize(
    ("host", "marker"),
    [
        (_BEFORE, _MARKER_BEFORE),
        (_AFTER, _MARKER_AFTER),
    ],
)
def test_import_url_rejects_neighbors_of_ipv6_anycast_holes(host, marker):
    """2001:1:: and 2001:1::3 stay inside the non-routable assignment block."""
    s3 = mock_s3()
    url = f"https://[{host}]/{marker}"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 403
    assert response.json()["detail"] == "URL resolves to a disallowed address"
    assert gai.call_count == 0
    assert client.requests == []
    s3.upload_fileobj.assert_not_called()
    pub.assert_not_called()
    idx.assert_not_called()


@pytest.mark.parametrize(
    ("host", "marker"),
    [
        (_PCP, _MARKER_PCP),
        (_TURN, _MARKER_TURN),
    ],
)
def test_import_url_fetches_globally_reachable_ipv6_anycast(host, marker):
    """The two /128 holes are public literals: no DNS, one GET, stored text."""
    s3 = mock_s3()
    url = f"https://[{host}]/{marker}"
    response, gai, client, pub, idx = _post_import(s3, url)

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "imported"
    assert data["file"].startswith("imports/")
    assert data["file"].endswith(".txt")
    assert gai.call_count == 0
    assert client.requests == [("GET", url)]
    stored = s3.upload_fileobj.call_args.args[0]
    stored.seek(0)
    assert stored.read() == marker.encode("ascii")
    pub.assert_called_once()
    idx.assert_called_once()
    assert idx.call_args.args[2] == marker
