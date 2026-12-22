"""Tests for multi-agent ResponsePipeline."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from src.analyzer.project_brief import buyer_checklist_issues
from src.analyzer.response_pipeline import (
    DEFAULT_DRAFT_SYSTEM_PROMPT,
    DEFAULT_EXPERT_REVIEWER_PROMPT,
    DEFAULT_LOGIC_CRITIC_PROMPT,
    DRAFT_SYSTEM_PROMPT,
    EXPERT_REVIEWER_PROMPT,
    HUMANIZE_SYSTEM_PROMPT,
    HUMAN_VOICE_DRAFT_RULES,
    LOGIC_CRITIC_PROMPT,
    MSG_DONE,
    MSG_DRAFT,
    MSG_EXPERT,
    MSG_HUMANIZE,
    MSG_LOGIC,
    MSG_REVISE,
    ResponsePipeline,
    draft_too_short_for_questions,
    force_logic_fail_for_questions,
    format_limit_message,
    collapse_repeated_scope,
    near_duplicate_issues,
    soft_banned_issues,
    tautology_issues,
    task_match_issues,
    _buyer_first_name,
)
from src.analyzer.curator_prompts import (
    CURATOR_DRAFT_SYSTEM_PROMPT,
    CURATOR_EXPERT_REVIEWER_PROMPT,
    CURATOR_LOGIC_CRITIC_PROMPT,
)
from tests.test_project_brief_checklist import (
    _YANDEX_347BC2FC_BAD,
    _YANDEX_347BC2FC_GOLD,
    _yandex_347bc2fc,
)
from src.config import Settings
from src.evidence.models import (
    EvidenceBundle,
    EvidenceFact,
    EvidenceInsight,
    EvidenceSource,
)
from src.models import ProjectFull


def _settings(**overrides: object) -> Settings:
    return Settings(
        openai_api_key="k",
        telegram_bot_token="t",
        telegram_chat_id="1",
        response_journal="j.xlsx",
        _env_file=None,
        **overrides,
    )


def _project(*, buyer: str | None = None) -> ProjectFull:
    return ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="42",
        url="https://kwork.ru/projects/42",
        title="Telegram-бот",
        full_description="Нужен Telegram-бот на aiogram для заявок без онлайн-оплаты.",
        desired_budget="от 20000",
        buyer=buyer,
    )


def _project_torgi_evidence() -> ProjectFull:
    """TZ domain matches _EVIDENCE_GOOD_DRAFT / torgi evidence bundle."""
    return ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="3252339",
        url="https://kwork.ru/projects/3252339",
        title="Парсер поиска извещений ГИС торги без ЛК",
        full_description=(
            "Нужен парсинг и поиск по извещениям torgi.gov.ru: "
            "выдача документов и вложений без личного кабинета, MVP."
        ),
        desired_budget="от 30000",
    )


def _project_non_kwork(*, full_description: str) -> ProjectFull:
    return ProjectFull(
        platform="upwork",
        source_key="upwork_webdev",
        project_id="84",
        url="https://example.com/jobs/84",
        title="Simple API task",
        full_description=full_description,
        desired_budget="1000",
    )


SAMPLE_DRAFT = (
    "Здравствуйте! Сделаю Telegram-бота под заявки менеджеру: каталог, форма и уведомление.\n"
    "Срок — 5–7 дней. Стоимость — от 20 000 ₽.\n"
    "Если подход ок — напишите, согласуем старт."
)


def _is_humanize_call(*, system: str, user: dict) -> bool:
    return system == HUMANIZE_SYSTEM_PROMPT or (
        isinstance(user, dict) and "draft" in user and "instruction" in user
    )


def _passthrough_humanize(user: dict) -> str:
    return str(user.get("draft") or "")


def test_bare_hello_required_named_from_payload() -> None:
    assert "opener:missing_hello" in soft_banned_issues("Сделаю бота под ваши заявки за 5 дней.")
    bare = "Здравствуйте! Сделаю бота под ваши заявки за 5 дней."
    assert not any(i.startswith("opener:missing") for i in soft_banned_issues(bare))
    named = "Ирина, здравствуйте! Сделаю бота под ваши заявки за 5 дней."
    # Hallucinated name (no payload) still banned
    assert "opener:named_hello_instead_of_bare" in soft_banned_issues(named)
    # Payload name → named hello allowed
    assert soft_banned_issues(named, buyer_name="Ирина") == []
    assert _buyer_first_name("Ирина · 80%") == "Ирина"
    assert _buyer_first_name(None) is None
    assert _buyer_first_name("ООО Ромашка") is None
    assert _buyer_first_name("Заказчик") is None


def test_soft_banned_sobery_opener_and_cta() -> None:
    sobery = soft_banned_issues("Соберу бота под ваши заявки за 5 дней.")
    assert any(i == "opener:^соберу" for i in sobery)
    named_sobery = soft_banned_issues(
        "Здравствуйте! Соберу бота под ваши заявки за 5 дней."
    )
    assert any(i == "opener:^соберу" for i in named_sobery)
    cta = soft_banned_issues(
        "Здравствуйте! Сделаю бота. Срок — 5 дней. Стоимость — от 20 000 ₽. "
        "Предлагаю обсудить детали и приступить."
    )
    assert any("предлагаю обсудить детали и приступить" in i for i in cta)
    clean = soft_banned_issues(
        "Здравствуйте! Сделаю бота под ваши заявки. "
        "Если подход ок — напишите, согласуем старт."
    )
    assert clean == []


def test_soft_banned_docx_prompt_phrases() -> None:
    assert any("задача понятна" in i for i in soft_banned_issues("Задача понятна. Сделаю бота."))
    assert any(
        "по договорённости" in i or "по договоренности" in i
        for i in soft_banned_issues("Сделаю бота. Стоимость — по договорённости.")
    )
    assert any(
        "я специализируюсь" in i
        for i in soft_banned_issues("Я специализируюсь на ботах. Сделаю интеграцию.")
    )


def test_soft_banned_ponimayu_template_opener() -> None:
    template = "Здравствуйте! Понимаю, что вам требуется бот."
    issues = soft_banned_issues(template)
    assert any("понимаю, что вам" in i for i in issues)
    assert not soft_banned_issues(
        "Здравствуйте! Сделаю Telegram-бота под заявки менеджеру."
    )


def test_soft_banned_vazhnee_ne_prosto_opener() -> None:
    vazhnee = soft_banned_issues(
        "Здравствуйте! В таком Telegram-боте важнее не просто отвечать на сообщения, "
        "а выстроить сценарии под заявки."
    )
    assert "opener:важнее_не_просто" in vazhnee
    assert "opener:в_таком_важн" in vazhnee

    klyuchevoe = soft_banned_issues(
        "Здравствуйте! Здесь ключевое — не просто бот, а стабильная доставка заявок."
    )
    assert "opener:ключевое_не_просто" in klyuchevoe
    assert "opener:здесь_ключевое" in klyuchevoe

    clean = soft_banned_issues(
        "Здравствуйте! Настрою бота, который сразу принимает заявки и шлёт их менеджеру."
    )
    assert clean == []


def test_soft_banned_vague_cta_gotov_obsudit() -> None:
    vague = soft_banned_issues(
        "Здравствуйте! Сделаю бота. Срок — 5 дней. Стоимость — от 20 000 ₽. "
        "Готов обсудить."
    )
    assert any("готов обсудить" in i for i in vague)

    davayte = soft_banned_issues(
        "Здравствуйте! Сделаю бота. Давайте обсудим детали."
    )
    assert any("давайте обсудим" in i for i in davayte)

    # «обсудим старт после …» — не пустой CTA-бан
    discuss_start = soft_banned_issues(
        "Здравствуйте! Настрою бота под заявки. "
        "Обсудим старт после уточнения объёма."
    )
    assert not any("готов обсудить" in i or "давайте обсудим" in i for i in discuss_start)

    clean = soft_banned_issues(
        "Здравствуйте! Сделаю бота под ваши заявки. "
        "Если пришлёте текущее ТЗ — быстро проверю архитектуру и скажу, "
        "что выгоднее: доработка или с нуля."
    )
    assert clean == []


def test_task_match_mismatch_figma_landing_vs_finance() -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="figma1",
        url="https://kwork.ru/projects/figma1",
        title="Создание лендинга по презентации из Figma",
        full_description="Нужен лендинг по макету Figma: блоки, адаптив, форма заявки.",
        desired_budget="от 15000",
    )
    draft = (
        "Здравствуйте! Сделаю систему учёта финансов: доходы, расходы и отчёты для бухгалтерии.\n"
        "Срок — 7 дней. Стоимость — от 15 000 ₽."
    )
    issues = task_match_issues(project, draft)
    assert "tz:task_mismatch" in issues


def test_task_match_bot_draft_ok() -> None:
    issues = task_match_issues(_project(), SAMPLE_DRAFT)
    assert "tz:task_mismatch" not in issues


def test_task_match_erp_allows_corp_phrase_bans_dynamics() -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="erp1",
        url="https://kwork.ru/projects/erp1",
        title="Интеграция ERP и CRM",
        full_description=(
            "Нужна интеграция ERP/CRM/WMS и автоматизация бизнес-процессов "
            "обмена заказами со складом."
        ),
        desired_budget="от 80000",
    )
    corp_ok = (
        "Здравствуйте! Настрою интеграцию ERP и CRM под обмен заказами со складом — "
        "есть опыт корпоративных интеграций.\n"
        "Срок — 14 дней. Стоимость — от 80 000 ₽."
    )
    assert "tz:task_mismatch" not in task_match_issues(project, corp_ok)
    assert not any("dynamics" in i for i in task_match_issues(project, corp_ok))

    with_ax = (
        "Здравствуйте! Настрою интеграцию ERP и CRM. "
        "Работал с Microsoft Dynamics AX на похожих внедрениях.\n"
        "Срок — 14 дней. Стоимость — от 80 000 ₽."
    )
    ax_issues = task_match_issues(project, with_ax)
    assert "phrase:dynamics ax" in ax_issues


def test_pipeline_happy_path_one_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    texts: list[str] = []
    drafts = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal drafts
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts += 1
        return SAMPLE_DRAFT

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
                "score": 9,
                "feedback": "ok",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)

    out = pipe.generate(_project(), "ctx", progress=texts.append)
    assert "Сделаю Telegram-бота" in out
    assert drafts == 1
    assert texts[0] == MSG_DRAFT
    assert MSG_HUMANIZE in texts
    assert MSG_LOGIC in texts
    assert MSG_EXPERT in texts
    assert MSG_DONE in texts


def test_pipeline_critic_fail_then_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    drafts = 0
    logic_calls = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal drafts
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts += 1
        return SAMPLE_DRAFT + f" v{drafts}"

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        nonlocal logic_calls
        if "ExpertReviewer" in system:
            return {
                "verdict": "pass",
                "score": 8,
                "feedback": "ok",
                "must_fix": [],
            }
        logic_calls += 1
        if logic_calls == 1:
            return {
                "verdict": "fail",
                "issues": ["no price"],
                "missing": ["price"],
                "style_notes": "add price",
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    msgs: list[str] = []
    out = pipe.generate(_project(), "ctx", progress=msgs.append)
    assert drafts == 2
    assert "v2" in out
    assert MSG_REVISE.format(n=1, total=4) in msgs


def test_pipeline_expert_revise_then_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    drafts = 0
    expert_calls = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal drafts
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts += 1
        return SAMPLE_DRAFT + f" e{drafts}"

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        nonlocal expert_calls
        if "ExpertReviewer" in system:
            expert_calls += 1
            if expert_calls == 1:
                return {
                    "verdict": "revise_draft",
                    "score": 5,
                    "feedback": "слабый CTA",
                    "must_fix": ["усиль CTA"],
                }
            return {
                "verdict": "pass",
                "score": 9,
                "feedback": "ok",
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
    out = pipe.generate(_project(), "ctx")
    assert drafts == 2
    assert expert_calls == 2
    assert "e2" in out


def test_pipeline_max_cycles_returns_best(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    drafts = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal drafts
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts += 1
        return SAMPLE_DRAFT + f" lim{drafts}"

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
                "verdict": "revise_draft",
                "score": 4,
                "feedback": "ещё раз",
                "must_fix": ["fix"],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    msgs: list[str] = []
    out = pipe.generate(_project(), "ctx", progress=msgs.append)
    # initial + 3 revision rewrites after expert (response_max_cycles=4)
    assert drafts == 4
    assert any(m.startswith("⚠️ Сдан лучший вариант") for m in msgs)
    assert "lim4" in out


@pytest.mark.asyncio
async def test_generate_with_progress_async(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        return SAMPLE_DRAFT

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
                "score": 9,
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
    msgs: list[str] = []

    async def notify(m: str) -> None:
        msgs.append(m)

    out = await pipe.generate_with_progress(
        _project(buyer="Ирина"), "ctx", notify=notify, threaded=False
    )
    assert out
    assert msgs == [MSG_DRAFT, MSG_HUMANIZE, MSG_LOGIC, MSG_EXPERT, MSG_DONE]


def test_gpt_generator_banned_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.analyzer.gpt_response_generator import GptResponseGenerator

    gen = GptResponseGenerator(_settings(), http_client=MagicMock())
    pipe = gen._pipeline
    drafts: list[str] = []

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts.append(json.dumps(user, ensure_ascii=False))
        if len(drafts) == 1 and not user.get("feedback"):
            return "Добрый день! С удовольствием помогу с вашим проектом."
        return SAMPLE_DRAFT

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
    text = gen.generate(_project(), "ctx")
    assert "Добрый день" not in text
    assert any("banned_detected" in d for d in drafts)


def test_draft_too_short_for_many_questions() -> None:
    questions = [f"Вопрос {i}?" for i in range(1, 9)]
    assert draft_too_short_for_questions("Короткий ответ.", questions) is True
    long = "x" * 450
    assert draft_too_short_for_questions(long, questions) is False


def test_build_draft_payload_includes_budget_mismatch() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    gap = {
        "ceiling": 1500,
        "fair_price": 20_000,
        "fill_price": 1500,
        "ratio": 13.3333,
    }
    payload = pipe._build_draft_payload(
        _project(),
        "ctx",
        price_hint=1500,
        budget_mismatch=gap,
    )
    assert payload["budget_mismatch"] == gap
    assert payload["price_hint"] == 1500
    plain = pipe._build_draft_payload(_project(), "ctx")
    assert "budget_mismatch" not in plain


def test_platform_policy_kwork_preserved_in_payload() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    payload = pipe._build_draft_payload(_project(), "ctx")
    assert payload["platform"] == "kwork"
    assert payload["platform_policy"]["policy_id"] == "kwork"
    assert payload["platform_policy"]["max_chars"] == 2000
    assert any(
        "Здравствуйте" in rule for rule in payload["platform_policy"]["required_rules"]
    )


def test_platform_policy_kwork_max_chars_2000() -> None:
    from src.analyzer.response_pipeline import _platform_policy

    assert _platform_policy("kwork")["max_chars"] == 2000
    assert "4–6 предложений" in DRAFT_SYSTEM_PROMPT or "4-6 предложений" in DRAFT_SYSTEM_PROMPT
    assert "~800–1200" in DRAFT_SYSTEM_PROMPT or "800–1200" in DRAFT_SYSTEM_PROMPT


def test_platform_policy_yandex_has_1000_limit() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    payload = pipe._build_draft_payload(_yandex_347bc2fc(), "ctx")
    assert payload["platform"] == "yandex_uslugi"
    assert payload["platform_policy"]["policy_id"] == "yandex_uslugi"
    assert payload["platform_policy"]["max_chars"] == 1000


def test_kwork_over_2000_chars_too_long() -> None:
    project = _project()
    bloated = (
        "Здравствуйте!\n\n"
        + ("Сделаю бота на aiogram с заявками и админкой. " * 80)
        + "\n\nСтоимость 25000 ₽, срок 7 дней."
    )
    assert len(bloated) > 2000
    forced = force_logic_fail_for_questions(
        bloated, project, verdict="pass", missing=[]
    )
    assert "too_long" in forced
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    assert "too_long" in pipe._local_issues(bloated, project)


def test_platform_policy_non_kwork_relaxed_requirements(monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project_non_kwork(
        full_description="При отклике прошу указать: срок выполнения и стоимость."
    )
    draft = "Сделаю API-интеграцию. Срок 3 дня. Стоимость 1000."
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        assert user["platform"] == "default"
        assert user["platform_policy"]["policy_id"] == "default"
        assert user["local_issues"] == []
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(draft, project)
    assert result["verdict"] == "pass"


def test_draft_prompts_include_human_voice_rules() -> None:
    assert "ГОЛОС (АНТИ-ИИ)" in HUMAN_VOICE_DRAFT_RULES
    assert "кроме того" in HUMAN_VOICE_DRAFT_RULES
    assert "не просто X, а Y" in HUMAN_VOICE_DRAFT_RULES
    assert "оптимально идти" in HUMAN_VOICE_DRAFT_RULES
    assert "задел под" in HUMAN_VOICE_DRAFT_RULES
    assert "длинное тире" in HUMAN_VOICE_DRAFT_RULES or "«—»" in HUMAN_VOICE_DRAFT_RULES
    assert "«•»" in HUMAN_VOICE_DRAFT_RULES
    for prompt in (DRAFT_SYSTEM_PROMPT, DEFAULT_DRAFT_SYSTEM_PROMPT):
        assert HUMAN_VOICE_DRAFT_RULES in prompt
        assert "ГОЛОС (АНТИ-ИИ)" in prompt
        assert "кроме того" in prompt
        assert "seamless" in prompt
        assert "объём или артефакт" in prompt or "пилот" in prompt.lower()
        assert "Один срок на весь MVP" in prompt
    assert HUMANIZE_SYSTEM_PROMPT
    assert "СОХРАНИ" in HUMANIZE_SYSTEM_PROMPT or "сохрани" in HUMANIZE_SYSTEM_PROMPT.lower()
    assert "ЗАПРЕЩЕНО" in HUMANIZE_SYSTEM_PROMPT
    assert HUMAN_VOICE_DRAFT_RULES in HUMANIZE_SYSTEM_PROMPT
    assert "ритм" in HUMANIZE_SYSTEM_PROMPT
    assert "«—»" in HUMANIZE_SYSTEM_PROMPT or "замени" in HUMANIZE_SYSTEM_PROMPT.lower()
    humanize_low = HUMANIZE_SYSTEM_PROMPT.lower()
    assert "сжать" in humanize_low or "повтор" in humanize_low
    assert "mvp" in humanize_low
    assert "buyer_questions" in HUMANIZE_SYSTEM_PROMPT
    assert "не разворачивай второй список" in humanize_low


def test_local_issues_stage_deliverable_and_timeline() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    project = _project()
    bad = (
        "Здравствуйте! Сделаю выгрузку. "
        "Срок: 5 дней. Также обещаю за 2 дня."
    )
    issues = pipe._local_issues(bad, project)
    assert "timeline_conflict" in issues
    pilot_bad = "Здравствуйте! Сделаю пилот за 500 ₽. Срок: 2 дн."
    assert "stage_deliverable_missing" in pipe._local_issues(pilot_bad, project)
    good = (
        "Здравствуйте! Пилот: 200 контактов за 500 ₽, "
        "полный объём после проверки. Срок: 2 дн."
    )
    ok = pipe._local_issues(good, project)
    assert "stage_deliverable_missing" not in ok
    assert "timeline_conflict" not in ok


def test_local_issues_asks_for_existing_refs() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="3277893",
        url="https://kwork.ru/projects/3277893/view",
        title="Баннеры",
        full_description=(
            "Нужны баннеры.\n\n"
            "--- Вложение: IMG_45890.jpg ---\n[референс-фото]\n\n"
            "--- Вложение: photo_2.jpg ---\n[референс-фото]\n"
        ),
        desired_budget="от 5000",
    )
    asking = (
        "Здравствуйте! Сделаю баннеры. Срок: 3 дн. Стоимость от 8000 ₽. "
        "Если пришлете 3-5 референсных фото - быстрее попаду в стиль."
    )
    issues = pipe._local_issues(asking, project)
    assert "attachments:asks_for_existing_refs" in issues
    ok = (
        "Здравствуйте! Опираюсь на уже приложенные фото, сделаю баннеры в том же стиле. "
        "Срок: 3 дн. Стоимость от 8000 ₽. Напишите, с какого формата начать."
    )
    assert "attachments:asks_for_existing_refs" not in pipe._local_issues(ok, project)


def test_local_issues_site_probe_undisclosed() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    project = ProjectFull(
        platform="yandex_uslugi",
        source_key="yandex_manual",
        project_id="abf0e2bd",
        url="https://uslugi.yandex.ru/order/abf0e2bd",
        title="Разработать парсер",
        full_description="Необходимо разработать парсер с сайта Zakupki.gov",
        desired_budget="до 20000",
    )
    pipe._last_evidence = EvidenceBundle(
        status="failed",
        required=True,
        sources=[
            EvidenceSource(
                id="s1",
                kind="url",
                role="data_source",
                input_ref="https://zakupki.gov.ru/",
                status="unavailable",
                error_code="timeout",
            )
        ],
    )
    silent = (
        "Здравствуйте!\n"
        "Соберу парсер закупок под выгрузку.\n"
        "Срок: 7 дн. Стоимость: от 20 000 ₽."
    )
    issues = pipe._local_issues(silent, project)
    assert "evidence:site_probe_undisclosed" in issues
    assert "evidence:site_probe_no_budget_caveat" in issues

    payload: dict = {}
    pipe._attach_evidence_payload(payload, pipe._last_evidence)
    assert "verified_evidence" not in payload
    assert payload.get("site_probe", {}).get("disclosure_required") is True


def test_humanize_preserves_price_and_hello(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    humanize_calls = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal humanize_calls
        if _is_humanize_call(system=system, user=user):
            humanize_calls += 1
            draft = str(user.get("draft") or "")
            return draft.replace(
                "каталог, форма и уведомление",
                "каталог + форма + пинг менеджеру",
                1,
            )
        return SAMPLE_DRAFT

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
                "score": 9,
                "feedback": "ok",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    out = pipe.generate(_project(), "ctx")
    assert humanize_calls == 1
    assert "Здравствуйте!" in out
    assert "20 000" in out
    assert "каталог + форма + пинг менеджеру" in out


def test_humanize_fallback_on_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if _is_humanize_call(system=system, user=user):
            return ""
        return SAMPLE_DRAFT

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
                "score": 9,
                "feedback": "ok",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    out = pipe.generate(_project(), "ctx")
    assert "Сделаю Telegram-бота" in out
    assert "20 000" in out


def test_platform_prompt_selection_kwork_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    systems_text: list[str] = []
    systems_json: list[str] = []

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        systems_text.append(system)
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        return SAMPLE_DRAFT

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        systems_json.append(system)
        if "ExpertReviewer" in system or "финальный гейт" in system:
            return {
                "verdict": "pass",
                "score": 9,
                "feedback": "ok",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)

    pipe.generate(_project(), "ctx")
    assert systems_text[0] == DRAFT_SYSTEM_PROMPT
    assert HUMANIZE_SYSTEM_PROMPT in systems_text
    assert systems_json[0] == LOGIC_CRITIC_PROMPT
    assert systems_json[1] == EXPERT_REVIEWER_PROMPT

    systems_text.clear()
    systems_json.clear()
    pipe.generate(
        _project_non_kwork(
            full_description="Нужен API endpoint. При отклике укажите срок и стоимость."
        ),
        "ctx",
    )
    assert systems_text[0] == DEFAULT_DRAFT_SYSTEM_PROMPT
    assert HUMANIZE_SYSTEM_PROMPT in systems_text
    assert systems_json[0] == DEFAULT_LOGIC_CRITIC_PROMPT
    assert systems_json[1] == DEFAULT_EXPERT_REVIEWER_PROMPT


def test_soft_banned_still_flags_ponimayu_with_budget_gap() -> None:
    template = "Здравствуйте! Понимаю, что вам требуется бот."
    assert any("понимаю, что вам" in i for i in soft_banned_issues(template))


def test_critique_force_fail_short_draft_many_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    questions_block = "\n".join(f"{i}. Вопрос номер {i}?" for i in range(1, 9))
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="3217391",
        url="https://kwork.ru/projects/3217391",
        title="Бот с вопросами",
        full_description=f"Нужен бот.\n{questions_block}",
        desired_budget="от 20000",
    )
    short = (
        "Здравствуйте! Сделаю бота. Срок 5 дней. Стоимость от 20 000. Обсудим."
    )
    forced = force_logic_fail_for_questions(short, project, verdict="pass", missing=[])
    assert "too_short_for_all_questions" in forced
    assert "uncovered:1" in forced

    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        assert "buyer_questions" in user
        assert len(user["buyer_questions"]) >= 5
        assert temperature == 0.1
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(short, project)
    assert result["verdict"] == "fail"
    assert "too_short_for_all_questions" in result["missing"]


def test_critique_logic_passes_buyer_questions_colon_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="3234444",
        url="https://kwork.ru/projects/3234444/view",
        title="Telegram-бот",
        full_description=(
            "Нужен бот. При отклике прошу указать: "
            "Какие технологии будете использовать. Срок выполнения. Стоимость."
        ),
    )
    bad = "Сделаю бота. Срок 10 дней. Стоимость от 12 000 ₽."
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        assert len(user["buyer_questions"]) == 3
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(bad, project)
    assert result["verdict"] == "fail"
    assert "checklist:стек" in result["missing"]


def test_buyer_questions_uncovered_fail_deterministic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="5001",
        url="https://kwork.ru/projects/5001",
        title="Опрос перед стартом",
        full_description=(
            "Перед стартом ответьте:\n"
            "1) Сколько дней займёт работа?\n"
            "2) Какая будет стоимость в рублях?"
        ),
    )
    draft = "Здравствуйте! Могу начать сегодня. Работаю аккуратно и по этапам."
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(draft, project)
    assert result["verdict"] == "fail"
    assert "buyer_q:uncovered:1" in result["issues"]
    assert "checklist:стоимость" in result["missing"]


def test_buyer_questions_covered_no_extra_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="5002",
        url="https://kwork.ru/projects/5002",
        title="Опрос перед стартом",
        full_description=(
            "Перед стартом ответьте:\n"
            "1) Сколько дней займёт работа?\n"
            "2) Какая будет стоимость в рублях?"
        ),
    )
    draft = (
        "Здравствуйте! Работа займет 5 дней, стоимость 20000 рублей. "
        "Соберу MVP и подключу уведомления."
    )
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(draft, project)
    assert "buyer_q:uncovered:1" not in result["issues"]
    assert "buyer_q:uncovered:2" not in result["issues"]


def test_buyer_question_single_shared_word_not_enough_for_long_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="5003",
        url="https://kwork.ru/projects/5003",
        title="Интеграция CRM",
        full_description=(
            "Перед стартом ответьте:\n"
            "1) Какие технологии будете использовать для интеграции с amoCRM?"
        ),
    )
    draft = "Здравствуйте! Для интеграции подготовлю план этапов, срок 5 дней, стоимость 15000 рублей."
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(draft, project)
    assert result["verdict"] == "fail"
    assert "checklist:стек" in result["missing"]
    assert "buyer_q:uncovered:1" not in result["issues"]


def test_revise_parses_openai_response() -> None:
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": "  Исправленный отклик с сроком 5 дней.  "}}]
    }
    mock_client.post.return_value = mock_resp

    pipe = ResponsePipeline(_settings(), http_client=mock_client)
    out = pipe.revise(
        _project(),
        "Старый отклик без срока.",
        "добавь срок 5 дней",
    )
    assert out == "Исправленный отклик с сроком 5 дней."
    body = mock_client.post.call_args.kwargs["json"]
    assert body["messages"][0]["role"] == "system"
    user = json.loads(body["messages"][1]["content"])
    assert user["instruction"] == "добавь срок 5 дней"
    assert user["current_text"] == "Старый отклик без срока."


def test_revise_includes_verified_evidence_when_passed() -> None:
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": "Исправленный отклик с якорем 184729."}}]
    }
    mock_client.post.return_value = mock_resp

    pipe = ResponsePipeline(_settings(), http_client=mock_client)
    out = pipe.revise(
        _project(),
        "Старый отклик.",
        "добавь детали по лоту",
        evidence=_evidence_bundle_for_pipeline(),
    )
    assert "184729" in out or out
    body = mock_client.post.call_args.kwargs["json"]
    system = body["messages"][0]["content"]
    assert "verified_evidence" in system
    user = json.loads(body["messages"][1]["content"])
    assert "verified_evidence" in user
    assert user["verified_evidence"]["facts"]
    assert all("quote" not in f for f in user["verified_evidence"]["facts"])
    assert pipe._last_evidence is not None


def test_revise_omits_verified_evidence_when_none() -> None:
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": "Правка без evidence."}}]
    }
    mock_client.post.return_value = mock_resp

    pipe = ResponsePipeline(_settings(), http_client=mock_client)
    pipe.revise(_project(), "Старый.", "убери цену", evidence=None)
    user = json.loads(mock_client.post.call_args.kwargs["json"]["messages"][1]["content"])
    assert "verified_evidence" not in user
    assert pipe._last_evidence is None


def test_yandex_347bc2fc_bad_fails_logic_even_if_critic_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _yandex_347bc2fc()
    forced = force_logic_fail_for_questions(
        _YANDEX_347BC2FC_BAD, project, verdict="pass", missing=[]
    )
    assert "checklist:входит" in forced
    assert "checklist:расходы" in forced

    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(_YANDEX_347BC2FC_BAD, project)
    assert result["verdict"] == "fail"
    assert "checklist:входит" in result["missing"] or any(
        "checklist" in i for i in result["issues"]
    )


def test_yandex_347bc2fc_gold_no_uncovered_checklist() -> None:
    project = _yandex_347bc2fc()
    assert buyer_checklist_issues(project, _YANDEX_347BC2FC_GOLD) == []
    assert len(_YANDEX_347BC2FC_GOLD.strip()) <= 1000
    forced = force_logic_fail_for_questions(
        _YANDEX_347BC2FC_GOLD, project, verdict="pass", missing=[]
    )
    assert forced == []


def test_yandex_over_1000_chars_too_long() -> None:
    project = _yandex_347bc2fc()
    bloated = _YANDEX_347BC2FC_GOLD.strip() + (" подробно" * 40)
    assert len(bloated) > 1000
    forced = force_logic_fail_for_questions(
        bloated, project, verdict="pass", missing=[]
    )
    assert "too_long" in forced


def _evidence_bundle_for_pipeline(*, gov_status: str = "unavailable") -> EvidenceBundle:
    return EvidenceBundle(
        status="partial",
        required=True,
        project_hash="h3252339",
        sources=[
            EvidenceSource(
                id="src-rossii",
                kind="url",
                role="reference",
                input_ref="https://торги-россии.рф/",
                status="verified",
            ),
            EvidenceSource(
                id="src-gov",
                kind="url",
                role="data_source",
                input_ref="https://torgi.gov.ru",
                status=gov_status,  # type: ignore[arg-type]
            ),
        ],
        facts=[
            EvidenceFact(
                id="f1",
                source_id="src-rossii",
                claim="На странице указан лот №184729",
                anchors=["184729"],
                relevance=0.9,
                eligible_for_response=True,
            ),
            EvidenceFact(
                id="f2",
                source_id="src-rossii",
                claim="Указана цена 1 250 000 ₽",
                anchors=["1 250 000"],
                relevance=0.8,
                eligible_for_response=True,
            ),
        ],
        insights=[
            EvidenceInsight(
                fact_ids=["f1"],
                finding="ЛК на аналоге",
                implementation_consequence="MVP без ЛК",
                kind="scope",
            )
        ],
    )


_EVIDENCE_GOOD_DRAFT = (
    "Здравствуйте!\n"
    "По лоту 184729 вижу цену 1 250 000 ₽ - нужен поиск и выдача документов без ЛК.\n"
    "Сделаю MVP: отчёт поиска по извещению и вложениям под структуру ГИС.\n"
    "Страница статическая, HTML, антибот пока не мешает.\n"
    "Срок: 10–14 дн. Стоимость: от 32 700 ₽.\n"
    "Если подход ок - напишите, согласуем старт."
)


def test_pipeline_no_evidence_happy_path_one_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    drafts = 0

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        nonlocal drafts
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        drafts += 1
        assert "verified_evidence" not in user
        return SAMPLE_DRAFT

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
                "score": 9,
                "feedback": "ok",
                "must_fix": [],
            }
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    out = pipe.generate(_project(), "ctx", evidence=None)
    assert "Сделаю Telegram-бота" in out
    assert drafts == 1


def test_build_draft_payload_includes_verified_evidence() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline()
    payload = pipe._build_draft_payload(_project(), "ctx")
    assert "verified_evidence" in payload
    assert payload["verified_evidence"]["facts"]
    assert all("quote" not in f for f in payload["verified_evidence"]["facts"])


def test_critique_logic_fails_on_generic_evidence_opener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline()
    payloads: list[dict] = []

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        payloads.append(user)
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    draft = "Здравствуйте! Сделаю сайт под ваше ТЗ за неделю."
    result = pipe._critique_logic(draft, _project())
    assert result["verdict"] == "fail"
    assert any(i.startswith("evidence:generic_opener:") for i in result["issues"])
    assert "verified_evidence" in payloads[0]
    assert any(i.startswith("evidence:") for i in payloads[0]["local_issues"])


def test_critique_logic_passes_with_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline()

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        assert "verified_evidence" in user
        assert not any(i.startswith("evidence:") for i in user["local_issues"])
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    result = pipe._critique_logic(_EVIDENCE_GOOD_DRAFT, _project_torgi_evidence())
    assert result["verdict"] == "pass"


def test_critique_unverified_inspect_forces_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline(gov_status="unavailable")

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "ok",
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    draft = (
        "Здравствуйте!\n"
        "Лот 184729 и 1 250 000 ₽ — структура поиска без ЛК.\n"
        "Я открыл torgi.gov.ru и сверил извещения.\n"
        "Срок — 10 дней. Стоимость — от 30 000 ₽.\n"
        "Если подход ок — напишите, согласуем старт."
    )
    result = pipe._critique_logic(draft, _project())
    assert result["verdict"] == "fail"
    assert any("unverified_inspect" in i for i in result["issues"])


def test_expert_revises_when_evidence_usage_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline()

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        assert "verified_evidence" in user
        return {
            "verdict": "pass",
            "score": 9,
            "feedback": "ok",
            "must_fix": [],
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    draft = "Здравствуйте! Сделаю сайт аналогичный торги-россии."
    expert = pipe._expert_review(draft, {"verdict": "pass"}, _project())
    assert expert["verdict"] == "revise_draft"
    assert any(i.startswith("evidence:") for i in expert["must_fix"])


def test_draft_soft_retry_on_evidence_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    pipe._last_evidence = _evidence_bundle_for_pipeline()
    calls: list[dict] = []

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        calls.append(user)
        if len(calls) == 1:
            return "Здравствуйте! Сделаю сайт под ваше ТЗ."
        return _EVIDENCE_GOOD_DRAFT

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    out = pipe._draft(_project(), "ctx")
    assert "184729" in out
    assert len(calls) == 2
    assert "verified_evidence" in calls[0]
    assert "evidence_usage_issues" in (calls[1].get("feedback") or {})


_DRAFT_TWO_ISSUES = SAMPLE_DRAFT + "\n    Обращайтесь. Задача понятна. mark2"
_DRAFT_ONE_ISSUE = SAMPLE_DRAFT + "\n    Обращайтесь. mark1"

_BUDGET_GAP = {
    "ceiling": 1500,
    "fair_price": 20_000,
    "fill_price": 1500,
    "ratio": 13.3333,
}


def _text_by_generation(texts: list[str], models: list[str | None] | None = None):
    """Fake _openai_text: one text per _draft call, soft retry reuses it."""
    state = {"gen": 0}

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        if temperature != 0.9:
            state["gen"] += 1
            if models is not None:
                models.append(model)
        return texts[min(state["gen"], len(texts)) - 1]

    return fake_text


def _logic_fail_json(
    *,
    system: str,
    user: dict,
    project_id: str,
    temperature: float = 0.2,
    model: str | None = None,
):
    if "ExpertReviewer" in system:
        return {
            "verdict": "revise_draft",
            "score": 6,
            "feedback": "ещё",
            "must_fix": ["fix"],
        }
    return {
        "verdict": "fail",
        "issues": ["no price"],
        "missing": ["price"],
        "style_notes": "",
    }


def test_logic_always_fails_returns_later_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(
        _settings(response_max_cycles=2, response_stagnation_limit=9),
        http_client=MagicMock(),
    )
    monkeypatch.setattr(
        pipe,
        "_openai_text",
        _text_by_generation([_DRAFT_TWO_ISSUES, _DRAFT_ONE_ISSUE]),
    )
    monkeypatch.setattr(pipe, "_openai_json", _logic_fail_json)
    msgs: list[str] = []
    out = pipe.generate(_project(), "ctx", progress=msgs.append)
    assert "mark1" in out
    assert "mark2" not in out
    assert any(m.startswith("⚠️ Сдан лучший вариант") for m in msgs)


def test_expert_review_runs_even_when_logic_always_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(
        _settings(response_max_cycles=2, response_stagnation_limit=9),
        http_client=MagicMock(),
    )
    experts = 0

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        nonlocal experts
        if "ExpertReviewer" in system:
            experts += 1
        return _logic_fail_json(
            system=system,
            user=user,
            project_id=project_id,
            temperature=temperature,
            model=model,
        )

    monkeypatch.setattr(
        pipe,
        "_openai_text",
        _text_by_generation([_DRAFT_TWO_ISSUES, _DRAFT_ONE_ISSUE]),
    )
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    msgs: list[str] = []
    pipe.generate(_project(), "ctx", progress=msgs.append)
    assert experts >= 1
    assert MSG_EXPERT in msgs


def test_budget_scope_note_repaired_without_spending_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    no_note = (
        "Здравствуйте! Сделаю Telegram-бота под заявки менеджеру.\n"
        "Срок — 5 дней. Стоимость — от 1 500 ₽.\n"
        "Если подход ок — напишите, согласуем старт."
    )
    logic_calls = 0

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        nonlocal logic_calls
        if "ExpertReviewer" in system:
            return {"verdict": "pass", "score": 9, "feedback": "", "must_fix": []}
        logic_calls += 1
        assert not any(i.startswith("budget_mismatch:") for i in user["local_issues"])
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "",
        }

    monkeypatch.setattr(pipe, "_openai_text", _text_by_generation([no_note]))
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    msgs: list[str] = []
    out = pipe.generate(
        _project(), "ctx", budget_mismatch=_BUDGET_GAP, progress=msgs.append
    )
    low = out.lower()
    assert any(s in low for s in ("основной сценарий", "mvp", "базовый сценарий"))
    assert logic_calls == 1
    assert not any(m.startswith("🔄") for m in msgs)
    assert MSG_DONE in msgs


def test_stagnation_escalates_once_then_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(
        _settings(
            response_max_cycles=10,
            response_stagnation_limit=2,
            openai_model_escalation="gpt-escalate",
        ),
        http_client=MagicMock(),
    )
    models: list[str | None] = []
    logic_calls = 0

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        nonlocal logic_calls
        if "ExpertReviewer" in system:
            return {
                "verdict": "revise_draft",
                "score": 5,
                "feedback": "",
                "must_fix": ["fix"],
            }
        logic_calls += 1
        return {
            "verdict": "fail",
            "issues": ["no price"],
            "missing": ["price"],
            "style_notes": "",
        }

    monkeypatch.setattr(
        pipe, "_openai_text", _text_by_generation([SAMPLE_DRAFT], models)
    )
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    out = pipe.generate(_project(), "ctx")
    assert out
    assert models.count("gpt-escalate") == 1
    assert logic_calls == 4


def test_time_budget_exit_returns_best_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.analyzer.response_pipeline as rp

    pipe = ResponsePipeline(
        _settings(
            response_max_cycles=10,
            response_max_seconds=1.0,
            response_stagnation_limit=9,
        ),
        http_client=MagicMock(),
    )
    ticks = iter([0.0, 0.5, 5.0])

    def fake_monotonic() -> float:
        try:
            return next(ticks)
        except StopIteration:
            return 5.0

    monkeypatch.setattr(rp.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(
        pipe,
        "_openai_text",
        _text_by_generation([_DRAFT_TWO_ISSUES, _DRAFT_ONE_ISSUE]),
    )
    monkeypatch.setattr(pipe, "_openai_json", _logic_fail_json)
    msgs: list[str] = []
    out = pipe._generate_sync(_project(), "ctx", progress=msgs.append)
    assert "mark1" in out
    assert "mark2" not in out
    assert any(m.startswith("⚠️ Сдан лучший вариант") for m in msgs)


@pytest.mark.asyncio
async def test_sync_and_async_paths_match(monkeypatch: pytest.MonkeyPatch) -> None:
    def _prepare() -> ResponsePipeline:
        pipe = ResponsePipeline(
            _settings(response_max_cycles=3, response_stagnation_limit=9),
            http_client=MagicMock(),
        )
        monkeypatch.setattr(
            pipe,
            "_openai_text",
            _text_by_generation([_DRAFT_TWO_ISSUES, _DRAFT_ONE_ISSUE, SAMPLE_DRAFT]),
        )
        monkeypatch.setattr(pipe, "_openai_json", _logic_fail_json)
        return pipe

    sync_msgs: list[str] = []
    sync_out = _prepare()._generate_sync(
        _project(), "ctx", progress=sync_msgs.append
    )

    async_msgs: list[str] = []

    async def notify(msg: str) -> None:
        async_msgs.append(msg)

    async_out = await _prepare().generate_with_progress(
        _project(), "ctx", notify=notify, threaded=False
    )
    assert sync_out == async_out
    assert sync_msgs == async_msgs


def _capture_step_payloads(
    pipe: ResponsePipeline, monkeypatch: pytest.MonkeyPatch
) -> dict[str, dict]:
    payloads: dict[str, dict] = {}

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        if _is_humanize_call(system=system, user=user):
            return _passthrough_humanize(user)
        payloads.setdefault("draft", user)
        return SAMPLE_DRAFT

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        if system == EXPERT_REVIEWER_PROMPT:
            payloads["expert"] = user
            return {"verdict": "pass", "score": 9, "feedback": "", "must_fix": []}
        payloads["logic"] = user
        return {
            "verdict": "pass",
            "issues": [],
            "missing": [],
            "style_notes": "",
        }

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    return payloads


def test_review_steps_get_same_hints_and_history_as_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    payloads = _capture_step_payloads(pipe, monkeypatch)
    recent = {
        "count": 2,
        "recent_openings": ["Соберу бота", "Сделаю бота"],
        "recent_closings": ["Предлагаю обсудить детали и приступить."],
    }
    out = pipe._generate_sync(
        _project(),
        "ctx",
        recent_responses=recent,
        price_hint=25_000,
        days_hint=9,
    )
    assert out
    draft, logic, expert = payloads["draft"], payloads["logic"], payloads["expert"]
    assert logic["price_hint"] == draft["price_hint"] == 25_000
    assert logic["days_hint"] == draft["days_hint"] == 9
    assert logic["recent_responses"] == draft["recent_responses"] == recent
    assert expert["recent_responses"] == recent
    assert expert["buyer_questions"] == draft["buyer_questions"]
    assert expert["tz_facts"] == draft["tz_facts"]


@pytest.mark.asyncio
async def test_review_steps_hints_fallback_to_project_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings()
    pipe = ResponsePipeline(settings, http_client=MagicMock())
    payloads = _capture_step_payloads(pipe, monkeypatch)

    async def notify(msg: str) -> None:
        return None

    out = await pipe.generate_with_progress(
        _project(), "ctx", notify=notify, threaded=False
    )
    assert out
    draft, logic, expert = payloads["draft"], payloads["logic"], payloads["expert"]
    assert logic["price_hint"] == draft["price_hint"] == "20000"
    assert logic["days_hint"] == draft["days_hint"] == settings.default_offer_days
    assert logic["recent_responses"] == {"count": 0}
    assert expert["recent_responses"] == {"count": 0}
    assert expert["tz_facts"] == draft["tz_facts"]


def test_format_limit_message_lists_remaining_issues() -> None:
    msg = format_limit_message(
        4, ["budget_mismatch:no_scope_note", "evidence:insufficient_anchors"]
    )
    assert "циклов: 4" in msg
    assert "budget_mismatch:no_scope_note" in msg
    assert "evidence:insufficient_anchors" in msg
    trimmed = format_limit_message(4, [f"issue_{i}" for i in range(10)])
    assert "issue_3" not in trimmed
    assert "нет замечаний" in format_limit_message(2, [])


_TAUTOLOGY_3279511 = """\
Здравствуйте!

    Сначала зафиксирую саму цепочку: бот на aiogram принимает фото, через Vision API вытаскивает ID и дату, потом сверяет эти поля с реестром и возвращает вердикт.

    Сделаю на Python, в рамках основного сценария MVP: приём фото, разбор Vision API, сверка ID/даты с реестром.

    Срок: 5 дн. Стоимость: 10 000 ₽. В эту сумму входит MVP: бот принимает фото, вытаскивает ID и дату, сверяет с реестром.

    Если подход ок - напишите, согласуем старт.
"""

_TAUTOLOGY_PARAPHRASE = """\
Здравствуйте!

    Сначала зафиксирую саму цепочку: бот на aiogram принимает фото, через Vision API вытаскивает ID и дату, потом сверяет эти поля с реестром и возвращает вердикт.

    Сделаю на Python + aiogram, в рамках MVP: приём фото, разбор Vision API, сверка ID/даты с реестром и ответ пользователю.

    Срок: 5 дн. Стоимость: 10000 ₽.
"""

_COMPACT_SCOPE_ONCE = """\
Здравствуйте!
Сделаю MVP, в который входит приём фото, разбор Vision API и сверка ID/даты с реестром. Аналогичное уже делал, примеры покажу в чате.
Срок: 5 дн. Стоимость: 10 000 ₽.
Если пришлёте пример фото - сразу проверю формат.
"""

_QA_NEW_FACTS = """\
Здравствуйте!
Сделаю бота: приём фото, Vision API, сверка с реестром.
Стоимость 10 000 ₽, срок 5 дн.
Что входит в стоимость: исходники, инструкция, деплой на ваш сервер.
После запуска хостинг около 1 500 ₽/мес. Стек: Python, aiogram.
Напишите, с чего начать - зафиксируем объём и срок.
"""


_TAUTOLOGY_3267633 = """\
Здравствуйте!

    Сначала зафиксирую схему выгрузки под Opencart v3: парсер должен собрать карточки электронных компонентов и на выходе дать чистый CSV со столбцами _CATEGORY_, _NAME_, _SKU_. SKU генерируется из наименования, цена пересчитывается в рубли по формуле и округляется, ссылки на изображения очищаются от меток.

    По первому этапу настрою шаблон обработки для одного согласованного ресурса и отдам готовый файл. Туда войдут: разбор карточки, приведение бренда и категории, очистка image URL, генерация артикула.

    Делал похожие выгрузки. Близкий пример разберу в переписке. Срок: 7 дн. Стоимость: 9 000 ₽, в эту сумму входит MVP для одного источника с готовым CSV под основной сценарий импорта.

    Если пришлёте 1 целевой сайт, я сразу набросаю план обработки.
"""

_TAUTOLOGY_SYNONYM = (
    "Здравствуйте!\n"
    "Сначала сделаю парсер: соберёт карточки, CSV и очистку картинок.\n"
    "В MVP войдёт разбор карточек, CSV и очистка картинок.\n"
    "Срок: 5 дн. Стоимость: 10000 ₽."
)

_STACK_ONLY = (
    "Здравствуйте! Сделаю бота на Python и aiogram для заявок.\n"
    "Стек: Python, aiogram, FastAPI.\n"
    "Срок: 5 дн. Стоимость: 20 000 ₽."
)


def test_tautology_flags_3279511_and_paraphrase() -> None:
    assert tautology_issues(_TAUTOLOGY_3279511) == ["tautology:scope_restatement"]
    assert tautology_issues(_TAUTOLOGY_PARAPHRASE) == ["tautology:scope_restatement"]
    assert tautology_issues(_TAUTOLOGY_3267633) == ["tautology:scope_restatement"]
    assert tautology_issues(_TAUTOLOGY_SYNONYM) == ["tautology:scope_restatement"]


def test_tautology_skips_compact_and_qa_new_facts() -> None:
    assert tautology_issues(_COMPACT_SCOPE_ONCE) == []
    assert tautology_issues(_QA_NEW_FACTS) == []
    assert tautology_issues(SAMPLE_DRAFT) == []
    assert tautology_issues(_STACK_ONLY) == []
    compact_user = (
        "Здравствуйте! Сделаю MVP в который входит A, B и C. "
        "Аналогичное уже делал, примеры покажу."
    )
    assert tautology_issues(compact_user) == []


def test_near_duplicate_subscriptions_still_flagged() -> None:
    text = (
        "Добрый день!\n"
        "Бот будет проверять подписки пользователей перед доступом.\n"
        "Также настрою отдельную проверку подписок в админке.\n"
        "Плюс добавлю модуль подписок для повторного контроля доступа.\n"
        "Срок: 5 дн. Стоимость от 20 000 ₽."
    )
    assert "near_duplicate_paragraphs" in near_duplicate_issues(text)


def test_local_issues_include_tautology_for_kwork_and_curator() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    kwork_issues = pipe._local_issues(_TAUTOLOGY_PARAPHRASE, _project())
    assert "tautology:scope_restatement" in kwork_issues
    curator = ProjectFull(
        platform="telegram",
        source_key="tz_manual",
        project_id="curator-taut-1",
        url="tz://curator-taut-1",
        title="Бот проверки фото",
        full_description=(
            "Заявка от куратора Zerocoder.\n"
            "Бот принимает фото и сверяет ID с реестром."
        ),
    )
    curator_issues = pipe._local_issues(_TAUTOLOGY_PARAPHRASE, curator)
    assert "tautology:scope_restatement" in curator_issues


def test_expert_force_revise_on_tautology_even_if_llm_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())

    def fake_json(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ):
        return {
            "verdict": "pass",
            "score": 9,
            "feedback": "ok",
            "must_fix": [],
        }

    monkeypatch.setattr(pipe, "_openai_json", fake_json)
    expert = pipe._expert_review(
        _TAUTOLOGY_PARAPHRASE, {"verdict": "pass"}, _project()
    )
    assert expert["verdict"] == "revise_draft"
    assert "tautology:scope_restatement" in expert["must_fix"]


def test_prompts_mention_tautology_and_keep_buyer_questions() -> None:
    for prompt in (
        DRAFT_SYSTEM_PROMPT,
        DEFAULT_DRAFT_SYSTEM_PROMPT,
        CURATOR_DRAFT_SYSTEM_PROMPT,
    ):
        assert "ОДИН раз" in prompt or "один раз" in prompt
        assert "buyer_questions" in prompt
        assert "сначала сделаю" in prompt.lower() or "один раз" in prompt.lower()
    for prompt in (
        LOGIC_CRITIC_PROMPT,
        DEFAULT_LOGIC_CRITIC_PROMPT,
        CURATOR_LOGIC_CRITIC_PROMPT,
    ):
        assert "tautology" in prompt.lower()
        assert "перефраз ок" not in prompt.lower()
        assert "buyer_questions" in prompt
        assert "явный ответ" in prompt.lower() or "каждый пункт" in prompt.lower()
    for prompt in (
        EXPERT_REVIEWER_PROMPT,
        DEFAULT_EXPERT_REVIEWER_PROMPT,
        CURATOR_EXPERT_REVIEWER_PROMPT,
    ):
        assert "tautology" in prompt.lower()
        assert "MVP" in prompt
        assert "buyer_questions" in prompt
        assert "одной строк" in prompt.lower() or "одну строк" in prompt.lower()


def test_draft_soft_retry_collapses_tautology(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    calls: list[dict] = []

    def fake_text(
        *,
        system: str,
        user: dict,
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ):
        calls.append(user)
        if len(calls) == 1:
            return _TAUTOLOGY_PARAPHRASE
        return _COMPACT_SCOPE_ONCE

    monkeypatch.setattr(pipe, "_openai_text", fake_text)
    out = pipe._draft(_project(), "ctx")
    assert len(calls) == 2
    note = str((calls[1].get("feedback") or {}).get("note") or "")
    assert "buyer_questions" in note
    assert "один раз" in note
    assert "приём фото" in out


def test_collapse_repeated_scope_keeps_first_listing_and_qa() -> None:
    collapsed = collapse_repeated_scope(_TAUTOLOGY_PARAPHRASE)
    assert tautology_issues(collapsed) == []
    assert "Сначала зафиксирую саму цепочку" in collapsed
    assert collapsed.lower().count("vision") == 1
    qa = collapse_repeated_scope(_QA_NEW_FACTS)
    assert "исходники" in qa
    assert "1 500" in qa
    assert collapse_repeated_scope(_COMPACT_SCOPE_ONCE) == _COMPACT_SCOPE_ONCE
    assert "Что входит" in qa


_QA_RESTATE = """\
Здравствуйте!
Сделаю бота: приём фото, Vision API, сверка с реестром.
Стоимость 10 000 ₽, срок 5 дн.
Что входит в стоимость: приём фото, Vision API и сверка с реестром.
Напишите, с чего начать.
"""


def _qa_checklist_project() -> ProjectFull:
    return ProjectFull(
        platform="yandex_uslugi",
        source_key="yandex_uslugi",
        project_id="qa-collapse-1",
        url="https://uslugi.yandex.ru/orders/qa-collapse-1",
        title="Бот проверки фото",
        full_description=(
            "Нужен бот. Просьба в отклике сразу указать:"
            "ориентировочную стоимость разработки;"
            "срок;что входит в стоимость;"
            "какие будут обязательные расходы после запуска"
        ),
        desired_budget="10000",
    )


def test_collapse_keeps_buyer_question_inclusion_answer() -> None:
    collapsed = collapse_repeated_scope(_QA_RESTATE)
    assert "Что входит" in collapsed
    assert "стоимость" in collapsed.lower()
    mixed = collapse_repeated_scope(_QA_NEW_FACTS)
    assert "Что входит" in mixed
    assert "исходники" in mixed
    assert collapse_repeated_scope(_QA_NEW_FACTS) == _QA_NEW_FACTS
    project = _qa_checklist_project()
    before = buyer_checklist_issues(project, _QA_RESTATE)
    after = buyer_checklist_issues(project, collapsed)
    if "checklist:входит" not in before:
        assert "checklist:входит" not in after
    mixed_before = buyer_checklist_issues(project, _QA_NEW_FACTS)
    mixed_after = buyer_checklist_issues(project, mixed)
    if "checklist:входит" not in mixed_before:
        assert "checklist:входит" not in mixed_after
    paraphrase = collapse_repeated_scope(_TAUTOLOGY_PARAPHRASE)
    assert "в рамках MVP" not in paraphrase
    assert tautology_issues(paraphrase) == []


def test_repair_local_issues_collapses_tautology_before_logic() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    repaired, issues = pipe._repair_local_issues(_TAUTOLOGY_PARAPHRASE, _project())
    assert "tautology:scope_restatement" not in issues
    assert tautology_issues(repaired) == []
    assert "Сначала зафиксирую саму цепочку" in repaired
    assert "Срок" in repaired or "срок" in repaired.lower()


def test_cycle_limit_collapses_tautology_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipe = ResponsePipeline(
        _settings(response_max_cycles=1, response_stagnation_limit=9),
        http_client=MagicMock(),
    )
    monkeypatch.setattr(
        pipe, "_openai_text", _text_by_generation([_TAUTOLOGY_PARAPHRASE])
    )
    monkeypatch.setattr(pipe, "_openai_json", _logic_fail_json)
    out = pipe.generate(_project(), "ctx")
    assert tautology_issues(out) == []
    assert "Сначала зафиксирую саму цепочку" in out
    assert "Срок" in out or "срок" in out.lower()

