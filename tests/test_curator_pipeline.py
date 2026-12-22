from __future__ import annotations

from unittest.mock import MagicMock

from src.analyzer.curator_profile import (
    architecture_slot_issues,
    curator_fair_dump_must_fix,
    curator_local_issues,
    is_curator_project,
    required_architecture_slots,
    stage_deliverable_issues,
    timeline_conflict_issues,
)
from src.analyzer.curator_prompts import (
    CURATOR_DRAFT_SYSTEM_PROMPT,
    CURATOR_EXPERT_REVIEWER_PROMPT,
    CURATOR_LOGIC_CRITIC_PROMPT,
)
from src.analyzer.response_pipeline import (
    ResponsePipeline,
    _platform_policy,
    _prompts_for_project,
    near_duplicate_issues,
    soft_banned_issues,
    tautology_issues,
)
from src.analyzer.response_text import (
    ensure_hello_greeting,
    finalize_response_text,
)
from src.config import Settings
from src.models import ProjectFull


def _settings() -> Settings:
    return Settings(
        openai_api_key="k",
        telegram_bot_token="t",
        telegram_chat_id="1",
        response_journal="j.xlsx",
        _env_file=None,
    )


def _curator_confectionery() -> ProjectFull:
    return ProjectFull(
        platform="telegram",
        source_key="tz_manual",
        project_id="curator-conf-1",
        url="tz://curator-conf-1",
        title="AI-ассистент продаж для кондитерской",
        full_description=(
            "Заявка от куратора Zerocoder.\n"
            "Для отклика укажите стек, идеи реализации, стоимость и сроки.\n"
            "Запрещено: личные контакты, вставлять ссылки.\n"
            "Комиссия 20%.\n"
            "Нужен ассистент в мессенджере: квалификация лидов, вебинар, "
            "воронка продаж, ответы клиентам, передача менеджеру, "
            "реактивация на следующие мероприятия, эскалация на человека."
        ),
        desired_budget=None,
        max_budget=None,
    )


def _kwork_normal() -> ProjectFull:
    return ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="3270001",
        url="https://kwork.ru/projects/3270001",
        title="Telegram-бот для записи клиентов",
        full_description="Нужен бот на aiogram с календарём и напоминаниями.",
        desired_budget="15 000 ₽",
        max_budget="25 000 ₽",
    )


def test_detect_confectionery_zerocoder_markers() -> None:
    assert is_curator_project(_curator_confectionery()) is True


def test_detect_source_key_tz_curator() -> None:
    project = _kwork_normal().model_copy(
        update={"source_key": "tz_curator", "platform": "telegram"}
    )
    assert is_curator_project(project) is True


def test_normal_kwork_not_curator() -> None:
    assert is_curator_project(_kwork_normal()) is False


def test_master_switch_disables_detect() -> None:
    class _S:
        curator_auto_detect = False
        curator_profile_enabled = True

    assert is_curator_project(_curator_confectionery(), _S()) is False


def test_prompt_selection_curator_draft() -> None:
    prompts = _prompts_for_project(_curator_confectionery())
    assert prompts["draft"] is CURATOR_DRAFT_SYSTEM_PROMPT
    assert "куратор" in prompts["draft"].lower() or "Zerocoder" in prompts["draft"]


def test_prompt_selection_kwork_unchanged() -> None:
    from src.analyzer.response_pipeline import DRAFT_SYSTEM_PROMPT

    prompts = _prompts_for_project(_kwork_normal())
    assert prompts["draft"] is DRAFT_SYSTEM_PROMPT


def test_finalize_curator_keeps_dobry_den_strips_url() -> None:
    project = _curator_confectionery()
    sample = (
        "Добрый день!\n"
        "Интересная задача: AI-ассистент продаж для кондитерской.\n"
        "Стек: Python, aiogram, FastAPI, PostgreSQL.\n"
        "Сделаю бота в мессенджере с триггером 1-2 дня под вебинар, "
        "квалификацией лидов, handoff менеджеру, реактивацией и эскалацией на человека.\n"
        "Этап 1: 60–90 тыс. ₽ за MVP-бота воронки, срок: 9 дн. Этап 2 - после приёмки.\n"
        "Кейсы могу передать через куратора. См. https://github.com/example/repo"
    )
    out = finalize_response_text(sample, project)
    assert "Добрый день!" in out
    assert "Здравствуйте!" not in out.split("\n", 1)[0].replace("Добрый день!", "")
    assert out.lstrip().startswith("Добрый день!") or "Добрый день!" in out[:40]
    assert "http" not in out.lower()
    assert "github.com" not in out.lower()


def test_ensure_hello_curator_allows_dobry_den() -> None:
    assert ensure_hello_greeting("Добрый день!\nТекст.", curator=True).startswith(
        "Добрый день!"
    )
    assert ensure_hello_greeting("Текст без приветствия.", curator=True).startswith(
        "Добрый день!"
    )
    # Kwork path unchanged
    assert ensure_hello_greeting("Добрый день!\nТекст.", curator=False).startswith(
        "Здравствуйте!"
    )


def test_architecture_slots_required_for_funnel() -> None:
    slots = required_architecture_slots(_curator_confectionery())
    assert "delayed_trigger" in slots
    assert "qualify_score" in slots
    assert "handoff_manager" in slots
    assert "primary_outreach" in slots


def test_architecture_slot_issues_when_missing() -> None:
    project = _curator_confectionery()
    weak = (
        "Добрый день! Сделаю бота. Стек Python. "
        "Этап 1: 70 000 ₽, срок 9 дней."
    )
    issues = architecture_slot_issues(project, weak)
    assert any(i.startswith("curator:arch_slot:") for i in issues)


def test_curator_local_issues_url_and_stack() -> None:
    project = _curator_confectionery()
    bad = "Добрый день! Сделаю. https://clck.ru/3Mnd8x @zerocoders_jobs"
    issues = curator_local_issues(project, bad)
    assert "curator:has_url" in issues
    assert "curator:has_at_contact" in issues
    assert "curator:missing_stack" in issues


def test_fair_dump_must_fix_on_negotiable() -> None:
    project = _curator_confectionery()
    dump = "Добрый день! Стоимость 360 000 ₽, срок 30 дней."
    fixes = curator_fair_dump_must_fix(
        project, dump, price_hint=75_000, negotiable=True
    )
    assert "curator:fair_dump_use_mvp_stage_pricing" in fixes


def test_good_curator_sample_has_no_hard_url() -> None:
    project = _curator_confectionery()
    good = (
        "Добрый день!\n\n"
        "Проект мне близок: AI-ассистент продаж для кондитерской.\n\n"
        "Стек: Python, aiogram, FastAPI, PostgreSQL; опыт CRM/воронками.\n\n"
        "Сделаю первичный канал в мессенджере, отложенный триггер 1-2 дня под вебинар, "
        "квалификацию лидов со score, handoff менеджеру, реактивацию на следующие "
        "мероприятия и эскалацию на человека при сложном кейсе.\n\n"
        "Этап 1: 60–90 тыс. ₽ за MVP-бота воронки, срок: 9 дн. "
        "Этап 2 - после приёмки.\n\n"
        "Кейсы по похожим воронкам могу передать через куратора.\n"
        "Уточните, есть ли уже CRM?"
    )
    out = finalize_response_text(good, project)
    assert "http" not in out.lower()
    hard = [
        i
        for i in curator_local_issues(project, out)
        if not i.startswith("curator:soft_")
    ]
    assert "curator:has_url" not in hard
    assert "curator:missing_stack" not in hard
    assert "curator:missing_implementation" not in hard
    assert "curator:missing_stage_pricing" not in hard
    assert "stage_deliverable_missing" not in hard
    assert "timeline_conflict" not in hard
    assert not any(i.startswith("curator:arch_slot:") for i in hard)
    assert near_duplicate_issues(out) == []
    assert not soft_banned_issues(out, curator=True)


def test_stage_deliverable_missing_without_volume() -> None:
    bad = "Добрый день! Сделаю пилот за 500 ₽, срок: 2 дн."
    assert "stage_deliverable_missing" in stage_deliverable_issues(bad)


def test_stage_deliverable_ok_with_volume() -> None:
    good = (
        "Добрый день! Пилот: 200 контактов за 500 ₽, "
        "полный объём после проверки. Срок: 2 дн."
    )
    assert stage_deliverable_issues(good) == []


def test_timeline_conflict_distinct_days() -> None:
    bad = "Срок: 5 дней. Сделаю за 2 дня."
    assert "timeline_conflict" in timeline_conflict_issues(bad)


def test_timeline_conflict_srok_n_not_staged() -> None:
    """«Срок N» must not count as stage marker «к N»."""
    bad = "Срок 3 дня. Потом ещё 7 дней на доработку"
    assert timeline_conflict_issues(bad)


def test_timeline_staged_days_ok() -> None:
    good = "Этап 1: 2 дня. К 5 дню - демо после приёмки."
    assert timeline_conflict_issues(good) == []
    staged = "через 2 дня — MVP; к 5-му дню — полный"
    assert timeline_conflict_issues(staged) == []


def test_curator_draft_prompt_has_deliverable_and_bans_ai_tells() -> None:
    assert "объём или артефакт" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "Один срок на весь MVP" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "«—»" in CURATOR_DRAFT_SYSTEM_PROMPT or "длинное тире" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "«•»" in CURATOR_DRAFT_SYSTEM_PROMPT


def test_curator_draft_prompt_short_solution_and_opening_seeds() -> None:
    assert "2–4 коротких предложения" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "4–6 конкретных шагов" not in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "ОДНА короткая фраза" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "Интересная задача" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "Проект мне близок" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "двух вариантах" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "recent_openings" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "1200" in CURATOR_DRAFT_SYSTEM_PROMPT


def test_platform_policy_curator_max_chars_1200() -> None:
    assert _platform_policy("curator")["max_chars"] == 1200


def test_curator_draft_payload_has_recent_openings() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    recent = {
        "count": 2,
        "recent_openings": ["Интересная задача про бота", "Сделаю воронку"],
        "recent_closings": ["Уточните CRM?"],
    }
    payload = pipe._build_draft_payload(
        _curator_confectionery(),
        "ctx",
        recent_responses=recent,
        price_hint=75_000,
        days_hint=9,
    )
    assert payload["platform"] == "curator"
    assert payload["platform_policy"]["max_chars"] == 1200
    assert payload["recent_openings"] == recent["recent_openings"]
    assert payload["recent_responses"] == recent


def test_curator_local_issues_soft_banned_and_too_long() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    project = _curator_confectionery()
    cliche = (
        "Добрый день!\n"
        "Задача понятна. Я специализируюсь на ботах. "
        "Стек Python. Срок: 5 дн. Стоимость 70 000 ₽."
    )
    issues = pipe._local_issues(cliche, project)
    assert any(i.startswith("phrase:") for i in issues)

    bloated = (
        "Добрый день!\n\n"
        + ("Сделаю AI-ассистента для кондитерской на Python с воронкой. " * 40)
        + "\n\nЭтап 1: 70 000 ₽, срок: 9 дн."
    )
    assert len(bloated) > 1200
    assert "too_long" in pipe._local_issues(bloated, project)


def test_near_duplicate_subscriptions_three_times() -> None:
    text = (
        "Добрый день!\n"
        "Бот будет проверять подписки пользователей перед доступом.\n"
        "Также настрою отдельную проверку подписок в админке.\n"
        "Плюс добавлю модуль подписок для повторного контроля доступа.\n"
        "Срок: 5 дн. Стоимость от 20 000 ₽."
    )
    assert "near_duplicate_paragraphs" in near_duplicate_issues(text)


def test_curator_prompts_mention_tautology_and_buyer_questions() -> None:
    for prompt in (
        CURATOR_DRAFT_SYSTEM_PROMPT,
        CURATOR_LOGIC_CRITIC_PROMPT,
        CURATOR_EXPERT_REVIEWER_PROMPT,
    ):
        assert "buyer_questions" in prompt
    assert "ОДИН раз" in CURATOR_DRAFT_SYSTEM_PROMPT
    assert "tautology" in CURATOR_LOGIC_CRITIC_PROMPT.lower()
    assert "перефраз ок" not in CURATOR_LOGIC_CRITIC_PROMPT.lower()
    assert "явным ответом" in CURATOR_LOGIC_CRITIC_PROMPT
    assert "tautology" in CURATOR_EXPERT_REVIEWER_PROMPT.lower()
    assert "одной строки MVP" in CURATOR_EXPERT_REVIEWER_PROMPT
    compact = (
        "Добрый день!\n"
        "Сделаю MVP, в который входит воронка, вебинар и handoff менеджеру. "
        "Аналогичное уже делал, кейсы передам через куратора.\n"
        "Этап 1: 70 000 ₽, срок: 9 дн."
    )
    assert tautology_issues(compact) == []


def test_soft_banned_curator_allows_dobry_den() -> None:
    ok = (
        "Добрый день!\n"
        "Сделаю бота под заявки. Срок: 5 дн. Стоимость от 20 000 ₽."
    )
    assert soft_banned_issues(ok, curator=True) == []
    assert "opener:missing_hello" in soft_banned_issues(ok, curator=False)
