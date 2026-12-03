import asyncio
import json
from types import SimpleNamespace

import pytest

from backend import analyze, config, context_budget, prompts, protocol_quality
from tests.protocol_quality_fixtures import is_review, quality_response
from tests.protocol_schema_fixtures import complete_protocol


def response(data, finish="stop"):
    if "status" not in data:
        data = complete_protocol(data)
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish,
        message=SimpleNamespace(content=json.dumps(data)))])


def run(create, text):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return asyncio.run(analyze.analyze_long_transcript(client, text, None))


@pytest.fixture(autouse=True)
def setup(monkeypatch):
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    monkeypatch.setattr(prompts, "snapshot", lambda: {"protocol_prompt": "Return JSON"})


def test_larger_configured_window_prefers_one_complete_request(monkeypatch):
    profile = config.get_protocol_limits().profile_id
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", json.dumps({
        profile: {"context_tokens": 32768, "output_tokens": 4096},
    }))
    text = "\n".join(f"[реплика {i}] Анна: " + "Я" * 3000 for i in range(1, 5))
    calls = []

    async def create(**kwargs):
        calls.append(kwargs)
        body = kwargs["messages"][1]["content"]
        assert text in body
        assert kwargs["max_tokens"] == 4096
        assert not is_review(body)
        return response({"summary": "Встреча целиком", "decisions": ["Запуск"]})

    assert run(create, text)["summary"] == "Встреча целиком"
    assert len(calls) == 1


def test_neighbours_use_whole_turns_without_overwriting_core():
    previous = "[реплика 1] Длинный предыдущий текст " + "Я" * 500 + "\n[реплика 2] Борис: Мы ещё не решили.\n"
    core = "[реплика 3] Анна: Согласовали перенос.\n"
    following = "[реплика 4] Борис: На март.\n[реплика 5] " + "Я" * 500
    overlap = analyze._neighbour_context(previous, following, core, 1024, context_budget.estimate_tokens)
    assert "[реплика 2]" in overlap and "[реплика 4]" in overlap
    assert "[реплика 1]" not in overlap and "[реплика 5]" not in overlap
    assert core not in overlap
    assert context_budget.estimate_tokens(overlap + core) <= 1024


def test_later_decision_and_owner_replace_old_items_without_reintroducing_them():
    old = "Утвердили запуск в январе."
    new = "Январский запуск отменён, утверждаем март."
    first_task = "Борис готовит план к пятнице."
    new_task = "Вместо Бориса план готовит Анна к понедельнику."
    text = (f"[реплика 1] Анна: {old} " + "Я" * 3000
            + f"\n[реплика 2] {first_task}\n"
            + f"[реплика 3] Анна: {new} " + "Б" * 3000
            + f"\n[реплика 4] {new_task}\n")
    calls = []

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        calls.append(body)
        assert sum(context_budget.estimate_tokens(m["content"]) for m in kwargs["messages"]) + kwargs["max_tokens"] + 64 <= 8192
        if protocol_quality.VERIFY_MARKER in body:
            return response(quality_response(body))
        if is_review(body):
            payload = json.loads(body.split("\nДАННЫЕ JSON:\n", 1)[1])
            ids = {item["text"] + "|" + str(item.get("assignee")): item["id"] for item in payload["candidates"]}
            assert any(event["quote"] == new for part in payload["chronology"] for event in part["revision_events"])
            return response(quality_response(body, summary="Запуск перенесён на март; план готовит Анна.", superseded=[
                {"id": ids["Январь|None"], "kind": "replaced", "replacement_id": ids["Март|None"],
                 "earlier_quote": old, "later_turn": 3, "later_quote": new},
                {"id": ids["Подготовить план|Борис"], "kind": "replaced", "replacement_id": ids["Подготовить план|Анна"],
                 "earlier_quote": first_task, "later_turn": 4, "later_quote": new_task},
            ]))
        primary = body.split("ОСНОВНОЙ текст:\n", 1)[-1]
        if "[реплика 1]" in primary:
            return response({"decisions": ["Январь"], "decision_sources": [{"decision": "Январь", "turns": [1]}],
                "action_items": [{"task": "Подготовить план", "assignee": "Борис", "due": "пятница", "source_turns": [2]}],
                "revision_events": []})
        return response({"decisions": ["Март"], "decision_sources": [{"decision": "Март", "turns": [3]}],
            "action_items": [{"task": "Подготовить план", "assignee": "Анна", "due": "понедельник", "source_turns": [4]}],
            "revision_events": [{"turn": 3, "quote": new}, {"turn": 4, "quote": new_task}]})

    result = run(create, text)
    assert len(calls) == 5
    assert result["decisions"] == ["Март"]
    assert result["decision_sources"] == [{"decision": "Март", "turns": [3]}]
    assert len(result["action_items"]) == 1
    assert result["action_items"][0]["assignee"] == "Анна"
    assert result["action_items"][0]["due"] == "понедельник"
    assert result["action_items"][0]["source_turns"] == [4]
    assert "revision_events" not in result


@pytest.mark.parametrize("change", ["invented", "earlier", "missing_id", "wrong_replacement", "uncertain", "missing_review"])
def test_reviewer_cannot_silently_remove_a_candidate(change):
    ledger = [{"id": "D1", "type": "decision", "text": "Январь", "turns": [1]},
              {"id": "D2", "type": "decision", "text": "Март", "turns": [2]}]
    text = "[реплика 1] Утвердили январь.\n[реплика 2] Утвердили март вместо января."
    data = {"status": "complete", "reviewed_count": 2, "reviewed_ids": ["D1", "D2"], "additions": [], "superseded": [{
        "id": "D1", "kind": "replaced", "replacement_id": "D2", "later_turn": 2,
        "later_quote": "Утвердили март вместо января.",
    }]}
    if change == "invented":
        data["superseded"][0]["later_quote"] = "Перенесли всё на апрель."
    elif change == "earlier":
        data["superseded"][0].update(later_turn=1, later_quote="Утвердили январь.")
    elif change == "missing_id":
        data["reviewed_ids"] = ["D1", "D1"]
    elif change == "wrong_replacement":
        data["superseded"][0]["replacement_id"] = "D1"
    elif change == "uncertain":
        data["status"] = "needs_review"
    else:
        del data["superseded"]
    with pytest.raises(protocol_quality.ProtocolQualityError):
        protocol_quality.validated_supersessions(data, ledger, text)


def test_unverified_global_review_is_not_published():
    text = "\n".join(f"[реплика {i}] " + "Я" * 3100 for i in (1, 2))

    async def create(**kwargs):
        body = kwargs["messages"][1]["content"]
        if is_review(body):
            return response(quality_response(body, status="needs_review"))
        return response({"summary": "Часть", "revision_events": []})

    with pytest.raises(protocol_quality.ProtocolQualityError):
        run(create, text)


def test_unverified_revision_event_is_not_accepted():
    with pytest.raises(protocol_quality.ProtocolQualityError):
        protocol_quality.validate_revision_events(
            [{"turn": 2, "quote": "Отменили запуск"}],
            "[реплика 1] Утвердили запуск.\n[реплика 2] Обсудили бюджет.",
        )


def test_plain_text_requires_actual_order_for_supersession():
    ledger = [{"id": "D1", "type": "decision", "text": "Январь", "turns": []}]
    original = "Утвердили запуск в январе.\nПозже отменили запуск."
    data = {"status": "complete", "reviewed_count": 1, "reviewed_ids": ["D1"], "additions": [], "superseded": [{
        "id": "D1", "kind": "cancelled", "earlier_quote": "Утвердили запуск в январе.",
        "later_quote": "Позже отменили запуск.",
    }]}
    assert protocol_quality.validated_supersessions(data, ledger, original)[0]["id"] == "D1"
    with pytest.raises(protocol_quality.ProtocolQualityError):
        protocol_quality.validated_supersessions(data, ledger, "\n".join(reversed(original.splitlines())))
