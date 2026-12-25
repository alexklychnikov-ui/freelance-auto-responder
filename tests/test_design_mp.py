"""Tests for design_mp vertical (Kwork fc=286)."""
from __future__ import annotations

from unittest.mock import MagicMock

from src.analyzer.design_mp_profile import (
    DESIGN_DRAFT_EXTRA,
    DESIGN_MP_ACCEPT_HINTS,
    createimage_scoring_cases,
    design_mp_hard_reject,
    is_design_mp_content,
    is_design_mp_project,
)
from src.analyzer.gpt_scorer import GptScorer
from src.analyzer.response_pipeline import ResponsePipeline
from src.analyzer.response_vertical import (
    VERTICAL_DESIGN_MP,
    resolve_response_vertical,
    vertical_hints_for,
)
from src.config import Settings
from src.models import ProjectFull


def _settings() -> Settings:
    return Settings(
        openai_api_key="sk-test",
        openai_model="gpt-4o-mini",
        default_offer_days=5,
    )


def _proj(
    *,
    source_key: str = "kwork_design_mp",
    url: str = "https://kwork.ru/projects/1",
    title: str = "Карточка WB",
    description: str = "Нужна инфографика карточки для Wildberries",
) -> ProjectFull:
    return ProjectFull(
        platform="kwork",
        source_key=source_key,
        project_id="dmp1",
        url=url,
        title=title,
        full_description=description,
        desired_budget="от 3000",
    )


def test_detect_by_source_key() -> None:
    assert is_design_mp_project(source_key="kwork_design_mp")
    assert is_design_mp_project(_proj(source_key="kwork_design_mp"))
    assert not is_design_mp_project(source_key="kwork_dev_it")


def test_detect_by_fc_286_url() -> None:
    assert is_design_mp_project(
        url="https://kwork.ru/projects?fc=286",
        source_key="other",
    )
    assert is_design_mp_project(
        _proj(
            source_key="kwork_manual",
            url="https://kwork.ru/projects?fc=286&page=2",
        )
    )
    assert not is_design_mp_project(
        source_key="kwork_dev_it",
        url="https://kwork.ru/projects?a=1",
    )


def test_hard_reject_logo_and_figma_template() -> None:
    assert design_mp_hard_reject("Нужен логотип и фирстиль для бренда")
    assert design_mp_hard_reject(
        "Сделать редактируемый шаблон карточки только в Figma"
    )
    assert design_mp_hard_reject("UI/UX дизайн мобильного приложения")
    assert design_mp_hard_reject("Нужен логотип и фирменный стиль в Figma")


def test_hard_reject_false_positives_negation() -> None:
    """Substring «логотип» / «в figma» must not skip valid AI-raster briefs."""
    assert not design_mp_hard_reject("нейрофото товара, без логотипа")
    assert not design_mp_hard_reject("карточка wb без логотипа")
    assert not design_mp_hard_reject(
        "Карточки WB PNG, исходники в figma не нужны"
    )
    assert not design_mp_hard_reject("инфографика WB, логотип не нужен")


def test_accept_keywords_wb_and_youtube() -> None:
    wb = "карточка wb инфографика wildberries"
    yt = "превью youtube для ролика"
    assert any(h in wb for h in DESIGN_MP_ACCEPT_HINTS)
    assert any(h in yt for h in DESIGN_MP_ACCEPT_HINTS)
    assert is_design_mp_content(wb)
    assert is_design_mp_content(yt)
    assert not design_mp_hard_reject(wb)
    assert not design_mp_hard_reject(yt)
    # bare «маркетплейс» in a dev brief must not trip content-detect
    assert not is_design_mp_content(
        "Разработка спортивного маркетплейса с помощью ИИ Lovable Cursor"
    )


def test_createimage_cases_static_blurbs() -> None:
    cases = createimage_scoring_cases()
    assert len(cases) >= 5
    joined = " ".join(cases).lower()
    assert "wb" in joined or "wildberries" in joined
    assert "ozon" in joined
    assert "http://" not in joined and "https://" not in joined
    assert "avito" in joined


def test_vertical_resolves_to_design_mp() -> None:
    project = _proj()
    assert resolve_response_vertical(project) == VERTICAL_DESIGN_MP
    assert (
        resolve_response_vertical(project, "Telegram-бот") == VERTICAL_DESIGN_MP
    )


def test_it_source_not_forced_to_design_mp() -> None:
    project = _proj(
        source_key="kwork_dev_it",
        url="https://kwork.ru/projects/99",
        title="Telegram-бот",
        description="Нужен бот на aiogram",
    )
    assert not is_design_mp_project(project)
    assert resolve_response_vertical(project) != VERTICAL_DESIGN_MP


def test_content_detect_selling_images_on_it_source() -> None:
    """Design-like brief on IT: content True, but project/vertical not design_mp."""
    project = _proj(
        source_key="kwork_dev_it",
        url="https://kwork.ru/projects/3278160/view",
        title="Сделать продающие картинки из фото",
        description=(
            "Нужны продающие картинки для Авито из моих фотографий "
            "отопительного оборудования"
        ),
    )
    blob = f"{project.title}\n{project.full_description}"
    assert is_design_mp_content(blob)
    assert not is_design_mp_project(project)
    assert resolve_response_vertical(project) != VERTICAL_DESIGN_MP
    assert not is_design_mp_project(
        source_key="kwork_dev_it",
        url="https://kwork.ru/projects/3278160/view",
    )


def test_content_detect_rejects_generic_site_design() -> None:
    assert not is_design_mp_content("Нужен дизайн сайта компании")
    assert not is_design_mp_content("Дизайн приложения под iOS")


def test_soft_skip_predicate_design_like_on_it() -> None:
    """Auto Kwork IT soft-skips design-like content; manual/force bypasses in orchestrator."""
    it_design = _proj(
        source_key="kwork_dev_it",
        url="https://kwork.ru/projects/3278160/view",
        title="Сделать продающие картинки из фото",
        description="Картинки для Авито из моих фотографий",
    )
    blob = f"{it_design.title}\n{it_design.full_description}"
    assert not is_design_mp_project(it_design)
    assert is_design_mp_content(blob)
    # auto-scan predicate: kwork + not design_mp + content (manual=False only)
    assert it_design.platform == "kwork"

    fl_dev = _proj(
        source_key="flru_orders",
        url="https://www.fl.ru/projects/5531935/",
        title="Разработка спортивного маркетплейса с помощью ИИ",
        description="Lovable, Cursor, Claude Code",
    )
    fl_dev = fl_dev.model_copy(update={"platform": "flru"})
    assert fl_dev.platform == "flru"
    assert not is_design_mp_content(
        f"{fl_dev.title}\n{fl_dev.full_description}"
    )

    design_src = _proj()
    assert is_design_mp_project(design_src)
    assert is_design_mp_content(
        f"{design_src.title}\n{design_src.full_description}"
    )


def test_hard_reject_skips_gpt_call() -> None:
    scorer = GptScorer(_settings(), http_client=MagicMock())
    project = _proj(
        title="Логотип",
        description="Нужен логотип и фирстиль компании",
    )
    result = scorer.score(project, "ctx")
    assert result.fit is False
    assert result.score <= 3
    assert result.recommendation == "пропустить"
    scorer._client.post.assert_not_called()


def test_design_mp_source_draft_has_extra_and_volume_language() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    project = _proj()
    assert resolve_response_vertical(project) == VERTICAL_DESIGN_MP
    payload = pipe._build_draft_payload(project, "ctx")
    assert payload["vertical"] == VERTICAL_DESIGN_MP
    assert "design_draft_extra" in payload
    assert payload["design_draft_extra"] == DESIGN_DRAFT_EXTRA
    hints = str(payload["vertical_hints"]).lower()
    assert "кадр" in hints or "слайд" in hints
    assert "без python" in hints
    vh = vertical_hints_for(VERTICAL_DESIGN_MP).lower()
    assert "слайд" in vh or "кадр" in vh
    assert "без python" in vh


def test_draft_payload_has_design_hints() -> None:
    pipe = ResponsePipeline(_settings(), http_client=MagicMock())
    payload = pipe._build_draft_payload(_proj(), "ctx")
    assert payload["vertical"] == VERTICAL_DESIGN_MP
    hints = payload["vertical_hints"].lower()
    assert "портфолио" in hints or "createimage" in hints or "wb" in hints
    assert "python" not in hints or "без python" in hints
    assert "design_draft_extra" in payload
