"""Design marketplace (Kwork fc=286) detect + scoring helpers."""
from __future__ import annotations

import re
from typing import Any

from src.models import ProjectFull

DESIGN_MP_ACCEPT_HINTS: tuple[str, ...] = (
    "карточка wb",
    "карточки wb",
    "wildberries",
    "инфографик",
    "карточка ozon",
    "карточки ozon",
    "карточки маркетплейс",
    "карточка маркетплейс",
    "инфографика маркетплейс",
    "lifestyle",
    "лайфстайл",
    "аватар",
    "нейрофото",
    "нейро фото",
    "нейролюди",
    "превью youtube",
    "превью ютуб",
    "шапка канала",
    "ai-изображен",
    # bare «маркетплейс»/«ozon»/«youtube»/«нейросеть» — too broad (dev briefs)
)

# Legacy substring list (docs / debug). Hard reject uses intent regexes below.
DESIGN_MP_REJECT_HINTS: tuple[str, ...] = (
    "логотип",
    "фирстиль",
    "брендбук",
    "айдентик",
    "только figma",
    "в figma",
    "figma-файл",
    "figma файл",
    "редактируемый шаблон",
    "редактируемые шаблон",
    "psd-шаблон",
    "psd шаблон",
    "ui/ux",
    "ui ux",
    "ui-ux",
    "интерфейс приложения",
    "дизайн приложения",
    "мобильное приложение",
    "веб-приложение",
)

# Logo / brand as the main ask (not «без логотипа»).
_RE_LOGO_ASK = re.compile(
    r"(?:"
    r"(?:нужен|нужна|нужны|сделать|создать|разработать|заказать|требуется|ищу)"
    r"\s+лого(?:тип)?|"
    r"фирменн\w*\s+стиль|"
    r"фирстиль|"
    r"брендбук|"
    r"айдентик"
    r")",
    re.IGNORECASE,
)
_RE_LOGO_NEG = re.compile(
    r"(?:без\s+логотип|логотип\w*\s+не\s+нуж|не\s+нуж\w*\s+логотип)",
    re.IGNORECASE,
)

# Figma/PSD as deliverable — not «исходники в figma не нужны».
_RE_FIGMA_ASK = re.compile(
    r"(?:"
    r"только\s+(?:в\s+)?figma|"
    r"редактируем\w*.{0,48}?figma|"
    r"исходник(?:и)?\s+в\s+figma|"
    r"figma[- ]файл|"
    r"сдать\s+(?:только\s+)?в\s+figma|"
    r"макет(?:ы)?\s+в\s+figma"
    r")",
    re.IGNORECASE,
)
_RE_FIGMA_NEG = re.compile(
    r"(?:(?:в\s+)?figma\s+не\s+нуж|исходник(?:и)?\s+в\s+figma\s+не\s+нуж)",
    re.IGNORECASE,
)

# UI-only / editable template briefs.
_RE_UI_TEMPLATE_ASK = re.compile(
    r"(?:"
    r"ui\s*/\s*ux|ui\s+ux|ui-ux|"
    r"интерфейс\s+приложения|"
    r"дизайн\s+приложения|"
    r"мобильное\s+приложение|"
    r"веб-приложение|"
    r"редактируем(?:ый|ые|ого|ая)?\s+шаблон|"
    r"psd[- ]шаблон"
    r")",
    re.IGNORECASE,
)

DESIGN_SCORING_SYSTEM_PROMPT = """\
Ты — ассистент фрилансера по AI-растровому дизайну для маркетплейсов и соцсетей \
(CreateImage / Kwork «Дизайн для маркетплейсов»).

Оцени FIT заказа под AI-растр и визуальный креатив. НЕ оценивай как Python/бот-разработку.

ПОДХОДИТ (score >= 7, fit=true при ясном ТЗ):
- карточки WB / Ozon / Avito, инфографика маркетплейса или объявлений
- продающие картинки / креативы ИЗ ФОТО клиента (услуги, товар, объекты) — \
это ядро CreateImage; заказчику НЕ обязательно писать «AI»/«нейросеть»
- lifestyle товара, нейрофото людей/товара, AI-аватары / портреты
- превью YouTube / шапка+превью (растр, не монтаж видео)
- соцкреатив / баннеры под CTR, если это генерация/сборка изображений

Неясный объём (сколько кадров/слайдов) — риск в risks, но при ясной нише \
и фото/референсах всё равно score >= 7, fit=true.

НЕ ПОДХОДИТ (score <= 3, fit=false, recommendation=пропустить):
- логотип / фирстиль / брендбук / айдентика
- только Figma/PSD как редактируемый шаблон без AI-растра
- UI/UX приложения, интерфейсы, веб-дизайн лендинга как чистый макет
- полиграфия без AI-растра
- чистый видеомонтаж без растровых кадров

scoring_context содержит кейсы CreateImage — опирайся на них для matched_skills и reason.

Правила полей:
- reason: 1–2 предложения про ЭТОТ заказ
- matched_skills: навыки из ТЗ, подтверждённые кейсами (WB/Ozon/lifestyle/нейрофото/аватары/превью)
- risks: 2–4 риска по объёму, референсам, правкам, формату сдачи
- suggested_project_type: Дизайн МП | AI-изображения | Другое

Верни СТРОГО JSON:
{
  "score": 0,
  "fit": false,
  "reason": "",
  "matched_skills": [],
  "risks": [],
  "suggested_project_type": "",
  "competition_level": "medium",
  "recommendation": "пропустить"
}
"""

DESIGN_DRAFT_EXTRA = (
    "Дизайн МП / AI-изображения: пиши языком портфолио и объёма работ "
    "(карточки WB/Ozon, lifestyle, нейрофото, аватары, превью). "
    "Не вставляй Python/бот/FastAPI стек. Предложи образец/мок по нише ТЗ. "
    "Явно обозначь объём за пилот (сколько слайдов/кадров/вариантов)."
)

_CREATEIMAGE_CASE_BLURBS: tuple[str, ...] = (
    "WB инфографика карточки — инфографика карточки товара для Wildberries",
    "Ozon карточка товара — карточка товара для Ozon с акцентом на CTR",
    "AI lifestyle товара — AI lifestyle-сцена товара для маркетплейса",
    "Нейрофото товара — нейрофотосессия товара для маркетплейса",
    "Нейрофотосессия людей — нейрофотосессия по фото клиента",
    "ИИ-аватары и портреты — деловой портрет / AI-аватар",
    "Превью YouTube / шапка+превью — растровые обложки в стиле соцкреатива",
    "Avito продающие картинки из фото — растровые креативы объявлений по фото клиента",
)

# Selling-from-photos / Avito raster briefs (favorites may land on kwork_dev_it).
_RE_SELLING_FROM_PHOTOS = re.compile(
    r"(?:"
    r"продающ\w*.{0,48}?картинк|"
    r"картинк\w*.{0,48}?из\s+(?:моих\s+)?фото|"
    r"из\s+(?:моих\s+)?фотограф"
    r")",
    re.IGNORECASE,
)
_RE_AVITO_RASTER = re.compile(
    r"(?:"
    r"авито.{0,64}?(?:картинк|фото|баннер|инфографик)|"
    r"(?:картинк|фото|баннер|инфографик).{0,64}?авито"
    r")",
    re.IGNORECASE,
)


def createimage_scoring_cases() -> list[str]:
    return list(_CREATEIMAGE_CASE_BLURBS)


def createimage_scoring_context() -> str:
    lines = "\n".join(f"- {b}" for b in _CREATEIMAGE_CASE_BLURBS)
    return (
        "## Кейсы CreateImage (AI-растр / маркетплейс / соцкреатив)\n"
        f"{lines}\n"
        "При совпадении ниши — score >= 7, fit=true, "
        "suggested_project_type=Дизайн МП или AI-изображения."
    )


def _as_source_key(project: Any, source_key: str | None) -> str:
    if source_key is not None:
        return str(source_key)
    if project is None:
        return ""
    if isinstance(project, str):
        return project
    return str(getattr(project, "source_key", "") or "")


def _as_url(project: Any, url: str | None) -> str:
    if url is not None:
        return str(url)
    if project is None or isinstance(project, str):
        return ""
    return str(getattr(project, "url", "") or "")


def is_design_mp_content(text: str) -> bool:
    """True if title+description looks like AI-raster / MP / social creative brief."""
    lower = (text or "").lower()
    if not lower.strip():
        return False
    if any(h in lower for h in DESIGN_MP_ACCEPT_HINTS):
        return True
    if _RE_SELLING_FROM_PHOTOS.search(lower):
        return True
    if _RE_AVITO_RASTER.search(lower):
        return True
    return False


def is_design_mp_project(
    project: ProjectFull | str | None = None,
    source_key: str | None = None,
    url: str | None = None,
) -> bool:
    """True only for design_mp source_key or listing URL with fc=286."""
    sk = _as_source_key(project, source_key).lower()
    if "design_mp" in sk:
        return True
    u = _as_url(project, url).lower()
    if "fc=286" in u or "fc%3d286" in u:
        return True
    return False


def design_mp_hard_reject(text: str) -> bool:
    """Cheap pre-GPT reject for logo / Figma-only / UI app briefs."""
    lower = (text or "").lower()
    if not lower.strip():
        return False

    if _RE_UI_TEMPLATE_ASK.search(lower):
        return True

    if _RE_LOGO_ASK.search(lower) and not _RE_LOGO_NEG.search(lower):
        return True

    if _RE_FIGMA_ASK.search(lower) and not _RE_FIGMA_NEG.search(lower):
        return True

    return False
