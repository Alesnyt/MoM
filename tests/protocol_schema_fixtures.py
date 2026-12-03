"""Complete LLM protocol fixtures; sparse overrides keep each scenario focused."""


def complete_protocol(overrides=None):
    return {
        "title": "Встреча",
        "language": "ru",
        "participants": [],
        "date_hint": None,
        "summary": "Обсудили вопросы встречи.",
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "mom": {"agenda": [], "next_meeting": None},
        **(overrides or {}),
    }
