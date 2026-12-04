import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import analyze, config, prompts, protocol_checkpoint, store
from backend.mail import complete_protocol
from tests.protocol_quality_fixtures import is_review, quality_response
from tests.protocol_schema_fixtures import complete_protocol as protocol_fixture


@pytest.fixture
def meeting(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", tmp_path / "whisper")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 4096)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"version": 0, "protocol_prompt": "Return JSON"})
    store.init_db()
    user = store.create_user("checkpoint@example.test", "unused")
    store.create_meeting("checkpoint", "Test", "test.wav", user["id"])
    store.update_meeting("checkpoint", status="analyzing", transcript="Saved")
    return "checkpoint"


def response(data, finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
        message=SimpleNamespace(content=json.dumps({"revision_events": [], **protocol_fixture(data)})))])


def run(meeting, create, text):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with protocol_checkpoint.meeting_scope(meeting):
        return asyncio.run(analyze.analyze_long_transcript(client, text, None))


def rows():
    with store.connect() as conn:
        return conn.execute("SELECT * FROM protocol_checkpoints").fetchall()


def test_retry_after_split_reuses_validated_parts_and_split_decision(meeting):
    first = "[реплика 1] " + "А" * 1600 + "\n"
    second = "[реплика 2] " + "Б" * 1600
    requests = []

    async def fail(**kwargs):
        body = kwargs["messages"][1]["content"]
        requests.append(body)
        if first in body:
            return response({"decisions": ["First"]})
        if second in body:
            return response({"summary": "bad"}, "length")
        raise RuntimeError("temporary failure")

    with pytest.raises(RuntimeError, match="temporary"):
        run(meeting, fail, first + second)
    assert len(requests) == 3
    assert len(rows()) == 2
    store.finish_processing_error(meeting, status_message="Error", error="Error")
    store.queue_reprocessing(store.get_meeting(meeting), resume_transcript=True)
    store.update_meeting(meeting, status="analyzing")
    requests.clear()

    async def retry(**kwargs):
        body = kwargs["messages"][1]["content"]
        requests.append(body)
        if is_review(body):
            if "Верни только поля сверки" in body or "verified_supersessions" in body:
                return response(quality_response(body))
            return response({"summary": "bad"}, "length")
        assert first not in body and second not in body
        return response({"action_items": [{"task": "Second", "source_turns": [2]}]})

    result = run(meeting, retry, first + second)
    assert result["decisions"] == ["First"]
    assert result["action_items"][0]["source_turns"] == [2]
    assert requests
    # Simulate a final-save failure: validated global review is reusable too.
    requests.clear()
    assert run(meeting, retry, first + second) == result
    assert not requests
    complete_protocol(store.get_meeting(meeting), result=result)
    assert not rows()


def test_changed_input_or_explicit_rebuild_invalidates_and_delete_cascades(meeting):
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        return response({"summary": "Complete"})

    run(meeting, create, "Original")
    assert len(rows()) == 1
    run(meeting, create, "Original")
    assert len(calls) == 1
    run(meeting, create, "Changed")
    assert len(calls) == 2 and len(rows()) == 1
    store.queue_reprocessing(store.get_meeting(meeting))
    assert not rows()
    store.update_meeting(meeting, status="analyzing")
    run(meeting, create, "Changed")
    assert len(calls) == 3 and len(rows()) == 1
    assert store.delete_meeting(meeting)
    assert not rows()


def test_unavailable_checkpoint_does_not_fail_protocol(meeting, monkeypatch):
    def unavailable(*args):
        raise OSError("private")
    monkeypatch.setattr(protocol_checkpoint.Checkpoint, "_save", unavailable)

    async def create(**kwargs):
        return response({"summary": "Complete"})

    assert run(meeting, create, "Input")["summary"] == "Complete"
