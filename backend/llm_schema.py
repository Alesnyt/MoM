"""Shared allowlist for LLM diagnostics, persisted traces and server log lines."""
from __future__ import annotations

import math
import re
from typing import Any

from .llm_failure import (
    COUNT_SOURCES, ERROR_KINDS, EVIDENCE, FAILURE_REASONS, LIMIT_SIDES,
    ORIGINS, PARAMS, PROVIDER_CODES, TOKEN_FIELDS,
)

PHASES = frozenset({"protocol", "protocol_part", "protocol_merge", "protocol_review", "name_review",
                    "proofread", "term_discovery"})
NUMBERS = frozenset({
    "seconds", "input_chars", "input_messages", "prompt_tokens", "completion_tokens", "total_tokens",
    "reasoning_tokens", "cached_tokens", "http_status", "sdk_attempts", "http_attempts", "ttft_seconds", "max_tokens",
    "call_seq", "offset_seconds", "configured_context_tokens", "configured_output_tokens",
    "estimated_input_tokens", "estimated_system_tokens", "estimated_user_tokens",
    "estimated_request_tokens", "framing_reserve_tokens", "estimated_context_overflow_tokens",
    "output_chars", "estimated_output_text_tokens",
    "http_4xx_attempts", "http_5xx_attempts", "http_429_attempts", "last_failed_http_status",
    "provider_error_number", *TOKEN_FIELDS,
    "part_index", "part_total", "split_depth", "chunk_chars", "chunk_tokens_estimate",
    "overlap_chars", "candidate_count", "revision_event_count",
    "transcript_chars", "transcript_tokens_estimate", "available_input_tokens",
    "available_part_tokens", "planned_parts", "new_parts", "new_chunk_token_budget",
})
ENUMS = {
    "phase": PHASES,
    "finish_reason": frozenset({"stop", "length", "tool_calls", "content_filter", "function_call", "other", "unknown"}),
    "outcome": frozenset({"ok", "error", "cancelled"}),
    "retry_reason": frozenset({"none", "json_fallback", "context_split", "output_split", "error_retry",
                               "review_compact", "review_separate", "review_bounded"}),
    "error_kind": ERROR_KINDS,
    "failure_reason": FAILURE_REASONS,
    "limit_side": LIMIT_SIDES,
    "failure_origin": ORIGINS,
    "limit_evidence": EVIDENCE,
    "provider_error_code": PROVIDER_CODES,
    "provider_error_param": PARAMS,
    "provider_counts_source": COUNT_SOURCES,
    "token_count_method": frozenset({"conservative", "local_tokenizer", "conservative_fallback", "unknown"}),
    "output_cap_reached": frozenset({"yes", "no", "unknown"}),
    "configured_context_cap_reached": frozenset({"yes", "no", "unknown"}),
    "json_mode": frozenset({"json_object", "plain"}),
    "review_pass": frozenset({"combined", "ledger", "narrative", "verification", "bounded_ledger", "narrative_reduce"}),
    "source_scope": frozenset({"full_transcript", "selected_turns", "source_window"}),
    "event": frozenset({"plan", "local_limit", "recovery", "validation", "checkpoint"}),
    "strategy": frozenset({"full", "split", "split_input", "split_output", "review_compact",
                            "review_separate", "retry_exhausted", "cache_result", "cache_split",
                            "review_budget_exceeded", "protocol_budget_exceeded", "review_bounded"}),
    "validation_outcome": frozenset({"passed", "failed", "not_checked"}),
    "validation_code": frozenset({"none", "invalid_json", "invalid_schema", "invalid_result",
                                   "invalid_evidence", "quality_unresolved", "review_incomplete",
                                   "empty_response", "model_refusal", "other"}),
}
DEFAULTS = {"phase": "protocol", "finish_reason": "unknown", "outcome": "error", "retry_reason": "none",
            "error_kind": "other", "provider_error_param": "other", "provider_counts_source": "none",
            "json_mode": "plain", "review_pass": "combined", "source_scope": "selected_turns",
            "event": "validation", "strategy": "retry_exhausted", "validation_outcome": "not_checked",
            "validation_code": "other"}


def clean(data: Any) -> dict:
    if not isinstance(data, dict):
        return {}
    result = {}
    for key in NUMBERS:
        if key not in data:
            continue
        value = data[key]
        if type(value) not in (int, float) or value < 0 or (isinstance(value, float) and not math.isfinite(value)):
            result[key] = None
        else:
            result[key] = min(value, 10**18)
    for key, choices in ENUMS.items():
        if key in data:
            value = data[key]
            default = DEFAULTS.get(key, "unknown")
            if default not in choices:
                default = "none" if "none" in choices else next(iter(sorted(choices)))
            result[key] = value if isinstance(value, str) and value in choices else default
    trace = data.get("trace_ref")
    if isinstance(trace, str) and re.fullmatch(r"[0-9a-f]{16}", trace):
        result["trace_ref"] = trace
    return result
