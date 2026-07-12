#!/usr/bin/env python3
"""
HTTP/WebSocket proxy that rewrites the Host header and WebSocket URL.

Chrome's DevTools server rejects non-localhost Host headers (anti-DNS-rebinding).
This proxy:
  - rewrites Host: <client> -> Host: localhost:9222 (passes Chrome's check)
  - rewrites "webSocketDebuggerUrl" in /json/version to use the original host
    so Playwright connects back through the same port (9223) instead of
    trying to reach localhost:9222 from a different container.
  - Supports HTTP keep-alive — Playwright reuses the same TCP connection for
    the initial /json/version call and the subsequent WebSocket upgrade.

Usage (supervisord):
  command=python3 /etc/neko/debug_proxy.py
"""

import asyncio
import json
import logging
import sys

TARGET_HOST = "127.0.0.1"
TARGET_PORT = 9222
LISTEN_PORT = 9223

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("debug-proxy")

HEADER_END = b"\r\n\r\n"
CDP_URL_KEY = b'"webSocketDebuggerUrl"'


def _parse_content_length(headers: bytes) -> int | None:
    for line in headers.split(b"\r\n"):
        if line.lower().startswith(b"content-length:"):
            try:
                return int(line.split(b":", 1)[1].strip())
            except ValueError:
                return None
    return None


def _has_upgrade(headers: bytes) -> bool:
    for line in headers.split(b"\r\n"):
        if line.lower().startswith(b"upgrade:"):
            return b"websocket" in line.lower()
    return False


async def _read_exact(reader: asyncio.StreamReader, n: int) -> bytes:
    chunks = []
    while n > 0:
        chunk = await reader.read(n)
        if not chunk:
            break
        chunks.append(chunk)
        n -= len(chunk)
    return b"".join(chunks)


async def handle_request(client_reader, writer, original_host):
    """Read one HTTP request, proxy to Chrome, send response.
       If the response is a WebSocket upgrade, relay full-duplex.
       Returns True if the caller should continue to the next request
       (keep-alive), or False if the connection is dead."""
    # ── Read request ────────────────────────────────────────────
    data = b""
    while True:
        chunk = await client_reader.read(65536)
        if not chunk:
            return False
        data += chunk
        if HEADER_END in data:
            break

    split = data.find(HEADER_END) + 4
    req_raw = data[:split]
    req_body = data[split:]

    # ── Rewrite Host header ─────────────────────────────────────
    lines = req_raw.split(b"\r\n")
    new_lines = []
    host_value = None
    for line in lines:
        if line.lower().startswith(b"host:"):
            host_value = line.split(b":", 1)[1].strip()
            if original_host is None:
                original_host = host_value
            new_lines.append(b"Host: localhost:9222")
        else:
            new_lines.append(line)
    new_req = b"\r\n".join(new_lines) + req_body

    is_ws_upgrade = _has_upgrade(req_raw)

    # ── Forward to Chrome ───────────────────────────────────────
    cr_reader, cr_writer = await asyncio.open_connection(TARGET_HOST, TARGET_PORT)
    cr_writer.write(new_req)
    await cr_writer.drain()

    # ── Read response ───────────────────────────────────────────
    resp = b""
    while True:
        chunk = await cr_reader.read(65536)
        if not chunk:
            break
        resp += chunk
        if HEADER_END in resp:
            break

    resp_split = resp.find(HEADER_END) + 4
    resp_headers = resp[:resp_split]
    resp_body_raw = resp[resp_split:]

    if is_ws_upgrade:
        # WebSocket — relay the 101 response + full-duplex frames
        writer.write(resp)
        await writer.drain()

        async def relay(src, dst):
            try:
                while True:
                    d = await src.read(65536)
                    if not d:
                        break
                    dst.write(d)
                    await dst.drain()
            except Exception:
                pass
            try:
                dst.close()
            except Exception:
                pass

        await asyncio.gather(
            relay(cr_reader, writer),
            relay(client_reader, cr_writer),
        )
        return False  # connection consumed

    # ── Plain HTTP — read full body ─────────────────────────────
    cl = _parse_content_length(resp_headers)
    if cl is not None:
        remaining = cl - len(resp_body_raw)
        if remaining > 0:
            more = await _read_exact(cr_reader, remaining)
            resp_body = resp_body_raw + more
        else:
            resp_body = resp_body_raw[:cl]
    else:
        resp_body = resp_body_raw

    cr_writer.close()

    # ── Rewrite webSocketDebuggerUrl if present ─────────────────
    if CDP_URL_KEY in resp_body and original_host:
        try:
            obj = json.loads(resp_body.decode("utf-8"))
            ws_key = "webSocketDebuggerUrl"
            if ws_key in obj:
                old_url = obj[ws_key]
                host_str = original_host.decode("utf-8")
                new_url = old_url.replace("localhost:9222", host_str)
                if new_url != old_url:
                    obj[ws_key] = new_url
                    new_body = json.dumps(obj, indent=3).encode("utf-8")
                    hdr_lines = resp_headers.split(b"\r\n")
                    new_cl = str(len(new_body)).encode("utf-8")
                    resp_headers = b"\r\n".join(
                        b"Content-Length: " + new_cl
                        if line.lower().startswith(b"content-length:")
                        else line
                        for line in hdr_lines
                    )
                    resp_body = new_body
                    log.info("Rewrote %s -> %s", old_url, new_url)
        except Exception as exc:
            log.warning("Failed to rewrite webSocketDebuggerUrl: %s", exc)

    writer.write(resp_headers + resp_body)
    await writer.drain()
    return True  # keep-alive for next request


async def proxy(reader, writer):
    original_host = None
    try:
        while True:
            ok = await handle_request(reader, writer, original_host)
            if not ok:
                break
    except Exception as e:
        log.error("Error: %s", e)
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def main():
    server = await asyncio.start_server(proxy, "0.0.0.0", LISTEN_PORT)
    log.info("Listening on 0.0.0.0:%d -> %s:%d", LISTEN_PORT, TARGET_HOST, TARGET_PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
