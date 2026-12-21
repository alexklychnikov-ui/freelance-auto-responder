"""Labor-based MVP ask when project budget is TBD / negotiable."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from src.adapters.kwork_pricing import project_has_listed_budget
from src.models import ProjectFull

TaskKind = Literal["ai_funnel", "crm_api", "default"]

_NEGOTIABLE_RE = re.compile(
    r"договор[её]нност|обсуждается|по\s+согласован",
    flags=re.IGNORECASE,
)

# Listed card digits are indicative only — wait for freelancer proposal.
_EXAMPLE_BUDGET_RE = re.compile(
    r"(?:"
    r"(?:цен[аыуе]|бюджет\w*)[^\n.]{0,48}для\s+пример|"
    r"указан[аоыуе]?\s+для\s+пример|"
    r"для\s+пример[аы]|"
    r"по\s+цене\s+жд[её]м\s+предложен|"
    r"жд[её]м\s+предложен\w*[^\n.]{0,48}(?:по\s+цене|от\s+вас)"
    r")",
    flags=re.IGNORECASE,
)

_AI_FUNNEL_RE = re.compile(
    r"воронк|ассистент\s+продаж|квалификац|вебинар|webinar|"
    r"lead\s*qualif|ai\s*sales|продаж\w*\s+воронк",
    flags=re.IGNORECASE,
)

_CRM_API_RE = re.compile(
    r"\bcrm\b|api\s*integr|интеграц\w*\s+api|вебхук|webhook|"
    r"google\s*sheets|гугл\s*таблиц|директ|\bapi\b",
    flags=re.IGNORECASE,
)

_BANDS: dict[TaskKind, tuple[int, int]] = {
    "ai_funnel": (60_000, 90_000),
    "crm_api": (50_000, 80_000),
    "default": (50_000, 100_000),
}

_HOURS: dict[TaskKind, float] = {
    "ai_funnel": 25.0,
    "crm_api": 20.0,
    "default": 22.0,
}

_DAYS: dict[TaskKind, int] = {
    "ai_funnel": 9,
    "crm_api": 8,
    "default": 10,
}


@dataclass(frozen=True)
class NegotiableMvpParams:
    enabled: bool = True
    pricing_mode: str = "hungry"
    hungry_factor: float = 0.65
    hourly_rate_rub: int = 3000


def _project_text(project: ProjectFull) -> str:
    parts = [
        project.title or "",
        project.full_description or "",
        project.desired_budget or "",
        project.max_budget or "",
    ]
    return "\n".join(parts)


def is_example_listed_budget(project: ProjectFull) -> bool:
    """True when TZ says card price/budget is an example and waits for our ask."""
    return bool(_EXAMPLE_BUDGET_RE.search(_project_text(project)))


def is_negotiable_budget(project: ProjectFull) -> bool:
    """TBD / negotiable: no parseable listed budget digits, or marker text in budgets.

    Example/indicative listed digits still count as negotiable (override listed short-circuit).
    """
    if is_example_listed_budget(project):
        return True
    if project_has_listed_budget(project):
        return False
    budget_blob = f"{project.desired_budget or ''}\n{project.max_budget or ''}"
    if _NEGOTIABLE_RE.search(budget_blob):
        return True
    # Empty / unknown / non-numeric budgets → treat as negotiable TBD.
    return True


def classify_mvp_task(project: ProjectFull) -> TaskKind:
    text = _project_text(project)
    if _AI_FUNNEL_RE.search(text):
        return "ai_funnel"
    if _CRM_API_RE.search(text):
        return "crm_api"
    return "default"


def mvp_band(project: ProjectFull) -> tuple[int, int]:
    return _BANDS[classify_mvp_task(project)]


def mvp_labor_hours(project: ProjectFull) -> float:
    return float(_HOURS[classify_mvp_task(project)])


def mvp_days_hint(project: ProjectFull) -> int:
    return int(_DAYS[classify_mvp_task(project)])


def negotiable_params_from_settings(settings: object | None = None) -> NegotiableMvpParams:
    if settings is None:
        try:
            from src.config import get_settings

            settings = get_settings()
        except Exception:
            return NegotiableMvpParams()
    mode = str(getattr(settings, "offer_pricing_mode", "hungry") or "hungry").strip().lower()
    if mode not in ("hungry", "normal"):
        mode = "hungry"
    return NegotiableMvpParams(
        enabled=bool(getattr(settings, "negotiable_mvp_pricing", True)),
        pricing_mode=mode,
        hungry_factor=float(getattr(settings, "offer_hungry_factor", 0.65) or 0.65),
        hourly_rate_rub=int(
            getattr(settings, "offer_mvp_hourly_rate_rub", 3000) or 3000
        ),
    )


def _round_rub(value: float) -> int:
    return int(round(float(value) / 100.0) * 100)


def compute_negotiable_mvp_ask(
    project: ProjectFull,
    *,
    fair: int = 0,
    params: NegotiableMvpParams | None = None,
) -> int:
    """Labor ask × hungry/normal factor, clamped to task MVP band.

    ``fair`` is ignored for the ask (callers keep it as ceiling_hint separately).
    Ask never falls through to full-market fair.
    """
    _ = int(fair or 0)
    cfg = params or negotiable_params_from_settings()
    lo, hi = mvp_band(project)
    hours = mvp_labor_hours(project)
    rate = max(1, int(cfg.hourly_rate_rub))
    raw = hours * rate
    if cfg.pricing_mode == "hungry":
        factor = float(cfg.hungry_factor)
        if factor <= 0:
            factor = 0.65
        raw *= factor
    ask = _round_rub(raw)
    return max(lo, min(hi, ask))
