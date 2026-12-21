from __future__ import annotations

from src.adapters.kwork_pricing import pick_listed_offer_price
from src.adapters.negotiable_pricing import (
    NegotiableMvpParams,
    classify_mvp_task,
    compute_negotiable_mvp_ask,
    is_example_listed_budget,
    is_negotiable_budget,
    mvp_band,
    mvp_days_hint,
    mvp_labor_hours,
)
from src.models import ProjectFull
from src.pipeline.orchestrator import PipelineOrchestrator


def _project(
    *,
    title: str,
    description: str,
    desired: str | None = None,
    max_budget: str | None = None,
) -> ProjectFull:
    return ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="neg-1",
        url="https://kwork.ru/projects/neg-1",
        title=title,
        full_description=description,
        desired_budget=desired,
        max_budget=max_budget,
    )


def test_confectionery_ai_funnel_ask_clamped_not_fair() -> None:
    project = _project(
        title="AI-ассистент продаж для кондитерской",
        description=(
            "Нужен ассистент в мессенджере: квалификация лидов, "
            "вебинар, воронка продаж, ответы клиентам."
        ),
        desired=None,
        max_budget=None,
    )
    assert is_negotiable_budget(project)
    assert classify_mvp_task(project) == "ai_funnel"
    assert mvp_band(project) == (60_000, 90_000)
    ask = pick_listed_offer_price(project, fair=360_000, negotiable_mvp=True)
    assert 60_000 <= ask <= 90_000
    assert ask != 360_000


def test_crm_tbd_ask_in_band() -> None:
    project = _project(
        title="Интеграция CRM и API",
        description="Связать CRM с вебхуком и Google Sheets, директ.",
        desired="по договорённости",
        max_budget=None,
    )
    assert is_negotiable_budget(project)
    assert classify_mvp_task(project) == "crm_api"
    ask = pick_listed_offer_price(project, fair=200_000, negotiable_mvp=True)
    assert 50_000 <= ask <= 80_000
    assert ask != 200_000


def test_listed_desired_keeps_corridor() -> None:
    project = _project(
        title="Бот для вебинара и воронки",
        description="Квалификация лидов, воронка.",
        desired="50 000 ₽",
        max_budget="до 150 000 ₽",
    )
    assert not is_negotiable_budget(project)
    listed = pick_listed_offer_price(project, fair=200_000, negotiable_mvp=True)
    # Corridor near желаемый (mix toward ceiling), not AI MVP band force.
    assert 50_000 <= listed <= 80_000
    assert listed != 200_000
    assert listed != 360_000


def test_example_listed_budget_is_negotiable_and_mvp_ask() -> None:
    """Example flag stays for logging; form fill uses digit corridor, not labor MVP."""
    project = _project(
        title="AI-бот под ключ",
        description=(
            "Сложная воронка и квалификация.\n"
            "ПО ЦЕНЕ ЖДЕМ предложение ОТ ВАС. ЦЕНА указана ДЛЯ примера."
        ),
        desired="до 10 000 ₽",
        max_budget="до 30 000 ₽",
    )
    assert is_example_listed_budget(project)
    assert is_negotiable_budget(project)
    ask = pick_listed_offer_price(project, fair=200_000, negotiable_mvp=True)
    assert 10_000 <= ask <= 30_000
    assert ask != 200_000


def test_example_budget_detection_variants() -> None:
    a = _project(
        title="Заказ",
        description="Бюджет указан для примера, жду ваше предложение.",
        desired="5000 ₽",
    )
    b = _project(
        title="Заказ",
        description="По цене ждём предложение от вас.",
        desired="до 8 000 ₽",
        max_budget="20 000 ₽",
    )
    c = _project(
        title="Заказ",
        description="Ждем предложение по цене.",
        desired="12 000 ₽",
    )
    assert is_example_listed_budget(a)
    assert is_example_listed_budget(b)
    assert is_example_listed_budget(c)
    assert is_negotiable_budget(a)
    plain = _project(
        title="Заказ",
        description="Нужен бот.",
        desired="до 10 000 ₽",
        max_budget="до 30 000 ₽",
    )
    assert not is_example_listed_budget(plain)
    assert not is_negotiable_budget(plain)


def test_negotiable_mvp_off_restores_fair() -> None:
    project = _project(
        title="AI воронка вебинар квалификация",
        description="воронка продаж",
        desired=None,
        max_budget=None,
    )
    params = NegotiableMvpParams(enabled=False)
    listed = pick_listed_offer_price(
        project,
        fair=360_000,
        negotiable_mvp=False,
        negotiable_params=params,
    )
    assert listed == 360_000


def test_hungry_lower_than_normal_within_band() -> None:
    project = _project(
        title="AI sales funnel webinar",
        description="воронка, квалификация, вебинар",
    )
    hours = mvp_labor_hours(project)
    assert hours == 25.0
    hungry = compute_negotiable_mvp_ask(
        project,
        fair=360_000,
        params=NegotiableMvpParams(
            enabled=True, pricing_mode="hungry", hungry_factor=0.65, hourly_rate_rub=3000
        ),
    )
    normal = compute_negotiable_mvp_ask(
        project,
        fair=360_000,
        params=NegotiableMvpParams(
            enabled=True, pricing_mode="normal", hungry_factor=0.65, hourly_rate_rub=3000
        ),
    )
    lo, hi = mvp_band(project)
    assert lo <= hungry <= hi
    assert lo <= normal <= hi
    assert hungry < normal


def test_mvp_days_hint_by_type() -> None:
    ai = _project(title="вебинар воронка", description="квалификация")
    crm = _project(title="CRM webhook", description="google sheets")
    other = _project(title="Парсер", description="собрать каталог")
    assert mvp_days_hint(ai) == 9
    assert mvp_days_hint(crm) == 8
    assert mvp_days_hint(other) == 10


def test_resolve_listed_fill_tbd_not_fair() -> None:
    project = _project(
        title="AI ассистент продаж воронка вебинар",
        description="квалификация лидов в мессенджере",
    )
    orch = object.__new__(PipelineOrchestrator)
    orch.settings = type(
        "S",
        (),
        {
            "negotiable_mvp_pricing": True,
            "offer_pricing_mode": "hungry",
            "offer_hungry_factor": 0.65,
            "offer_mvp_hourly_rate_rub": 3000,
        },
    )()
    fill, gap, fair = orch._resolve_listed_fill(
        project,
        fair_price=360_000,
        offer_price=288_000,
        response_text="",
    )
    assert 60_000 <= fill <= 90_000
    assert fill != 360_000
    assert fill != 288_000
    assert fair == 360_000
    assert gap is None
