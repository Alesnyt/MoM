import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import analyze, config, control, prompts, protocol_checkpoint
from tests.protocol_schema_fixtures import complete_protocol


@pytest.mark.parametrize("during_cache", [False, True])
def test_stop_prevents_following_fragment_requests(monkeypatch, during_cache):
    meeting_id = "stop-protocol-fragments"
    calls, writes = [], []

    class Cache:
        async def get(self, *args):
            if during_cache:
                control.request_stop(meeting_id, restart=False)
                return {"state": "result", "result": complete_protocol({"revision_events": []})}
            return None

        async def put(self, *args):
            writes.append(args)

    cache = Cache()
    cache.meeting_id = meeting_id

    async def open_cache(*args):
        return cache

    async def create(**kwargs):
        calls.append(kwargs)
        control.request_stop(meeting_id, restart=False)
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(
            content=json.dumps(complete_protocol({"revision_events": []}))))])

    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 4096)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 1024)
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Return complete JSON"})
    monkeypatch.setattr(protocol_checkpoint, "open_checkpoint", open_cache)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    try:
        with pytest.raises(control.ProcessingStopped):
            asyncio.run(analyze.analyze_long_transcript(client, "[реплика 1] " + "Обсуждение. " * 1000, "План"))
        assert len(calls) == (0 if during_cache else 1)
        assert writes == []
    finally:
        control.release(meeting_id)
