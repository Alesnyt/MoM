"""Normalize provider failures without retaining messages, URLs or request bodies.

Only fixed categories and explicitly labelled token counts leave this module.
A provider's context-window error is not necessarily an input-only error.
"""
from __future__ import annotations

import re
from typing import Any

from openai import APIConnectionError, APITimeoutError


CONTEXT_CODES = frozenset({
    "context_length_exceeded", "max_context_length_exceeded", "context_window_exceeded",
    "context_length_error", "max_model_len_exceeded",
})
INPUT_CODES = frozenset({
    "input_length_exceeded", "input_token_limit_exceeded", "max_input_tokens_exceeded",
    "prompt_too_long", "input_too_long", "prompt_length_exceeded",
})
OUTPUT_CODES = frozenset({
    "max_output_tokens_exceeded", "output_token_limit_exceeded", "output_length_exceeded",
    "invalid_max_tokens", "max_completion_tokens_exceeded",
})
OTHER_CODES = frozenset({
    "model_not_found", "model_not_available", "invalid_api_key", "authentication_error",
    "permission_denied", "rate_limit_exceeded", "insufficient_quota", "content_filter",
    "content_policy_violation", "invalid_request_error", "unsupported_value",
    "unsupported_parameter", "invalid_parameter", "invalid_argument",
    "request_too_large", "payload_too_large", "server_error", "overloaded",
})
PROVIDER_CODES = CONTEXT_CODES | INPUT_CODES | OUTPUT_CODES | OTHER_CODES | {"unknown", "none"}
ERROR_KINDS = frozenset({
    "none", "timeout", "connection", "rate_limit", "auth", "server", "request",
    "cancelled", "context_limit", "output_limit", "payload_limit", "model_unavailable",
    "model_refusal", "unsupported_parameter", "empty_response", "unexpected_finish", "other",
})
FAILURE_REASONS = frozenset({
    "none", "unknown", "cancelled", "transport_timeout", "transport_connection",
    "rate_limited", "authentication_rejected", "provider_server_error", "http_rejected",
    "input_budget_rejected", "context_budget_rejected", "output_budget_rejected",
    "generation_truncated", "payload_too_large", "model_unavailable", "content_filter",
    "explicit_refusal", "unsupported_json_format", "unsupported_parameter",
    "empty_choices", "empty_content", "unexpected_finish", "provider_error",
    "local_input_budget_exceeded", "local_review_budget_exceeded",
})
LIMIT_SIDES = frozenset({"none", "input", "output", "context_total", "request_bytes", "unknown"})
EVIDENCE = frozenset({"none", "provider_code", "provider_message", "provider_counts", "finish_reason",
                      "response_field", "http_status", "exception_type", "local_estimate", "unknown"})
ORIGINS = frozenset({"none", "provider_http", "provider_response", "sdk", "local_preflight", "application_validation", "unknown"})
PARAMS = frozenset({"none", "input", "output", "context", "response_format", "model", "other"})
COUNT_SOURCES = frozenset({"none", "structured", "message", "mixed"})
TOKEN_FIELDS = {
    "provider_input_tokens": ("prompt_tokens", "input_tokens", "num_prompt_tokens", "num_input_tokens"),
    "provider_output_tokens": ("completion_tokens", "output_tokens"),
    "provider_requested_output_tokens": ("requested_max_tokens", "requested_output_tokens", "requested_completion_tokens"),
    "provider_total_tokens": ("total_tokens", "requested_total_tokens", "requested_tokens"),
    "provider_context_tokens": ("max_context_length", "maximum_context_length", "max_model_len", "context_window", "context_limit", "max_context_tokens", "context_window_tokens"),
    "provider_max_input_tokens": ("max_input_tokens", "prompt_token_limit"),
    "provider_max_output_tokens": ("max_output_tokens", "max_completion_tokens", "completion_token_limit"),
}

# Recognize only quantities explicitly labelled as token counts. Never extract
# arbitrary digits (IDs, timestamps, account numbers) from an exception message.
_NUMBER = r"([0-9][0-9,]{0,12})"
_PATTERNS = {
    "provider_context_tokens": (
        r"(?:maximum|max(?:imum)? model|model(?:'s)? maximum|supported) context (?:length|window|size)(?: is| of|:|=)?\s*" + _NUMBER + r"\s*tokens?",
        r"\bmax_model_len\s*[:=]\s*" + _NUMBER,
    ),
    "provider_input_tokens": (
        _NUMBER + r"\s+(?:input|prompt) tokens?\b",
        _NUMBER + r"\s+in the (?:messages|prompt)\b",
        r"\b(?:input|prompt)[_ ]tokens?\s*(?:is|:|=)\s*" + _NUMBER,
        r"\b(?:your )?(?:messages|prompt|input) (?:resulted in|contains?|has|have)\s+" + _NUMBER + r"\s+tokens?\b",
    ),
    "provider_requested_output_tokens": (
        _NUMBER + r"\s+in the completion\b",
        r"\b(?:requested|given) (?:max_tokens|max_completion_tokens|output tokens)\s*(?:is|:|=)?\s*" + _NUMBER,
        r"\b(?:max_tokens|max_completion_tokens) is too large:\s*" + _NUMBER,
    ),
    "provider_total_tokens": (
        r"\b(?:you requested|requested total(?: of)?)\s+" + _NUMBER + r"\s+tokens?\b",
    ),
    "provider_max_input_tokens": (
        r"\b(?:maximum|max|allowed) (?:input|prompt) (?:length|tokens?)(?: is| of|:|=)?\s*" + _NUMBER,
    ),
    "provider_max_output_tokens": (
        r"\b(?:maximum|max|allowed) (?:output|completion|generation) (?:length|tokens?)(?: is| of|:|=)?\s*" + _NUMBER,
        r"\b(?:max_tokens|max_completion_tokens|max_output_tokens)\s+(?:cannot exceed|must be (?:less than or equal to|at most|no more than|<=))\s*" + _NUMBER,
    ),
}


def integer(value: Any, *, numeric_string: bool = False) -> int | None:
    if numeric_string and isinstance(value, str) and len(value) <= 13 and re.fullmatch(r"[0-9][0-9,]*", value):
        try:
            value = int(value.replace(",", ""))
        except ValueError:
            return None
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else None


def field(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def _code(value: Any) -> str:
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in PROVIDER_CODES:
            return normalized
    return "unknown" if value is not None else "none"


def _param(value: Any) -> str:
    if not isinstance(value, str):
        return "none" if value is None else "other"
    name = value.strip().lower()
    if name in {"max_tokens", "max_completion_tokens", "max_output_tokens", "output_tokens", "completion_tokens"}:
        return "output"
    if name in {"input", "messages", "prompt", "input_tokens", "prompt_tokens", "max_input_tokens"}:
        return "input"
    if name in {"context_length", "max_context_length", "context_window", "max_model_len"}:
        return "context"
    if name in {"response_format", "model"}:
        return name
    return "other"


def _details(body: Any, *, code: Any = None, param: Any = None, message: Any = None) -> tuple[dict, str]:
    error = field(body, "error")
    base = field(body, "base_resp")
    objects = [obj for obj in (error, base, body, field(error, "metadata"), field(body, "metadata"),
                               field(error, "usage"), field(body, "usage")) if obj is not None]
    codes = [field(obj, "code") for obj in objects] + [code] + [field(obj, "type") for obj in objects]
    code_values = [_code(value) for value in codes]
    recognized = next((value for value in code_values if value not in {"none", "unknown"}), None)
    provider_code = recognized or ("unknown" if "unknown" in code_values else "none")
    numeric_code = next((number for value in codes + [field(base, "status_code")]
                         if (number := integer(value, numeric_string=True)) is not None), None)
    provider_param = next((_param(value) for value in [field(obj, "param") for obj in objects] + [param]
                           if _param(value) not in {"none", "other"}), _param(param))
    candidates = [field(obj, "message") for obj in objects] + [field(base, "status_msg"), message]
    # Prefer the explicit provider message; SDK error strings can contain
    # additional metadata. The text is used transiently and never returned.
    raw = next((value for value in candidates if isinstance(value, str) and value.strip()), "")
    raw = raw[:8192].lower().replace(chr(96), "")
    numbers = {}
    structured = False
    parsed = False
    for target, keys in TOKEN_FIELDS.items():
        for obj in objects:
            for key in keys:
                number = integer(field(obj, key), numeric_string=True)
                if number is not None:
                    numbers[target] = number
                    structured = True
                    break
            if target in numbers:
                break
        if target not in numbers:
            for pattern in _PATTERNS.get(target, ()):
                match = re.search(pattern, raw, flags=re.I)
                if match:
                    number = integer(match.group(1), numeric_string=True)
                    if number is not None:
                        numbers[target] = number
                        parsed = True
                        break
    source = "mixed" if structured and parsed else "structured" if structured else "message" if parsed else "none"
    return {"provider_error_code": provider_code, "provider_error_number": numeric_code,
            "provider_error_param": provider_param, "provider_counts_source": source, **numbers}, raw


def _classification(details: dict, raw: str, status: int | None, *, origin: str) -> dict:
    code = details["provider_error_code"]
    param = details["provider_error_param"]

    def result(kind, reason, side="none", evidence="none"):
        return {**details, "error_kind": kind, "failure_reason": reason,
                "limit_side": side, "failure_origin": origin, "limit_evidence": evidence}

    if status in {401, 403} or code in {"invalid_api_key", "authentication_error", "permission_denied"}:
        return result("auth", "authentication_rejected", evidence="http_status" if status in {401, 403} else "provider_code")
    if status == 429 or code in {"rate_limit_exceeded", "insufficient_quota"}:
        return result("rate_limit", "rate_limited", evidence="http_status" if status == 429 else "provider_code")
    if status == 408:
        return result("timeout", "transport_timeout", evidence="http_status")
    if status is not None and 500 <= status <= 599:
        return result("server", "provider_server_error", evidence="http_status")
    if status == 413 or code in {"request_too_large", "payload_too_large"}:
        return result("payload_limit", "payload_too_large", "request_bytes", "http_status" if status == 413 else "provider_code")
    if code in {"model_not_found", "model_not_available"}:
        return result("model_unavailable", "model_unavailable", evidence="provider_code")
    if code in {"content_filter", "content_policy_violation"}:
        return result("model_refusal", "content_filter", evidence="provider_code")
    input_tokens = details.get("provider_input_tokens")
    max_input = details.get("provider_max_input_tokens")
    context = details.get("provider_context_tokens")
    output = details.get("provider_requested_output_tokens")
    total = details.get("provider_total_tokens")
    if total is None and input_tokens is not None and output is not None:
        total = input_tokens + output  # derived for classification, not exported as a provider count
    if code in INPUT_CODES:
        return result("context_limit", "input_budget_rejected", "input", "provider_code")
    if (input_tokens is not None and
            ((max_input is not None and input_tokens > max_input) or (context is not None and input_tokens > context))):
        return result("context_limit", "input_budget_rejected", "input", "provider_counts")
    # Explicit input/output caps take precedence over generic window language.
    max_output = details.get("provider_max_output_tokens")
    if (code in OUTPUT_CODES - {"invalid_max_tokens"}
            or (output is not None and max_output is not None and output > max_output)):
        return result("output_limit", "output_budget_rejected", "output",
                      "provider_code" if code in OUTPUT_CODES else "provider_counts")
    input_message = any(term in raw for term in (
        "input tokens exceed", "too many input tokens", "prompt is too long", "input is too long",
        "prompt length exceeds", "input length exceeds", "prompt token limit exceeded",
        "maximum input length", "maximum prompt length",
    ))
    if input_message:
        return result("context_limit", "input_budget_rejected", "input", "provider_message")
    context_message = any(term in raw for term in (
        "maximum context length", "context window exceeded", "context length exceeded", "context length is exceeded",
        "maximum context window", "max_model_len", "exceeds the context window", "exceed the model's context",
        "exceeds model context", "context limit exceeded",
    ))
    if code in CONTEXT_CODES or context_message or (context is not None and total is not None and total > context):
        evidence = "provider_code" if code in CONTEXT_CODES else "provider_message" if context_message else "provider_counts"
        return result("context_limit", "context_budget_rejected", "context_total", evidence)
    if code in OUTPUT_CODES or any(term in raw for term in (
        "max_tokens is too large", "max_completion_tokens is too large", "max_output_tokens is too large",
        "max_tokens must be", "max_completion_tokens must be", "max_output_tokens must be",
        "maximum output tokens", "maximum completion tokens", "output token limit",
    )) or (param == "output" and code in {"unsupported_value", "invalid_parameter", "invalid_argument"}):
        return result("output_limit", "output_budget_rejected", "output",
                      "provider_code" if code in OUTPUT_CODES else "provider_message" if raw else "provider_code")
    if ("response_format" in raw and ("not supported" in raw or "unsupported" in raw)) or (
            param == "response_format" and code in {"unsupported_value", "unsupported_parameter"}):
        return result("unsupported_parameter", "unsupported_json_format", evidence="provider_message" if raw else "provider_code")
    if code in {"unsupported_value", "unsupported_parameter"}:
        return result("unsupported_parameter", "unsupported_parameter", evidence="provider_code")
    if status is not None and 400 <= status <= 499:
        return result("request", "http_rejected", "unknown", "http_status")
    return result("other", "provider_error" if origin == "provider_response" else "unknown", "unknown")


def classify_exception(exc: Exception, status: int | None = None) -> dict:
    if status is None:
        status = integer(getattr(exc, "status_code", None))
    if isinstance(exc, (APITimeoutError, TimeoutError)):
        return {"error_kind": "timeout", "failure_reason": "transport_timeout", "limit_side": "none",
                "failure_origin": "sdk", "limit_evidence": "exception_type"}
    if isinstance(exc, APIConnectionError):
        return {"error_kind": "connection", "failure_reason": "transport_connection", "limit_side": "none",
                "failure_origin": "sdk", "limit_evidence": "exception_type"}
    details, raw = _details(getattr(exc, "body", None), code=getattr(exc, "code", None),
                            param=getattr(exc, "param", None), message=getattr(exc, "message", None) or str(exc))
    origin = "provider_response" if status is not None and 200 <= status < 300 else "provider_http" if status is not None else "sdk"
    return _classification(details, raw, status, origin=origin)


def finish_reason(response: Any) -> str:
    choices = field(response, "choices")
    raw = field(choices[0], "finish_reason") if isinstance(choices, (list, tuple)) and choices else None
    if raw is None:
        return "unknown"
    return raw if isinstance(raw, str) and raw in {"stop", "length", "tool_calls", "content_filter", "function_call"} else "other"


def public_message(kind: str, reason: str = "") -> str:
    if reason == "output_budget_rejected":
        return "Провайдер отклонил заданный лимит ответа. Проверьте максимум выходных токенов модели в админке."
    return {
        "context_limit": "Запрос не помещается в контекст модели. Проверьте лимит контекста в админке.",
        "output_limit": "Модель исчерпала лимит генерации ответа. Проверьте лимиты модели.",
        "payload_limit": "Провайдер отклонил размер HTTP-запроса. Проверьте ограничение API.",
        "model_unavailable": "Выбранная модель недоступна. Проверьте модель в админке.",
        "model_refusal": "Модель отказалась формировать ответ или сработал фильтр провайдера.",
        "empty_response": "Модель вернула пустой ответ. Повторите обработку.",
        "unexpected_finish": "Модель завершила генерацию в неподдерживаемом режиме.",
        "unsupported_parameter": "Провайдер не поддерживает параметр запроса. Проверьте настройки модели.",
        "auth": "Провайдер отклонил запрос. Проверьте ключ в админке.",
        "timeout": "Сервер не ответил вовремя. Повторите обработку.",
        "rate_limit": "Провайдер временно ограничил запросы. Повторите позже.",
        "connection": "Не удалось соединиться с моделью. Проверьте доступность API.",
        "server": "Сервер модели вернул ошибку. Повторите обработку.",
    }.get(kind, "Провайдер отклонил запрос. Подробности в диагностике.")


class ModelResponseError(ValueError):
    """Safe terminal error for an unusable response, including HTTP 200."""

    def __init__(self, failure: dict):
        kind = failure.get("error_kind")
        self.kind = kind if isinstance(kind, str) and kind in ERROR_KINDS else "other"
        reason = failure.get("failure_reason")
        self.reason = reason if isinstance(reason, str) and reason in FAILURE_REASONS else "unknown"
        super().__init__(public_message(self.kind, self.reason))


def classify_response(response: Any, finish: str) -> dict:
    """Recognize generation termination and explicit refusals even with HTTP 200."""
    error = field(response, "error")
    base = field(response, "base_resp")
    code = integer(field(base, "status_code"), numeric_string=True)
    if error or (code is not None and code != 0):
        details, raw = _details(response)
        return _classification(details, raw, None, origin="provider_response")
    def result(kind, reason, side="none", evidence="response_field"):
        return {"error_kind": kind, "failure_reason": reason, "limit_side": side,
                "failure_origin": "provider_response", "limit_evidence": evidence}
    if finish == "length":
        return result("output_limit", "generation_truncated", "output", "finish_reason")
    if finish == "content_filter":
        return result("model_refusal", "content_filter", evidence="finish_reason")
    choices = field(response, "choices")
    if not isinstance(choices, (list, tuple)) or not choices:
        return result("empty_response", "empty_choices")
    message = field(choices[0], "message")
    if field(message, "refusal"):
        return result("model_refusal", "explicit_refusal")
    content = field(message, "content")
    if finish in {"tool_calls", "function_call", "other"}:
        return result("unexpected_finish", "unexpected_finish", evidence="finish_reason")
    if not isinstance(content, str) or not content.strip():
        return result("empty_response", "empty_content")
    return {"error_kind": "none", "failure_reason": "none", "limit_side": "none",
            "failure_origin": "none", "limit_evidence": "none"}
