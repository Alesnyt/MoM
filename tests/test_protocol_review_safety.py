import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import config, context_budget, control, protocol_quality as quality, protocol_review_batches as batches
from tests.protocol_quality_fixtures import quality_response
from tests.protocol_schema_fixtures import complete_protocol


class Cache:
    def __init__(self):
        self.rows = {}

    async def get(self, phase, key):
        return self.rows.get((phase, key))

    async def put(self, phase, key, value):
        self.rows[phase, key] = value


def response(data, finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
        message=SimpleNamespace(content=json.dumps(data)))])


def review_data(ids, *, superseded=(), additions=()):
    return {"status": "complete", "reviewed_count": len(ids), "reviewed_ids": ids,
            "superseded": list(superseded), "additions": list(additions)}


def reconcile(create, text, combined, *, parts=None, cache=None):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return asyncio.run(quality.reconcile(
        client, text, parts or [combined, combined], combined, cache or Cache(),
        context_budget.estimate_tokens, chat_kwargs={}, format_unsupported=lambda exc: False,
        system_prompt="Return JSON", roster=""))


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 1024)


def test_same_turn_revision_uses_exact_nonoverlapping_quote_positions():
    old, new = "Запускаем пилот в январе.", "Нет, январь отменяем; запускаем в марте."
    text = f"[реплика 1] Анна: {old} {new}"
    ledger = [{"id": "D1", "type": "decision", "text": "Январский пилот", "turns": [1]},
              {"id": "D2", "type": "decision", "text": "Мартовский пилот", "turns": [1]}]
    change = {"id": "D1", "kind": "replaced", "replacement_id": "D2", "earlier_quote": old,
              "later_turn": 1, "later_quote": new}
    data = review_data(["D1", "D2"], superseded=[change])
    assert quality.validated_supersessions(data, ledger, text)[0]["replacement_id"] == "D2"
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_supersessions(data, ledger, f"[реплика 1] {new} {old}")


def test_cancellation_cannot_override_a_later_reaffirmation():
    ledger = [{"id": "D1", "type": "decision", "text": "Запуск", "turns": [1, 3]}]
    text = "[реплика 1] Утвердили запуск.\n[реплика 2] Отменяем запуск.\n[реплика 3] Всё-таки запускаем."
    data = review_data(["D1"], superseded=[{"id": "D1", "kind": "cancelled",
        "earlier_quote": "Утвердили запуск.", "later_turn": 2, "later_quote": "Отменяем запуск."}])
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_supersessions(data, ledger, text)


def test_repeated_identical_confirmations_use_latest_context_for_cancellation():
    old, cancel = "Утвердили запуск.", "Запуск полностью отменили."
    text = (f"[реплика 1] {old}\n[реплика 2] " + "Обсуждение бюджета. " * 40
            + f"\n[реплика 3] {old}\n[реплика 4] {cancel}")
    combined = complete_protocol({"decisions": ["Запуск"],
        "decision_sources": [{"decision": "Запуск", "turns": [1, 3]}]})
    change = {"id": "D1", "kind": "cancelled", "earlier_quote": old,
              "later_turn": 4, "later_quote": cancel}
    excerpts = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        if quality.VERIFY_MARKER in body:
            data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
            excerpts.extend(data["source_excerpts"])
            return response(quality_response(body))
        return response(quality_response(body, superseded=[change]))

    assert reconcile(create, text, combined)["decisions"] == []
    assert "[реплика 3]" in excerpts[0] and "[реплика 1]" not in excerpts[0]


def test_cancellation_between_identical_confirmations_is_rejected():
    old, cancel = "Утвердили запуск.", "Запуск полностью отменили."
    text = f"[реплика 1] {old}\n[реплика 2] {cancel}\n[реплика 3] {old}"
    ledger = [{"id": "D1", "type": "decision", "text": "Запуск", "turns": [1, 3]}]
    data = review_data(["D1"], superseded=[{"id": "D1", "kind": "cancelled",
        "earlier_quote": old, "later_turn": 2, "later_quote": cancel}])
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_supersessions(data, ledger, text)


@pytest.mark.parametrize("numbered", [False, True])
def test_duplicate_quote_inside_one_source_still_has_no_unique_anchor(numbered):
    old, cancel = "Утвердили запуск.", "Запуск полностью отменили."
    text = ("[реплика 1] " if numbered else "") + f"{old} {old} {cancel}"
    ledger = [{"id": "D1", "type": "decision", "text": "Запуск", "turns": [1] if numbered else []}]
    data = review_data(["D1"], superseded=[{"id": "D1", "kind": "cancelled", "earlier_quote": old,
        "later_turn": 1 if numbered else None, "later_quote": cancel}])
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_supersessions(data, ledger, text)


def test_unrelated_later_quote_is_rejected_by_independent_verifier():
    text = "[реплика 1] Утвердили запуск продукта.\n[реплика 2] Отменяем покупку стульев."
    combined = complete_protocol({"decisions": ["Запуск продукта"],
        "decision_sources": [{"decision": "Запуск продукта", "turns": [1]}]})
    calls = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        calls.append(body)
        if quality.VERIFY_MARKER in body:
            data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
            assert data["candidate"]["text"] == "Запуск продукта"
            assert data["later_quote"] == "Отменяем покупку стульев."
            return response({"status": "needs_review", "operation_id": data["operation_id"]})
        return response(quality_response(body, superseded=[{
            "id": "D1", "kind": "cancelled", "earlier_quote": "Утвердили запуск продукта.",
            "later_turn": 2, "later_quote": "Отменяем покупку стульев.",
        }]))

    with pytest.raises(quality.ProtocolQualityError, match="не опубликован"):
        reconcile(create, text, combined)
    assert len(calls) == 2


def test_missing_replacement_is_added_with_verified_owner_and_deadline():
    old = "Борис готовит отчёт к пятнице."
    new = "Вместо Бориса отчёт готовит Анна к понедельнику."
    text = f"[реплика 1] {old}\n[реплика 2] {new}"
    combined = complete_protocol({"action_items": [{"task": "Подготовить отчёт", "assignee": "Борис",
        "due": "пятница", "source_turns": [1]}]})
    calls = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        calls.append(body)
        if quality.VERIFY_MARKER in body:
            return response(quality_response(body))
        data = quality_response(body)
        data["additions"] = [{"id": "N1", "type": "action", "text": "Подготовить отчёт",
            "assignee": "Анна", "due": "понедельник", "evidence": [{"turn": 2, "quote": new}]}]
        data["superseded"] = [{"id": "A1", "kind": "replaced", "replacement_id": "N1",
            "earlier_quote": old, "later_turn": 2, "later_quote": new}]
        return response(data)

    result = reconcile(create, text, combined)
    assert result["action_items"] == [{"task": "Подготовить отчёт", "assignee": "Анна", "due": "понедельник",
                                      "priority": "medium", "source_turns": [2]}]
    assert len(calls) == 3


def test_invented_addition_quote_is_rejected_before_any_mutation():
    data = review_data([], additions=[{"id": "N1", "type": "decision", "text": "Запуск утверждён",
        "evidence": [{"turn": 1, "quote": "Утвердили запуск."}]}])
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_additions(data, [], "[реплика 1] Обсуждали возможный запуск.")


def test_verifier_context_uses_scoped_duplicate_quote():
    old, new = "Утвердили запуск.", "Отменили запуск продукта."
    text = f"[реплика 1] Чужая тема. {old}\n" + "Я" * 500 + f"\n[реплика 2] Нужная тема. {old}\n[реплика 3] {new}"
    combined = complete_protocol({"decisions": ["Запуск продукта"],
        "decision_sources": [{"decision": "Запуск продукта", "turns": [2]}]})
    verified = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        if quality.VERIFY_MARKER in body:
            data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
            verified.extend(data["source_excerpts"])
            return response(quality_response(body))
        return response(quality_response(body, superseded=[{"id": "D1", "kind": "cancelled",
            "earlier_quote": old, "later_turn": 3, "later_quote": new}]))

    assert reconcile(create, text, combined)["decisions"] == []
    assert "Нужная тема" in verified[0] and "Чужая тема" not in verified[0]


def test_bounded_review_covers_every_candidate_and_source_window():
    decisions = [(f"Утвердили мероприятие {index}: " + "подробности " * 18).strip() for index in range(30)]
    text = "\n".join(f"[реплика {i + 1}] {decision}" for i, decision in enumerate(decisions))
    combined = complete_protocol({"decisions": decisions,
        "decision_sources": [{"decision": decision, "turns": [i + 1]} for i, decision in enumerate(decisions)]})
    parts = [complete_protocol({"summary": "Описание " * 800, "revision_events": []}) for _ in range(4)]
    windows = {}
    seen_turns = set()

    async def create(**kwargs):
        assert sum(context_budget.estimate_tokens(m["content"]) for m in kwargs["messages"]) + kwargs["max_tokens"] + 256 <= 8192
        body = kwargs["messages"][1]["content"]
        data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
        if data.get("source_scope") == "original_source_window":
            windows.setdefault(data["window_index"], set()).update(item["id"] for item in data["candidates"])
            seen_turns.update(record["turn"] for record in data["source"])
        return response(quality_response(body))

    result = reconcile(create, text, combined, parts=parts)
    assert windows and all(ids == {f"D{i + 1}" for i in range(30)} for ids in windows.values())
    assert seen_turns == set(range(1, 31))
    assert result["decisions"] == decisions


def test_source_windows_preserve_all_characters_and_same_turn_offsets():
    original = "[реплика 7] " + "Текст одной длинной реплики. " * 200
    records = [record for window in batches.source_windows(original, 600, context_budget.estimate_tokens) for record in window]
    covered = set()
    for record in records:
        assert record["turn"] == 7
        assert original[record["offset"]:record["offset"] + len(record["text"])] == record["text"]
        covered.update(range(record["offset"], record["offset"] + len(record["text"])))
    assert covered == set(range(len("[реплика 7] "), len(original)))


def test_cross_batch_replacement_reuses_existing_candidate_and_cannot_resurrect_it():
    old = {"id": "D1", "type": "decision", "text": "Январский запуск", "turns": [1]}
    active = {"id": "D2", "type": "decision", "text": "Мартовский запуск", "turns": [2]}
    added = {**active, "id": "N1"}
    replace = {"id": "D1", "kind": "replaced", "replacement_id": "N1"}
    result = batches._apply_window([old, active], [([added], [replace])], {"D": 2, "A": 0})
    assert [item["id"] for item in result] == ["D2"]
    cancel = {"id": "D2", "kind": "cancelled", "replacement_id": None}
    for proposals in ([([], [cancel]), ([added], [replace])], [([added], [replace]), ([], [cancel])]):
        with pytest.raises(quality.ProtocolQualityError):
            batches._apply_window([old, active], proposals, {"D": 2, "A": 0})


def test_bounded_review_work_limit_fails_closed(monkeypatch):
    monkeypatch.setattr(batches, "MAX_BATCH_REQUESTS", 1)
    combined = complete_protocol({"decisions": ["Запуск"]})
    text = "[реплика 1] " + "Обсуждение. " * 2000
    parts = [complete_protocol({"summary": "Описание " * 800}) for _ in range(2)]

    async def create(**kwargs):
        return response(quality_response(kwargs["messages"][1]["content"]))

    with pytest.raises(quality.ProtocolQualityError):
        reconcile(create, text, combined, parts=parts)


def test_bounded_narrative_preserves_discussion_without_any_obligations():
    risk = "Риск: поставщик может задержать оборудование."
    parts = [complete_protocol({"summary": "Обсуждали варианты архитектуры. " * 300,
        "participants": ["Анна", "Борис"], "date_hint": "2026-12-03",
        "key_points": [risk], "mom": {"agenda": [{"topic": "Архитектура", "discussion": "Сравнивали варианты.",
        "outcome": "Решение отложено."}], "next_meeting": "В пятницу"}}) for _ in range(2)]
    seen = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
        if data.get("source_kind") == "historical_context":
            seen.extend(data.get("records", []))
        result = quality_response(body, summary="Обсудили архитектуру; есть риск задержки оборудования.")
        result["narrative"]["key_points"] = [risk]
        return response(result)

    result = reconcile(create, "[реплика 1] " + risk, complete_protocol({}), parts=parts)
    values = [record["value"] for record in seen]
    assert risk in values and "Сравнивали варианты." in values and "В пятницу" in values
    assert result["decisions"] == [] and result["action_items"] == []
    assert result["key_points"] == [risk]
    assert result["participants"] == ["Анна", "Борис"]
    assert result["date_hint"] == "2026-12-03"


def test_bounded_narrative_receives_checked_cancellation_as_separate_source():
    old, new = "Запуск утверждён на январь.", "Январский запуск полностью отменяем."
    text = f"[реплика 1] {old}\n[реплика 2] {new}"
    combined = complete_protocol({"decisions": ["Запуск в январе"],
        "decision_sources": [{"decision": "Запуск в январе", "turns": [1]}]})
    parts = [complete_protocol({"summary": "Обсуждение " * 900, "revision_events": []}) for _ in range(2)]
    changes = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        if quality.VERIFY_MARKER in body:
            return response(quality_response(body))
        data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
        result = quality_response(body)
        if data.get("source_scope") == "original_source_window" and data["candidates"]:
            result["superseded"] = [{"id": "D1", "kind": "cancelled", "earlier_quote": old,
                                     "later_turn": 2, "later_quote": new}]
        if data.get("source_kind") == "verified_changes":
            changes.extend(data.get("records", []))
        return response(result)

    assert reconcile(create, text, combined, parts=parts)["decisions"] == []
    assert any(record["value"] == new for record in changes)
    assert any(record["value"] == "cancelled" for record in changes)


def test_tombstones_reject_stale_overlapping_addition_but_allow_later_reapproval():
    old, cancel, renewed = "План Б утверждён.", "Полностью отменили план Б.", "Снова утверждаем план Б."
    text = f"[реплика 1] {old}\n[реплика 2] {cancel}\n[реплика 3] {renewed}"
    item = {"id": "D1", "type": "decision", "text": "План Б", "turns": [1]}
    change = {"id": "D1", "kind": "cancelled", "replacement_id": None, "later_turn": 2, "later_quote": cancel}
    tombstones = {}
    counters = {"D": 1, "A": 0}
    assert batches._apply_window([item], [([], [change])], counters, tombstones=tombstones, transcript=text) == []
    added = {**item, "id": "N1", "evidence": [{"turn": 1, "quote": old}]}
    with pytest.raises(quality.ProtocolQualityError):
        batches._apply_window([], [([added], [])], counters, tombstones=tombstones, transcript=text)
    added.update(turns=[3], evidence=[{"turn": 3, "quote": renewed}])
    result = batches._apply_window([], [([added], [])], counters, tombstones=tombstones, transcript=text)
    assert result[0]["id"] == "D2" and result[0]["turns"] == [3]


def test_priority_change_cannot_disguise_a_stale_addition():
    old, cancel = "Борис готовит срочный отчёт.", "Отчёт Бориса полностью отменили."
    text = f"[реплика 1] {old}\n[реплика 2] {cancel}"
    ledger = [{"id": "A1", "type": "action", "text": "Подготовить отчёт", "assignee": "Борис",
               "due": None, "priority": "medium", "turns": [1]}]
    data = review_data(["A1"], superseded=[{"id": "A1", "kind": "cancelled", "earlier_quote": old,
        "later_turn": 2, "later_quote": cancel}], additions=[{"id": "N1", "type": "action", "text": "Подготовить отчёт",
        "assignee": "Борис", "priority": "high", "evidence": [{"turn": 1, "quote": old}]}])
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_additions(data, ledger, text)


def test_review_requires_explicit_omission_scan_field():
    data = review_data([])
    del data["additions"]
    with pytest.raises(quality.ProtocolQualityError):
        quality.validated_supersessions(data, [], "Обсуждение")


def test_bounded_provider_output_limit_retries_smaller_candidate_groups():
    decisions = [f"Решение {index}: " + "подробное условие " * 22 for index in range(5)]
    combined = complete_protocol({"decisions": decisions})
    parts = [complete_protocol({"summary": "Описание " * 1000}) for _ in range(2)]
    rejected, accepted = [], set()

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
        if data.get("source_scope") == "original_source_window":
            if len(data["candidates"]) > 1:
                rejected.append(len(data["candidates"]))
                return response({}, finish="length")
            accepted.update(item["id"] for item in data["candidates"])
        return response(quality_response(body))

    result = reconcile(create, "Обсуждение общей темы.", combined, parts=parts)
    assert rejected and accepted == {f"D{i + 1}" for i in range(5)}
    assert len(result["decisions"]) == 5


def test_late_source_anchor_is_carried_to_cancellation_review():
    old, cancel = "Утвердили строительство склада.", "Строительство склада полностью отменили."
    text = "[реплика 1] " + "Обсуждение. " * 400 + old + "\n[реплика 2] " + "Другие темы. " * 400 + cancel
    combined = complete_protocol({"decisions": ["Строительство склада"],
        "decision_sources": [{"decision": "Строительство склада", "turns": [1]}]})
    parts = [complete_protocol({"summary": "Описание " * 1000}) for _ in range(2)]
    carried = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        if quality.VERIFY_MARKER in body:
            return response(quality_response(body))
        data = json.loads(body.split("\nДАННЫЕ JSON:\n")[1])
        result = quality_response(body)
        if data.get("source_scope") == "original_source_window" and data["candidates"]:
            if any(old in record["text"] for record in data["source"]):
                result["source_anchors"] = [{"id": "D1", "turn": 1, "quote": old}]
            if any(cancel in record["text"] for record in data["source"]):
                carried.extend(data["candidates"][0].get("evidence", []))
                result["superseded"] = [{"id": "D1", "kind": "cancelled", "earlier_quote": old,
                                         "later_turn": 2, "later_quote": cancel}]
        return response(result)

    assert reconcile(create, text, combined, parts=parts)["decisions"] == []
    assert carried == [{"turn": 1, "quote": old}]


def test_stop_prevents_further_bounded_or_verification_calls():
    cache = Cache()
    cache.meeting_id = "stopped-quality-review"
    calls = []
    combined = complete_protocol({})
    parts = [complete_protocol({"summary": "Описание " * 1000}) for _ in range(2)]

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        calls.append(body)
        control.request_stop(cache.meeting_id, restart=False)
        return response(quality_response(body))

    try:
        with pytest.raises(control.ProcessingStopped):
            reconcile(create, "[реплика 1] Обсуждение.", combined, parts=parts, cache=cache)
        assert len(calls) == 1
    finally:
        control.release(cache.meeting_id)


def test_work_cap_is_shared_across_all_smaller_retries(monkeypatch):
    monkeypatch.setattr(batches, "MAX_BATCH_REQUESTS", 2)
    calls = []
    logical_calls = []
    checked = quality._checked_request

    async def track(*args, **kwargs):
        logical_calls.append(kwargs["review_pass"])
        return await checked(*args, **kwargs)

    monkeypatch.setattr(quality, "_checked_request", track)
    combined = complete_protocol({"decisions": [f"Решение {i}" for i in range(10)]})
    parts = [complete_protocol({"summary": "Описание " * 1000}) for _ in range(2)]

    async def create(**kwargs):
        calls.append(kwargs)
        return response({}, finish="length")

    with pytest.raises(quality.ProtocolQualityError):
        reconcile(create, "[реплика 1] Обсуждение общей темы.", combined, parts=parts)
    assert len(logical_calls) == 2
    assert 0 < len(calls) <= 2  # A cached split may avoid the second HTTP call.
