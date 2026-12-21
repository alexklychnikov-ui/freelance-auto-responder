from __future__ import annotations

import json
from pathlib import Path

from src.models import GptScoreResult, ProjectFull
from src.responses.prepared_store import PreparedResponse, PreparedResponseStore


def _minimal_payload(**overrides: object) -> dict:
    base = {
        "platform": "telegram",
        "source_key": "tz_manual",
        "project_id": "tz_1",
        "url": "tz://tz_1",
        "title": "t",
        "project": {
            "platform": "telegram",
            "source_key": "tz_manual",
            "project_id": "tz_1",
            "url": "tz://tz_1",
            "title": "t",
            "full_description": "body",
        },
        "score": {
            "score": 7,
            "fit": True,
            "reason": "ok",
            "matched_skills": [],
            "risks": [],
            "suggested_project_type": "AI/RAG",
            "competition_level": "medium",
            "recommendation": "откликаться",
        },
        "response_text": "hi",
        "price": "8000",
        "delivery_days": 7,
        "prepared_at": "2026-11-26T10:00:00+00:00",
    }
    base.update(overrides)
    return base


def test_from_dict_null_delivery_days_and_price() -> None:
    item = PreparedResponse.from_dict(
        _minimal_payload(delivery_days=None, price=None)
    )
    assert item.delivery_days == 14
    assert item.price == ""


def test_list_all_skips_corrupt_and_loads_null_days(tmp_path: Path) -> None:
    store = PreparedResponseStore(tmp_path)
    good = _minimal_payload(project_id="tz_ok", delivery_days=None, price=None)
    good["project"]["project_id"] = "tz_ok"
    (tmp_path / "telegram_tz_manual_tz_ok.json").write_text(
        json.dumps(good, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "broken.json").write_text("{not-json", encoding="utf-8")
    items = store.list_all()
    assert len(items) == 1
    assert items[0].project_id == "tz_ok"
    assert items[0].delivery_days == 14
