
import json

from backend import protocol_quality


def is_review(body):
    return protocol_quality.REVIEW_MARKER in body or protocol_quality.VERIFY_MARKER in body


def quality_response(body, *, superseded=None, status="complete", summary="Итоги"):
    data = json.loads(body.split("\nДАННЫЕ JSON:\n", 1)[1])
    if protocol_quality.VERIFY_MARKER in body:
        return {"status": "verified" if status == "complete" else status, "operation_id": data["operation_id"]}
    ids = [item["id"] for item in data.get("candidates", [])]
    return {"status": status, "reviewed_count": len(ids), "reviewed_ids": ids,
            "superseded": superseded or [], "additions": [],
            "narrative": {"title": "Встреча", "language": "ru",
                          "participants": [], "date_hint": None,
                          "summary": summary, "key_points": [],
                          "mom": {"agenda": [], "next_meeting": None}}}
