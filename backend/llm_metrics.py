"""Numeric/allowlisted observations of LLM requests, never their contents."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncIterator, Iterator

from . import config, context_budget, llm_failure, llm_schema

log = logging.getLogger("mom.llm.metrics")
_scope: ContextVar[tuple[str, str]] = ContextVar("llm_metric_scope", default=("protocol", "none"))
_details: ContextVar[dict | None] = ContextVar("llm_metric_details", default=None)
_last: ContextVar[dict | None] = ContextVar("llm_metric_last", default=None)
_sequence = itertools.count(1)
_DETAIL_FIELDS = frozenset({
    "part_index", "part_total", "split_depth", "chunk_chars", "chunk_tokens_estimate",
    "overlap_chars", "candidate_count", "revision_event_count", "review_pass", "source_scope",
})


@dataclass
class _Attempts:
    http: int = 0
    sdk: int | None = None
    status: int | None = None
    client_errors: int = 0
    server_errors: int = 0
    rate_limits: int = 0
    last_failed_status: int | None = None


_attempts: ContextVar[_Attempts | None] = ContextVar("llm_metric_attempts", default=None)


def _integer(value: Any) -> int | None:
    return llm_failure.integer(value)


def _field(value: Any, key: str) -> Any:
    return llm_failure.field(value, key)


async def _on_request(request: Any) -> None:
    try:
        observation = _attempts.get()
        if observation is None:
            return
        observation.http += 1
        raw = request.headers.get("x-stainless-retry-count", "")
        if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 4:
            observation.sdk = max(observation.sdk or 0, int(raw) + 1)
    except Exception:
        pass


async def _on_response(response: Any) -> None:
    try:
        observation = _attempts.get()
        status = _integer(response.status_code)
        if observation is not None and status is not None and 100 <= status <= 599:
            observation.status = status
            if 400 <= status <= 499:
                observation.client_errors += 1
                observation.last_failed_status = status
                if status == 429:
                    observation.rate_limits += 1
            elif 500 <= status <= 599:
                observation.server_errors += 1
                observation.last_failed_status = status
    except Exception:
        pass


def instrument_client(client: Any) -> None:
    """Attach observations to the SDK-owned HTTP pool without changing its options.

    Hooks observe status/counts only, not URLs, bodies, authorization or other
    response headers. Unsupported/custom clients keep transport counts unknown.
    """
    try:
        if getattr(client, "_mom_metrics_hooks", False) is True:
            return
        hooks = client._client.event_hooks
        if not isinstance(hooks, dict):
            return
        requests, responses = hooks.get("request"), hooks.get("response")
        if not isinstance(requests, list) or not isinstance(responses, list):
            return
        if _on_request not in requests:
            requests.append(_on_request)
        if _on_response not in responses:
            responses.append(_on_response)
        client._mom_metrics_hooks = True
    except Exception:
        pass


@contextmanager
def request_scope(phase: str, retry_reason: str = "none") -> Iterator[None]:
    token = _scope.set((phase, retry_reason))
    try:
        yield
    finally:
        _scope.reset(token)


@asynccontextmanager
async def operation_scope(phase: str) -> AsyncIterator[None]:
    """Persist auxiliary operations that have no meeting pipeline trace.

    The anonymous key is random: document contents, terms, user IDs and URLs
    never enter this trace. Existing meeting runs remain the owning scope.
    A broken diagnostics store must not prevent the underlying operation.
    """
    from . import diagnostics
    from .background import run_sync

    if diagnostics.current_trace_ref():
        yield
        return
    captured = []

    def begin():
        try:
            captured.append(diagnostics.begin_run(uuid.uuid4().hex, phase))
            diagnostics.sample_run(captured[0])
        except Exception:
            pass

    def finish(status):
        if not captured:
            return
        try:
            diagnostics.sample_run(captured[0])
        except Exception:
            pass
        try:
            diagnostics.finish_run(captured[0], status=status)
        except Exception:
            pass

    try:
        # run_sync waits for its thread even on repeated cancellation. Capture
        # the run inside that thread so cancellation cannot orphan a new trace.
        await run_sync(begin)
    except asyncio.CancelledError:
        await run_sync(finish, "cancelled")
        raise
    if not captured:
        yield
        return
    status = "error"
    try:
        with diagnostics.run_scope(captured[0]):
            yield
        status = "done"
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    finally:
        await run_sync(finish, status)


@contextmanager
def request_details(**values: Any) -> Iterator[None]:
    """Apply bounded numeric/enum metadata to all SDK calls in this operation."""
    safe = llm_schema.clean({key: value for key, value in values.items() if key in _DETAIL_FIELDS})
    token = _details.set({**(_details.get() or {}), **safe})
    try:
        yield
    finally:
        _details.reset(token)


def forget_last_call() -> None:
    _last.set(None)


def _trace() -> dict:
    try:
        from . import diagnostics

        ref = diagnostics.current_trace_ref()
        return {"trace_ref": ref} if ref else {}
    except Exception:
        return {}


def _log(kind: str, data: dict, *, warning: bool = False) -> None:
    try:
        # The same allowlist is applied again when persisting/exporting. Never
        # interpolate a provider exception, a model name or a request payload.
        (log.warning if warning else log.info)("%s %s", kind, json.dumps(
            llm_schema.clean(data), ensure_ascii=True, separators=(",", ":"), allow_nan=False))
    except Exception:
        pass


def event(kind: str, *, phase: str | None = None, link: bool = False, **values: Any) -> None:
    """Non-HTTP planning/recovery/validation event, not an extra LLM call."""
    try:
        current = _last.get() if link else None
        record = llm_schema.clean({
            **_trace(), **(_details.get() or {}),
            **({key: current[key] for key in ("call_seq", "limit_side", "failure_reason", "failure_origin",
                                               "error_kind", "limit_evidence", "prompt_tokens", "completion_tokens",
                                               "total_tokens", "max_tokens", "estimated_input_tokens",
                                               "configured_context_tokens", "provider_input_tokens",
                                               "provider_context_tokens", "provider_requested_output_tokens")
                if key in current} if current is not None else {}),
            **values, "event": kind,
            "phase": phase or (current["phase"] if current is not None else _scope.get()[0]),
        })
        _log("llm_event", record, warning=kind == "local_limit" or record.get("validation_outcome") == "failed")
        from . import diagnostics

        diagnostics.record_llm_event(record)
    except Exception:
        pass


@contextmanager
def validation_scope(*, phase: str | None = None, error_code: str = "invalid_schema") -> Iterator[None]:
    """Record application parsing/verification separately from transport success."""
    try:
        yield
    except Exception as exc:
        code = "invalid_json" if isinstance(exc, json.JSONDecodeError) else getattr(exc, "diagnostic_code", error_code)
        event("validation", phase=phase, link=True, validation_outcome="failed", validation_code=code,
              failure_origin="application_validation")
        raise
    else:
        event("validation", phase=phase, link=True, validation_outcome="passed", validation_code="none")


def _input_texts(messages: Any) -> list[tuple[str, str]]:
    if not isinstance(messages, (list, tuple)):
        return []
    texts = []
    for message in messages:
        role = _field(message, "role")
        content = _field(message, "content")
        if isinstance(content, str):
            texts.append((role, content))
        elif isinstance(content, (list, tuple)):
            for part in content:
                text = _field(part, "text")
                if isinstance(text, str):
                    texts.append((role, text))
    return texts


def _counter():
    try:
        count = context_budget.token_counter()
        return count, "conservative" if count is context_budget.estimate_tokens else "local_tokenizer"
    except Exception:
        return context_budget.estimate_tokens, "conservative_fallback"


def _input_metrics(kwargs: dict, phase: str, count, method: str) -> dict:
    messages = kwargs.get("messages")
    texts = _input_texts(messages)
    counts = [(role, count(text)) for role, text in texts]
    estimated = sum(size for _, size in counts)
    output = _integer(kwargs.get("max_tokens"))
    if output is None:
        output = _integer(kwargs.get("max_completion_tokens"))
    limits = config.get_protocol_limits()
    framing = 256 if phase in llm_schema.PHASES else None
    requested = estimated + output if output is not None else None
    return {
        "input_chars": sum(len(text) for _, text in texts),
        "input_messages": len(messages) if isinstance(messages, (list, tuple)) else 0,
        "max_tokens": output,
        "configured_context_tokens": limits.context_tokens,
        "configured_output_tokens": limits.output_tokens,
        "estimated_input_tokens": estimated,
        "estimated_system_tokens": sum(size for role, size in counts if role == "system"),
        "estimated_user_tokens": sum(size for role, size in counts if role == "user"),
        "estimated_request_tokens": requested,
        "framing_reserve_tokens": framing,
        "estimated_context_overflow_tokens": (
            max(0, requested + (framing or 0) - limits.context_tokens) if requested is not None else None),
        "token_count_method": method,
        "json_mode": "json_object" if kwargs.get("response_format") == {"type": "json_object"} else "plain",
    }


def _usage(response: Any) -> dict:
    usage = _field(response, "usage")
    completion = _field(usage, "completion_tokens_details")
    prompt = _field(usage, "prompt_tokens_details")
    return {
        "prompt_tokens": _integer(_field(usage, "prompt_tokens")),
        "completion_tokens": _integer(_field(usage, "completion_tokens")),
        "total_tokens": _integer(_field(usage, "total_tokens")),
        "reasoning_tokens": _integer(_field(completion, "reasoning_tokens")),
        "cached_tokens": _integer(_field(prompt, "cached_tokens")),
    }


def _cap(actual: int | None, limit: int | None) -> str:
    if actual is None or limit is None:
        return "unknown"
    return "yes" if actual >= limit else "no"


async def completion(client: Any, *, phase: str | None = None,
                     retry_reason: str | None = None, **kwargs: Any) -> Any:
    """Observe one SDK invocation, including internal retries, without changing it."""
    observed = _Attempts()
    token = _attempts.set(observed)
    current_phase, current_retry = _scope.get()
    current_phase = phase or current_phase
    call = {**_trace(), "call_seq": next(_sequence), "phase": current_phase,
            "retry_reason": retry_reason or current_retry, **(_details.get() or {})}
    _last.set(call)
    count, method = _counter()
    try:
        call.update(_input_metrics(kwargs, current_phase, count, method))
    except Exception:
        # A broken optional tokenizer or collector must not block a request.
        try:
            count, method = context_budget.estimate_tokens, "conservative_fallback"
            call.update(_input_metrics(kwargs, current_phase, count, method))
        except Exception:
            pass
    _log("llm_request_start", call)
    started = time.perf_counter()
    outcome, status, reply = "error", None, None
    failure = {"error_kind": "other", "failure_reason": "unknown", "limit_side": "unknown",
               "failure_origin": "unknown", "limit_evidence": "unknown"}
    try:
        reply = await client.chat.completions.create(**kwargs)
        outcome = "ok"
        return reply
    except asyncio.CancelledError:
        outcome = "cancelled"
        failure = {"error_kind": "cancelled", "failure_reason": "cancelled",
                   "limit_side": "none", "failure_origin": "sdk", "limit_evidence": "exception_type"}
        raise
    except Exception as exc:
        try:
            status = _integer(getattr(exc, "status_code", None))
            failure = llm_failure.classify_exception(exc, status)
        except Exception:
            pass
        raise
    finally:
        elapsed = time.perf_counter() - started
        _attempts.reset(token)
        try:
            finish = llm_failure.finish_reason(reply)
            choices = _field(reply, "choices")
            if outcome == "ok":
                failure = llm_failure.classify_response(reply, finish)
                if failure["error_kind"] != "none":
                    outcome = "error"
            has_hooks = getattr(client, "_mom_metrics_hooks", False) is True
            usage = _usage(reply)
            actual_total = usage["total_tokens"]
            if actual_total is None and usage["prompt_tokens"] is not None and usage["completion_tokens"] is not None:
                actual_total = usage["prompt_tokens"] + usage["completion_tokens"]
            content = _field(_field(choices[0], "message"), "content") if isinstance(choices, (list, tuple)) and choices else None
            try:
                visible_tokens = count(content) if isinstance(content, str) else None
            except Exception:
                visible_tokens = None
            record = llm_schema.clean({
                **call, **usage, **failure, "seconds": elapsed, "finish_reason": finish, "outcome": outcome,
                "output_chars": len(content) if isinstance(content, str) else None,
                "estimated_output_text_tokens": visible_tokens,
                "output_cap_reached": _cap(usage["completion_tokens"], call.get("max_tokens")),
                "configured_context_cap_reached": _cap(actual_total, call.get("configured_context_tokens")),
                "http_status": status if status is not None and 100 <= status <= 599 else observed.status,
                "sdk_attempts": observed.sdk if has_hooks else None,
                "http_attempts": observed.http if has_hooks else None,
                "http_4xx_attempts": observed.client_errors if has_hooks else None,
                "http_5xx_attempts": observed.server_errors if has_hooks else None,
                "http_429_attempts": observed.rate_limits if has_hooks else None,
                "last_failed_http_status": observed.last_failed_status if has_hooks else None,
                "ttft_seconds": None,
            })
            _last.set(record)
            _log("llm_request_end", record, warning=outcome == "error")
            from . import diagnostics

            diagnostics.record_llm(current_phase, record)
        except Exception:
            pass
