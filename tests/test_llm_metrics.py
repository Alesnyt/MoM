"""LLM diagnostics must be private and must not change provider behavior."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai import APIConnectionError, APITimeoutError, AsyncOpenAI, BadRequestError
from openai import _base_client

# Use the SDK's HTTP implementation (OpenAI 3 uses httpx2, older releases httpx).
httpx = getattr(_base_client, "httpx", None) or _base_client.httpx2

from backend import analyze, config, diagnostics, llm_metrics, name_review, prompts
from tests.protocol_schema_fixtures import complete_protocol


def response(*, usage=None, finish="stop", content=None):
    if content is None:
        content = json.dumps(complete_protocol({"title": "Meeting", "summary": "Done", "mentions": []}))
    return SimpleNamespace(usage=usage, choices=[SimpleNamespace(
        finish_reason=finish, message=SimpleNamespace(content=content),
    )])


def client_for(create):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


@pytest.fixture
def observations(monkeypatch):
    rows = []
    monkeypatch.setattr(diagnostics, "record_llm", lambda phase, metrics: rows.append((phase, metrics)))
    return rows


def test_usage_and_sizes_are_numeric_and_do_not_include_private_values(observations):
    private = "PRIVATE: user@example.test /secret/config https://internal.test key-123"
    result = response(usage=SimpleNamespace(
        prompt_tokens=100, completion_tokens=20, total_tokens=120,
        completion_tokens_details=SimpleNamespace(reasoning_tokens=12),
        prompt_tokens_details=SimpleNamespace(cached_tokens=75),
        private_value=private,
    ), content=private)
    create = AsyncMock(return_value=result)
    messages = [{"role": "system", "content": private}, {"role": "user", "content": "текст"}]
    assert asyncio.run(llm_metrics.completion(client_for(create), phase="name_review",
                                             model=private, messages=messages)) is result
    phase, data = observations[0]
    assert phase == "name_review"
    assert data["input_chars"] == len(private) + len("текст")
    assert data["input_messages"] == 2
    assert (data["prompt_tokens"], data["completion_tokens"], data["total_tokens"]) == (100, 20, 120)
    assert (data["reasoning_tokens"], data["cached_tokens"]) == (12, 75)
    assert data["outcome"] == "ok" and data["finish_reason"] == "stop"
    assert data["seconds"] >= 0 and data["ttft_seconds"] is None
    assert data["sdk_attempts"] is None and data["http_attempts"] is None
    assert private not in json.dumps(observations)
    create.assert_awaited_once_with(model=private, messages=messages)


def test_missing_or_malformed_usage_stays_unknown(observations):
    result = response(usage={"prompt_tokens": "secret", "completion_tokens": -1, "total_tokens": True,
                             "completion_tokens_details": {"reasoning_tokens": float("nan")}},
                      finish="private-server-output")
    asyncio.run(llm_metrics.completion(client_for(AsyncMock(return_value=result)), messages=[]))
    data = observations[0][1]
    assert all(data[key] is None for key in ("prompt_tokens", "completion_tokens", "total_tokens",
                                           "reasoning_tokens", "cached_tokens"))
    assert data["finish_reason"] == "other"
    assert "private-server-output" not in json.dumps(observations)


@pytest.mark.parametrize("error", [ValueError("secret internal response"), asyncio.CancelledError()])
def test_errors_and_cancellation_are_recorded_without_exception_contents(observations, error):
    with pytest.raises(type(error)):
        asyncio.run(llm_metrics.completion(client_for(AsyncMock(side_effect=error)), messages=[]))
    data = observations[0][1]
    assert data["outcome"] == ("cancelled" if isinstance(error, asyncio.CancelledError) else "error")
    assert "secret" not in json.dumps(observations)
    assert llm_metrics._attempts.get() is None


def test_unavailable_recorder_does_not_discard_response_or_replace_error(monkeypatch):
    def fail(*args):
        raise OSError("diagnostics storage unavailable")
    monkeypatch.setattr(diagnostics, "record_llm", fail)
    result = response()
    assert asyncio.run(llm_metrics.completion(client_for(AsyncMock(return_value=result)))) is result
    with pytest.raises(ValueError, match="original provider failure"):
        asyncio.run(llm_metrics.completion(client_for(AsyncMock(side_effect=ValueError("original provider failure")))))


@pytest.mark.parametrize("cls,kind", [(APITimeoutError, "timeout"), (APIConnectionError, "connection")])
def test_network_failures_have_safe_categories(observations, cls, kind):
    error = cls(request=httpx.Request("POST", "https://private.test/secret"))
    with pytest.raises(cls):
        asyncio.run(llm_metrics.completion(client_for(AsyncMock(side_effect=error))))
    assert observations[0][1]["error_kind"] == kind
    assert observations[0][1]["http_status"] is None
    assert "private" not in json.dumps(observations)


def format_rejection():
    return BadRequestError("response_format not supported; private details", body={},
                           response=httpx.Response(400, request=httpx.Request("POST", "https://private.test")))


@pytest.mark.parametrize("operation", ["protocol", "name_review"])
def test_json_fallback_is_a_distinct_logical_call_with_unchanged_params(observations, operation):
    create = AsyncMock(side_effect=[format_rejection(), response()])
    client = client_for(create)
    if operation == "protocol":
        asyncio.run(analyze.analyze_transcript(client, "Private transcript", None, system_prompt="Return JSON"))
    else:
        asyncio.run(name_review._request(client, {"name_review_prompt": "Return JSON"}, [], []))
    assert [phase for phase, _ in observations] == [operation, operation]
    assert [data["outcome"] for _, data in observations] == ["error", "ok"]
    assert [data["retry_reason"] for _, data in observations] == ["none", "json_fallback"]
    assert observations[0][1]["http_status"] == 400
    assert create.await_count == 2
    assert "response_format" in create.await_args_list[0].kwargs
    assert "response_format" not in create.await_args_list[1].kwargs
    assert "retry_reason" not in create.await_args_list[1].kwargs


def test_protocol_parts_and_merge_are_identified_without_changing_chunking(observations, monkeypatch):
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 4096)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Return JSON"})
    text = "\n".join(f"[реплика {i}] " + "Я" * 1600 for i in (1, 2))
    from tests.protocol_quality_fixtures import is_review, quality_response

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        result = quality_response(body) if is_review(body) else complete_protocol({"summary": "Done", "revision_events": []})
        return response(content=json.dumps(result))

    client = client_for(create)
    asyncio.run(analyze.analyze_long_transcript(client, text, None))
    phases = [phase for phase, _ in observations]
    assert phases[:2] == ["protocol_part", "protocol_part"]
    assert phases[2:] and set(phases[2:]) == {"protocol_review"}
    assert llm_metrics._scope.get() == ("protocol", "none")


def test_actual_sdk_retry_is_observed_without_network(observations):
    async def scenario():
        attempts = []
        async def transport(request):
            attempts.append(request.headers.get("x-stainless-retry-count"))
            if len(attempts) == 1:
                return httpx.Response(429, headers={"retry-after-ms": "1"},
                                      json={"error": {"message": "private provider details", "type": "rate_limit"}})
            return httpx.Response(200, json={
                "id": "private-id", "object": "chat.completion", "created": 1, "model": "private-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "private output"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            })
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            async with AsyncOpenAI(api_key="private-key", base_url="https://private.test/v1",
                                   http_client=http, max_retries=1) as client:
                llm_metrics.instrument_client(client)
                llm_metrics.instrument_client(client)
                assert http.event_hooks["request"].count(llm_metrics._on_request) == 1
                result = await llm_metrics.completion(client, model="private-model",
                                                      messages=[{"role": "user", "content": "private prompt"}])
                assert result.choices[0].message.content == "private output"
        assert attempts == ["0", "1"]
    asyncio.run(scenario())
    data = observations[0][1]
    assert data["http_attempts"] == data["sdk_attempts"] == 2
    assert data["http_status"] == 200 and data["outcome"] == "ok"
    assert data["http_4xx_attempts"] == 1 and data["http_429_attempts"] == 1
    assert data["last_failed_http_status"] == 429
    assert len(observations) == 1
    assert "private" not in json.dumps(observations)


def test_overlapping_calls_keep_attempts_and_phases_separate(observations):
    async def scenario():
        hooks = {"request": [], "response": []}
        async def create(**kwargs):
            attempts = 2 if kwargs["model"] == "a" else 1
            for i in range(attempts):
                await asyncio.sleep(0)
                await hooks["request"][0](SimpleNamespace(headers={"x-stainless-retry-count": str(i)}))
                await hooks["response"][0](SimpleNamespace(status_code=200))
            return response()
        client = client_for(create)
        client._client = SimpleNamespace(event_hooks=hooks)
        llm_metrics.instrument_client(client)
        async def run(phase, model):
            with llm_metrics.request_scope(phase):
                await llm_metrics.completion(client, model=model)
        await asyncio.gather(run("protocol_part", "a"), run("name_review", "b"))
    asyncio.run(scenario())
    counts = {phase: data["sdk_attempts"] for phase, data in observations}
    assert counts == {"protocol_part": 2, "name_review": 1}


def test_make_client_installs_observers_and_closes_normally(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://private.test/v1")
    async def scenario():
        client = analyze.make_client("private-key")
        assert client._mom_metrics_hooks is True
        await client.close()
        assert client.is_closed()
    asyncio.run(scenario())


def test_length_is_recorded_as_error_without_changing_provider_response(observations):
    result = response(finish="length")
    create = AsyncMock(return_value=result)
    assert asyncio.run(llm_metrics.completion(client_for(create), max_tokens=8192,
                                             retry_reason="output_split")) is result
    data = observations[0][1]
    assert data["finish_reason"] == "length"
    assert data["error_kind"] == "output_limit"
    assert data["outcome"] == "error"
    assert data["retry_reason"] == "output_split"
    assert data["max_tokens"] == 8192



def _provider_error(message, *, code=None, param=None, status=400, **fields):
    from openai import APIStatusError

    return APIStatusError(message, response=httpx.Response(status, request=httpx.Request("POST", "https://private.test/secret")),
                          body={"error": {"message": message, "code": code, "param": param, **fields}})


@pytest.mark.parametrize("message,code,param,extra,status,kind,side,reason,counts", [
    ("This model's maximum context length is 32768 tokens. However, you requested 40768 tokens (32576 in the messages, 8192 in the completion).",
     "context_length_exceeded", None, {}, 400, "context_limit", "context_total", "context_budget_rejected",
     {"provider_context_tokens": 32768, "provider_input_tokens": 32576, "provider_total_tokens": 40768,
      "provider_requested_output_tokens": 8192}),
    ("This model's maximum context length is 32768 tokens. Your messages resulted in 40000 tokens.",
     "context_length_exceeded", None, {}, 400, "context_limit", "input", "input_budget_rejected",
     {"provider_context_tokens": 32768, "provider_input_tokens": 40000}),
    ("Input tokens exceed configured limit.", "prompt_too_long", "messages", {"input_tokens": 12000, "max_input_tokens": 8192},
     400, "context_limit", "input", "input_budget_rejected", {"provider_input_tokens": 12000, "provider_max_input_tokens": 8192}),
    ("max_tokens is too large: 8192. This model's maximum context length is 32768 tokens and your request has 30000 input tokens.",
     "invalid_request_error", "max_tokens", {}, 400, "context_limit", "context_total", "context_budget_rejected",
     {"provider_context_tokens": 32768, "provider_input_tokens": 30000, "provider_requested_output_tokens": 8192}),
    ("Maximum output tokens: 4096; requested max_tokens: 8192. Model maximum context length is 98304 tokens.",
     "max_output_tokens_exceeded", "max_tokens", {}, 400, "output_limit", "output", "output_budget_rejected",
     {"provider_max_output_tokens": 4096, "provider_requested_output_tokens": 8192, "provider_context_tokens": 98304}),
    ("max_tokens is too large: 16384", "invalid_max_tokens", "max_tokens", {}, 400,
     "output_limit", "output", "output_budget_rejected", {"provider_requested_output_tokens": 16384}),
    ("Request entity too large", None, None, {}, 413, "payload_limit", "request_bytes", "payload_too_large", {}),
    ("maximum context length 8192 tokens", None, None, {}, 429, "rate_limit", "none", "rate_limited", {}),
    ("maximum context length 8192 tokens", None, None, {}, 503, "server", "none", "provider_server_error", {}),
    ("Unknown gateway refusal", "internal-private-code", None, {}, 400, "request", "unknown", "http_rejected", {}),
])
def test_provider_rejection_records_evidence_not_prompt(observations, caplog, message, code, param, extra,
                                                        status, kind, side, reason, counts):
    from backend import llm_failure

    secret = "corp-secret-987654321"
    exc = _provider_error(message + " " + secret, code=code, param=param, status=status, **extra)
    create = AsyncMock(side_effect=exc)
    with caplog.at_level("INFO", logger="mom.llm.metrics"):
        with pytest.raises(type(exc)):
            asyncio.run(llm_metrics.completion(client_for(create), model=secret,
                messages=[{"role": "system", "content": "system"}, {"role": "user", "content": secret}], max_tokens=8192))
    record = observations[0][1]
    assert record["error_kind"] == kind and record["failure_reason"] == reason
    assert record["limit_side"] == side
    assert record["http_status"] == status
    assert record["outcome"] == "error"
    assert record["prompt_tokens"] is None and record["completion_tokens"] is None
    assert record["estimated_input_tokens"] > 0 and record["max_tokens"] == 8192
    for key, value in counts.items():
        assert record[key] == value, key
    assert "llm_request_start" in caplog.text and "llm_request_end" in caplog.text
    assert secret not in caplog.text and secret not in json.dumps(record)
    assert "internal-private-code" not in caplog.text
    assert (llm_failure.classify_exception(exc)["error_kind"] == "context_limit") == (kind == "context_limit")


@pytest.mark.parametrize("actual,cap_reached,context_reached", [
    (8192, "yes", "no"), (4096, "no", "yes"), (None, "unknown", "unknown"),
])
def test_generation_length_distinguishes_known_output_cap_and_context(observations, monkeypatch,
                                                                actual, cap_reached, context_reached):
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 98304)
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    usage = None if actual is None else SimpleNamespace(
        prompt_tokens=94208 if actual == 4096 else 30000, completion_tokens=actual,
        total_tokens=98304 if actual == 4096 else 38192)
    result = response(usage=usage, finish="length", content="private reasoning omitted")
    asyncio.run(llm_metrics.completion(client_for(AsyncMock(return_value=result)), max_tokens=8192, messages=[]))
    record = observations[0][1]
    assert record["failure_reason"] == "generation_truncated" and record["limit_side"] == "output"
    assert record["limit_evidence"] == "finish_reason"
    assert record["output_cap_reached"] == cap_reached
    assert record["configured_context_cap_reached"] == context_reached
    assert record["completion_tokens"] == actual
    assert record["estimated_output_text_tokens"] is not None


@pytest.mark.parametrize("reply,kind,reason", [
    (SimpleNamespace(choices=[], base_resp={"status_code": 1002, "status_msg": "gateway-secret"}), "other", "provider_error"),
    (SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="", refusal="gateway-secret"))]),
     "model_refusal", "explicit_refusal"),
    (response(finish="content_filter"), "model_refusal", "content_filter"),
    (SimpleNamespace(choices=[]), "empty_response", "empty_choices"),
    (response(content=""), "empty_response", "empty_content"),
])
def test_200_response_error_is_classified_without_exposing_content(observations, reply, kind, reason):
    asyncio.run(llm_metrics.completion(client_for(AsyncMock(return_value=reply)), messages=[]))
    record = observations[0][1]
    assert record["outcome"] == "error" and record["error_kind"] == kind
    assert record["failure_reason"] == reason and record["failure_origin"] == "provider_response"
    assert "gateway-secret" not in json.dumps(record)
    if getattr(reply, "base_resp", None):
        assert record["provider_error_number"] == 1002


def test_validation_failure_is_linked_to_successful_transport(observations, monkeypatch):
    events = []
    monkeypatch.setattr(diagnostics, "record_llm_event", events.append)
    with pytest.raises(json.JSONDecodeError):
        asyncio.run(analyze.analyze_transcript(
            client_for(AsyncMock(return_value=response(content="not-json-private"))), "private transcript", None,
            system_prompt="JSON only"))
    record = observations[0][1]
    assert record["outcome"] == "ok"  # HTTP/finish success is not validation success.
    event = events[-1]
    assert event["event"] == "validation" and event["validation_outcome"] == "failed"
    assert event["validation_code"] == "invalid_json"
    assert event["failure_origin"] == "application_validation"
    assert event["call_seq"] == record["call_seq"]
    assert "not-json-private" not in json.dumps(events)


def test_planning_and_output_split_trace_correlate_with_the_failed_call(observations, monkeypatch):
    from tests.protocol_quality_fixtures import is_review, quality_response

    events = []
    monkeypatch.setattr(diagnostics, "record_llm_event", events.append)
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 2048)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Return JSON"})
    count = 0

    async def create(**kwargs):
        nonlocal count
        count += 1
        body = kwargs["messages"][1]["content"]
        if count == 1:
            return response(finish="length", usage=SimpleNamespace(
                prompt_tokens=1000, completion_tokens=2048, total_tokens=3048))
        data = quality_response(body) if is_review(body) else complete_protocol({"summary": "Part", "revision_events": []})
        return response(content=json.dumps(data))

    asyncio.run(analyze.analyze_long_transcript(client_for(create), "Я" * 2400, None))
    first = observations[0][1]
    plan = next(event for event in events if event["event"] == "plan")
    recovery = next(event for event in events if event.get("strategy") == "split_output")
    assert plan["strategy"] == "full" and plan["planned_parts"] == 1
    assert plan["transcript_tokens_estimate"] == 2400
    assert recovery["call_seq"] == first["call_seq"]
    assert recovery["limit_side"] == "output" and recovery["completion_tokens"] == 2048
    assert recovery["new_parts"] >= 2
    parts = [record for phase, record in observations if phase == "protocol_part"]
    assert parts and all(record["split_depth"] >= 1 and record["retry_reason"] == "output_split" for record in parts)
    assert any(phase == "protocol_review" for phase, _ in observations)
    assert any(event.get("validation_outcome") == "passed" for event in events)


def test_local_preflight_limit_is_not_a_provider_call(observations, monkeypatch):
    events = []
    monkeypatch.setattr(diagnostics, "record_llm_event", events.append)
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 4096)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 1024)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Я" * 4096})
    create = AsyncMock()
    with pytest.raises(ValueError, match="контекст"):
        asyncio.run(analyze.analyze_long_transcript(client_for(create), "Я" * 100, None))
    assert observations == [] and create.await_count == 0
    issue = events[-1]
    assert issue["event"] == "local_limit" and issue["failure_origin"] == "local_preflight"
    assert issue["limit_side"] == "context_total"
    assert issue["estimated_context_overflow_tokens"] > 0
    assert "call_seq" not in issue
