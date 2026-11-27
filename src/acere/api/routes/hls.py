"""Stream Handling Blueprint."""

import asyncio
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated

import httpx2
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import HttpUrl

from acere.constants import STATIC_DIR
from acere.instances.ace_pool import get_ace_pool
from acere.instances.ace_quality import get_quality_handler
from acere.instances.ace_streams import get_ace_streams_db_handler
from acere.instances.config import settings
from acere.instances.paths import get_app_path_handler
from acere.services.ace_quality import LATE_SEGMENT_PUNISHMENT
from acere.services.xc.helpers import check_xc_auth
from acere.utils.api_models import MessageResponseModel
from acere.utils.exception_handling import log_http_exception
from acere.utils.helpers import check_valid_content_id_or_infohash
from acere.utils.hls import (
    replace_hls_m3u_sources,
)
from acere.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
else:
    AsyncGenerator = object

logger = get_logger(__name__)
router = APIRouter(tags=["Media/Stream"])

REVERSE_PROXY_EXCLUDED_HEADERS = [
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
]
REVERSE_PROXY_TIMEOUT = 10  # Very high but alas
TS_CHUNK_SIZE = 188 * 348  # ~64KB, whole TS packets so clients joining a shared stream start on a packet
TS_CLIENT_QUEUE_CHUNKS = 64  # ~4MB a client can lag behind a shared TS stream before it's dropped
TS_TOUCH_EVERY = 100  # Chunks between update_last_used calls (~6MB), protects long watches from LRU reclaim


# region /hls/
@router.api_route("/hls/{path}", methods=["GET", "HEAD"], response_class=Response)
async def hls(path: str) -> Response:
    """Reverse proxy the HLS from Ace."""
    ace_pool = get_ace_pool()

    if not check_valid_content_id_or_infohash(path):
        msg = f"Invalid content ID or infohash: {path}"
        logger.error("HLS stream error: %s", msg)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=msg,
        )

    instance_ace_hls_m3u8_url = await ace_pool.get_instance_hls_url_by_content_id(path)

    if not instance_ace_hls_m3u8_url:
        msg = f"Can't serve hls_stream, Ace pool is full or invalid stream: {path}"
        logger.error("HLS stream error: %s", msg)
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            detail=msg,
        )

    logger.trace("HLS stream requested for path: %s", instance_ace_hls_m3u8_url)

    try:
        async with httpx2.AsyncClient(timeout=REVERSE_PROXY_TIMEOUT) as client:
            ace_resp = await client.get(instance_ace_hls_m3u8_url.encoded_string())
            ace_resp.raise_for_status()
    except httpx2.HTTPError as e:
        log_http_exception(logger, f"[ace hls {path}]", e)

        # Determine error type and response
        if isinstance(e, httpx2.TimeoutException):
            error_msg, status = "HLS stream timeout", HTTPStatus.REQUEST_TIMEOUT
            get_quality_handler().increment_quality(path, "")
        else:
            error_msg, status = (
                "Cannot connect to Ace",
                HTTPStatus.INTERNAL_SERVER_ERROR,
            )

        raise HTTPException(status_code=status, detail=error_msg) from e

    content_str = ace_resp.content.decode("utf-8", errors="replace")

    if "#EXTM3U" not in content_str:
        logger.error("Invalid HLS stream received for path: %s", path)
        logger.debug("Content received: %s", content_str[:1000])
        get_quality_handler().increment_quality(path, "")
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f"Invalid HLS stream for {content_str}",
        )

    content_str = replace_hls_m3u_sources(
        m3u_content=content_str,
        ace_address=settings.app.ace_address,
        server_name=HttpUrl(settings.EXTERNAL_URL),
    )

    get_quality_handler().increment_quality(path, m3u_playlist=content_str)

    resp = Response(content_str, ace_resp.status_code)
    resp.headers.update(
        {
            name: value
            for (name, value) in ace_resp.headers.items()
            if name.lower() not in REVERSE_PROXY_EXCLUDED_HEADERS
        }
    )
    return resp


# region /hls/m/
# Taking the easy route and capturing the full following path
@router.get("/hls/m/{path:path}", response_class=Response)
async def hls_multi(path: str) -> Response:
    """Reverse proxy the HLS multistream from Ace."""
    ace_pool = get_ace_pool()

    content_id = ace_pool.get_instance_by_multistream_path(path)

    url = HttpUrl(
        f"{settings.app.ace_address.encoded_string()}hls/m/{path}"
    ).encoded_string()  # This will deduplicate slashes

    try:
        async with httpx2.AsyncClient(timeout=REVERSE_PROXY_TIMEOUT) as client:
            ace_resp = await client.get(url)
            ace_resp.raise_for_status()
    except httpx2.HTTPError as e:
        error_msg = "Failed to fetch HLS multistream"
        log_http_exception(logger, url, e, error_msg)

        raise HTTPException(status_code=HTTPStatus.INTERNAL_SERVER_ERROR, detail=error_msg) from e

    content_str = ace_resp.content.decode("utf-8", errors="replace")

    if "#EXTM3U" not in content_str:
        logger.error("Invalid HLS stream received for path: %s", path)
        logger.debug("Content received: %s", content_str[:1000])
        get_quality_handler().increment_quality(content_id, "")
        response_body = MessageResponseModel(message="Invalid HLS stream", errors=[content_str]).model_dump_json()
        return Response(
            content=response_body,
            media_type="application/json",
            status_code=HTTPStatus.BAD_REQUEST,
        )

    content_str = replace_hls_m3u_sources(
        m3u_content=content_str,
        ace_address=settings.app.ace_address,
        server_name=HttpUrl(settings.EXTERNAL_URL),
    )

    get_quality_handler().increment_quality(content_id, m3u_playlist=content_str)

    return Response(content_str, ace_resp.status_code)


# region /ts/
class _TsBroadcast:
    """One Ace TS connection per content_id, copied to every client watching it.

    Ace serves a stream's MPEG-TS to one connection at a time: a second getstream connection for the same
    content (even on another pid) gets dropped or an empty 200. So clients share one upstream connection,
    late joiners start mid-stream (fine for TS, chunks are packet-aligned), and the upstream closes when
    the last client leaves.
    """

    def __init__(self, content_id: str) -> None:
        self.content_id = content_id
        self.subscribers: set[asyncio.Queue[bytes | None]] = set()
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.task: asyncio.Task[None] | None = None

    def subscribe(self) -> asyncio.Queue[bytes | None]:
        """Add a client. Its queue gets chunks, then None when the stream is over for it."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=TS_CLIENT_QUEUE_CHUNKS)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[bytes | None]) -> None:
        """Remove a client, closing the upstream connection when it was the last one."""
        self.subscribers.discard(queue)
        if not self.subscribers and self.task:
            self.task.cancel()

    @staticmethod
    def _end(queue: asyncio.Queue[bytes | None]) -> None:
        """Tell a client its stream is over, discarding whatever it hadn't read yet if its queue is full."""
        while queue.full():
            queue.get_nowait()
        queue.put_nowait(None)

    def _close_out(self) -> None:
        """Stop taking new clients (the next one starts a fresh connection) and end every current one."""
        if _ts_broadcasts.get(self.content_id) is self:
            del _ts_broadcasts[self.content_id]
        for queue in self.subscribers:
            self._end(queue)

    async def _connect(self) -> tuple[httpx2.AsyncClient, httpx2.Response]:
        ts_url = await get_ace_pool().get_instance_ts_url_by_content_id(self.content_id)
        if not ts_url:
            msg = f"Can't serve ts_stream, Ace pool is full or invalid stream: {self.content_id}"
            logger.error("TS stream error: %s", msg)
            raise HTTPException(status_code=HTTPStatus.SERVICE_UNAVAILABLE, detail=msg)

        logger.trace("TS stream requested for url: %s", ts_url)

        # httpx timeouts are per operation (no total), so a live TS stream can run forever as long as chunks keep coming
        # Ace answers the getstream playback_url (/ace/r/...) with a 302 to the actual stream
        client = httpx2.AsyncClient(timeout=REVERSE_PROXY_TIMEOUT, follow_redirects=True)
        try:
            ace_resp = await client.send(client.build_request("GET", ts_url.encoded_string()), stream=True)
            ace_resp.raise_for_status()
        except httpx2.HTTPError as e:
            await client.aclose()
            log_http_exception(logger, f"[ace ts {self.content_id}]", e)
            if isinstance(e, httpx2.TimeoutException):
                get_quality_handler().increment_quality(self.content_id, "")
                error_msg, status = "TS stream timeout", HTTPStatus.REQUEST_TIMEOUT
            else:
                error_msg, status = "Cannot connect to Ace", HTTPStatus.INTERNAL_SERVER_ERROR
            raise HTTPException(status_code=status, detail=error_msg) from e
        return client, ace_resp

    async def run(self) -> None:
        """Connect to Ace, then copy chunks to every client until upstream ends or the last client leaves."""
        try:
            client, ace_resp = await self._connect()
        except HTTPException as e:
            self._close_out()
            self.ready.set_exception(e)  # Every waiting client gets the same error response
            return
        except BaseException:  # Cancelled: every client left while Ace was still buffering
            self._close_out()
            self.ready.cancel()
            raise
        self.ready.set_result(None)

        quality = get_quality_handler()
        try:
            chunk_n = 0
            async for chunk in ace_resp.aiter_bytes(TS_CHUNK_SIZE):
                for queue in list(self.subscribers):
                    try:
                        queue.put_nowait(chunk)
                    except asyncio.QueueFull:
                        # Don't let one slow client stall everyone, it reconnects like after any dropped stream
                        logger.warning("TS client too far behind on %s, dropping it", self.content_id)
                        self.subscribers.discard(queue)
                        self._end(queue)
                chunk_n += 1
                if chunk_n % TS_TOUCH_EVERY == 0:
                    get_ace_pool().touch(self.content_id)
                    quality.increment_quality_raw(self.content_id, 1, "TS stream flowing")
            # A live stream ending on its own is a death signal, clients leaving cancel this task instead
            quality.increment_quality_raw(self.content_id, LATE_SEGMENT_PUNISHMENT, "TS stream ended")
        except httpx2.HTTPError as e:
            # Headers already sent as 200, log and end the stream, the players will retry
            log_http_exception(logger, f"[ace ts {self.content_id}]", e)
            quality.increment_quality_raw(self.content_id, LATE_SEGMENT_PUNISHMENT, "TS stream stalled")
        finally:
            self._close_out()
            await ace_resp.aclose()
            await client.aclose()


_ts_broadcasts: dict[str, _TsBroadcast] = {}


@router.api_route("/ts/{content_id}", methods=["GET", "HEAD"])
async def ts(content_id: str, request: Request) -> Response:
    """Reverse proxy the MPEG-TS stream from Ace, sharing one Ace connection between all clients of a stream."""
    if not check_valid_content_id_or_infohash(content_id):
        msg = f"Invalid content ID or infohash: {content_id}"
        logger.error("TS stream error: %s", msg)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=msg,
        )

    # Some clients probe with HEAD, answer without tying up an engine slot
    if request.method == "HEAD":
        return Response(media_type="video/MP2T")

    # No await between lookup and subscribe, so a broadcast can't finish in between
    broadcast = _ts_broadcasts.get(content_id)
    if broadcast is None:
        broadcast = _TsBroadcast(content_id)
        _ts_broadcasts[content_id] = broadcast
        broadcast.task = asyncio.create_task(broadcast.run())
    queue = broadcast.subscribe()

    try:
        await asyncio.shield(broadcast.ready)  # Shielded so one client giving up doesn't cancel it for the rest
    except BaseException:
        broadcast.unsubscribe(queue)
        raise

    async def stream() -> AsyncGenerator[bytes]:
        # Client disconnect -> Starlette closes the generator -> finally unsubscribes
        try:
            while (chunk := await queue.get()) is not None:
                yield chunk
        finally:
            broadcast.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="video/MP2T")


# region XC
# Only .m3u8 gets HLS, everything else (.ts, extensionless) gets MPEG-TS like a real XC server.
# Depending on the Client, it will either be:
# /live/u/p/<xc_id>.m3u8  | UHF, M3UAndroid, IPTV Smarters Pro
# /u/p/<xc_id>            | Smarters Player Lite (iOS), iMPlayer Android (TODO: re-test on MPEG-TS)
# /u/p/<xc_id>.ts         | iMPlayer iOS, TiViMate, Purple Simple (real MPEG-TS)
# /u/p/<xc_id>.m3u8      | SparkleTV
@router.get("/{_path_username}/{_path_password}/{xc_stream}", response_class=Response)
@router.get("/live/{_path_username}/{_path_password}/{xc_stream}", response_class=Response)
async def xc_live_stream(
    request: Request,
    _path_username: str = "",
    _path_password: str = "",
    xc_stream: str = "",
    password: Annotated[str, Query(alias="password")] = "",
    username: Annotated[str, Query(alias="username")] = "",
) -> Response:
    """Serve the XC m3u8 file for Ace content."""
    # Who knows if it makes it more efficent
    # the non-path query params do show up sometimes
    # maybe i'll need them in the future
    username = _path_username or username
    password = _path_password or password

    check_xc_auth(username=username, password=password)

    logger.trace(
        "XC stream: path='%s' args='%s' ua='%s'",
        str(request.url) if request else xc_stream,
        f"username={username},password={password}",
        request.headers.get("User-Agent", "") if request else "",
    )

    xc_id_clean = xc_stream.split(".", 1)[0]  # Remove file extension if present

    try:
        xc_id_int = int(xc_id_clean)
    except ValueError:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f"Client requested invalid XC ID: {xc_stream} -> {xc_id_clean}",
        ) from None

    content_id = get_ace_streams_db_handler().get_content_id_by_xc_id(xc_id_int)

    if not content_id:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail="Content ID not found for the given XC ID",
        )

    if xc_stream.endswith(".m3u8"):
        return await hls(content_id)

    return await ts(content_id, request)


# region /ace/c/ and /hls/c/ Content paths for regular and multistream
# Do a full path capture here, since ace puts a bunch of stuff following
@router.get("/ace/c/{path:path}", response_class=Response, name="ace_content_1")
@router.get("/hls/c/{path:path}", response_class=Response, name="ace_content_2")
async def ace_content(path: str, request: Request) -> Response:
    """Reverse proxy the Ace content."""
    # Determine the correct URL based on the request path
    if "/hls/c/" in request.url.path:
        url = HttpUrl(f"{settings.app.ace_address}hls/c/{path}").encoded_string()
    else:
        url = HttpUrl(f"{settings.app.ace_address}ace/c/{path}").encoded_string()

    logger.trace("Ace content requested for url: %s", url)

    try:
        async with httpx2.AsyncClient(timeout=REVERSE_PROXY_TIMEOUT) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except httpx2.HTTPError as e:
        log_http_exception(logger, url, e)
        response_body = MessageResponseModel(message="Ace content timeout").model_dump_json()

        if isinstance(e, httpx2.TimeoutException):
            return Response(
                content=response_body,
                media_type="application/json",
                status_code=HTTPStatus.REQUEST_TIMEOUT,
            )
        return Response(
            content=response_body,
            media_type="application/json",
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
        )

    headers = [
        (name, value) for (name, value) in resp.headers.items() if name.lower() not in REVERSE_PROXY_EXCLUDED_HEADERS
    ]

    response = Response(content=resp.content, status_code=resp.status_code, headers=dict(headers))

    response.headers["Content-Type"] = "video/MP2T"

    return response


# region /tvg-logo/
@router.get("/tvg-logo/{path}", response_class=FileResponse)
def tvg_logo(path: str) -> FileResponse:
    """Serve the TVG logo from the local filesystem."""
    # You'll need to define where static_folder and instance_path come from
    # This might be from settings or app configuration
    # Not sure if this check is needed
    if STATIC_DIR is None:
        raise HTTPException(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            detail="Static folder not configured",
        )

    logo_path = get_app_path_handler().tvg_logos_dir / path

    if not logo_path.is_file():
        default_logo = STATIC_DIR / "default_tvg_logo.png"
        return FileResponse(
            path=default_logo,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    return FileResponse(path=logo_path, headers={"Cache-Control": "public, max-age=3600"})
