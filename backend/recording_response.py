"""Stream an already opened recording without reopening a removable path."""
from __future__ import annotations

import re
import unicodedata
from typing import BinaryIO
from urllib.parse import quote

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from .background import run_sync

CHUNK_BYTES = 64 * 1024


def _attachment(filename: str) -> str:
    # Storage supplies a safe basename. Keep this boundary safe even if a
    # legacy original filename contains Windows paths or control characters.
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in name if not unicodedata.category(char).startswith("C")).strip(" .")
    name = name or "recording.bin"
    extension = re.search(r"\.(webm|mkv|mp4|mp3|wav|m4a|ogg)$", name, flags=re.I)
    fallback = "recording" + (extension.group().lower() if extension else ".bin")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def _range(header: str | None, size: int, if_range: str | None) -> tuple[int, int, int]:
    """Return start, exclusive end and status for one byte range.

    Unknown units and multipart ranges are ignored, as permitted for a server
    that only supports single ranges. We publish no validator, so If-Range
    cannot match and requests carrying it receive the complete representation.
    """
    full = (0, size, 200)
    if header is None or if_range is not None:
        return full
    value = header.strip()
    if not value.lower().startswith("bytes=") or "," in value:
        return full
    # Bound numeric conversion independently of the HTTP server's header cap.
    match = re.fullmatch(r"bytes=([0-9]*)-([0-9]*)", value, flags=re.I) if len(value) <= 128 else None
    if match is None or size <= 0:
        return 0, 0, 416
    first, last = match.groups()
    if not first:
        suffix = int(last) if last else 0
        return (max(0, size - suffix), size, 206) if suffix > 0 else (0, 0, 416)
    start = int(first)
    end = min(size, int(last) + 1) if last else size
    if start >= size or end <= start:
        return 0, 0, 416
    return start, end, 206


class RecordingResponse(StreamingResponse):
    """Own the open handle until every send/read has completed or failed."""

    def __init__(self, stream: BinaryIO, *, filename: str, size_bytes: int,
                 range_header: str | None = None, if_range: str | None = None):
        self._stream = stream
        self._start, end, status = _range(range_header, size_bytes, if_range)
        self._length = end - self._start
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": _attachment(filename),
            "Accept-Ranges": "bytes",
            "Content-Length": str(self._length),
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {self._start}-{end - 1}/{size_bytes}"
        elif status == 416:
            headers["Content-Range"] = f"bytes */{size_bytes}"
        super().__init__(self._chunks(), status_code=status, media_type="application/octet-stream", headers=headers)

    async def _chunks(self):
        remaining = self._length
        if not remaining:
            return
        await run_sync(self._stream.seek, self._start)
        while remaining:
            chunk = await run_sync(self._stream.read, min(CHUNK_BYTES, remaining))
            if not chunk:
                raise OSError("Recording ended before its declared length")
            remaining -= len(chunk)
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            if scope.get("method") == "HEAD":
                await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
                await send({"type": "http.response.body", "body": b""})
            else:
                await super().__call__(scope, receive, send)
        finally:
            # BackgroundTask alone is skipped when sending headers/body fails.
            # run_sync also waits for its thread when the task is cancelled.
            await run_sync(self._stream.close)
