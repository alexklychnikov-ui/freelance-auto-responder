"""Zerocoder curator project detection + local quality gates."""
from __future__ import annotations

import re
from typing import Any

from src.models import ProjectFull

_CURATOR_TEXT_MARKERS: tuple[str, ...] = (
    "куратор",
    "zerocoder",
    "для отклика укажите",
    "запрещено",
    "личные контакты",
    "вставлять ссылки",
    "clck.ru/3mnd8x",
)

_COMMISSION_20_RE = re.compile(r"комисси\w*.{0,40}20|20\s*%.{0,40}комисси", re.I)

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_AT_HANDLE_RE = re.compile(r"(?<!\w)@[A-Za-z][\w_]{2,}\b")
_PHONE_RE = re.compile(
    r"(?:\+7|8)\s*[\-(]?\d{3}[\-)]?\s*\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_STACK_SIGNAL_RE = re.compile(
    r"стек|python|aiogram|fastapi|django|flask|sqlalchemy|postgres|"
    r"sqlite|llm|openai|gpt|crm|erp|telegram|aiogram|langchain|"
    r"веб[- ]?хук|webhook|api\b",
    re.I,
)
_IMPL_STEPS_RE = re.compile(
    r"(?:^|\n)\s*(?:\d+[.)]|[-]|сначала|затем|далее|после\s+этого)|"
    r"этап\s*\d|реализ|архитектур|подключ|настро|квалиф|воронк|"
    r"триггер|эскалац|передач",
    re.I,
)
_STAGE_PRICE_RE = re.compile(
    r"этап\s*1|mvp|стоим\w*|бюджет|от\s+\d[\d\s\u00a0]{2,}|"
    r"\d[\d\s\u00a0]{3,}\s*(?:₽|руб)|срок\s*[—\-:]?\s*\d",
    re.I,
)
_STAGE2_RE = re.compile(r"этап\s*2|после\s+при[её]мк|расширен", re.I)

_PILOT_STAGE_RE = re.compile(r"пилот|этап\s*1|\bmvp\b", re.I)
_STAGE_PRICE_SIGNAL_RE = re.compile(
    r"\d[\d\s\u00a0.\-–—]{0,12}\s*(?:тыс\.?\s*)?(?:₽|руб)|"
    r"за\s+\d[\d\s\u00a0]+\s*(?:₽|руб)",
    re.I,
)
_DELIVERABLE_VOLUME_RE = re.compile(
    r"контакт\w*|запис\w*|отч[её]т\w*|таблиц\w*|бот\w*|экран\w*|"
    r"csv|excel|шт\.?|штук|"
    r"\d+\s*(?:контакт|запис|страниц|экран|таблиц|строк|лид|шт)",
    re.I,
)

# TZ trigger → response keyword groups (any hit counts as covered).
_ARCH_SLOTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "primary_outreach",
        ("мессенджер", "telegram", "whatsapp", "whats app", "чат-бот", "чатбот", "первичн"),
        ("мессенджер", "telegram", "whatsapp", "первичн", "outreach", "канал", "чат"),
    ),
    (
        "delayed_trigger",
        ("вебинар", "отложен", "триггер", "через 1", "через 2", "1-2 дня", "1–2 дня"),
        ("вебинар", "отлож", "триггер", "через 1", "через 2", "1-2", "1–2", "отложк"),
    ),
    (
        "qualify_score",
        ("квалиф", "скор", "интерес", "лид", "балл", "оценк", "воронк"),
        ("квалиф", "скор", "интерес", "лид", "балл", "оценк", "score", "воронк"),
    ),
    (
        "handoff_manager",
        ("менеджер", "handoff", "передач", "менеджеру"),
        ("менеджер", "handoff", "передач", "менеджеру"),
    ),
    (
        "reactivation",
        ("реактив", "повторн", "следующ", "приглаш", "мероприят", "invite"),
        ("реактив", "повтор", "следующ", "приглаш", "мероприят", "invite", "реанимац"),
    ),
    (
        "escalation_human",
        ("эскалац", "оператор", "живому", "человеку", "human"),
        ("эскалац", "оператор", "человек", "живому", "human"),
    ),
)

_AMOUNT_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0]\d{3})+|\d{5,7})(?!\d)\s*(?:₽|руб)?",
    re.I,
)

_FAIR_DUMP_THRESHOLD = 250_000


def _settings_flag(settings: object | None, name: str, default: bool = True) -> bool:
    if settings is None:
        return default
    return bool(getattr(settings, name, default))


def _project_blob(project: ProjectFull) -> str:
    parts = [
        project.title or "",
        project.full_description or "",
        project.source_key or "",
        project.platform or "",
    ]
    return "\n".join(parts)


def _source_looks_curator(source_key: str) -> bool:
    key = (source_key or "").strip().lower()
    if not key:
        return False
    if key == "tz_curator":
        return True
    return "curator" in key


def _text_has_curator_markers(text: str) -> bool:
    low = (text or "").lower()
    if any(marker in low for marker in _CURATOR_TEXT_MARKERS):
        return True
    if _COMMISSION_20_RE.search(text or ""):
        return True
    return False


def is_curator_project(
    project: ProjectFull,
    settings: object | None = None,
) -> bool:
    """True when the brief is a Zerocoder curator job (or equivalent)."""
    if not _settings_flag(settings, "curator_profile_enabled", True):
        return False
    if not _settings_flag(settings, "curator_auto_detect", True):
        return False

    if _source_looks_curator(project.source_key):
        return True

    blob = _project_blob(project)
    if _text_has_curator_markers(blob):
        return True

    platform = (project.platform or "").strip().lower()
    if platform in {"telegram", "tg"} and _text_has_curator_markers(blob):
        return True

    return False


def required_architecture_slots(project: ProjectFull) -> list[str]:
    """Slots that must appear in the reply when TZ mentions them."""
    tz = f"{project.title or ''}\n{project.full_description or ''}".lower()
    required: list[str] = []
    for slot_id, tz_triggers, _resp in _ARCH_SLOTS:
        if any(trigger in tz for trigger in tz_triggers):
            required.append(slot_id)
    return required


def architecture_slot_issues(project: ProjectFull, draft: str) -> list[str]:
    """Fail when TZ asks for funnel pieces the reply never names."""
    body = (draft or "").lower()
    issues: list[str] = []
    for slot_id in required_architecture_slots(project):
        keywords: tuple[str, ...] = ()
        for cand_id, _tz, resp_kw in _ARCH_SLOTS:
            if cand_id == slot_id:
                keywords = resp_kw
                break
        if keywords and not any(kw in body for kw in keywords):
            issues.append(f"curator:arch_slot:{slot_id}")
    return issues


def curator_contact_or_url_issues(draft: str) -> list[str]:
    issues: list[str] = []
    body = draft or ""
    if _URL_RE.search(body):
        issues.append("curator:has_url")
    if _AT_HANDLE_RE.search(body):
        issues.append("curator:has_at_contact")
    if _PHONE_RE.search(body):
        issues.append("curator:has_phone")
    if _EMAIL_RE.search(body):
        issues.append("curator:has_email")
    if re.search(r"демо\s+в\s+чате\s+kwork|в\s+чате\s+kwork", body, re.I):
        issues.append("curator:kwork_demo_cta")
    if re.search(r"пришлю\s+(?:файл|pdf|документ)", body, re.I):
        issues.append("curator:file_offer")
    return issues


def curator_structure_issues(draft: str) -> list[str]:
    issues: list[str] = []
    body = draft or ""
    if not _STACK_SIGNAL_RE.search(body):
        issues.append("curator:missing_stack")
    if not _IMPL_STEPS_RE.search(body):
        issues.append("curator:missing_implementation")
    if not _STAGE_PRICE_RE.search(body):
        issues.append("curator:missing_stage_pricing")
    # Soft preference — do not hard-fail stage-2 alone; prompt asks for it.
    if not _STAGE2_RE.search(body):
        issues.append("curator:soft_missing_stage2")
    return issues


def stage_deliverable_issues(draft: str) -> list[str]:
    """Pilot/stage/MVP + price without concrete volume/artifact → local issue."""
    body = draft or ""
    if not _PILOT_STAGE_RE.search(body):
        return []
    if not _STAGE_PRICE_SIGNAL_RE.search(body):
        return []
    if _DELIVERABLE_VOLUME_RE.search(body):
        return []
    return ["stage_deliverable_missing"]


_DAY_COUNT_RE = re.compile(
    r"(?<!\d)(?P<n>\d{1,3})(?:-му|-го)?\s*дн\w*",
    re.I,
)
_DAY_STAGE_NEAR_RE = re.compile(
    r"этап|mvp|пилот|(?<!\w)после(?!\w)"
    r"|(?<![А-Яа-яЁёA-Za-z])к\s*\d+-?(?:му|го)?",
    re.I,
)
_DAY_NON_DELIVERY_RE = re.compile(
    r"триггер|вебинар|отлож|подписк",
    re.I,
)


def _day_context_window(body: str, match: re.Match[str]) -> str:
    # Tight prefix so a distant «пилот/MVP» does not mark unrelated deadlines.
    return body[max(0, match.start() - 18) : min(len(body), match.end() + 8)]


def extract_day_counts(text: str) -> list[int]:
    """All delivery-ish day counts (N дн / N дней), skipping trigger-delay noise."""
    body = text or ""
    out: list[int] = []
    for match in _DAY_COUNT_RE.finditer(body):
        window = _day_context_window(body, match)
        if _DAY_NON_DELIVERY_RE.search(window):
            continue
        out.append(int(match.group("n")))
    return out


def timeline_conflict_issues(draft: str) -> list[str]:
    """≥2 distinct day counts without stage markers nearby → conflict."""
    body = draft or ""
    by_n: dict[int, bool] = {}
    for match in _DAY_COUNT_RE.finditer(body):
        window = _day_context_window(body, match)
        if _DAY_NON_DELIVERY_RE.search(window):
            continue
        n = int(match.group("n"))
        staged = bool(_DAY_STAGE_NEAR_RE.search(window))
        by_n[n] = by_n.get(n, False) or staged
    unstaged = [n for n, staged in by_n.items() if not staged]
    if len(unstaged) >= 2:
        return ["timeline_conflict"]
    return []


def curator_local_issues(project: ProjectFull, draft: str) -> list[str]:
    """Deterministic curator gates (hard + soft prefixes)."""
    hard: list[str] = []
    hard += [i for i in curator_structure_issues(draft) if not i.startswith("curator:soft_")]
    hard += curator_contact_or_url_issues(draft)
    hard += architecture_slot_issues(project, draft)
    hard += stage_deliverable_issues(draft)
    hard += timeline_conflict_issues(draft)
    soft = [i for i in curator_structure_issues(draft) if i.startswith("curator:soft_")]
    # Soft issues do not fail logic by themselves — still expose for expert feedback.
    return hard + soft


def _amounts_in_text(text: str) -> list[int]:
    out: list[int] = []
    for match in _AMOUNT_RE.finditer(text or ""):
        digits = re.sub(r"[\s\u00a0]", "", match.group(1))
        if digits.isdigit():
            out.append(int(digits))
    return out


def curator_fair_dump_must_fix(
    project: ProjectFull,
    draft: str,
    *,
    price_hint: int | str | None = None,
    negotiable: bool = False,
) -> list[str]:
    """If negotiable ask looks like full-fair dump → force MVP stage pricing."""
    if not negotiable:
        return []
    amounts = _amounts_in_text(draft)
    if not amounts:
        return []
    hint_val: int | None = None
    if price_hint is not None:
        digits = re.sub(r"\D", "", str(price_hint))
        if digits:
            hint_val = int(digits)
    scary = [a for a in amounts if a >= _FAIR_DUMP_THRESHOLD]
    if not scary:
        return []
    # Single scary number (or all scary and far above MVP hint) → revise.
    non_scary = [a for a in amounts if a < _FAIR_DUMP_THRESHOLD]
    if non_scary and hint_val and any(abs(a - hint_val) <= max(5_000, hint_val // 5) for a in non_scary):
        return []
    if not non_scary or (hint_val and all(a >= _FAIR_DUMP_THRESHOLD for a in amounts)):
        return ["curator:fair_dump_use_mvp_stage_pricing"]
    if hint_val and hint_val < _FAIR_DUMP_THRESHOLD and max(amounts) >= _FAIR_DUMP_THRESHOLD:
        # Mentions huge fair without clear stage-1 MVP nearby.
        if not re.search(r"этап\s*1", draft or "", re.I):
            return ["curator:fair_dump_use_mvp_stage_pricing"]
    return []


def curator_draft_extra_payload(project: ProjectFull) -> dict[str, Any]:
    """Extra draft payload fields for architecture coverage + soft OpEx."""
    return {
        "architecture_slots_required": required_architecture_slots(project),
        "opex_guidance": (
            "Опционально одна короткая строка про ежемесячные расходы "
            "(VPS / API) как ориентир — не раздувать этап 1."
        ),
    }
