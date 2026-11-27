#!/usr/bin/env python3
"""Dispatcharr custom stream profile for AceReStreamer MPEG-TS URLs.

AceStream takes up to ~60s to buffer, and during that time AceReStreamer's /ts endpoint sends
nothing, so Dispatcharr sees a stalled stream and fails over. This script sits between the two:
it writes MPEG-TS null packets to stdout while Ace buffers, then passes the real stream through.

Stdlib only, so it runs with the Python already inside the Dispatcharr container. Mount it in,
then create a stream profile:

    Command:    python3
    Parameters: /data/dispatcharr_ace_profile.py {streamUrl}

Don't pass --user-agent {userAgent}: Dispatcharr splits parameters on spaces after substituting, so a user
agent like "VLC/3.0.20 LibVLC/3.0.20" becomes stray arguments and the script exits before connecting.

and assign that profile to the AceReStreamer M3U account only.

Exit codes: 0 when Dispatcharr closes the pipe, 1 when upstream fails, never starts, or stalls,
so Dispatcharr still fails over on streams that are actually dead.
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request

TS_PACKET_SIZE = 188
# PID 0x1FFF is the reserved null PID, demuxers and players discard these packets
NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * (TS_PACKET_SIZE - 4)
TICK_SECONDS = 0.1
READ_SIZE = 64 * 1024

_DONE = object()  # Sentinel pushed by the reader thread when upstream ends


def log(msg: str) -> None:
    """Log to stderr, stdout is the video stream."""
    sys.stderr.write(f"[ace-profile] {msg}\n")
    sys.stderr.flush()


def read_upstream(url: str, user_agent: str, connect_timeout: float, out: queue.Queue[object]) -> None:
    """Read the upstream stream into a queue. Pushes bytes, then an exception or _DONE."""
    if not url.startswith(("http://", "https://")):
        out.put(ValueError(f"Refusing non-http URL: {url}"))
        return
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})  # noqa: S310 scheme checked above
    try:
        with urllib.request.urlopen(request, timeout=connect_timeout) as resp:  # noqa: S310 scheme checked above
            while chunk := resp.read1(READ_SIZE):
                out.put(chunk)
    except (OSError, urllib.error.URLError) as e:  # HTTPError and timeouts are subclasses
        out.put(e)
        return
    out.put(_DONE)


def run(args: argparse.Namespace) -> int:
    """Pump filler until upstream produces data, then pass upstream through to stdout."""
    stdout = sys.stdout.buffer
    chunks: queue.Queue[object] = queue.Queue(maxsize=256)
    threading.Thread(
        target=read_upstream,
        args=(args.url, args.user_agent, args.max_wait, chunks),
        daemon=True,
    ).start()

    filler_per_tick = NULL_PACKET * max(1, round(args.filler_kbps * 1000 / 8 * TICK_SECONDS / TS_PACKET_SIZE))
    started = time.monotonic()
    last_data: float | None = None  # None until the first real bytes arrive

    while True:
        try:
            item = chunks.get(timeout=TICK_SECONDS)
        except queue.Empty:
            now = time.monotonic()
            if last_data is None:
                if now - started > args.max_wait:
                    log(f"No data after {args.max_wait}s, giving up")
                    return 1
                stdout.write(filler_per_tick)
                stdout.flush()
            elif now - last_data > args.stall_timeout:
                log(f"Upstream stalled for {args.stall_timeout}s, giving up")
                return 1
            continue

        if item is _DONE:
            log("Upstream ended")
            return 1
        if not isinstance(item, bytes):
            log(f"Upstream error: {item}")
            return 1
        if last_data is None:
            log(f"First data after {time.monotonic() - started:.1f}s")
        last_data = time.monotonic()
        stdout.write(item)
        stdout.flush()


def main() -> None:
    """Parse arguments and run, exiting quietly when Dispatcharr closes the pipe."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="AceReStreamer MPEG-TS URL ({streamUrl} in Dispatcharr)")
    parser.add_argument("--user-agent", default="dispatcharr-ace-profile")
    parser.add_argument("--max-wait", type=float, default=120, help="Seconds to wait for Ace to start (default 120)")
    parser.add_argument(
        "--stall-timeout",
        type=float,
        default=30,
        help="Seconds without data after the stream starts before giving up (default 30)",
    )
    parser.add_argument(
        "--filler-kbps",
        type=float,
        default=2000,
        help="Filler bitrate while buffering, raise it if Dispatcharr still flags buffering (default 2000)",
    )
    try:
        code = run(parser.parse_args())
    except BrokenPipeError:
        # Dispatcharr stopped reading, normal shutdown. Point stdout at devnull so the
        # interpreter's final flush doesn't raise again (recipe from the Python signal docs)
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        code = 0
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()
