"""Tests for HLS streaming endpoints."""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from fastapi.responses import StreamingResponse
from pydantic import HttpUrl

from acere.api.routes.hls import TS_CHUNK_SIZE, ts
from acere.constants import STATIC_DIR
from acere.instances.ace_quality import get_quality_handler
from acere.instances.config import settings
from acere.instances.paths import get_app_path_handler
from acere.services.xc.helpers import XC_USERNAME
from tests.test_utils.ace import get_random_content_id
from tests.test_utils.fake_http import FakeSession
from tests.test_utils.hls import generate_hls_m3u8

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

    from fastapi import Request
    from fastapi.testclient import TestClient
else:
    Request = object
    AsyncGenerator = object
    TestClient = object
    Path = object


# Sample HLS M3U8 content
SAMPLE_HLS_M3U8 = generate_hls_m3u8(5)

INVALID_HLS_RESPONSE = "ERROR: Something went wrong"


@pytest.fixture
def valid_content_id() -> str:
    """Generate a valid content ID for testing."""
    return get_random_content_id()


def test_hls_with_invalid_content_id(
    client: TestClient,
) -> None:
    """Test HLS endpoint with invalid content ID format."""
    invalid_content_id = "invalid_id"
    response = client.get(f"/hls/{invalid_content_id}")

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid content ID or infohash" in response.json()["detail"]


@pytest.mark.asyncio
async def test_hls_success(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test successful HLS stream retrieval."""
    # Mock ace pool to return a valid URL
    mock_hls_url = HttpUrl(f"http://localhost:6878/ace/getstream?id={valid_content_id}")

    # Create fake session with HLS response
    fake_session = FakeSession(
        {
            mock_hls_url.encoded_string(): {
                "status": 200,
                "data": SAMPLE_HLS_M3U8,
            }
        }
    )

    # Mock httpx ClientSession
    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    # Mock ace pool to return our test URL
    async def mock_get_instance_hls_url(self: Any, content_id: str) -> HttpUrl:
        return mock_hls_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_hls_url_by_content_id": mock_get_instance_hls_url},
        ),
    )

    response = client.get(f"/hls/{valid_content_id}")

    assert response.status_code == HTTPStatus.OK
    assert "#EXTM3U" in response.text
    # Check that URLs have been rewritten to our external URL
    assert settings.EXTERNAL_URL in response.text


@pytest.mark.asyncio
async def test_hls_pool_full(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLS endpoint when Ace pool is full."""

    # Mock ace pool to return None (pool full)
    async def mock_get_instance_hls_url_none(self: Any, content_id: str) -> None:
        return None

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_hls_url_by_content_id": mock_get_instance_hls_url_none},
        ),
    )

    response = client.get(f"/hls/{valid_content_id}")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "Ace pool is full" in response.json()["detail"]


@pytest.mark.asyncio
async def test_hls_invalid_response_from_ace(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLS endpoint when Ace returns invalid response."""
    mock_hls_url = HttpUrl(f"http://localhost:6878/ace/getstream?id={valid_content_id}")

    # Create fake session with invalid HLS response (no #EXTM3U)
    fake_session = FakeSession(
        {
            mock_hls_url.encoded_string(): {
                "status": 200,
                "data": INVALID_HLS_RESPONSE,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    async def mock_get_instance_hls_url(self: Any, content_id: str) -> HttpUrl:
        return mock_hls_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_hls_url_by_content_id": mock_get_instance_hls_url},
        ),
    )

    response = client.get(f"/hls/{valid_content_id}")

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid HLS stream" in response.json()["detail"]


@pytest.mark.asyncio
async def test_hls_multi_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLS multistream endpoint."""
    multistream_path = "test/multistream/path.m3u8"
    mock_content_id = get_random_content_id()
    mock_url = f"http://localhost:6878/hls/m/{multistream_path}"

    # Create fake session
    fake_session = FakeSession(
        {
            mock_url: {
                "status": 200,
                "data": SAMPLE_HLS_M3U8,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    # Mock ace pool
    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_by_multistream_path": lambda self, path: mock_content_id},
        ),
    )

    response = client.get(f"/hls/m/{multistream_path}")

    assert response.status_code == HTTPStatus.OK
    assert "#EXTM3U" in response.text


@pytest.mark.asyncio
async def test_ace_content_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test Ace content proxy endpoint."""
    content_path = "test_content_id/segment1.ts"
    mock_ts_data = b"FAKE TS DATA"
    mock_url = f"http://localhost:6878/ace/c/{content_path}"

    # Create fake session
    fake_session = FakeSession(
        {
            mock_url: {
                "status": 200,
                "data": mock_ts_data,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    response = client.get(f"/ace/c/{content_path}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == mock_ts_data
    assert response.headers["Content-Type"] == "video/MP2T"


@pytest.mark.asyncio
async def test_hls_content_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HLS content proxy endpoint."""
    content_path = "test_content_id/segment1.ts"
    mock_ts_data = b"FAKE TS DATA"
    mock_url = f"http://localhost:6878/hls/c/{content_path}"

    # Create fake session
    fake_session = FakeSession(
        {
            mock_url: {
                "status": 200,
                "data": mock_ts_data,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    response = client.get(f"/hls/c/{content_path}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == mock_ts_data


def test_tvg_logo_with_existing_file(
    client: TestClient,
    temp_instance_dir: Path,
) -> None:
    """Test TVG logo endpoint with existing logo file."""
    # Create a test logo file
    logo_filename = "test_logo.png"
    logo_path = get_app_path_handler().tvg_logos_dir / logo_filename
    logo_path.parent.mkdir(parents=True, exist_ok=True)
    logo_path.write_bytes(b"FAKE PNG DATA")

    response = client.get(f"/tvg-logo/{logo_filename}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == b"FAKE PNG DATA"

    # Cleanup
    logo_path.unlink()


def test_tvg_logo_fallback_to_default(
    client: TestClient,
    temp_instance_dir: Path,
) -> None:
    """Test TVG logo endpoint falls back to default logo when file doesn't exist."""
    # Create a default logo file for testing
    default_logo = STATIC_DIR / "default_tvg_logo.png"
    default_logo.parent.mkdir(parents=True, exist_ok=True)
    default_logo.write_bytes(b"DEFAULT PNG DATA")

    non_existent_logo = "non_existent_logo.png"

    response = client.get(f"/tvg-logo/{non_existent_logo}")

    assert response.status_code == HTTPStatus.OK
    # Should serve default logo
    assert response.headers["Cache-Control"] == "public, max-age=3600"
    assert response.content == b"DEFAULT PNG DATA"

    # Cleanup
    default_logo.unlink()


# region /ts/
SAMPLE_TS_DATA = b"\x47" + b"FAKE MPEGTS DATA" * 100


def test_ts_with_invalid_content_id(
    client: TestClient,
) -> None:
    """Test TS endpoint with invalid content ID format."""
    response = client.get("/ts/invalid_id")

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "Invalid content ID or infohash" in response.json()["detail"]


@pytest.mark.asyncio
async def test_ts_success(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test successful TS stream retrieval."""
    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{valid_content_id}/stream")

    fake_session = FakeSession(
        {
            mock_ts_url.encoded_string(): {
                "status": 200,
                "data": SAMPLE_TS_DATA,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {
                "get_instance_ts_url_by_content_id": mock_get_instance_ts_url,
                "touch": lambda self, content_id: None,
            },
        ),
    )

    response = client.get(f"/ts/{valid_content_id}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == SAMPLE_TS_DATA
    assert response.headers["Content-Type"] == "video/MP2T"

    # The fake stream EOFs, which scores as a death signal
    assert get_quality_handler().get_quality(valid_content_id).last_message == "TS stream ended"


@pytest.mark.asyncio
async def test_ts_follows_ace_redirect(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ace answers the getstream playback URL with a 302, the TS route must follow it."""
    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{valid_content_id}/session")
    redirected_path = f"/ace/c/{valid_content_id}/stream"

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == mock_ts_url.path:
            return httpx2.Response(HTTPStatus.FOUND, headers={"Location": redirected_path})
        if request.url.path == redirected_path:
            return httpx2.Response(HTTPStatus.OK, content=SAMPLE_TS_DATA)
        return httpx2.Response(HTTPStatus.NOT_FOUND)

    # Real client + mock transport so httpx's own redirect handling runs (FakeSession ignores follow_redirects)
    real_async_client = httpx2.AsyncClient
    monkeypatch.setattr(
        "acere.api.routes.hls.httpx2.AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx2.MockTransport(handler), **kwargs),
    )

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {
                "get_instance_ts_url_by_content_id": mock_get_instance_ts_url,
                "touch": lambda self, content_id: None,
            },
        ),
    )

    response = client.get(f"/ts/{valid_content_id}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == SAMPLE_TS_DATA


@pytest.mark.asyncio
async def test_ts_clients_share_one_ace_connection(
    client: TestClient,  # Sets up the app instances (quality handler)
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ace serves a stream's TS to one connection only, so concurrent clients must share one."""
    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{valid_content_id}/stream")
    chunks = [b"\x47" + bytes([n]) * (TS_CHUNK_SIZE - 1) for n in range(6)]
    second_client_joined = asyncio.Event()
    upstream_connections = 0

    async def upstream_body() -> AsyncGenerator[bytes]:
        for n, chunk in enumerate(chunks):
            if n == 2:  # Hold the stream until the second client is in, so it joins mid-stream deterministically
                await second_client_joined.wait()
            yield chunk

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal upstream_connections
        upstream_connections += 1
        return httpx2.Response(HTTPStatus.OK, content=upstream_body())

    real_async_client = httpx2.AsyncClient
    monkeypatch.setattr(
        "acere.api.routes.hls.httpx2.AsyncClient",
        lambda **kwargs: real_async_client(transport=httpx2.MockTransport(handler), **kwargs),
    )

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {
                "get_instance_ts_url_by_content_id": mock_get_instance_ts_url,
                "touch": lambda self, content_id: None,
            },
        ),
    )
    get_request = cast("Request", type("FakeRequest", (), {"method": "GET"})())

    response_a = await ts(valid_content_id, get_request)
    assert isinstance(response_a, StreamingResponse)
    body_a = aiter(response_a.body_iterator)
    received_a = [await anext(body_a), await anext(body_a)]

    response_b = await ts(valid_content_id, get_request)  # Joins the running stream
    assert isinstance(response_b, StreamingResponse)
    second_client_joined.set()
    received_b = [chunk async for chunk in response_b.body_iterator]
    received_a += [chunk async for chunk in body_a]

    assert upstream_connections == 1
    assert received_a == chunks
    assert received_b == chunks[2:]


@pytest.mark.asyncio
async def test_ts_pool_full(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test TS endpoint when Ace pool is full."""

    async def mock_get_instance_ts_url_none(self: Any, content_id: str) -> None:
        return None

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_ts_url_by_content_id": mock_get_instance_ts_url_none},
        ),
    )

    response = client.get(f"/ts/{valid_content_id}")

    assert response.status_code == HTTPStatus.SERVICE_UNAVAILABLE
    assert "Ace pool is full" in response.json()["detail"]


@pytest.mark.asyncio
async def test_xc_ts_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test XC stream route with a .ts extension returns real MPEG-TS."""
    xc_id = 12345
    mock_content_id = get_random_content_id()

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_streams_db_handler",
        type(
            "MockHandler",
            (),
            {"get_content_id_by_xc_id": lambda self, xc_id: mock_content_id},
        ),
    )

    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{mock_content_id}/stream")
    fake_session = FakeSession(
        {
            mock_ts_url.encoded_string(): {
                "status": 200,
                "data": SAMPLE_TS_DATA,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {
                "get_instance_ts_url_by_content_id": mock_get_instance_ts_url,
                "touch": lambda self, content_id: None,
            },
        ),
    )

    response = client.get(f"/live/{XC_USERNAME}/{settings.XC_PASSWORD}/{xc_id}.ts")

    assert response.status_code == HTTPStatus.OK
    assert response.content == SAMPLE_TS_DATA
    assert response.headers["Content-Type"] == "video/MP2T"


@pytest.mark.asyncio
async def test_xc_extensionless_returns_ts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test XC stream route without an extension returns MPEG-TS, like a real XC server."""
    xc_id = 12345
    mock_content_id = get_random_content_id()

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_streams_db_handler",
        type(
            "MockHandler",
            (),
            {"get_content_id_by_xc_id": lambda self, xc_id: mock_content_id},
        ),
    )

    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{mock_content_id}/stream")
    fake_session = FakeSession(
        {
            mock_ts_url.encoded_string(): {
                "status": 200,
                "data": SAMPLE_TS_DATA,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {
                "get_instance_ts_url_by_content_id": mock_get_instance_ts_url,
                "touch": lambda self, content_id: None,
            },
        ),
    )

    response = client.get(f"/{XC_USERNAME}/{settings.XC_PASSWORD}/{xc_id}")

    assert response.status_code == HTTPStatus.OK
    assert response.content == SAMPLE_TS_DATA
    assert response.headers["Content-Type"] == "video/MP2T"


def test_ts_head_does_not_touch_engine(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test HEAD on /ts/ answers without contacting the Ace pool for a stream."""
    # A pool with no URL getter: any engine contact would AttributeError -> 500
    monkeypatch.setattr("acere.api.routes.hls.get_ace_pool", type("MockPool", (), {}))

    response = client.head(f"/ts/{valid_content_id}")

    assert response.status_code == HTTPStatus.OK
    assert response.headers["Content-Type"] == "video/MP2T"


@pytest.mark.asyncio
async def test_ts_timeout_returns_408(
    client: TestClient,
    valid_content_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test /ts/ returns 408 when Ace times out."""
    mock_ts_url = HttpUrl(f"http://localhost:6878/ace/r/{valid_content_id}/stream")

    class TimeoutSession(FakeSession):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__({})

        async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
            raise httpx2.ReadTimeout("timed out", request=request)

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", TimeoutSession)

    async def mock_get_instance_ts_url(self: Any, content_id: str) -> HttpUrl:
        return mock_ts_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_ts_url_by_content_id": mock_get_instance_ts_url},
        ),
    )

    response = client.get(f"/ts/{valid_content_id}")

    assert response.status_code == HTTPStatus.REQUEST_TIMEOUT
    assert "timeout" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_xc_m3u8_success(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test XC API m3u8 endpoint with valid credentials."""
    xc_id = 12345
    mock_content_id = get_random_content_id()

    # Mock the database handler to return our content_id
    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_streams_db_handler",
        type(
            "MockHandler",
            (),
            {"get_content_id_by_xc_id": lambda self, xc_id: mock_content_id},
        ),
    )

    # Mock the HLS URL retrieval
    mock_hls_url = HttpUrl(f"http://localhost:6878/ace/getstream?id={mock_content_id}")
    fake_session = FakeSession(
        {
            mock_hls_url.encoded_string(): {
                "status": 200,
                "data": SAMPLE_HLS_M3U8,
            }
        }
    )

    monkeypatch.setattr("acere.api.routes.hls.httpx2.AsyncClient", lambda **kwargs: fake_session)

    async def mock_get_instance_hls_url(self: Any, content_id: str) -> HttpUrl:
        return mock_hls_url

    monkeypatch.setattr(
        "acere.api.routes.hls.get_ace_pool",
        type(
            "MockPool",
            (),
            {"get_instance_hls_url_by_content_id": mock_get_instance_hls_url},
        ),
    )

    # Test with path parameters
    response = client.get(f"/{XC_USERNAME}/{settings.XC_PASSWORD}/{xc_id}.m3u8")

    assert response.status_code == HTTPStatus.OK
    assert "#EXTM3U" in response.text


def test_xc_m3u8_invalid_xc_id(
    client: TestClient,
) -> None:
    """Test XC API m3u8 endpoint with invalid XC ID format."""
    response = client.get(f"/{XC_USERNAME}/{settings.XC_PASSWORD}/invalid_id.m3u8")

    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert "invalid XC ID" in response.json()["detail"]


def test_xc_m3u8_invalid_credentials(client: TestClient) -> None:
    """Test XC API m3u8 endpoint with invalid credentials."""
    response = client.get("/invalid_user/invalid_token/12345.m3u8")

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert "Invalid username or password" in response.json()["detail"]


def test_xc_m3u8_wrong_password(client: TestClient) -> None:
    """Test XC API m3u8 endpoint with the right username but wrong password."""
    response = client.get(f"/{XC_USERNAME}/wrongpassword/12345.m3u8")

    assert response.status_code == HTTPStatus.UNAUTHORIZED
    assert "Invalid username or password" in response.json()["detail"]
