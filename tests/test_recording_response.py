"""Open recording handles stay bounded and close on every response exit."""
from __future__ import annotations

import asyncio
import threading
from urllib.parse import unquote

import pytest
from starlette.requests import ClientDisconnect

from backend.recording_response import CHUNK_BYTES, RecordingResponse


class TrackedFile:
    def __init__(self, stream):
        self.stream = stream
        self.reads = []

    def seek(self, offset):
        return self.stream.seek(offset)

    def read(self, size):
        self.reads.append((size, threading.get_ident()))
        return self.stream.read(size)

    def close(self):
        self.stream.close()

    @property
    def closed(self):
        return self.stream.closed


def opened(tmp_path, content: bytes):
    path = tmp_path / "recording.bin"
    path.write_bytes(content)
    return TrackedFile(path.open("rb"))


async def collect(response, *, method="GET", fail_on=None, on_body=None):
    messages = []

    async def receive():
        await asyncio.Future()

    async def send(message):
        if message["type"] == fail_on:
            raise OSError("client disconnected")
        messages.append(message)
        if on_body is not None and message["type"] == "http.response.body" and message.get("body"):
            on_body()

    await response({"type": "http", "method": method, "asgi": {"spec_version": "2.4"}}, receive, send)
    return messages


def test_streams_fixed_chunks_off_event_loop_and_closes_handle(tmp_path):
    content = bytes(range(256)) * 1000
    stream = opened(tmp_path, content)
    event_thread = threading.get_ident()
    response = RecordingResponse(stream, filename="Встреча.wav", size_bytes=len(content))

    messages = asyncio.run(collect(response))

    assert b"".join(message.get("body", b"") for message in messages) == content
    assert max(len(message.get("body", b"")) for message in messages) == CHUNK_BYTES
    assert all(0 < size <= CHUNK_BYTES and thread != event_thread for size, thread in stream.reads)
    assert stream.closed


@pytest.mark.parametrize("fail_on", ["http.response.start", "http.response.body"])
def test_send_failure_closes_even_before_stream_iteration(tmp_path, fail_on):
    stream = opened(tmp_path, b"private recording")
    response = RecordingResponse(stream, filename="recording.wav", size_bytes=17)

    with pytest.raises(ClientDisconnect):
        asyncio.run(collect(response, fail_on=fail_on))

    assert stream.closed


def test_disconnect_cancels_old_asgi_stream_and_closes_handle(tmp_path):
    content = b"x" * (CHUNK_BYTES * 4)
    stream = opened(tmp_path, content)
    response = RecordingResponse(stream, filename="recording.wav", size_bytes=len(content))

    async def run():
        first_chunk = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first_chunk.set()

        async def receive():
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        await response({"type": "http", "method": "GET", "asgi": {"spec_version": "2.0"}}, receive, send)

    asyncio.run(run())
    assert stream.closed
    assert stream.reads


def test_cancellation_waits_for_in_progress_read_before_closing(tmp_path):
    stream = opened(tmp_path, b"recording")
    started, proceed = threading.Event(), threading.Event()
    original_read = stream.read
    reading = False
    closed_while_reading = []
    original_close = stream.close

    def read(size):
        nonlocal reading
        reading = True
        started.set()
        try:
            assert proceed.wait(3)
            return original_read(size)
        finally:
            reading = False

    def close():
        closed_while_reading.append(reading)
        original_close()

    stream.read = read
    stream.close = close
    response = RecordingResponse(stream, filename="recording.wav", size_bytes=9)

    async def run():
        task = asyncio.create_task(collect(response))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            task.cancel()
            proceed.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            proceed.set()

    asyncio.run(run())
    assert closed_while_reading == [False]
    assert stream.closed


@pytest.mark.parametrize("method, range_header, status", [("HEAD", None, 200), ("GET", "bytes=999-", 416)])
def test_bodyless_responses_close_without_reading(tmp_path, method, range_header, status):
    stream = opened(tmp_path, b"recording")
    response = RecordingResponse(stream, filename="recording.wav", size_bytes=9, range_header=range_header)

    messages = asyncio.run(collect(response, method=method))

    assert messages[0]["status"] == status
    assert all(not message.get("body") for message in messages)
    assert stream.reads == [] and stream.closed


def test_attachment_header_strips_paths_and_controls_and_preserves_unicode(tmp_path):
    stream = opened(tmp_path, b"recording")
    response = RecordingResponse(stream, filename='../folder\\Совещание "А"\r\nInjected: yes.wav', size_bytes=9)
    header = response.headers["content-disposition"]

    assert header.startswith('attachment; filename="recording.wav"; filename*=UTF-8\'\'')
    assert "\r" not in header and "\n" not in header
    assert unquote(header.split("filename*=UTF-8''", 1)[1]) == 'Совещание "А"Injected: yes.wav'
    assert "folder" not in header and "../" not in header and "\\" not in header
    asyncio.run(collect(response, method="HEAD"))
