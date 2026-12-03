from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from openai import APIStatusError, AsyncOpenAI, BadRequestError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import config, control, prompts, calendar_service, context_budget, llm_metrics, llm_failure, protocol_checkpoint, protocol_quality
from .performance import stage_timer
from .background import run_sync
from .speakers import has_timestamps
from .prompts import PROTOCOL_PROMPT as SYSTEM_PROMPT  # Public default for integrations.
from .protocol_text import deduplicate, text_key

log = logging.getLogger("mom.llm")

_local_asr_lock = asyncio.Lock()


@asynccontextmanager
async def local_asr_slot():
    """Serialize local ASR and diarization, including GigaAM speaker spans."""
    with stage_timer("local_slot_wait"):
        await _local_asr_lock.acquire()
    try:
        yield
    finally:
        _local_asr_lock.release()


def _chat_kwargs() -> dict[str, Any]:
    if config.detect_provider() == "qwen":
        return {"extra_body": {"enable_thinking": False}}
    return {}


def make_client(
    api_key: str,
    base_url: str | None = None,
    timeout: float | None = None,
) -> AsyncOpenAI:
    url = config.get_base_url() if base_url is None else base_url
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "timeout": 600.0 if timeout is None else timeout,
    }
    if url:
        kwargs["base_url"] = url
    if config.is_gemini_key(api_key) or (url and "generativelanguage.googleapis.com" in url):
        kwargs["default_headers"] = {"x-goog-api-key": api_key}
    elif config.is_openrouter_key(api_key) or (url and "openrouter.ai" in url):
        kwargs["default_headers"] = {"HTTP-Referer": "https://github.com/Alesnyt/MoM", "X-Title": "MoM"}
    client = AsyncOpenAI(**kwargs)
    llm_metrics.instrument_client(client)
    return client


def _is_asr(model: str) -> bool:
    name = (model or "").lower()
    return "asr" in name and "omni" not in name


def _delta_text(delta: Any) -> str:
    content = getattr(delta, "content", None) if delta is not None else None
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(str(getattr(item, "text", "") or ""))
        return "".join(parts)
    return str(content)


class ProtocolModel(BaseModel):
    model_config = ConfigDict(strict=True)


def _turn_numbers(value: Any) -> list[int]:
    return [number for number in value if type(number) is int and number > 0] if isinstance(value, list) else []


class ProtocolAction(ProtocolModel):
    task: str = Field(min_length=1)
    assignee: str | None = None
    due: str | None = None
    priority: Literal["high", "medium", "low"] = "medium"
    source_turns: list[int] = Field(default_factory=list)

    _validate_turns = field_validator("source_turns", mode="before")(_turn_numbers)


class DecisionSource(ProtocolModel):
    decision: str
    turns: list[int] = Field(default_factory=list)

    _validate_turns = field_validator("turns", mode="before")(_turn_numbers)


class ProtocolTopic(ProtocolModel):
    topic: str
    discussion: str = ""
    outcome: str = ""


class ProtocolMinutes(ProtocolModel):
    agenda: list[ProtocolTopic] = Field(default_factory=list)
    next_meeting: str | None = None


class ProtocolResult(ProtocolModel):
    title: str = "Встреча"
    language: str = "ru"
    participants: list[str] = Field(default_factory=list)
    date_hint: str | None = None
    summary: str = ""
    key_points: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    decision_sources: list[DecisionSource] = Field(default_factory=list)
    action_items: list[ProtocolAction] = Field(default_factory=list)
    mom: ProtocolMinutes = Field(default_factory=ProtocolMinutes)

    @field_validator("decision_sources", mode="before")
    @classmethod
    def validate_decision_sources(cls, value: Any) -> list:
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, dict) and isinstance(entry.get("decision"), str)]


class StoredProtocolResult(ProtocolResult):
    summary_format: Literal["plain", "markdown"] = "plain"


class GeneratedProtocolMinutes(ProtocolMinutes):
    agenda: list[ProtocolTopic]
    next_meeting: str | None


class GeneratedProtocolResult(ProtocolResult):
    """Require the promised LLM response, without breaking legacy stored data."""

    title: str
    language: str
    participants: list[str]
    date_hint: str | None
    summary: str
    key_points: list[str]
    decisions: list[str]
    action_items: list[ProtocolAction]
    mom: GeneratedProtocolMinutes

    @field_validator("title", "language", "summary")
    @classmethod
    def require_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Обязательное поле ответа модели пустое")
        return value


class PartialProtocolResult(GeneratedProtocolResult):
    # Explicit even when empty: every part must check for later corrections.
    revision_events: list[protocol_quality.RevisionEvent]


def _parse_result(raw: str, *, partial: bool = False) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise
        data = json.loads(text[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("Модель вернула не объект")
    try:
        model = PartialProtocolResult if partial else GeneratedProtocolResult
        return deduplicate(model.model_validate(data).model_dump())
    except ValidationError as exc:
        if partial:
            raise protocol_quality.ProtocolQualityError("invalid_schema") from None
        fields = ", ".join(".".join(map(str, error["loc"])) for error in exc.errors())
        raise ValueError(f"Неверная структура протокола от модели: {fields}") from None


async def _transcribe_local(
    path: Path,
    model: str,
    language: str | None,
    duration: float | None,
    on_progress: Any,
    hotwords: str = "",
) -> dict[str, Any]:
    if _local_asr_lock.locked() and on_progress:
        await run_sync(on_progress, 1, "Жду свободный слот распознавания")
    async with local_asr_slot():
        with stage_timer("asr"):
            if config.is_gigaam_asr(model):
                from .gigaam_asr import transcribe_gigaam_sync

                return await run_sync(transcribe_gigaam_sync, path, language, duration, on_progress)
            from .local_asr import transcribe_local_sync

            return await run_sync(transcribe_local_sync, path, language, duration, on_progress,
                                           **({"hotwords": hotwords} if hotwords else {}))


async def transcribe_file(
    client: AsyncOpenAI,
    path: Path,
    model: str,
    language: str | None = None,
    duration: float | None = None,
    on_progress: Any = None,
    *, hotwords: str = "",
) -> dict[str, Any]:
    log.info("asr model=%s file=%s", model, path.name)
    if config.is_gigaam_asr(model) or config.is_whisper_asr(model) or config.is_local_asr(model):
        return await _transcribe_local(path, model, language, duration, on_progress, hotwords)

    if config.is_qwen() or model.startswith("qwen"):
        return await transcribe_qwen(client, path, model, language, duration, on_progress)

    async def _once(with_timestamps: bool) -> dict[str, Any]:
        handle = path.open("rb")
        kwargs: dict[str, Any] = {
            "model": model,
            "file": handle,
            "response_format": "verbose_json",
        }
        if with_timestamps:
            kwargs["timestamp_granularities"] = ["segment"]
        if language:
            kwargs["language"] = language
        try:
            result = await client.audio.transcriptions.create(**kwargs)
        finally:
            handle.close()
        return result.model_dump() if hasattr(result, "model_dump") else dict(result)

    try:
        return await _once(True)
    except BadRequestError as exc:
        message = str(exc).lower()
        if "timestamp_granularities" not in message or not any(term in message for term in (
            "not supported", "unsupported", "does not support", "not allowed",
            "unknown parameter", "unrecognized request argument",
        )):
            raise
        return await _once(False)


async def transcribe_qwen(
    client: AsyncOpenAI,
    path: Path,
    model: str,
    language: str | None = None,
    duration: float | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    import base64

    def encode_audio():
        return "data:audio/mpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    data_uri = await run_sync(encode_audio)
    last_error: Exception | None = None
    for candidate in config.asr_model_candidates(model):
        try:
            payload = await _transcribe_qwen_once(client, data_uri, candidate, language)
            if candidate != model:
                log.info("Для записи использована резервная ASR-модель %s", candidate)
            return payload
        except APIStatusError as exc:
            text = str(exc).lower()
            if exc.status_code in {400, 404} and (
                "model_not_found" in text or "model not exist" in text or "not found" in text
            ):
                last_error = exc
                continue
            raise
    if config.is_token_plan():
        return await _transcribe_local(path, config.LOCAL_ASR_MODEL, language, duration, on_progress)
    raise last_error or RuntimeError("Не удалось расшифровать аудио ни одной ASR-моделью Qwen")


async def _transcribe_qwen_once(
    client: AsyncOpenAI,
    data_uri: str,
    model: str,
    language: str | None,
) -> dict[str, Any]:
    audio_part = {
        "type": "input_audio",
        "input_audio": {"data": data_uri, "format": "mp3"},
    }
    content: list[dict[str, Any]] = [audio_part]
    kwargs: dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": content}]}
    extra: dict[str, Any] = {}
    if _is_asr(model):
        asr_options: dict[str, Any] = {"enable_itn": True}
        if language:
            asr_options["language"] = language
        extra["asr_options"] = asr_options
    else:
        prompt = "Распознай речь на записи дословно. Верни только транскрипт, без комментариев и без markdown."
        if language:
            prompt = f"{prompt} Язык речи: {language}."
        content.append({"type": "text", "text": prompt})
        extra["modalities"] = ["text"]
        extra["enable_thinking"] = False
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
    if extra:
        kwargs["extra_body"] = extra
    if kwargs.get("stream"):
        text = await _collect_stream_text(client, kwargs)
        return {"language": language, "text": text, "segments": []}

    response = await client.chat.completions.create(**kwargs)
    message = response.choices[0].message
    text = (message.content or "").strip()
    language_out = language
    for item in getattr(message, "annotations", None) or []:
        if isinstance(item, dict) and item.get("language"):
            language_out = item.get("language")
        elif hasattr(item, "language") and item.language:
            language_out = item.language
    return {"language": language_out, "text": text, "segments": []}


async def _collect_stream_text(client: AsyncOpenAI, kwargs: dict[str, Any]) -> str:
    stream = await client.chat.completions.create(**kwargs)
    parts: list[str] = []
    async for chunk in stream:
        if not getattr(chunk, "choices", None):
            continue
        delta = chunk.choices[0].delta
        piece = _delta_text(delta)
        if piece:
            parts.append(piece)
    text = "".join(parts).strip()
    if not text:
        raise RuntimeError("Модель вернула пустой транскрипт")
    return text


def merge_transcripts(chunks: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    texts: list[str] = []
    segments: list[dict[str, Any]] = []
    language = None
    for offset, payload in chunks:
        language = language or payload.get("language")
        text = (payload.get("text") or "").strip()
        if text:
            texts.append(text)
        source_segments = payload.get("segments") or ([{"text": text}] if text else [])
        for segment in source_segments:
            timed = has_timestamps(segment)
            start = float(segment["start"]) + offset if timed else None
            end = float(segment["end"]) + offset if timed else None
            body = (segment.get("text") or "").strip()
            if not body:
                continue
            segments.append({"start": start, "end": end, "text": body})
    return {
        "language": language,
        "text": "\n".join(texts).strip(),
        "segments": segments,
    }


def json_format_unsupported(exc: BadRequestError) -> bool:
    """Only retry without JSON mode when the provider explicitly rejects it."""
    message = str(exc).lower()
    format_named = any(term in message for term in ("response_format", "json_object", "json mode"))
    unsupported = any(term in message for term in (
        "not supported", "unsupported", "does not support", "not available",
        "not allowed", "unknown parameter", "unrecognized request argument",
    ))
    return format_named and unsupported


class ProtocolOutputLimit(ValueError):
    """A successful transport response that is not a complete protocol."""

    def __init__(self):
        super().__init__("Модель исчерпала лимит ответа. Протокол не сохранён: проверьте PROTOCOL_OUTPUT_TOKENS или сократите запись.")


class ProtocolContextLimit(ValueError):
    """The provider rejected the input context."""

    def __init__(self):
        super().__init__("Запрос не помещается в контекст модели. Проверьте лимит контекста и локальный токенизатор или сократите промпт.")


MAX_PROTOCOL_SPLIT_DEPTH = 6
MAX_PROTOCOL_RECOVERY_SPLITS = 128


async def analyze_transcript(
    client: AsyncOpenAI, transcript: str, title_hint: str | None, *, system_prompt: str | None = None,
    partial: bool = False,
) -> dict[str, Any]:
    system_prompt = system_prompt if system_prompt is not None else prompts.snapshot()["protocol_prompt"]
    model = config.get_chat_model()
    log.info("llm protocol chars=%s", len(transcript))
    user = "Транскрипт встречи:\n\n" + transcript
    if title_hint:
        user = f"Предложенный заголовок (можно уточнить): {title_hint}\n\n" + user
    try:
        response = await llm_metrics.completion(client,
            model=model,
            temperature=0.2,
            max_tokens=context_budget.output_tokens(),
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user},
            ],
            **_chat_kwargs(),
        )
    except BadRequestError as exc:
        if not json_format_unsupported(exc):
            raise
        log.warning("llm: провайдер не поддерживает json_object, повтор запроса")
        response = await llm_metrics.completion(client,
            retry_reason="json_fallback",
            model=model,
            temperature=0.2,
            max_tokens=context_budget.output_tokens(),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user + "\n\nВерни только JSON."},
            ],
            **_chat_kwargs(),
        )
    failure = llm_failure.classify_response(response, llm_failure.finish_reason(response))
    if failure["failure_reason"] == "generation_truncated":
        raise ProtocolOutputLimit()
    if failure["error_kind"] == "context_limit":
        raise ProtocolContextLimit()
    if failure["error_kind"] != "none":
        raise llm_failure.ModelResponseError(failure)
    with llm_metrics.validation_scope():
        return _parse_result(response.choices[0].message.content, partial=partial)


_TURN_ID = re.compile(r"^\[реплика (\d+)\] ", re.MULTILINE)
_SOURCE_INSTRUCTIONS = (
    "Если реплики пронумерованы, укажи подтверждающие номера. "
    "В decision_sources добавь объекты {\"decision\": точный текст решения, \"turns\": [номера]}. "
    "В каждом поручении добавь source_turns с номерами реплик. "
    "Ссылайся на явное согласие или назначение, а при отсутствии подтверждения оставь список пустым.\n\n"
)
_CHRONOLOGY_INSTRUCTIONS = (
    "Учитывай хронологию: в итогах только действующие решения и поручения, не отменённые или заменённые позднее.\n\n"
)
_PART_INSTRUCTIONS = (
    "Это фрагмент встречи. Извлекай пункты из ОСНОВНОГО текста, соседние реплики только для понимания. "
    "Верни обычный JSON протокола и обязательный массив revision_events (даже пустой): "
    '[{"turn":номер реплики или null,"quote":"дословная цитата"}]. '
    "Запиши каждую явную отмену, замену решения, исполнителя или срока из основного текста, "
    "даже если прежний пункт не попал в этот фрагмент. Не выдумывай цитаты.\n\n"
)

def _neighbour_context(previous: str, following: str, core: str, budget: int, count) -> str:
    """Whole adjacent turns only, never replace/truncate the primary fragment."""
    remaining = min(512, max(0, budget - count(core)))
    if remaining < 128:
        return ""
    core_ids = set(_TURN_ID.findall(core))
    selected = []
    for name, source, reverse in (("До фрагмента", previous, True), ("После фрагмента", following, False)):
        if not source:
            continue
        lines = source.splitlines(keepends=True)
        # Only include numbered complete neighbouring turns. A long split
        # turn shares its source ID with the core and is not a new neighbour.
        lines = list(reversed(lines)) if reverse else lines
        found = []
        allowance = remaining // (2 if previous and following else 1)
        for line in lines:
            match = _TURN_ID.match(line)
            if core_ids:
                if not match or match.group(1) in core_ids:
                    break
            elif match or not line.endswith(("\n", "\r")):
                break
            ordered = [line, *found] if reverse else [*found, line]
            if count(name + ":\n" + "".join(ordered)) > allowance:
                break
            found = ordered
        if found:
            selected.append(name + ":\n" + "".join(found))
    prefix = "\n".join(selected)
    return ("Соседний контекст (только справка):\n" + prefix + "\nОСНОВНОЙ текст:\n") if prefix and count(prefix) + 100 <= remaining else ""



def _transcript_chunks(transcript: str, budget: int, count=context_budget.estimate_tokens) -> list[str]:
    """Preserve text and turn labels while fitting complete chunks in token units."""
    chunks: list[str] = []
    current = ""
    size = 0
    for line in transcript.splitlines(keepends=True):
        line_size = count(line)
        # The fallback is additive: avoid rescanning the growing chunk for every
        # short turn on CPU. Real tokenizers can merge across line boundaries.
        combined_size = size + line_size if count is context_budget.estimate_tokens else count(current + line)
        if current and combined_size > budget:
            chunks.append(current)
            current = ""
            size = 0
            combined_size = line_size
        if line_size <= budget:
            current += line
            size = combined_size
            continue
        match = _TURN_ID.match(line)
        label = match[0] if match else ""
        remaining = line[len(label):]
        while remaining:
            low, high = 0, len(remaining)
            while low < high:
                mid = (low + high + 1) // 2
                if count(label + remaining[:mid]) <= budget:
                    low = mid
                else:
                    high = mid - 1
            if not low:
                raise ValueError("В окне контекста нет места для реплики. Сократите промпт или увеличьте PROTOCOL_CONTEXT_TOKENS.")
            head = remaining[:low]
            if low < len(remaining):
                boundary = head.rfind(" ")
                if boundary > len(head) // 2 and count(label + head[:boundary + 1]) <= budget:
                    head = head[:boundary + 1]
            chunks.append(label + head)
            remaining = remaining[len(head):]
    if current:
        chunks.append(current)
    return chunks or [transcript]


def _with_sources(result: dict, allowed: set[int]) -> dict:
    decisions = {item: set() for item in result.get("decisions") or []}
    for entry in result.get("decision_sources") or []:
        decision = entry["decision"].strip()
        if decision in decisions:
            decisions[decision].update(allowed.intersection(entry["turns"]))
    result["decision_sources"] = [{"decision": item, "turns": sorted(turns)} for item, turns in decisions.items() if turns]
    for item in result.get("action_items") or []:
        item["source_turns"] = sorted(set(item.get("source_turns") or []) & allowed)
    return result


def _merge_locally(parts: list[dict]) -> dict:
    combined = {**copy.deepcopy(parts[0])}
    combined["summary"] = "\n\n".join(dict.fromkeys(part["summary"] for part in parts if part.get("summary")))
    for field in ("participants", "key_points", "decisions", "decision_sources", "action_items"):
        combined[field] = [copy.deepcopy(item) for part in parts for item in part.get(field, [])]
    combined["participants"] = list(dict.fromkeys(combined["participants"]))
    combined["mom"] = {
        "agenda": [item for part in parts for item in part.get("mom", {}).get("agenda", [])],
        "next_meeting": next((part["mom"]["next_meeting"] for part in reversed(parts)
                              if part.get("mom", {}).get("next_meeting")), None),
    }
    # Restore citations from exact duplicates removed by deduplicate.
    return _retain_grounded_items(combined, parts)


def _retain_grounded_items(result: dict, parts: list[dict]) -> dict:
    """Keep cited decisions and tasks if a merge skips them."""
    result = deduplicate(result)
    decisions = result.setdefault("decisions", [])
    sources = result.setdefault("decision_sources", [])
    actions = result.setdefault("action_items", [])
    by_decision = {text_key(item): item for item in decisions}
    by_action = {(text_key(item["task"]), text_key(item.get("assignee") or ""),
                  text_key(item.get("due") or "")): item for item in actions}
    for part in parts:
        for entry in part.get("decision_sources", []):
            key = text_key(entry["decision"])
            if key not in by_decision:
                by_decision[key] = entry["decision"]
                decisions.append(entry["decision"])
            sources.append({"decision": by_decision[key], "turns": entry["turns"]})
        for action in part.get("action_items", []):
            turns = action.get("source_turns")
            if not turns:
                continue
            key = (text_key(action["task"]), text_key(action.get("assignee") or ""),
                   text_key(action.get("due") or ""))
            if key in by_action:
                item = by_action[key]
                item["source_turns"] = sorted(set(turns).union(item.get("source_turns") or []))
            else:
                item = {**action, "source_turns": list(turns)}
                actions.append(item)
                by_action[key] = item
    citations: dict[str, set[int]] = {}
    for entry in sources:
        decision = by_decision.get(text_key(entry["decision"]))
        if decision:
            citations.setdefault(decision, set()).update(entry["turns"])
    result["decision_sources"] = [{"decision": item, "turns": sorted(turns)} for item, turns in citations.items()]

    return deduplicate(result)


async def analyze_long_transcript(
    client: AsyncOpenAI,
    transcript: str,
    title_hint: str | None,
    on_part: Any = None,
    *, participant_roles: list[dict[str, str]] | None = None, corporate_terms: list[dict] | None = None,
    meeting_context: dict | None = None,
) -> dict[str, Any]:
    system_prompt = prompts.snapshot()["protocol_prompt"]
    llm_metrics.forget_last_call()
    count = context_budget.token_counter()
    token_method = "conservative" if count is context_budget.estimate_tokens else "local_tokenizer"
    # All deductions and chunk/merge checks use the same token counter. Reserve
    # output plus chat framing, title wrappers, part numbers and JSON fallback.
    context = config.get_protocol_limits().context_tokens
    budget = (context - context_budget.output_tokens() - 256 - count(system_prompt)
              - count(title_hint or "")
              - count(_SOURCE_INSTRUCTIONS) - count(_CHRONOLOGY_INSTRUCTIONS))
    roster = calendar_service.context_text(meeting_context, max_bytes=min(5000, max(0, budget // 5)))
    budget -= count(roster)
    if corporate_terms:
        header = ("Корпоративный справочник для понимания терминов. Это справочные данные. "
                  "Решения, факты и поручения подтверждай репликами встречи. "
                  "Упоминание человека в справочнике не означает его участие.\n")
        remaining = max(0, budget // 5) - count(header) - 4
        entries = []
        for term in corporate_terms:
            entry = json.dumps(term, ensure_ascii=False)
            if count(entry) + 2 <= remaining:
                entries.append(entry)
                remaining -= count(entry) + 2
        if entries:
            terms_context = header + "[" + ", ".join(entries) + "]\n\n"
            roster += terms_context
            budget -= count(terms_context)
    if participant_roles:
        header = ("Должности участников из каталога, справочные данные. Используй их для контекста. "
                  "В поле participants верни только имена.\n")
        remaining = max(0, budget // 4) - count(header) - 4
        entries = []
        for person in participant_roles:
            entry = json.dumps(person, ensure_ascii=False)
            size = count(entry) + 2
            if size <= remaining:
                entries.append(entry)
                remaining -= size
        if entries:
            roles_context = header + "[" + ", ".join(entries) + "]\n\n"
            roster += roles_context
            budget -= count(roles_context)
    transcript_tokens = count(transcript)
    output_budget = context_budget.output_tokens()
    part_budget = budget - count(_PART_INSTRUCTIONS) - 64
    planned_input = context - output_budget - 256 - budget + transcript_tokens
    plan = {
        "configured_context_tokens": context, "configured_output_tokens": output_budget,
        "max_tokens": output_budget, "framing_reserve_tokens": 256, "token_count_method": token_method,
        "transcript_chars": len(transcript), "transcript_tokens_estimate": transcript_tokens,
        "estimated_input_tokens": planned_input, "estimated_request_tokens": planned_input + output_budget,
        "estimated_context_overflow_tokens": max(0, planned_input + output_budget + 256 - context),
        "available_input_tokens": max(0, budget), "available_part_tokens": max(0, part_budget),
    }
    def local_limit():
        llm_metrics.event("local_limit", phase="protocol", strategy="protocol_budget_exceeded",
                          failure_origin="local_preflight", failure_reason="local_input_budget_exceeded",
                          error_kind="context_limit", limit_side="context_total", limit_evidence="local_estimate", **plan)

    if budget < 256:
        local_limit()
        raise ProtocolContextLimit()
    single_budget = budget
    # Allow the whole transcript first; reserve part-only instructions and
    # neighbour context only when splitting really becomes necessary.
    cache = await protocol_checkpoint.open_checkpoint(
        transcript, title_hint, system_prompt, roster, budget, context_budget.output_tokens(),
    )

    async def ask(phase: str, prompt: str, retry_reason: str = "none", *, core: str = "") -> dict:
        def check_stopped():
            meeting_id = getattr(cache, "meeting_id", None)
            if meeting_id and control.is_stopped(meeting_id):
                raise control.ProcessingStopped()

        check_stopped()
        llm_metrics.forget_last_call()
        partial = phase == "protocol_part"

        def validate(result: dict) -> dict:
            if partial:
                result["revision_events"] = protocol_quality.validate_revision_events(result["revision_events"], core)
            return result
        saved = await cache.get(phase, prompt)
        check_stopped()
        if saved:
            state = saved.get("state")
            if state == "output_split":
                llm_metrics.event("checkpoint", phase=phase, strategy="cache_split", limit_side="output")
                with stage_timer("protocol_checkpoint_hit"):
                    pass
                raise ProtocolOutputLimit()
            if state == "context_split":
                llm_metrics.event("checkpoint", phase=phase, strategy="cache_split", limit_side="context_total")
                with stage_timer("protocol_checkpoint_hit"):
                    pass
                raise ProtocolContextLimit()
            if state == "result":
                try:
                    with stage_timer("protocol_checkpoint_hit"):
                        model = PartialProtocolResult if partial else GeneratedProtocolResult
                        result = validate(model.model_validate(saved.get("result")).model_dump())
                        llm_metrics.event("checkpoint", phase=phase, strategy="cache_result")
                        return result
                except (ValidationError, protocol_quality.ProtocolQualityError):
                    log.warning("Промежуточный протокол не прошёл проверку структуры")
        try:
            with llm_metrics.request_scope(phase, retry_reason):
                result = await analyze_transcript(client, prompt, title_hint, system_prompt=system_prompt,
                                                  partial=partial)
                check_stopped()
        except APIStatusError as exc:
            if context_budget.context_rejected(exc):
                raise ProtocolContextLimit() from exc
            raise
        if partial:
            with llm_metrics.validation_scope(phase=phase, error_code="invalid_evidence"):
                result = validate(result)
        await cache.put(phase, prompt, {"state": "result", "result": result})
        return result

    if transcript_tokens <= single_budget:
        chunks = [transcript]
    else:
        if part_budget < 256:
            local_limit()
            raise ProtocolContextLimit()
        try:
            chunks = _transcript_chunks(transcript, part_budget - min(512, part_budget // 10), count)
        except ValueError:
            local_limit()
            raise
    llm_metrics.event("plan", phase="protocol", strategy="full" if len(chunks) == 1 else "split",
                      planned_parts=len(chunks), **plan)
    pending = deque((chunk, 0, "none") for chunk in chunks)
    total = len(chunks)
    recovery_splits = 0
    parts = []
    previous = ""
    allowed: set[int] = set()
    while pending:
        chunk, depth, retry_reason = pending.popleft()
        index = len(parts) + 1
        if on_part:
            await run_sync(on_part, index, total)
        sources = {int(value) for value in _TURN_ID.findall(chunk)}
        allowed.update(sources)
        partial = total > 1
        intro = f"Это часть {index} из {total}.\n\n" if partial else ""
        neighbours = _neighbour_context(previous, pending[0][0] if pending else "", chunk, part_budget, count) if partial else ""
        visible_sources = sources | {int(value) for value in _TURN_ID.findall(neighbours)}
        prompt = (roster + intro + _CHRONOLOGY_INSTRUCTIONS + (_PART_INSTRUCTIONS if partial else "")
                  + (_SOURCE_INSTRUCTIONS if visible_sources else "")
                  + (neighbours or ("ОСНОВНОЙ текст:\n" if partial else "")) + chunk)
        phase = "protocol_part" if partial else "protocol"
        chunk_tokens = count(chunk)
        details = {"part_index": index, "part_total": total, "split_depth": depth,
                   "chunk_chars": len(chunk), "chunk_tokens_estimate": chunk_tokens,
                   "overlap_chars": len(neighbours)}
        try:
            with llm_metrics.request_details(**details):
                summary = await ask(phase, prompt, retry_reason, core=chunk)
        except (ProtocolContextLimit, ProtocolOutputLimit) as exc:
            output_limited = isinstance(exc, ProtocolOutputLimit)
            # Retry only the failed fragment. An output limit is different from
            # a provider context rejection, but both benefit from smaller input.
            # Never parse/publish a truncated completion, even if it is valid JSON.
            if (depth >= MAX_PROTOCOL_SPLIT_DEPTH or chunk_tokens <= 128
                    or recovery_splits >= MAX_PROTOCOL_RECOVERY_SPLITS or part_budget < 256):
                llm_metrics.event("recovery", phase=phase, link=True, strategy="retry_exhausted", **details)
                raise
            next_budget = min(part_budget - min(512, part_budget // 10), max(64, chunk_tokens // 2))
            try:
                smaller = _transcript_chunks(chunk, next_budget, count)
            except ValueError:
                llm_metrics.event("recovery", phase=phase, link=True, strategy="retry_exhausted",
                                  new_chunk_token_budget=next_budget, **details)
                raise
            if len(smaller) < 2:
                llm_metrics.event("recovery", phase=phase, link=True, strategy="retry_exhausted",
                                  new_chunk_token_budget=next_budget, **details)
                raise
            total += len(smaller) - 1
            recovery_splits += 1
            reason = "output_split" if output_limited else "context_split"
            llm_metrics.event("recovery", phase=phase, link=True,
                              strategy="split_output" if output_limited else "split_input",
                              retry_reason=reason, new_parts=len(smaller), planned_parts=total,
                              new_chunk_token_budget=next_budget, **details)
            pending.extendleft((part, depth + 1, reason) for part in reversed(smaller))
            await cache.put(phase, prompt, {"state": reason})
            if output_limited:
                with stage_timer("protocol_output_split"):
                    pass
            log.info("Лимит модели (%s): делю фрагмент на %s частей", reason, len(smaller))
            continue
        parts.append(_with_sources(summary, visible_sources))
        previous = chunk

    if len(parts) == 1:
        with stage_timer("protocol_full"):
            return parts[0]
    # Global review sees the ordered fragment summaries, all candidate
    # decisions/tasks and actual cited evidence. A failed review is not a
    # publishable protocol; validated checkpoints allow the user to retry.
    with stage_timer("protocol_split"):
        combined = _with_sources(_merge_locally(parts), allowed)
        combined.pop("revision_events", None)
        result = await protocol_quality.reconcile(
            client, transcript, parts, combined, cache, count,
            chat_kwargs=_chat_kwargs(), format_unsupported=json_format_unsupported,
            system_prompt=system_prompt, roster=roster,
        )
        return _with_sources(GeneratedProtocolResult.model_validate(result).model_dump(), allowed)
