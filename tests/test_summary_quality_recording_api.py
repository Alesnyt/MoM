"""Original recordings cross the admin boundary only through an open handle."""
from __future__ import annotations

import asyncio
import os
from urllib.parse import unquote

import pytest

from backend import auth, config, summary_quality
from backend.recording_response import CHUNK_BYTES, RecordingResponse
from tests.test_summary_quality_api import (
    API_KEY, PATH, PROVIDER_URL, TRANSCRIPT, admin, installation, publish,
)


def latest(installation):
    admin(installation.client)
    return installation.client.get(PATH).json()["items"][0]


def download_path(snapshot_id):
    return f"{PATH}/{snapshot_id}/recording"


@pytest.mark.parametrize("credentials", ["anonymous", "ordinary_user", "user_as_admin", "expired_admin"])
def test_recording_get_and_head_require_admin_before_opening(installation, monkeypatch, credentials):
    publish(installation, recording=b"PRIVATE-ORIGINAL-RECORDING")
    snapshot_id = latest(installation)["id"]
    client = installation.client
    client.cookies.clear()
    if credentials == "ordinary_user":
        client.cookies.set(auth.USER_COOKIE, "user-1")
    elif credentials == "user_as_admin":
        client.cookies.set(auth.COOKIE_NAME, "user-1")
    elif credentials == "expired_admin":
        client.cookies.set(auth.COOKIE_NAME, "expired-admin-token")

    def forbidden_open(_snapshot_id):
        pytest.fail("An unauthorized request must not open a retained recording")

    monkeypatch.setattr(summary_quality, "open_recording", forbidden_open)
    for method in ("GET", "HEAD"):
        response = client.request(method, download_path(snapshot_id))
        assert response.status_code == 401
        assert b"PRIVATE-ORIGINAL-RECORDING" not in response.content
        assert "content-disposition" not in response.headers


def test_admin_downloads_exact_original_after_owner_deletes_source(installation):
    content = b"ORIGINAL-MP4-CONTAINER" + bytes(range(256)) * 1000
    filename = 'Совещание "План".mp4'
    publish(installation, "other-owner-original", owner=1, filename=filename, recording=content)
    snapshot = latest(installation)
    expected = {"available": True, "filename": filename, "size_bytes": len(content)}
    assert snapshot["recording"] == expected
    client = installation.client
    client.cookies.clear()
    client.cookies.set(auth.USER_COOKIE, "user-2")
    assert client.delete("/api/meetings/other-owner-original").status_code == 200
    assert not (config.UPLOAD_DIR / "other-owner-original.mp4").exists()
    assert client.get(download_path(snapshot["id"])).status_code == 401
    admin(client)

    response = client.get(download_path(snapshot["id"]))

    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-length"] == str(len(content))
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["accept-ranges"] == "bytes"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="recording.mp4"; filename*=UTF-8\'\'')
    assert unquote(disposition.split("filename*=UTF-8''", 1)[1]) == filename
    detail = client.get(f"{PATH}/{snapshot['id']}")
    assert detail.json()["recording"] == expected
    assert not {"path", "meeting_id", "recording_key", "user_id"} & detail.json().keys()
    assert all(private not in detail.text + disposition for private in (
        TRANSCRIPT, API_KEY, PROVIDER_URL, str(installation.data),
        *[owner["id"] for owner in installation.owners],
    ))


def test_recording_metadata_and_attachment_expose_only_safe_original_basename(installation):
    filename = 'C:\\PRIVATE-OWNER-DIRECTORY\\Созвон\r\n"План".wav'
    publish(installation, filename=filename, recording=b"original")
    snapshot = latest(installation)

    assert snapshot["recording"] == {"available": True, "filename": 'Созвон"План".wav', "size_bytes": 8}
    response = installation.client.get(download_path(snapshot["id"]))
    assert response.status_code == 200 and response.content == b"original"
    header = response.headers["content-disposition"]
    assert unquote(header.split("filename*=UTF-8''", 1)[1]) == 'Созвон"План".wav'
    assert "PRIVATE-OWNER-DIRECTORY" not in str(snapshot) + header
    assert "\r" not in header and "\n" not in header


@pytest.mark.parametrize("range_header,status,expected,content_range", [
    ("bytes=2-5", 206, b"2345", "bytes 2-5/16"),
    ("bytes=10-", 206, b"abcdef", "bytes 10-15/16"),
    ("bytes=-4", 206, b"cdef", "bytes 12-15/16"),
    ("bytes=-100", 206, b"0123456789abcdef", "bytes 0-15/16"),
    ("bytes=14-999", 206, b"ef", "bytes 14-15/16"),
    ("bytes=16-", 416, b"", "bytes */16"),
    ("bytes=5-2", 416, b"", "bytes */16"),
    ("bytes=-0", 416, b"", "bytes */16"),
    ("bytes=-", 416, b"", "bytes */16"),
    ("bytes=" + "9" * 5000 + "-", 416, b"", "bytes */16"),
    ("bytes=0-1,4-5", 200, b"0123456789abcdef", None),
    ("items=0-1", 200, b"0123456789abcdef", None),
])
def test_single_byte_ranges(installation, range_header, status, expected, content_range):
    publish(installation, recording=b"0123456789abcdef")
    snapshot_id = latest(installation)["id"]

    response = installation.client.get(download_path(snapshot_id), headers={"Range": range_header})

    assert response.status_code == status
    assert response.content == expected
    assert response.headers["content-length"] == str(len(expected))
    assert response.headers.get("content-range") == content_range
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_head_if_range_and_416_close_every_opened_handle(installation, monkeypatch):
    content = b"0123456789abcdef"
    publish(installation, recording=content)
    snapshot_id = latest(installation)["id"]
    opened = []
    original = summary_quality.open_recording

    def track(snapshot_id):
        recording = original(snapshot_id)
        opened.append(recording.stream)
        return recording

    monkeypatch.setattr(summary_quality, "open_recording", track)
    client = installation.client
    head = client.head(download_path(snapshot_id), headers={"Range": "bytes=1-2"})
    assert head.status_code == 200 and head.content == b""
    assert head.headers["content-length"] == str(len(content))
    assert head.headers["cache-control"] == "no-store"
    assert head.headers["x-content-type-options"] == "nosniff"
    assert "content-range" not in head.headers
    if_range = client.get(download_path(snapshot_id), headers={"Range": "bytes=1-2", "If-Range": '"unknown"'})
    assert if_range.status_code == 200 and if_range.content == content
    invalid = client.get(download_path(snapshot_id), headers={"Range": "bytes=99-"})
    assert invalid.status_code == 416
    assert len(opened) == 3 and all(stream.closed for stream in opened)


@pytest.mark.parametrize("kind", ["text", "missing", "removed", "wrong_size", "symlink", "unknown", "large_id"])
def test_unavailable_recordings_return_uncached_404(installation, kind):
    publish(installation, source_type="text" if kind == "text" else "audio",
            recording=None if kind in {"text", "missing"} else b"original")
    snapshot = latest(installation)
    snapshot_id = snapshot["id"]
    if kind in {"removed", "wrong_size", "symlink"}:
        retained = next((installation.data / "summary_quality_recordings").glob("*.bin"))
        if kind == "wrong_size":
            retained.write_bytes(b"changed bytes")
        else:
            retained.unlink()
            if kind == "symlink":
                private = installation.data / "PRIVATE-OTHER-FILE"
                private.write_bytes(b"private!")
                retained.symlink_to(private)
        unavailable = installation.client.get(f"{PATH}/{snapshot_id}").json()["recording"]
        assert unavailable == {"available": False, "filename": None, "size_bytes": None}
    if kind == "unknown":
        snapshot_id = 999999
    elif kind == "large_id":
        snapshot_id = 2**100

    for method in ("GET", "HEAD"):
        response = installation.client.request(method, download_path(snapshot_id))
        assert response.status_code == 404
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert str(installation.data) not in response.text
        assert b"original" not in response.content and b"private!" not in response.content


def test_in_flight_download_survives_eviction_and_new_requests_return_404(installation):
    content = bytes(range(256)) * 1000
    publish(installation, "evicted-original", recording=content)
    snapshot_id = latest(installation)["id"]
    opened = summary_quality.open_recording(snapshot_id)
    assert opened is not None
    response = RecordingResponse(opened.stream, filename=opened.filename, size_bytes=opened.size_bytes)
    retained = next((installation.data / "summary_quality_recordings").glob("*.bin"))
    chunks = []

    def evict():
        for number in range(summary_quality.MAX_SNAPSHOTS):
            publish(installation, f"newer-{number}", source_type="text")
        assert not retained.exists()

    async def run():
        async def receive():
            await asyncio.Future()

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                chunks.append(message["body"])
                if len(chunks) == 1:
                    await asyncio.to_thread(evict)
                    assert not opened.stream.closed
                    assert os.fstat(opened.stream.fileno()).st_size == len(content)

        await response({"type": "http", "method": "GET", "asgi": {"spec_version": "2.4"}}, receive, send)

    asyncio.run(run())
    assert len(chunks) > 1 and all(len(chunk) <= CHUNK_BYTES for chunk in chunks)
    assert b"".join(chunks) == content and opened.stream.closed
    assert installation.client.get(download_path(snapshot_id)).status_code == 404
    assert len(installation.client.get(PATH).json()["items"]) == summary_quality.MAX_SNAPSHOTS
