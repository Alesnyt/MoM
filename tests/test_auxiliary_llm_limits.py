"""Auxiliary LLM work uses the effective profile and private durable telemetry."""
import asyncio
import json
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from openai import APIStatusError, AsyncOpenAI, _base_client

from backend import (
    analyze, config, context_budget, diagnostics, llm_metrics, name_review,
    prompts, protocol_editor as editor, store, term_discovery,
)

httpx = getattr(_base_client, "httpx", None) or _base_client.httpx2


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "PRIVATE-KEY")
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://private-provider.invalid/v1")
    monkeypatch.setattr(config, "OPENAI_MODEL", "private-model")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "mom.db")
    monkeypatch.setattr(diagnostics, "_active", {})
    monkeypatch.setattr(diagnostics, "_environment", lambda: {})
    monkeypatch.setattr(diagnostics, "_resource_values", lambda: ({}, None, None))
    store.init_db()


def profile(monkeypatch, context, output):
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", json.dumps({config._protocol_profile_id(): {
        "context_tokens": context, "output_tokens": output,
    }}))


class Client:
    def __init__(self, result, *, finish="stop", error=None):
        self.chat = SimpleNamespace(completions=self)
        self.calls = []
        self.result, self.finish, self.error = result, finish, error

    def with_options(self, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(choices=[SimpleNamespace(finish_reason=self.finish,
            message=SimpleNamespace(content=json.dumps(self.result, ensure_ascii=False)))])


def request_size(request):
    return sum(context_budget.estimate_tokens(row["content"]) for row in request["messages"]) + request["max_tokens"] + 256


def test_name_review_covers_every_piece_and_budgets_neighbours_and_json(isolated, monkeypatch):
    profile(monkeypatch, 4096, 512)
    texts = [('Оля: "текст"\n\t😀 ' * 300), "Оля, ответь."]
    doc = {"speakers": [{"id": "S1", "name": "Аля"}],
           "segments": [{"speaker": "S1", "text": text} for text in texts]}
    client = Client({"mentions": []})
    result = asyncio.run(name_review.review_names(client, doc))
    assert result["name_review"]["status"] == "done"
    assert result["segments"] == doc["segments"]
    assert len(client.calls) > 1
    seen = {}
    for call in client.calls:
        assert call["max_tokens"] == 512 and request_size(call) <= 4096
        for row in json.loads(call["messages"][1]["content"])["segments"]:
            seen[row["segment_index"]] = row["text"]
    assert "".join(seen[index] for index in sorted(seen)) == "".join(texts)


def test_name_review_unusable_prompt_makes_no_request_and_keeps_source(isolated, monkeypatch):
    profile(monkeypatch, 4096, 512)
    monkeypatch.setattr(prompts, "snapshot", lambda: {
        "name_review_prompt": "Ж" * 5000, "name_review_enabled": True, "version": 1,
    })
    doc = {"speakers": [{"id": "S1", "name": "Анна"}], "segments": [{"speaker": "S1", "text": "Анна, привет!"}]}
    client = Client({"mentions": []})
    result = asyncio.run(name_review.review_names(client, doc))
    assert result["name_review"]["status"] == "error"
    assert result["segments"] == doc["segments"] and not client.calls


def test_name_review_cache_does_not_cross_provider_profiles(isolated, monkeypatch):
    doc = {"speakers": [{"id": "S1", "name": "Анна"}], "segments": [{"speaker": "S1", "text": "Анна, привет!"}]}
    client = Client({"mentions": []})
    first = asyncio.run(name_review.review_names(client, doc))
    asyncio.run(name_review.review_names(client, first))
    assert len(client.calls) == 1
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://another-private-provider.invalid/v1")
    second = asyncio.run(name_review.review_names(client, first))
    assert len(client.calls) == 2
    assert second["name_review"]["fingerprint"] != first["name_review"]["fingerprint"]


def test_proofreading_output_override_above_global_context_cannot_hang():
    # This scenario used to halve a negative size forever. Run it out of
    # process so a regression fails within a bound instead of hanging pytest.
    source = '''
import json
from backend import config, protocol_editor
config.PROTOCOL_CONTEXT_TOKENS = 98304
config.PROTOCOL_MODEL_LIMITS = json.dumps({config._protocol_profile_id(): {
    "context_tokens": 262144, "output_tokens": 131072}})
text = "Проверить текст согласно решению. " * 1000
assert "".join(p["summary"] for p in protocol_editor.batches({"summary": text})) == text
'''
    completed = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr


def test_proofreading_uses_profile_and_preserves_every_field(isolated, monkeypatch):
    profile(monkeypatch, 4096, 512)
    fields = {"summary": ('Текст "цитата"\n\t😀 ' * 400), "title": "Название", "decisions.0": "Решение" * 300}
    chunks = list(editor.batches(fields))
    assert len(chunks) > 1
    rebuilt = {name: "".join(chunk.get(name, "") for chunk in chunks) for name in fields}
    assert rebuilt == fields
    for chunk in chunks:
        cost = (context_budget.estimate_tokens(editor.PROMPT) +
                context_budget.estimate_tokens(json.dumps(chunk, ensure_ascii=False)) + editor._output_limit() + 256)
        assert cost <= 4096


def test_proofreading_rejects_unusable_prompt_or_field_framing(isolated, monkeypatch):
    profile(monkeypatch, 4096, 512)
    with pytest.raises(ValueError, match="Поле документа"):
        list(editor.batches({"field" * 1000: "Я"}))
    monkeypatch.setattr(editor, "PROMPT", "Ж" * 5000)
    with pytest.raises(ValueError, match="Недостаточно контекста"):
        list(editor.batches({"summary": "Я"}))


async def connected():
    return False


@pytest.mark.parametrize("operation", ["proofread", "term_discovery"])
def test_auxiliary_calls_have_private_durable_runs(isolated, monkeypatch, operation):
    profile(monkeypatch, 4096, 512)
    client = Client({"suggestions": [], "candidates": []})
    monkeypatch.setattr(editor, "make_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(analyze, "make_client", lambda *args, **kwargs: client)
    private = "Секретный текст PRIVATE-DOCUMENT"
    if operation == "proofread":
        assert asyncio.run(editor.proofread({"summary": private}, connected)) == []
    else:
        _, parts = term_discovery.original_parts(json.dumps({"segments": [{"text": private * 130}]}))
        assert asyncio.run(term_discovery.extract(parts)) == []
        assert len(client.calls) > 1
    assert all(request_size(call) <= 4096 for call in client.calls)
    report = diagnostics.export_report()
    run, = report["runs"]
    assert run["phase"] == operation and run["status"] == "done"
    assert len(run["llm"]) == len(client.calls)
    assert all(row["phase"] == operation and row["outcome"] == "ok" for row in run["llm"])
    assert any(row["validation_outcome"] == "passed" for row in run["llm_events"])
    serialized = json.dumps(report)
    assert all(secret not in serialized for secret in (private, "PRIVATE-KEY", "private-provider", "private-model"))
    assert not diagnostics._active


@pytest.mark.parametrize("operation", ["proofread", "term_discovery"])
def test_auxiliary_truncated_generation_does_not_count_as_success(isolated, monkeypatch, operation):
    client = Client({"suggestions": [], "candidates": []}, finish="length")
    monkeypatch.setattr(editor, "make_client", lambda *args, **kwargs: client)
    monkeypatch.setattr(analyze, "make_client", lambda *args, **kwargs: client)
    if operation == "proofread":
        with pytest.raises(editor.HTTPException) as error:
            asyncio.run(editor.proofread({"summary": "Текст"}, connected))
        assert error.value.status_code == 502
    else:
        with pytest.raises(ValueError):
            asyncio.run(term_discovery.extract([{"id": 0, "turn": 0, "text": "Название"}]))
    run, = diagnostics.export_report()["runs"]
    assert run["status"] == "error"
    assert run["llm"][0]["error_kind"] == "output_limit"
    assert not diagnostics._active


def test_auxiliary_scope_preserves_parent_and_closes_on_cancellation(isolated):
    async def scenario():
        run = diagnostics.begin_run("private-meeting", "protocol")
        with diagnostics.run_scope(run):
            async with llm_metrics.operation_scope("proofread"):
                assert diagnostics.current_trace_ref() == run.id[:16]
        diagnostics.finish_run(run, status="done")
        with pytest.raises(asyncio.CancelledError):
            async with llm_metrics.operation_scope("term_discovery"):
                raise asyncio.CancelledError
    asyncio.run(scenario())
    assert {row["status"] for row in diagnostics.export_report()["runs"]} == {"done", "cancelled"}
    assert not diagnostics._active


def test_auxiliary_diagnostics_failure_does_not_block_work(monkeypatch):
    def unavailable(*args):
        raise OSError("private-path")
    monkeypatch.setattr(diagnostics, "begin_run", unavailable)
    async def scenario():
        async with llm_metrics.operation_scope("proofread"):
            pass
    asyncio.run(scenario())


@pytest.mark.parametrize("stage,cancel", [("begin", False), ("finish", False), ("begin", True)])
def test_auxiliary_storage_never_blocks_event_loop_or_orphans_cancelled_run(isolated, monkeypatch, stage, cancel):
    entered, release = threading.Event(), threading.Event()
    original = diagnostics._persist
    loop_thread = threading.get_ident()

    def persist(run, **kwargs):
        assert threading.get_ident() != loop_thread
        if run.finished == (stage == "finish"):
            entered.set()
            assert release.wait(3), "test did not release diagnostics persistence"
        return original(run, **kwargs)

    monkeypatch.setattr(diagnostics, "_persist", persist)

    async def work():
        async with llm_metrics.operation_scope("proofread"):
            pass

    async def scenario():
        task = asyncio.create_task(work())
        try:
            async def started():
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            await asyncio.wait_for(started(), 1)
            # This coroutine must run while persistence is still blocked in a
            # worker. A synchronous collector would already finish the task.
            assert not task.done()
            if cancel:
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()  # Repeated cancellation must also retain the run.
            release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())
    run, = diagnostics.export_report()["runs"]
    assert run["status"] == ("cancelled" if cancel else "done")
    assert not diagnostics._active


@pytest.mark.parametrize("operation", ["proofread", "term_discovery"])
@pytest.mark.parametrize("status", [200, 429, 503])
def test_auxiliary_sdk_copies_preserve_transport_observations(isolated, monkeypatch, operation, status):
    """Use real SDK option copies; a fake returning self conceals lost markers."""
    requests = []

    async def scenario():
        async def transport(request):
            requests.append(request)
            if status != 200:
                return httpx.Response(status, json={"error": {
                    "message": "PRIVATE-PROVIDER-DETAILS", "type": "rate_limit" if status == 429 else "server_error",
                }})
            return httpx.Response(200, json={
                "id": "PRIVATE-REPLY-ID", "object": "chat.completion", "created": 1, "model": "private-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps({
                    "suggestions": [], "candidates": [],
                })}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            # Exercise make_client -> instrumented SDK -> with_options copy ->
            # the actual proofread/term helper. No remote connection is opened.
            monkeypatch.setattr(analyze, "AsyncOpenAI", lambda **kwargs: AsyncOpenAI(http_client=http, **kwargs))

            async def work():
                if operation == "proofread":
                    return await editor.proofread({"summary": "Секретный текст PRIVATE-DOCUMENT"}, connected)
                return await term_discovery.extract([{"id": 0, "turn": 0, "text": "Секретный текст PRIVATE-DOCUMENT"}])

            if status == 200:
                assert await work() == []
            elif operation == "proofread":
                with pytest.raises(editor.HTTPException) as failure:
                    await work()
                assert failure.value.status_code == 502
            else:
                with pytest.raises(APIStatusError) as failure:
                    await work()
                assert failure.value.status_code == status
            assert http.event_hooks["request"].count(llm_metrics._on_request) == 1
            assert http.event_hooks["response"].count(llm_metrics._on_response) == 1

    asyncio.run(scenario())
    run, = diagnostics.export_report()["runs"]
    call, = run["llm"]
    assert len(requests) == 1  # max_retries=0 must remain effective.
    assert call["phase"] == operation and call["http_status"] == status
    assert call["http_attempts"] == call["sdk_attempts"] == 1
    assert call["http_4xx_attempts"] == call["http_429_attempts"] == int(status == 429)
    assert call["http_5xx_attempts"] == int(status == 503)
    assert call["last_failed_http_status"] == (None if status == 200 else status)
    assert run["status"] == ("done" if status == 200 else "error")
    serialized = json.dumps(run)
    assert all(secret not in serialized for secret in (
        "PRIVATE-DOCUMENT", "PRIVATE-KEY", "PRIVATE-PROVIDER-DETAILS", "private-provider", "PRIVATE-REPLY-ID",
    ))
