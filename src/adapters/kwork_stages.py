from __future__ import annotations

import re

from src.adapters.kwork_pricing import round_rub_100
from src.analyzer.project_brief import build_project_brief
from src.models import ProjectFull

MIN_STAGE_RUB = 500


def _split_amounts(total: int, names: list[str], shares: list[float]) -> list[tuple[str, int]]:
    if len(names) < 2:
        raise ValueError("need at least 2 stages")
    if len(names) != len(shares):
        raise ValueError("names/shares length mismatch")
    total = max(sum(MIN_STAGE_RUB for _ in names), int(total))
    amounts: list[int] = []
    for share in shares[:-1]:
        amounts.append(max(MIN_STAGE_RUB, round_rub_100(int(total * share))))
    last = total - sum(amounts)
    if last < MIN_STAGE_RUB:
        # Steal from earlier stages (keep 100-step) so last meets floor.
        need = MIN_STAGE_RUB - last
        for i in range(len(amounts) - 1, -1, -1):
            can = max(0, amounts[i] - MIN_STAGE_RUB)
            take = min(can, need)
            take = (take // 100) * 100
            if take <= 0 and can >= need:
                take = need  # total may not be multiple of 100
            if take <= 0:
                continue
            amounts[i] -= take
            last += take
            need = MIN_STAGE_RUB - last
            if need <= 0:
                break
        last = total - sum(amounts)
    amounts.append(last)
    return [(name[:70], amount) for name, amount in zip(names, amounts)]


def _needs_three_stages(brief: str) -> bool:
    low = brief.lower()
    if re.search(r"проект\s*№?\s*2", low):
        return True
    if re.search(r"\b2\s+telegram", low):
        return True
    if "два" in low and "бот" in low:
        return True
    if low.count("бот") >= 2:
        return True
    if re.search(r"этап\s*[123]", low) and len(brief) > 200:
        return True
    return False


def _short_project_label(project: ProjectFull | None) -> str:
    if project is None:
        return "проект"
    title = re.sub(r"\s+", " ", (project.title or "").strip())
    if not title:
        return "проект"
    if len(title) > 48:
        return title[:45].rstrip() + "…"
    return title


def _two_stage_names(project: ProjectFull | None) -> list[str]:
    label = _short_project_label(project)
    return [
        f"Разработка: {label}",
        "Тесты, правки и передача",
    ]


def plan_offer_stages(total: int, project: ProjectFull | None = None) -> list[tuple[str, int]]:
    """Разбить сумму отклика на этапы оплаты (минимум 2)."""
    brief = build_project_brief(project) if project else ""
    title = (project.title or "") if project else ""
    combined = f"{title}\n{brief}".strip()
    total_rub = max(MIN_STAGE_RUB * 2, int(total or 0))

    if _needs_three_stages(combined):
        low = combined.lower()
        if "контакт" in low and ("поддерж" in low or "клиент" in low):
            names = [
                "Аудит наработок и согласование плана",
                "MVP: бот учёта контактов",
                "MVP: бот поддержки и передача",
            ]
        else:
            names = [
                "Аудит наработок и согласование плана",
                "Реализация основной части по ТЗ",
                "Финальная доработка, тесты и передача",
            ]
        return _split_amounts(total_rub, names, [0.2, 0.45, 0.35])

    return _split_amounts(
        total_rub,
        _two_stage_names(project),
        [0.55, 0.45],
    )
