"""Independent speech services remain usable while the protocol LLM is offline."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from backend import config, keys, main, pipeline, processing_readiness, store


@pytest.fixture
def service(tmp_path, monkeypatch):
    for module in (config, store):
        monkeypatch.setattr(module, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    for module in (config, main, pipeline):
        monkeypatch.setattr(module, "UPLOAD_DIR", tmp_path / "uploads")
        monkeypatch.setattr(module, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "MIN_FREE_BYTES", 0)
    monkeypatch.setattr(config, "get_api_key", lambda: "")
    monkeypatch.setattr(config, "get_asr_model", lambda: "local-whisper")
    monkeypatch.setattr(keys, "snapshot", lambda: {"connected": False, "configured": False, "message": "LLM offline"})
    monkeypatch.setattr(main, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(main, "looks_like_audio", lambda path: True)
    store.init_db()
    user = store.create_user("speech@example.test", "unused")
    monkeypatch.setitem(main.app.dependency_overrides, main.require_user, lambda: {"user_id": user["id"]})
    return TestClient(main.app), user["id"]


@pytest.mark.parametrize("model", ["local-whisper", "gigaam-multilingual", "remote-api"])
def test_audio_upload_and_processing_do_not_need_protocol_llm(service, monkeypatch, model):
    client, _ = service
    monkeypatch.setattr(config, "get_asr_model", lambda: model)
    monkeypatch.setattr(config, "get_asr_connection", lambda: config.AsrConnection("https://speech.test/v1", "speech-key", "gigaam"))
    calls = []

    def no_llm(*args, **kwargs):
        pytest.fail("An independent ASR job must not create a protocol LLM client")

    def wav(src, dst):
        dst.write_bytes(b"wav")
        return 10.0

    async def transcribe(llm, *args, **kwargs):
        assert llm is None
        calls.append("asr")
        return {"text": "Обсудили план", "language": "ru", "segments": []}

    monkeypatch.setattr(pipeline, "make_client", no_llm)
    monkeypatch.setattr(pipeline, "extract_wav", wav)
    monkeypatch.setattr(pipeline, "_transcribe", transcribe)
    monkeypatch.setattr(pipeline, "diarization_available", lambda: False)
    monkeypatch.setattr(pipeline, "apply_diarization", lambda path, payload, *args, **kwargs: payload)

    health = client.get("/api/health").json()
    assert health["transcription"]["ready"] is True
    assert health["openai"]["connected"] is False
    assert "speech.test" not in str(health) and "speech-key" not in str(health)
    uploaded = client.post("/api/meetings", files={"file": ("test.wav", b"recording", "audio/wav")})
    assert uploaded.status_code == 200, uploaded.text
    meeting_id = uploaded.json()["id"]
    asyncio.run(pipeline._process_meeting(meeting_id))
    current = store.get_meeting(meeting_id)
    assert calls == ["asr"]
    assert current["status"] == "review"
    assert current["transcript"] == "Обсудили план"
    assert client.post(f"/api/meetings/{meeting_id}/protocol").status_code == 400


@pytest.mark.parametrize("connection", [
    config.AsrConnection("", "speech-key", "gigaam"),
    config.AsrConnection("https://speech.test/v1", "", "gigaam"),
    config.AsrConnection("https://speech.test/v1", "speech-key", ""),
])
def test_unconfigured_independent_service_is_blocked(service, monkeypatch, connection):
    client, _ = service
    monkeypatch.setattr(config, "get_asr_model", lambda: config.REMOTE_ASR)
    monkeypatch.setattr(config, "get_asr_connection", lambda: connection)
    assert processing_readiness.transcription_status()["ready"] is False
    assert client.post("/api/meetings", files={"file": ("test.wav", b"recording")}).status_code == 400


def test_shared_provider_asr_still_requires_its_connection(service, monkeypatch):
    client, _ = service
    monkeypatch.setattr(config, "get_asr_model", lambda: "whisper-1")
    assert processing_readiness.transcription_status()["ready"] is False
    assert client.post("/api/meetings", files={"file": ("test.wav", b"recording")}).status_code == 400


def test_retry_mode_chooses_required_service_and_keeps_last_result(service, monkeypatch):
    client, user_id = service
    store.create_meeting("retry", "Saved", "recording.wav", user_id)
    result = {"title": "Saved", "summary": "Published result"}
    store.update_meeting("retry", status="done", transcript="Saved transcript", result=result)
    assert client.post("/api/meetings/retry/retry?mode=protocol").status_code == 400
    assert store.get_meeting("retry")["status"] == "done"
    queued = client.post("/api/meetings/retry/retry?mode=asr")
    assert queued.status_code == 200, queued.text
    assert queued.json()["transcript"] is None
    store.finish_processing_error("retry", status_message="Failed", error="ASR unavailable")
    restored = store.get_meeting("retry")
    assert restored["status"] == "done" and restored["result"] == result
    assert restored["transcript"] == "Saved transcript"
    monkeypatch.setattr(keys, "snapshot", lambda: {"connected": True, "message": ""})
    queued = client.post("/api/meetings/retry/retry?mode=protocol")
    assert queued.status_code == 200
    assert queued.json()["transcript"] == "Saved transcript"


def test_text_and_manual_protocols_cannot_be_replaced_by_audio_retry(service):
    client, user_id = service
    store.create_text_meeting("text", "Imported", "transcript.txt", user_id,
                              {"source_type": "text", "speakers": [], "segments": []})
    store.update_meeting("text", status="done", transcript="Saved", result={"summary": "Published"})
    assert client.post("/api/meetings/text/retry?mode=asr").status_code == 409
    store.create_meeting("manual", "Edited", "recording.wav", user_id)
    store.update_meeting("manual", status="done", transcript="Saved", result={"summary": "Edited", "edited_manually": True})
    assert client.post("/api/meetings/manual/retry?mode=asr").status_code == 409
    assert client.post("/api/meetings/manual/retry?mode=unexpected").status_code == 422
