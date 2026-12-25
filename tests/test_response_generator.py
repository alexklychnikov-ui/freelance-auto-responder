from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

from src.analyzer.response_history import load_recent_response_context
from src.analyzer.response_strategy import build_generation_strategy
from src.models import GptScoreResult, ProjectFull
from src.responses.prepared_store import PreparedResponse, PreparedResponseStore


def test_build_generation_strategy_varies_by_project() -> None:
    brief = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="100",
        url="https://kwork.ru/projects/100",
        title="Бот",
        full_description="Нужен бот срочно",
    )
    detailed = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="200",
        url="https://kwork.ru/projects/200",
        title="RAG",
        full_description="Python FastAPI " + ("подробное ТЗ " * 80),
    )
    s1 = build_generation_strategy(brief)
    s2 = build_generation_strategy(detailed)
    assert s1["approach"] == "speed"
    assert s1["structure_variant"] == "D"
    assert s2["writing_style"] == "экспертный"
    assert s1["structure_variant"] != s2["structure_variant"] or s1["approach"] != s2["approach"]


def test_load_recent_response_context(tmp_path) -> None:
    store = PreparedResponseStore(tmp_path)
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="1",
        url="https://kwork.ru/projects/1",
        title="A",
        full_description="",
    )
    score = GptScoreResult(
        score=8,
        fit=True,
        reason="ok",
        matched_skills=[],
        risks=[],
        suggested_project_type="Бот",
        competition_level="low",
        recommendation="откликаться",
    )
    store.save(
        PreparedResponse(
            platform="kwork",
            source_key="kwork_dev_it",
            project_id="1",
            url=project.url,
            title=project.title,
            project=project,
            score=score,
            response_text="По задаче с Excel вижу два этапа. Готов обсудить детали.",
            price="5000",
            prepared_at=datetime.now(timezone.utc),
        )
    )
    ctx = load_recent_response_context(store)
    assert ctx["count"] == 1
    assert "Excel" in ctx["recent_openings"][0]


def test_strip_markdown_links() -> None:
    from src.analyzer.response_text import strip_response_markdown

    text = "См. [Price Monitoring](https://github.com/foo/bar)."
    assert strip_response_markdown(text) == "См. Price Monitoring."


def test_append_missing_checklist() -> None:
    from src.analyzer.project_brief import extract_buyer_checklist
    from src.analyzer.response_text import append_missing_checklist_answers
    from tests.test_project_brief_checklist import _bots_project

    project = _bots_project()
    assert extract_buyer_checklist(project)
    base = "Понял задачу: два Telegram-бота по ТЗ."
    enriched = append_missing_checklist_answers(
        base, project, price_rub=42000, delivery_days=14
    )
    assert "42000" in enriched
    assert "14 дн" in enriched
    assert "aiogram" in enriched.lower()
    assert "исходный код" in enriched.lower()
    assert "в передачу входят" in enriched.lower()


def test_append_missing_checklist_входит_not_передача() -> None:
    from src.analyzer.response_text import append_missing_checklist_answers
    from tests.test_project_brief_checklist import _yandex_347bc2fc

    project = _yandex_347bc2fc()
    base = "Сделаю учёт рабочего времени на Python."
    enriched = append_missing_checklist_answers(base, project, price_rub=35000, delivery_days=14)
    low = enriched.lower()
    assert "в стоимость входит" in low
    assert "в передачу входят" not in low


def test_kwork_compliance_detects_call() -> None:
    from src.analyzer.response_text import kwork_compliance_issues

    assert "off_platform_call" in kwork_compliance_issues(
        "Давайте созвонимся и обсудим детали!"
    )
    assert not kwork_compliance_issues("Разработаю Telegram-бота для учёта расходов.")


def test_topic_mismatch_flags_parsing_on_bot_project() -> None:
    from src.analyzer.gpt_response_generator import _topic_mismatch_issues
    from tests.test_project_brief_checklist import _bots_project

    project = _bots_project()
    bad = "Задача по парсингу данных из Telegram полностью понятна."
    assert _topic_mismatch_issues(project, bad) == ["topic:парсинг_не_в_тз"]


def test_banned_phrase_triggers_retry(monkeypatch) -> None:
    from src.analyzer.gpt_response_generator import GptResponseGenerator
    from src.analyzer.response_pipeline import ResponsePipeline
    from src.config import Settings

    settings = Settings(
        openai_api_key="k",
        telegram_bot_token="t",
        telegram_chat_id="1",
        response_journal="j.xlsx",
        _env_file=None,
    )
    gen = GptResponseGenerator(settings, http_client=MagicMock())
    pipe: ResponsePipeline = gen._pipeline
    calls: list[str] = []

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if (
            "Перепиши отклик живее" in str(user.get("instruction") or "")
            or ("draft" in user and "instruction" in user)
        ):
            return str(user.get("draft") or "")
        calls.append(json.dumps(user, ensure_ascii=False))
        if len(calls) == 1:
            return "Добрый день! С удовольствием помогу с вашим проектом."
        return (
            "По выгрузке ведомостей из Excel логично начать с формата файла. "
            "Срок — 3–5 дней. Стоимость — от 15 000 ₽. "
            "Если подход ок — напишите, согласуем старт."
        )

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        if "ExpertReviewer" in system:
            return {
                "verdict": "pass",
                "score": 8,
                "feedback": "",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="9",
        url="https://kwork.ru/projects/9",
        title="Excel",
        full_description="выгрузка",
    )
    text = gen.generate(project, "ctx")
    assert len(calls) >= 2
    assert "Добрый день" not in text
    assert any("banned_detected" in c for c in calls)
