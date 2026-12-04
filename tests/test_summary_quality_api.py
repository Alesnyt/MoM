"""Admin quality history uses real authentication and publication boundaries."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend import auth, config, control, diagnostics, llm_metrics, mail, main, pipeline, prompts, store
from tests.protocol_schema_fixtures import complete_protocol

PATH = "/api/admin/summary-quality"
TRANSCRIPT = "SOURCE-TRANSCRIPT-SECRET: исходные реплики встречи"
FILENAME = "SOURCE-FILENAME-SECRET.wav"
API_KEY = "PROVIDER-KEY-SECRET"
PROVIDER_URL = "https://provider-secret.invalid/private-endpoint"
ITEM_FIELDS = {
    "id", "created_at", "title", "source_type", "duration_seconds", "model", "app_version",
    "prompt_version", "context_tokens", "output_tokens", "summary_preview", "recording",
}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    data = tmp_path / "PRIVATE-INSTALLATION-PATH"
    for module in (config, store):
        monkeypatch.setattr(module, "DB_PATH", data / "mom.db")
    monkeypatch.setattr(config, "DATA_DIR", data)
    for module in (config, main, pipeline):
        monkeypatch.setattr(module, "UPLOAD_DIR", data / "uploads")
        monkeypatch.setattr(module, "AUDIO_DIR", data / "audio")
    monkeypatch.setattr(config, "WHISPER_DIR", data / "whisper")
    monkeypatch.setattr(config, "OPENAI_API_KEY", API_KEY)
    monkeypatch.setattr(config, "OPENAI_BASE_URL", PROVIDER_URL)
    monkeypatch.setattr(config, "OPENAI_MODEL", "quality-test-model")
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 1024)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(diagnostics, "_active", {})
    monkeypatch.setattr(diagnostics, "_environment", lambda: {})
    monkeypatch.setattr(diagnostics, "_resource_values", lambda: ({}, None, None))
    # Exercise real dependencies even when another test installed an override.
    monkeypatch.setattr(main.app, "dependency_overrides", {})
    store.init_db()
    owners = [store.create_user(f"owner-{index}@example.test", "unused", archive_limit=100) for index in (1, 2)]
    for index, owner in enumerate(owners, 1):
        store.put_session(f"user-{index}", "user", user_id=owner["id"], email=owner["email"],
                          expires=time.time() + 3600)
    store.put_session("admin-token", "admin", username="quality-admin", expires=time.time() + 3600)
    store.put_session("expired-admin-token", "admin", username="quality-admin", expires=time.time() - 60)
    client = TestClient(main.app)  # No lifespan: no queue or external services.
    yield SimpleNamespace(client=client, owners=owners, data=data)
    client.close()


def publish(installation, meeting_id="quality-meeting", *, owner=0, source_type="audio", summary=None, extra=None,
            filename=FILENAME, recording: bytes | None = None):
    title = f"Результат {meeting_id}"
    result = complete_protocol({
        "title": title, "summary": summary or f"GENERATED-SUMMARY-{meeting_id}",
        "decisions": ["GENERATED-DECISION: согласовать план"],
        "action_items": [{"task": "GENERATED-TASK: подготовить план", "assignee": "Анна", "due": "завтра",
                          "priority": "high", "source_turns": [1]}],
        "decision_sources": [{"decision": "GENERATED-DECISION: согласовать план", "turns": [1]}],
        **(extra or {}),
    })
    store.create_meeting(meeting_id, title, filename, installation.owners[owner]["id"])
    if recording is not None:
        (config.UPLOAD_DIR / f"{meeting_id}{Path(filename).suffix.lower()}").write_bytes(recording)
    store.update_meeting(meeting_id, status="analyzing", transcript=TRANSCRIPT, duration_seconds=123.5,
                         transcript_segments={"source_type": source_type, "speakers": [], "segments": []})
    with config.model_settings_scope(), prompts.settings_scope():
        mail.complete_protocol(store.get_meeting(meeting_id), title=title, result=result, language="ru")
    return result


def admin(client):
    client.cookies.clear()
    client.cookies.set(auth.COOKIE_NAME, "admin-token")


@pytest.mark.parametrize("credentials", ["anonymous", "ordinary_user", "user_as_admin", "expired_admin"])
def test_list_and_detail_require_a_live_admin_session(installation, credentials):
    client = installation.client
    publish(installation)
    admin(client)
    snapshot_id = client.get(PATH).json()["items"][0]["id"]
    client.cookies.clear()
    if credentials == "ordinary_user":
        client.cookies.set(auth.USER_COOKIE, "user-1")
    elif credentials == "user_as_admin":
        client.cookies.set(auth.COOKIE_NAME, "user-1")
    elif credentials == "expired_admin":
        client.cookies.set(auth.COOKIE_NAME, "expired-admin-token")
    for path in (PATH, f"{PATH}/{snapshot_id}"):
        response = client.get(path)
        assert response.status_code == 401, response.text
        assert "GENERATED-SUMMARY" not in response.text


def test_admin_gets_global_metadata_and_full_generated_document_without_source_data(installation):
    client = installation.client
    original = publish(installation, "first", summary="Длинное саммари. " * 100, extra={
        "transcript": TRANSCRIPT, "filename": FILENAME, "api_key": API_KEY,
        "debug": {"path": str(installation.data), "endpoint": PROVIDER_URL},
    })
    publish(installation, "second", owner=1, source_type="text")
    admin(client)
    response = client.get(PATH)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    listing = response.json()
    assert set(listing) == {"limit", "items"} and listing["limit"] == 30
    second, first = listing["items"]
    assert second["id"] > first["id"]
    assert [item["title"] for item in listing["items"]] == ["Результат second", "Результат first"]
    assert [item["source_type"] for item in listing["items"]] == ["text", "audio"]
    for item in listing["items"]:
        assert set(item) == ITEM_FIELDS
        assert datetime.fromisoformat(item["created_at"]).tzinfo is not None
        assert item["duration_seconds"] == 123.5 and item["model"] == "quality-test-model"
        assert isinstance(item["app_version"], str) and item["app_version"]
        assert item["prompt_version"] == prompts.snapshot()["version"]
        assert item["context_tokens"] == 8192 and item["output_tokens"] == 1024
        assert item["recording"] == {"available": False, "filename": None, "size_bytes": None}
    assert len(first["summary_preview"]) <= 240 < len(original["summary"])
    detail = client.get(f"{PATH}/{first['id']}")
    assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
    document = detail.json()
    assert set(document) == ITEM_FIELDS | {"result"}
    assert document["result"]["summary"] == original["summary"]
    assert document["result"]["decisions"] == original["decisions"]
    assert document["result"]["action_items"] == original["action_items"]
    assert document["result"]["decision_sources"] == original["decision_sources"]
    serialized = response.text + detail.text
    assert all(private not in serialized for private in (
        TRANSCRIPT, FILENAME, API_KEY, PROVIDER_URL, str(installation.data),
        *[owner["id"] for owner in installation.owners],
        *[owner["email"] for owner in installation.owners],
    ))
    assert not {"transcript", "filename", "api_key", "debug"} & set(document["result"])


def test_owner_edits_and_deletion_do_not_expose_or_replace_the_admin_copy(installation):
    client = installation.client
    publish(installation, "owner-meeting", summary="GENERATED-ORIGINAL-SUMMARY")
    publish(installation, "other-meeting", owner=1, summary="OTHER-OWNER-PRIVATE-SUMMARY")
    admin(client)
    snapshot_id = next(item["id"] for item in client.get(PATH).json()["items"] if item["title"] == "Результат owner-meeting")
    client.cookies.clear()
    client.cookies.set(auth.USER_COOKIE, "user-1")
    meeting = client.get("/api/meetings/owner-meeting").json()
    saved = client.patch("/api/meetings/owner-meeting/protocol", json={
        "revision": meeting["result_revision"], "summary": "USER-EDITED-SUMMARY",
    })
    assert saved.status_code == 200, saved.text
    current = client.get("/api/meetings/owner-meeting")
    assert current.json()["result"]["summary"] == "USER-EDITED-SUMMARY"
    assert "GENERATED-ORIGINAL-SUMMARY" not in current.text
    listing = client.get("/api/meetings")
    assert [row["id"] for row in listing.json()] == ["owner-meeting"]
    assert "OTHER-OWNER-PRIVATE-SUMMARY" not in listing.text
    assert client.get("/api/meetings/other-meeting").status_code == 404
    assert client.get(f"/api/meetings/{snapshot_id}").status_code == 404
    assert client.get(f"{PATH}/{snapshot_id}").status_code == 401
    assert client.delete("/api/meetings/owner-meeting").status_code == 200
    assert client.get("/api/meetings/owner-meeting").status_code == 404
    admin(client)
    snapshots = client.get(PATH).json()["items"]
    assert len(snapshots) == 2  # A manual edit did not append another generation.
    old = client.get(f"{PATH}/{snapshot_id}")
    assert old.status_code == 200 and old.json()["result"]["summary"] == "GENERATED-ORIGINAL-SUMMARY"


def test_evicted_and_unknown_snapshot_ids_return_uncached_404(installation):
    client = installation.client
    publish(installation, "oldest")
    admin(client)
    oldest = client.get(PATH).json()["items"][0]["id"]
    # One HTTP-level retention boundary; detailed storage semantics live in the
    # dedicated summary_quality unit tests.
    for number in range(30):
        publish(installation, f"new-{number}", owner=number % 2)
    items = client.get(PATH).json()["items"]
    assert len(items) == 30 and oldest not in {item["id"] for item in items}
    assert items[0]["title"] == "Результат new-29"
    for snapshot_id in (oldest, 999999):
        response = client.get(f"{PATH}/{snapshot_id}")
        assert response.status_code == 404 and response.headers["cache-control"] == "no-store"
        assert "GENERATED-SUMMARY" not in response.text


def test_pipeline_captures_generated_document_but_diagnostics_remain_content_free(installation, monkeypatch):
    client = installation.client
    owner = installation.owners[0]
    meeting_id = "pipeline-private-meeting"
    result = complete_protocol({"title": "GENERATED-TITLE-SECRET", "summary": "GENERATED-SUMMARY-SECRET",
                                "decisions": ["GENERATED-DECISION-SECRET"]})
    store.create_meeting(meeting_id, "SOURCE-TITLE-SECRET", FILENAME, owner["id"])
    store.update_meeting(meeting_id, status="analyzing", transcript=TRANSCRIPT,
                         transcript_segments={"source_type": "text", "speakers": [], "segments": []})
    reply = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop",
        message=SimpleNamespace(content=json.dumps(result, ensure_ascii=False)))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120))
    provider = SimpleNamespace(close=AsyncMock(), chat=SimpleNamespace(
        completions=SimpleNamespace(create=AsyncMock(return_value=reply))))
    monkeypatch.setattr(pipeline, "make_client", lambda *args, **kwargs: provider)

    async def generate(model_client, transcript, *args, **kwargs):
        assert transcript == TRANSCRIPT
        response = await llm_metrics.completion(model_client, phase="protocol", model=config.get_chat_model(),
            max_tokens=1024, messages=[{"role": "system", "content": "PRIVATE-SYSTEM-PROMPT"},
                                       {"role": "user", "content": transcript}])
        return json.loads(response.choices[0].message.content)

    monkeypatch.setattr(pipeline, "_analyze_with_heartbeat", generate)
    try:
        asyncio.run(pipeline.process_meeting(meeting_id))
    finally:
        control.release(meeting_id)
    assert store.get_meeting(meeting_id)["status"] == "done"
    admin(client)
    snapshot, = client.get(PATH).json()["items"]
    detail = client.get(f"{PATH}/{snapshot['id']}").json()
    assert detail["result"]["summary"] == result["summary"]
    exported = client.get("/api/admin/diagnostics/export")
    assert exported.status_code == 200
    run, = exported.json()["runs"]
    assert run["status"] == "done" and len(run["llm"]) == 1
    assert all(private not in exported.text for private in (
        TRANSCRIPT, FILENAME, API_KEY, PROVIDER_URL, str(installation.data),
        "GENERATED-TITLE-SECRET", "GENERATED-SUMMARY-SECRET", "GENERATED-DECISION-SECRET",
        "PRIVATE-SYSTEM-PROMPT", meeting_id, owner["email"], owner["id"],
    ))
