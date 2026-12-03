import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import analyze, protocol_quality
from tests.protocol_schema_fixtures import complete_protocol


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("payload", [{}, {"title": "Встреча"}, {"revision_events": []}])
def test_incomplete_model_response_cannot_be_a_finished_protocol(partial, payload):
    with pytest.raises((ValueError, protocol_quality.ProtocolQualityError)):
        analyze._parse_result(json.dumps(payload), partial=partial)


@pytest.mark.parametrize("field", ["title", "language", "summary", "participants", "date_hint",
                                   "key_points", "decisions", "action_items", "mom"])
def test_model_response_requires_each_document_field(field):
    payload = complete_protocol()
    del payload[field]
    with pytest.raises(ValueError):
        analyze._parse_result(json.dumps(payload))


@pytest.mark.parametrize("field", ["title", "language", "summary"])
@pytest.mark.parametrize("value", ["", " \n\t"])
def test_blank_required_model_text_is_rejected(field, value):
    with pytest.raises(ValueError):
        analyze._parse_result(json.dumps(complete_protocol({field: value})))


def test_no_decisions_or_tasks_is_a_valid_explicit_result():
    payload = complete_protocol({"summary": "Обменялись статусами, решений и поручений не было."})
    result = analyze._parse_result(json.dumps(payload))
    assert result["decisions"] == [] and result["action_items"] == []
    assert result["summary"] == payload["summary"]


def test_partial_requires_explicit_revision_check():
    payload = complete_protocol()
    with pytest.raises(protocol_quality.ProtocolQualityError):
        analyze._parse_result(json.dumps(payload), partial=True)
    assert analyze._parse_result(json.dumps({**payload, "revision_events": []}), partial=True)["revision_events"] == []


def test_saved_legacy_documents_remain_readable():
    result = analyze.StoredProtocolResult.model_validate({"summary": "Старый протокол"})
    assert result.title == "Встреча"
    assert result.decisions == []


def test_incomplete_recovery_record_is_regenerated(monkeypatch):
    from backend import prompts, protocol_checkpoint

    class Cache:
        async def get(self, *args):
            return {"state": "result", "result": {}}

        async def put(self, *args):
            pass

    async def open_cache(*args):
        return Cache()

    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            content=json.dumps(complete_protocol({"summary": "Проверенный результат"}))))])

    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Return complete JSON"})
    monkeypatch.setattr(protocol_checkpoint, "open_checkpoint", open_cache)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    result = asyncio.run(analyze.analyze_long_transcript(client, "Обсудили план встречи", "План"))
    assert len(calls) == 1
    assert result["summary"] == "Проверенный результат"
