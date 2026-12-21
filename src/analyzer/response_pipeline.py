"""Multi-agent selling response pipeline: DraftWriter → LogicCritic → ExpertReviewer."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Generator
from typing import Any

import httpx

from src.adapters.kwork_pricing import budget_mismatch_issues, ensure_budget_mismatch_note
from src.adapters.negotiable_pricing import is_negotiable_budget
from src.analyzer.curator_profile import (
    curator_draft_extra_payload,
    curator_fair_dump_must_fix,
    curator_local_issues,
    is_curator_project,
    stage_deliverable_issues,
    timeline_conflict_issues,
)
from src.analyzer.curator_prompts import (
    CURATOR_DRAFT_SYSTEM_PROMPT,
    CURATOR_EXPERT_REVIEWER_PROMPT,
    CURATOR_LOGIC_CRITIC_PROMPT,
)
from src.analyzer.design_mp_profile import (
    DESIGN_DRAFT_EXTRA,
    is_design_mp_project,
)
from src.analyzer.gpt_scorer import _extract_json
from src.analyzer.openai_compat import post_chat
from src.analyzer.project_brief import (
    asks_for_reference_photos,
    build_project_brief,
    buyer_checklist_issues,
    checklist_rule_for_question,
    extract_buyer_checklist,
    extract_buyer_questions,
    extract_tz_facts,
    project_has_image_attachments,
)
from src.analyzer.response_text import (
    buyer_first_name as _buyer_first_name,
    finalize_response_text,
    kwork_compliance_issues,
    payment_mismatch_issues,
)
from src.analyzer.response_vertical import (
    VERTICAL_DESIGN_MP,
    resolve_response_vertical,
    vertical_hints_for,
)
from src.config import Settings
from src.evidence.discovery import reference_bot_usage_issues
from src.evidence.usage import (
    compact_site_probe,
    compact_verified_evidence,
    evidence_usage_issues,
    site_probe_disclosure_issues,
)
from src.models import ProjectFull

logger = logging.getLogger(__name__)

NotifyFn = Callable[[str], Awaitable[None]]
ProgressFn = Callable[[str], None]

MSG_DRAFT = "✍️ [1/3] Пишу продающий отклик…"
MSG_HUMANIZE = "✍️ Причёсываю формулировки…"
MSG_LOGIC = "🧠 [2/3] Проверяю логику и полноту…"
MSG_EXPERT = "🎓 [3/3] Экспертная рецензия…"
MSG_REVISE = "🔄 Доработка после рецензии (цикл {n}/{total})…"
MSG_DONE = "✅ Отклик готов (прошёл ExpertReview)"
MSG_LIMIT = "⚠️ Сдан лучший вариант (циклов: {cycles}). Осталось: {issues}"

LIMIT_ISSUES_SHOWN = 3
LIMIT_ISSUES_MAX_CHARS = 120

REVISE_SYSTEM_PROMPT = """\
Ты правишь готовый отклик по инструкциям фрилансера. \
Абзацы (приветствие / суть / детали / CTA) разделяй пустой строкой \
(реальные переносы, никогда не пиши символы \\n или \\r как текст). \
Красная строка = 4 пробела в начале абзаца. \
Не добавляй markdown. Верни ТОЛЬКО текст отклика. \
Если в user payload есть verified_evidence — вплети 1–2 проверенных факта/якоря в ответ; \
если есть site_probe (probe failed) — явно скажи, что сайт не открылся / антибот и \
динамика неизвестны, бюджет после пробы; не выдумывай «открыл»; \
не выдумывай API; не вставляй внешние http-ссылки в текст отклика; \
следуй инструкции фрилансера."""

MAX_REVISION_CYCLES = 2

_STEP_NOTIFY = "notify"
_STEP_CALL = "call"

_PLATFORM_POLICIES: dict[str, dict[str, Any]] = {
    "kwork": {
        "policy_id": "kwork",
        "max_chars": 2000,
        "required_rules": [
            "Приветствие: если buyer_name непустой — «{Name}, здравствуйте!»; иначе «Здравствуйте!»",
            "Kwork-only: без внешних контактов/ссылок/созвонов",
            "Учитывать kwork-compliance проверки",
            "Жёсткий лимит 2000 символов включая пробелы и переносы",
        ],
        "quality_rules": [
            "Ясно и по делу",
            "Срок и цена цифрами",
            "Без воды и выдуманных технологий",
            "Ответить на buyer_questions",
        ],
    },
    "curator": {
        "policy_id": "curator",
        "max_chars": 1200,
        "required_rules": [
            "Приветствие: если buyer_name непустой — «{Name}, здравствуйте!»; иначе «Добрый день!»",
            "Стек + короткое решение (2–4 предложения) + этап 1 цена/срок",
            "Zerocoder: без ссылок, @handles, телефонов, email, файлов",
            "Кейсы без URL — через куратора",
            "Мягкий лимит ~1200 символов включая пробелы и переносы",
        ],
        "quality_rules": [
            "Назвать заказ/title; ротировать opening (не копировать recent_openings)",
            "Решение в 2–4 коротких предложениях словами ТЗ (architecture slots)",
            "Этап 1 вилка/срок по price_hint/days_hint; этап 2 одной короткой фразой",
            "1 next-step вопрос; второй только если критично; CTA не пустой",
            "Без тройного повтора одного механизма / near-duplicate абзацев",
            "Без Kwork-DEFAULT («демо в чате Kwork», fair-as-ask)",
            "OpEx VPS/API — опционально одной строкой",
        ],
    },
    "default": {
        "policy_id": "default",
        "required_rules": [
            "Приветствие: если buyer_name непустой — «{Name}, здравствуйте!»; иначе «Здравствуйте!»",
            "Без platform-specific обязательств Kwork",
        ],
        "quality_rules": [
            "Ясно и по делу",
            "Срок и цена цифрами",
            "Без воды и выдуманных технологий",
            "Ответить на buyer_questions",
        ],
    },
    "yandex_uslugi": {
        "policy_id": "yandex_uslugi",
        "max_chars": 1000,
        "required_rules": [
            "Жёсткий лимит 1000 символов включая пробелы и переносы",
            "Не обрезать чеклист — укоротить воду",
        ],
        "quality_rules": [
            "Ясно и по делу",
            "Срок и цена цифрами",
            "Что входит и расходы после запуска — явно",
            "Без воды и выдуманных технологий",
            "Ответить на buyer_questions",
        ],
    },
}

_QUESTION_TOKEN_STOPWORDS = {
    "и",
    "в",
    "во",
    "на",
    "по",
    "с",
    "со",
    "к",
    "ко",
    "о",
    "об",
    "от",
    "до",
    "из",
    "за",
    "для",
    "ли",
    "а",
    "или",
    "что",
    "как",
    "какой",
    "какие",
    "какая",
    "каком",
    "какую",
    "когда",
    "будет",
    "будут",
    "нужно",
    "нужен",
    "нужна",
    "нужны",
    "where",
    "what",
    "how",
    "is",
    "are",
    "the",
    "a",
    "an",
}

# Extra stopwords for title salient tokens (task-match gate).
_TITLE_TOKEN_STOPWORDS = _QUESTION_TOKEN_STOPWORDS | {
    "создание",
    "создать",
    "сделать",
    "разработка",
    "разработать",
    "проект",
    "проекту",
    "система",
    "системы",
    "нужен",
    "нужна",
    "нужно",
    "нужны",
    "требуется",
    "нужна",
    "просто",
    "новый",
    "новая",
    "новое",
    "ваши",
    "вашей",
    "вашего",
    "заказ",
    "заказа",
    "помощь",
    "помогите",
    "ищу",
    "looking",
    "need",
    "wanted",
    "with",
    "from",
    "this",
    "that",
    "have",
}

# Domain / product markers already common in TZ (substring, lowercased).
_DOMAIN_MARKERS = (
    "telegram",
    "телеграм",
    "aiogram",
    "woocommerce",
    "wordpress",
    "excel",
    "csv",
    "crm",
    "erp",
    "wms",
    "парсинг",
    "парсер",
    "бот",
    "figma",
    "лендинг",
    "landing",
    "amocrm",
    "bitrix",
    "1с",
    "1c",
    "next.js",
    "nextjs",
    "портфолио",
    "интеграц",
    "парс",
    "магазин",
    "webhook",
    "fastapi",
    "postgresql",
    "docker",
    "openai",
    "chatgpt",
    "max бот",
    "бизнес-процесс",
    "бизнес процесс",
)

_ACTION_APPROACH_RE = re.compile(
    r"(?:"
    r"сделаю|настрою|реализую|разработаю|соберу|подключу|внедрю|"
    r"автоматизирую|интегрирую|напишу|построю|создам|запущу|"
    r"добавлю|выгружу|свяжу|парсю|соберу\s+данных|"
    r"этап\s*\d|через\s+\w+|сначала\s+\w+"
    r")",
    re.I | re.U,
)

_DYNAMICS_PHRASE_RE = re.compile(
    r"dynamics\s*ax|microsoft\s+dynamics|dynamicsax",
    re.I,
)

# Bare openers — «Здравствуйте!» required; other greetings banned.
_BANNED_OPENERS = (
    r"^добрый день",
    r"^доброго времени",
    r"^приветствую",
    r"^изучив ваш проект",
    r"^изучил ваш",
)

_BANNED_PHRASES = (
    "с удовольствием помогу",
    "имею большой опыт",
    "готов выполнить ваш проект",
    "готов выполнить",
    "буду рад сотрудничеству",
    "уважаемый заказчик",
    "обращайтесь",
    "понимаю, что вам",
    "понимаю что вам",
    "понимаю вашу задачу",
    "понимаю вашу потребность",
    "понимаю, что основная задача заключается",
    "ознакомился с тз",
    "ознакомился с заданием",
    "изучил заказ",
    "изучил тз",
    "заинтересовал проект",
    "заинтересовал ваш проект",
    "наткнулся",
    "работаю более",
    "предлагаю обсудить детали и приступить",
    "готов обсудить",
    "давайте обсудим",
    "задача понятна",
    "я занимаюсь",
    "я специализируюсь",
    "по договоренности",
    "по договорённости",
    "обсудим стоимость",
    "если интересно — пишите",
    "если интересно-пишите",
    "когда удобно созвониться",
)

_NAMED_HELLO_RE = re.compile(
    r"^[А-ЯЁA-Z][\w\-]*(?:\s+[А-ЯЁA-Z][\w\-]*)?,\s*здравствуйте\s*[!.]?",
    re.I | re.U,
)


def _normalize_platform(platform: str | None) -> str:
    value = (platform or "").strip().lower()
    return value if value in _PLATFORM_POLICIES else "default"


def _platform_policy(platform: str | None) -> dict[str, Any]:
    return _PLATFORM_POLICIES[_normalize_platform(platform)]


def _normalize_match_text(value: str) -> str:
    low = (value or "").lower()
    low = re.sub(r"[^\w\s]", " ", low, flags=re.U)
    return re.sub(r"\s+", " ", low, flags=re.U).strip()


def _question_keywords(question: str) -> set[str]:
    normalized = _normalize_match_text(question)
    tokens = {
        token
        for token in normalized.split()
        if len(token) >= 3 and token not in _QUESTION_TOKEN_STOPWORDS
    }
    return tokens


def _question_numbers(text: str) -> set[str]:
    return set(re.findall(r"\d+", text or ""))


def _is_question_covered(question: str, response_text: str) -> bool:
    q_norm = _normalize_match_text(question)
    r_norm = _normalize_match_text(response_text)
    if not q_norm:
        return True
    q_nums = _question_numbers(q_norm)
    if q_nums and not q_nums.issubset(_question_numbers(r_norm)):
        return False
    q_tokens = _question_keywords(q_norm)
    if not q_tokens:
        return q_norm in r_norm
    r_tokens = _question_keywords(r_norm)
    overlap = q_tokens & r_tokens
    required_overlap = 1 if len(q_tokens) <= 2 else 2
    return len(overlap) >= required_overlap


def _uncovered_buyer_questions(
    draft: str, questions: list[str]
) -> list[str]:
    missing: list[str] = []
    for idx, question in enumerate(questions, start=1):
        if not _is_question_covered(question, draft):
            missing.append(f"uncovered:{idx}")
    return missing

HUMAN_VOICE_DRAFT_RULES = """\
*** ГОЛОС (АНТИ-ИИ) ***
Пиши как живой исполнитель в чате, не как «идеально отполированный» бриф нейросети.
Меняй длину и строй фраз: короткая → длиннее → снова коротко. Не три однотипных \
«Сделаю… / Настрою… / Передам…» подряд. Не строй тройные параллели «A, B и C».
ЗАПРЕЩЕНО описывать один и тот же механизм/блок трижды разными словами \
(пример: подписки / триггер / квалификация — по сути один раз, без near-duplicate \
абзацев). Если уже сказал «как работает X» — не пересказывай X ещё два раза.
1–2 раза уместно «я» («я сделаю через…», «мне удобнее без плагина»), без биографии.
Термины из ТЗ ок; узкий жаргон (идемпотентность и т.п.) - либо просторечнее, \
либо полфразы пояснения, не штабелем «умных» слов.
Одна живая деталь по ЭТОМУ заказу (колонка Excel / поле WP / сценарий из ТЗ) - \
лучше общей «гладкой» пользы. Не выдумывай кейсы, метрики, «N лет», имена клиентов.
Без антитез «не просто X, а Y» и штампованных переходов.
ЗАПРЕЩЕНО в тексте отклика: длинное тире «—», маркеры «•»/«●». \
Срок пиши «Срок: N дн» или «Срок N дн»; шаги - «1)» или прозой, не буллеты.
ЗАПРЕЩЕНО-клише / ИИ-гладкость: кроме того, более того, в заключение, важно отметить, \
позволяет обеспечить, комплексный подход, оптимально идти, задел под, критичны \
явные ошибки, стабильный обмен данными (как пустой слоган), seamless, leverage, \
delve, robust, cutting-edge, «я бы хотел подчеркнуть».
"""

HUMANIZE_SYSTEM_PROMPT = f"""\
Ты правишь готовый отклик: сделай менее «нейросетевым», сохранив деловой смысл.

СОХРАНИ полностью: смысл, факты, цифры цены и сроки (дни), приветствие \
(«Здравствуйте!» / «Имя, здравствуйте!» / «Добрый день!»), слова из ТЗ, суть CTA, ответы на buyer_questions, \
заметки budget_mismatch, handles/@ботов. Не выкидывай блоки и не меняй факты.

{HUMAN_VOICE_DRAFT_RULES}

На этом проходе особенно:
- разбей ровную «гладкость»: разный ритм, одна фраза короче соседней;
- где текст безликий («Сделаю это через…») - допусти «я…», без воды;
- убери слоганы-пустышки и штабель терминов без пользы заказчику;
- замени «—» на «:»/дефис; убери ведущие «•»/«●»;
- не добавляй эмодзи, markdown-списки, URL, нарочные опечатки и разговоры про \
детекторы ИИ.

Верни ТОЛЬКО текст отклика.
"""

DRAFT_SYSTEM_PROMPT = f"""\
Ты — DraftWriter: эксперт по продающим откликам на биржах фриланса. \
Пишешь от имени Александра Клычникова (Python / AI / Telegram / MVP) для Kwork.

Главная цель: за 10–15 секунд заказчик думает \
«Этот человек уже понял задачу и знает, как её решить.» \
Не продавай себя — продавай решение проблемы клиента.

Это не массовая рассылка: текст только под этот заказ.

*** ПЕРЕД НАПИСАНИЕМ ***
Проанализируй заказ и определи: что хочет получить; главную боль; \
что важнее всего (скорость / стоимость / качество / автоматизация / простота / \
надёжность / масштабируемость / удобство / интеграция / безопасность / \
экономия времени / другое). Эта мысль — основа первого предложения.

*** АЛГОРИТМ (СТРОГО) ***

0. Ценность заказчика (см. выше) → база первой фразы. \
Обращение: если buyer_name в payload непустой — начни с «{{buyer_name}}, здравствуйте!» \
(имя как в payload, отчество только если есть в данных). \
Если buyer_name пустой — «Здравствуйте!». Не выдумывай имена.

1. Первое содержательное предложение после «Здравствуйте!» — докажи, что \
прочитал ЭТОТ заказ: назови конкретную задачу/боль заказчика словами из ТЗ. \
Без длинного вступления. Не «важнее не просто». Чередуй способы (не один шаблон):
- через решение: «Настрою …, который …»
- через результат: «После запуска … сможет …»
- через выгоду: «Сокращу … за счёт …»
- через экспертную мысль: «Сначала зафиксирую …, потом подключу …»
НЕ через парафраз ТЗ («Понимаю, что вам…»). \
Глагол действия ротируй; НЕ дефолт «Соберу». Если recent_openings с «Соберу» — другой глагол. \
Если в ТЗ ERP / CRM / WMS / интеграц* / бизнес-процесс — можно одну короткую \
фоновую фразу про опыт корп./интеграционной разработки; ЗАПРЕЩЕНО: Dynamics AX, \
«N+ лет», био-список.

2. Решение — 2–4 конкретных якоря в 1–2 предложениях прозой: что сделаешь / как / \
стек если нужен / какой артефакт на выходе. Не markdown-список (Kwork банит списки). \
Не пересказывай ТЗ. Экспертная рекомендация — только если реально полезна, иначе пропусти.

3. Релевантный опыт — опционально: максимум 1–2 похожих кейса, коротко. \
Не дамп GitHub / полный список проектов.

4. Mini-proof — опционально одно короткое предложение про demo/кейс в чате площадки \
(без http(s) URL / GitHub). Вплетай в середину/конец абзаца опыта, НЕ отдельным \
абзацем и НЕ штампом в начале абзаца. \
ЗАПРЕЩЕНО дословно/почти дословно: \
«Могу показать похожий demo/кейс в чате Kwork.» / \
«Могу показать близкий demo/кейс в чате Kwork.» \
Ротируй формулировки, например: \
«близкий пример пришлю в чате»; «разберу похожий кейс в переписке»; \
«короткое demo по сопоставимому кейсу — в чате».

5. Срок + цена - всегда. Срок: «Срок: 5–7 дн» (days_hint / default_days); \
если days_hint задан - используй его (одно число или узкий диапазон ±1 день), \
не раздувай из‑за каталога. Один срок на весь MVP; два+ срока только с ярлыками \
этапов («этап 1: N дн», «после приёмки: N дн»). Цена: «от … ₽» или диапазон \
(price_hint / бюджет). ЗАПРЕЩЕНО: «по договорённости», «обсудим стоимость» без цифры. \
Цена = price_hint в коридоре заказа (желаемый), не fair и не максимум. \
Если пилот / этап 1 / MVP / «за N ₽» - явно объём или артефакт за эту сумму \
(N контактов, отчёт, таблица, бот, экраны) и когда оценивается полный объём.

6. CTA - конкретный следующий шаг (не пустое «обсудим»). ЗАПРЕЩЕНО дословно: \
«Предлагаю обсудить детали и приступить» (+ «…к работе»); \
«готов обсудить»; «давайте обсудим» без конкретного действия. Варианты (ротируй):
- «Если пришлёте текущее ТЗ/код - быстро проверю архитектуру и скажу, \
что выгоднее: доработка или с нуля.»
- «Напишите, с чего начать - зафиксируем объём и срок.»
- «Если подход ок - напишите, согласуем старт.»
- «Могу сначала набросать план работ под вашу базу/сценарии.»

7. Если buyer_questions не пуст - ответь на КАЖДЫЙ пункт явно.

8. budget_mismatch: цена = price_hint / коридор заказа. Одной короткой фразой - \
что входит в эту сумму: конкретный объём из ТЗ если есть (N контактов / страниц), \
иначе MVP / основной сценарий. Полный объём - только как опциональное расширение, \
не как цена отклика. Ориентир расширения: max_budget или мягкая дооценка рядом \
с бюджетом; если fair_price в разы выше коридора (×5–10) - НЕ пиши эту цифру \
клиенту, скажи что расширение обсудим отдельно после уточнения объёма. \
ЗАПРЕЩЕНО: «бюджет занижен», «обсудить сумму» как главный CTA, цена = только fair, \
пугающие ориентиры в 5–10× от бюджета заказа.

9. Референс Telegram-бот: если в ТЗ / project_brief есть @handle или t.me/… — \
ОБЯЗАТЕЛЬНО назови этот handle в тексте (можно без @) и вплети ≥2 конкретные \
фичи/поведения из ТЗ и/или verified_evidence (og description). \
ЗАПРЕЩЕНО: «похожий бот» / «аналог бота» без имени референса.

10. Фото-вложения: если в ТЗ уже есть прикреплённые изображения / блок \
«--- Вложение ---» / список IMG_* — ЗАПРЕЩЕНО просить референсы / примеры фото / \
«пришлите N фото». Опирайся на уже приложенные фото.

*** ЯЗЫК И ФОРМАТ ***
- 4–6 предложений / предпочтительно ~800–1200 знаков. Простой человеческий язык. \
Без воды, биографии, длинных вступлений.
- Абзацы: логические блоки (приветствие, суть, детали/этапы, CTA) разделяй \
пустой строкой (реальный перенос \\n\\n, НЕ символы \\n в тексте). \
Каждый абзац начинай с красной строки (4 пробела в начале). \
Не сваливай весь текст в одну простыню.
- Каждое предложение помогает получить заказ.
- Используй слова заказчика из ТЗ (Telegram, WordPress, MAX, ChatGPT, amoCRM и т.д.).
- Не придумывай технологии, которых нет в заказе.
- Не перечисляй стек без необходимости.
- Один next-step вопрос; второй только если критично.
- Не рассказывай о себе и не перечисляй опыт списком.
- Похожий кейс — максимум 1–2 короткие фразы; mini-proof в чате — без штампа \
«Могу показать … demo/кейс в чате Kwork» в начале абзаца.

{HUMAN_VOICE_DRAFT_RULES}
*** ЗАПРЕЩЕНО НАВСЕГДА ***
- ознакомился с ТЗ / изучил заказ / наткнулся / заинтересовал проект / задача понятна
- готов выполнить / работаю более N лет / буду рад сотрудничеству / имею большой опыт
- я занимаюсь… / я специализируюсь…
- «Понимаю, что вам…» / любая «Понимаю, что…» после hello
- голое «Добрый день» / «Приветствую» вместо «Здравствуйте!» (если buyer_name пустой)
- выдуманное имя в приветствии (только buyer_name из payload)
- отклик без приветствия в начале
- markdown-списки, URL / GitHub / портфолио-ссылки
- длинное тире «—» и маркеры «•»/«●» (срок: «Срок: N дн»)
- созвоны, мессенджеры, контакты вне Kwork
- «если интересно - пишите» / «когда удобно созвониться?»
- пустой CTA: «готов обсудить» / «давайте обсудим» без конкретного действия
- игнор buyer_questions; цена = только fair при budget_mismatch; «бюджет занижен»
- просить референсы/примеры фото, если в ТЗ уже есть вложения/IMG_*

*** АНТИ-ШАБЛОН ***
Смотри recent_responses / recent_openings / recent_closings. \
Не повторяй первые/последние фразы. Не открывай снова с «Соберу». \
Не заканчивай «Предлагаю обсудить детали и приступить.» / «Готов обсудить.» \
Не штампуй одно и то же «Сделаю…» / «Разработаю…» в каждом отклике. \
Не штампуй «Могу показать похожий/близкий demo/кейс в чате Kwork» \
как начало абзаца в каждом отклике — ротируй или вплетай иначе. \
ЗАПРЕЩЕНО как первое содержательное предложение после «Здравствуйте!»:
- «В так(ом|их) … важнее (не просто|…)»
- «Здесь ключевое — (не просто|…)»
- «Для такого проекта важно…»
- generic «важнее не просто» / «ключевое — не просто»
Живой текст, не шаблон нейросети.

*** VERIFIED EVIDENCE (если verified_evidence в payload) ***
Если есть verified_evidence:
- первое содержательное предложение — наблюдение/отличие ЭТОГО заказа по фактам; \
НЕ начинай с Реализую/Создам/Сделаю/Разработаю/Соберу
- в первых 3 предложениях: ≥1 fact (claim), ≥1 insight.implementation_consequence, \
≥2 разных anchors из verified_evidence
- не утверждай, что открыл/проверил/изучил источник со status≠verified
- не выдумывай API endpoints вне evidence
- CTA — из реального пробела (missing param), если виден в evidence/ТЗ
- без внешних http(s) URL в тексте
- если evidence/ТЗ про Telegram-референс (@bot / t.me): назови handle и фичи из \
og/claim, не обобщай до «похожий бот»
- для site recon/parsing с verified: коротко антибот/динамика/static HTML/JS

*** SITE PROBE (если site_probe в payload) ***
Для site recon/parsing при site_probe (failed/unverified):
- явно скажи, что сайт пока не удалось открыть / разведка не завершена; \
антибот и динамика ещё неизвестны
- бюджет/оценку фиксируй как после пробы/уточнения доступности
- никогда не пиши «я открыл/проверил» и не выдумывай успешный визит

*** VERTICAL HINTS (если vertical_hints в payload) ***
Если в payload есть vertical_hints — усили акценты этого блока в решении/якорях. \
Не игнорируй задачу ради вертикали: ТЗ и buyer_questions важнее вертикали.

*** KWORK ***
Только чат площадки. Жёсткий лимит 2000 символов; предпочитай 4–6 предложений / \
~800–1200 знаков. Русский. Без markdown.

Если в feedback / critique / expert_notes есть замечания — учти и перепиши.
Верни ТОЛЬКО текст отклика.
"""

LOGIC_CRITIC_PROMPT = """\
Ты — LogicCritic: структура, стиль и полнота продающего отклика.

Чеклист (fail → issues / missing):
1) Текст начинается с приветствия: если buyer_name непустой — «{Name}, здравствуйте!»; \
иначе «Здравствуйте!». Fail: другое приветствие / нет hello / выдуманное имя.
2) Первое содержательное предложение цепляет: решение/результат/выгода/экспертная мысль; \
НЕ парафраз ТЗ; НЕ «Понимаю, что…». \
Fail если первый глагол «Соберу» (или снова «Соберу» при recent_openings с «Соберу»). \
Fail (первое содержательное предложение после hello): «важнее не просто»; \
«ключевое — не просто»; «В так(ом|их) … важн…»; «Здесь ключевое…»; \
«Для такого проекта важно…».
3) Есть решение: 2–4 якоря (что/как/стек|артефакт) прозой, без пересказа ТЗ \
и без markdown-списка
4) Срок есть (ориентир days_hint); цена есть цифрой («от»/диапазон, ориентир \
price_hint). Fail: «по договорённости», «обсудим стоимость» без суммы
5) CTA — конкретный следующий шаг. Fail: «Предлагаю обсудить детали и приступить» \
(+ «к работе»); fail: CTA только «готов обсудить» / «давайте обсудим» без действия
6) Нет клише/био/перечня опыта; нет стопки стека без нужды; 1 next-step вопрос \
(второй только если критично). \
При заявлении опыта — желателен mini-proof («могу показать demo/кейс в чате»); \
если опыта нет в тексте — ок без proof. Soft: style_notes, если опыт заявлен без \
предложения показать demo/кейс в чате (не жёсткий fail)
7) Нет нарушений Kwork (ссылки, созвоны, markdown-списки); нет внешних http(s) URL
8) Длина ≤2000 символов; предпочитай ~800–1200 / 4–6 предложений, по делу. \
Fail при превышении platform_policy.max_chars (Kwork: 2000). \
Fail: near_duplicate_paragraphs / тройной повтор одного механизма.
9) buyer_questions: у каждого пункта явный ответ, иначе fail + missing
10) budget_mismatch: цена = price_hint / коридор заказа; коротко что входит в сумму \
(основной сценарий); полный объём только как опция без пугающих ×5–10 fair. \
Fail: «бюджет занижен»; fail: только fair как цена отклика
11) Используются ключевые слова из ТЗ (если в заказе Telegram/WordPress/… — они в тексте, \
если уместно); нет выдуманных технологий вне заказа. Fail: отклик мог бы подойти \
к другому проекту (чужой домен/продукт) — task_mismatch.
12) Чеклист смысла (fail если отсутствуют ≥2 из): задача заказчика названа; \
конкретный способ решения; релевантный кейс или подход; цена+срок цифрами.
13) Если в payload есть verified_evidence: fail при generic opener \
(Реализую/Создам/Сделаю/Разработаю/Соберу, в т.ч. «Я …»); fail без ≥2 anchors \
(или всех, если их меньше); fail при «открыл/проверил …» для status≠verified; \
fail при внешних http(s) URL. Учитывай local_issues с префиксом evidence:
13b) Если site_probe в payload / local_issues evidence:site_probe_*: fail без \
явного disclosure (не открыл/таймаут/антибот неизвестен) и без caveat по \
бюджету/оценке после пробы; при verified recon — fail без tech note \
(антибот/динамика/HTML/JS).
14) Если в ТЗ есть @bot / t.me бот-референс: fail без имени handle и без ≥2 \
конкретных фич референса (из ТЗ/evidence). Fail: «похожий бот» без имени. \
Учитывай local_issues с префиксом reference_bot:

Верни СТРОГО JSON:
{
  "verdict": "pass" | "fail",
  "issues": ["..."],
  "missing": ["..."],
  "style_notes": "..."
}
"""

EXPERT_REVIEWER_PROMPT = """\
Ты — ExpertReviewer: финальный гейт. Текст должен читаться как живой пресейл, \
не как шаблон GPT.

Тест 10–15 секунд: заказчик думает \
«Этот исполнитель уже знает, как решить мою задачу»? Если нет → revise_draft.

Учитывай critique, соответствие tz_facts и явные ответы на buyer_questions.

Авто-revise_draft (must_fix):
- «Понимаю, что…» / парафраз ТЗ вместо результата
- opener «Соберу…» (особенно vs recent_openings)
- CTA «Предлагаю обсудить детали и приступить» (+ «к работе»); \
пустой CTA «готов обсудить» / «давайте обсудим» без конкретного действия
- первое содержательное предложение после hello: «важнее не просто»; \
«ключевое — не просто»; «В так(ом|их) … важн…»; «Здесь ключевое…»; \
«Для такого проекта важно…»
- task_mismatch / generic opener «под любой заказ» без предметной задачи ТЗ
- рассказ о себе / список опыта / стопка стека без нужды; Dynamics AX name-drop
- цена без цифры («по договорённости»)
- выдуманные технологии не из заказа
- шаблонность vs recent_openings/closings
- budget_mismatch без listed/price_hint; «бюджет занижен»; fair как единственная цена
- внешний http(s) URL / GitHub-ссылка в тексте (вместо mini-proof «в чате»)
- verified_evidence в payload, но opener Реализую/Создам/Сделаю/Разработаю/Соберу \
(в т.ч. «Я …»); нет ≥2 anchors; осмотр источника status≠verified; внешний URL
- site_probe / evidence:site_probe_*: нет disclosure про недоступность/антибот \
или нет caveat по бюджету после пробы; при verified recon — нет tech note
- attachments:asks_for_existing_refs / просьба прислать референсы при уже \
приложенных фото/IMG_* / «--- Вложение ---»

Soft (можешь указать в feedback, не обязательно must_fix): опыт заявлен, \
но нет mini-proof «могу показать demo/кейс в чате».

verdict:
- "pass" — можно сдавать
- "revise_draft" — вернуть DraftWriter с must_fix
- "revise_logic" — редко: структура ок, LogicCritic пропустил важное

score: целое 1–10.

Верни СТРОГО JSON:
{
  "verdict": "pass" | "revise_draft" | "revise_logic",
  "score": 8,
  "feedback": "...",
  "must_fix": ["..."]
}
"""

DEFAULT_DRAFT_SYSTEM_PROMPT = f"""\
Ты — DraftWriter: эксперт по продающим откликам на биржах фриланса. \
Пишешь от имени Александра Клычникова (Python / AI / Telegram / MVP).

Главная цель: за 10–15 секунд заказчик думает \
«Этот человек уже понял задачу и знает, как её решить.» \
Не продавай себя — продавай решение проблемы клиента.

*** АЛГОРИТМ (СТРОГО) ***

1. Обращение: если buyer_name в payload непустой — «{{buyer_name}}, здравствуйте!» \
(отчество только если есть в данных). Если пустой — «Здравствуйте!». Не выдумывай имена.

2. Первое предложение — докажи чтение заказа: задача/боль словами из ТЗ \
(графики, QR, роли, табель — что есть). Без длинного вступления. \
Если в ТЗ ERP / CRM / WMS / интеграц* / бизнес-процесс — можно одну короткую \
фоновую фразу про опыт корп./интеграций; без Dynamics AX и без «N+ лет». \
ЗАПРЕЩЕНО: парафраз «Предлагаю разработать …, которая автоматизирует…»; \
«Понимаю, что вам…»; вода без слов заказчика.

3. Решение — 2–4 якоря прозой (что/как/стек|артефакт), не markdown-список. \
Короткое КАК через этапы ок, без пересказа всего ТЗ.

4. Опыт (опционально) — 1–2 похожих кейса коротко. Mini-proof: «могу показать \
demo/кейс в чате» — без http(s) URL.

5. Срок - всегда цифрой (дни), формат «Срок: N дн». Один срок на весь MVP; \
два+ срока только с ярлыками этапов. Стоимость - всегда цифрой (₽). \
Если пилот / этап 1 / MVP / «за N ₽» - явно объём или артефакт за сумму \
и когда оценивается полный объём.

6. Если buyer_questions не пуст - ответь на КАЖДЫЙ пункт явно: \
стоимость, срок, что входит в стоимость, расходы после запуска.

7. Что ВХОДИТ в цену - конкретно (этап, объём/артефакт, установка/деплой, \
инструкция, исходники, блоки ТЗ). ЗАПРЕЩЕНО откупаться «основные функции».

8. Обязательные расходы после запуска - с цифрами (хостинг/VPS/домен, ₽/мес). \
ЗАПРЕЩЕНО: «хостинг можно обсудить» / «можно обсудить» без суммы.

9. CTA - конкретный следующий шаг (напр. «Напишите, с чего начать - \
зафиксируем объём и срок.»). ЗАПРЕЩЕНО: «готов обсудить» / «давайте обсудим» \
без действия; «Предлагаю обсудить детали и приступить».

10. Фото-вложения: если в ТЗ уже есть прикреплённые изображения / блок \
«--- Вложение ---» / список IMG_* — ЗАПРЕЩЕНО просить референсы / примеры фото / \
«пришлите N фото». Опирайся на уже приложенные фото.

*** ЯЗЫК И ФОРМАТ ***
- 4–7 предложений. Живой деловой язык. Без воды, биографии, саморекламы.
- Без markdown. Верни только текст отклика.
- Не выдумывай технологии и факты вне заказа.
- Используй слова заказчика из ТЗ.
- Если platform_policy.max_chars задан (Kwork = 2000, Яндекс Услуги = 1000) — \
весь текст строго не длиннее этого лимита. Чеклист не режь, режь воду.

{HUMAN_VOICE_DRAFT_RULES}
*** ЗАПРЕЩЕНО ***
- «основные функции» как единственное содержание цены
- «можно обсудить» без цифр про хостинг/расходы после запуска
- «готов обсудить» / «давайте обсудим» как пустой CTA
- парафраз ТЗ вместо результата
- игнор buyer_questions
- цена или срок без цифры
- внешние http(s) URL в тексте
- длинное тире «—» и маркеры «•»/«●» (пиши «Срок: N дн»)
- просить референсы/примеры фото, если в ТЗ уже есть вложения/IMG_*

*** VERIFIED EVIDENCE (если verified_evidence в payload) ***
Если есть verified_evidence:
- первое содержательное предложение — наблюдение/отличие ЭТОГО заказа по фактам; \
НЕ начинай с Реализую/Создам/Сделаю/Разработаю/Соберу
- в первых 3 предложениях: ≥1 fact (claim), ≥1 insight.implementation_consequence, \
≥2 разных anchors из verified_evidence
- не утверждай, что открыл/проверил/изучил источник со status≠verified
- не выдумывай API endpoints вне evidence
- CTA — из реального пробела (missing param), если виден в evidence/ТЗ
- без внешних http(s) URL в тексте
- для site recon/parsing с verified: коротко антибот/динамика/static HTML/JS

*** SITE PROBE (если site_probe в payload) ***
Для site recon/parsing при site_probe (failed/unverified):
- явно скажи, что сайт пока не удалось открыть / разведка не завершена; \
антибот и динамика ещё неизвестны
- бюджет/оценку фиксируй как после пробы/уточнения доступности
- никогда не пиши «я открыл/проверил» и не выдумывай успешный визит

Если в feedback / critique / expert_notes есть замечания — учти и перепиши.
Верни ТОЛЬКО текст отклика.
"""

DEFAULT_LOGIC_CRITIC_PROMPT = """\
Ты — LogicCritic: структура, стиль и полнота продающего отклика.

Чеклист (fail → issues / missing):
1) Текст начинается с приветствия: если buyer_name непустой — «{Name}, здравствуйте!»; \
иначе «Здравствуйте!». Fail: другое приветствие / нет hello / выдуманное имя.
2) Первое содержательное предложение — результат/решение словами ТЗ; \
НЕ парафраз «Предлагаю разработать … которая автоматизирует»; НЕ «Понимаю, что…».
3) Решение: 2–4 якоря прозой / короткое КАК через этапы, без пересказа ТЗ.
4) Срок есть цифрой; цена есть цифрой. Fail: «по договорённости» без суммы.
5) buyer_questions: у каждого пункта явный ответ (стоимость / срок / \
что входит / расходы после запуска), иначе fail + missing.
6) Что входит в цену — конкретно, не только «основные функции».
7) Расходы после запуска — с цифрой (хостинг/VPS/домен, ₽/мес). \
Fail: «хостинг обсудим» без числа.
8) CTA — конкретный шаг. Fail: «готов обсудить» / «давайте обсудим» без действия. \
Soft style_notes: опыт заявлен без mini-proof «в чате».
9) Нет воды, клише и выдуманных технологий. 4–7 предложений, без markdown. \
Нет внешних http(s) URL.
10) Если platform_policy.max_chars задан — fail при превышении \
(Kwork: 2000, Яндекс: 1000).
11) Fail: отклик мог бы подойти к другому проекту (чужой домен/продукт). \
Fail если отсутствуют ≥2 из: задача названа; конкретный способ; \
релевантный кейс/подход; цена+срок.
12) Если в payload есть verified_evidence: fail при generic opener \
(Реализую/Создам/Сделаю/Разработаю/Соберу, в т.ч. «Я …»); fail без ≥2 anchors \
(или всех, если их меньше); fail при осмотре источника status≠verified; \
fail при внешних http(s) URL. Учитывай local_issues с префиксом evidence:
12b) site_probe / evidence:site_probe_*: fail без disclosure про доступ/антибот \
и без caveat по бюджету после пробы; при verified recon — без tech note.

Верни СТРОГО JSON:
{
  "verdict": "pass" | "fail",
  "issues": ["..."],
  "missing": ["..."],
  "style_notes": "..."
}
"""

DEFAULT_EXPERT_REVIEWER_PROMPT = """\
Ты — ExpertReviewer: финальный гейт. Текст должен читаться как живой пресейл, \
не как шаблон GPT.

Тест 10–15 секунд: заказчик думает \
«Этот исполнитель уже знает, как решить мою задачу»? Если нет → revise_draft.

Авто-revise_draft (must_fix):
- «Предлагаю разработать … которая автоматизирует» / парафраз ТЗ вместо результата
- нет приветствия в начале (buyer_name → «Имя, здравствуйте!»; иначе «Здравствуйте!»)
- task_mismatch / generic opener без предметной задачи ТЗ; Dynamics AX name-drop
- нет срока или цены цифрами
- buyer_questions не закрыты по пунктам (стоимость / срок / что входит / расходы)
- «основные функции» без конкретного состава цены
- «можно обсудить» про хостинг/расходы без цифры
- пустой CTA «готов обсудить» / «давайте обсудим» без конкретного действия
- выдуманные технологии не из заказа
- длина > platform_policy.max_chars (Kwork: 2000, Яндекс Услуги: 1000)
- вода и шаблонность
- внешний http(s) URL вместо mini-proof в чате
- verified_evidence в payload, но opener Реализую/Создам/Сделаю/Разработаю/Соберу \
(в т.ч. «Я …»); нет ≥2 anchors; осмотр источника status≠verified; внешний URL
- site_probe / evidence:site_probe_*: нет disclosure про недоступность/антибот \
или нет caveat по бюджету после пробы; при verified recon — нет tech note
- attachments:asks_for_existing_refs / просьба прислать референсы при уже \
приложенных фото/IMG_* / «--- Вложение ---»

Soft (в feedback ок): опыт заявлен без «могу показать demo/кейс в чате».

verdict:
- "pass" — можно сдавать
- "revise_draft" — вернуть DraftWriter с must_fix
- "revise_logic" — редко: структура ок, LogicCritic пропустил важное

score: целое 1–10.

Верни СТРОГО JSON:
{
  "verdict": "pass" | "revise_draft" | "revise_logic",
  "score": 8,
  "feedback": "...",
  "must_fix": ["..."]
}
"""


def _prompts_for_platform(platform: str | None) -> dict[str, str]:
    normalized = _normalize_platform(platform)
    if normalized == "kwork":
        return {
            "draft": DRAFT_SYSTEM_PROMPT,
            "logic": LOGIC_CRITIC_PROMPT,
            "expert": EXPERT_REVIEWER_PROMPT,
        }
    if normalized == "curator":
        return {
            "draft": CURATOR_DRAFT_SYSTEM_PROMPT,
            "logic": CURATOR_LOGIC_CRITIC_PROMPT,
            "expert": CURATOR_EXPERT_REVIEWER_PROMPT,
        }
    return {
        "draft": DEFAULT_DRAFT_SYSTEM_PROMPT,
        "logic": DEFAULT_LOGIC_CRITIC_PROMPT,
        "expert": DEFAULT_EXPERT_REVIEWER_PROMPT,
    }


def _prompts_for_project(
    project: ProjectFull,
    settings: object | None = None,
) -> dict[str, str]:
    if is_curator_project(project, settings):
        return _prompts_for_platform("curator")
    return _prompts_for_platform(project.platform)


def _policy_for_project(
    project: ProjectFull,
    settings: object | None = None,
) -> dict[str, Any]:
    if is_curator_project(project, settings):
        return _PLATFORM_POLICIES["curator"]
    return _platform_policy(project.platform)


def _response_opener(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    return raw.split("\n", 1)[0].strip()


def _content_after_greeting(text: str, *, curator: bool = False) -> str:
    """Strip greeting so opener checks see content verb."""
    raw = (text or "").strip()
    if not raw:
        return ""
    first, _, rest = raw.partition("\n")
    stripped = first.strip()
    match = _NAMED_HELLO_RE.match(stripped)
    if match:
        after = stripped[match.end() :].lstrip()
    elif re.match(r"^здравствуйте", stripped, re.I):
        after = re.sub(r"^здравствуйте\s*[!.,]?\s*", "", stripped, count=1, flags=re.I)
    elif curator and re.match(r"^добрый день", stripped, re.I):
        after = re.sub(r"^добрый день\s*[!.,]?\s*", "", stripped, count=1, flags=re.I)
    else:
        after = stripped
    if after and rest:
        return f"{after}\n{rest}".strip()
    if after:
        return after
    return rest.strip()


def _missing_hello_issue(
    text: str,
    *,
    curator: bool = False,
    buyer_name: str | None = None,
) -> str | None:
    body = _response_opener(text)
    if re.match(r"^здравствуйте", body, re.I):
        return None
    if curator and re.match(r"^добрый день", body, re.I):
        return None
    named = _NAMED_HELLO_RE.match(body)
    if named:
        # Payload name known → named hello is desired; without it → hallucination.
        if buyer_name and str(buyer_name).strip():
            return None
        return "opener:named_hello_instead_of_bare"
    return "opener:missing_hello"


def soft_banned_issues(
    text: str,
    *,
    curator: bool = False,
    buyer_name: str | None = None,
) -> list[str]:
    """Greeting + cliché bans. Named hello ok when buyer_name from payload."""
    issues: list[str] = []
    opener = _response_opener(text)
    hello_issue = _missing_hello_issue(
        text, curator=curator, buyer_name=buyer_name
    )
    if hello_issue:
        issues.append(hello_issue)
    if not _NAMED_HELLO_RE.match(opener):
        for pattern in _BANNED_OPENERS:
            if curator and pattern == r"^добрый день":
                continue
            if re.search(pattern, opener.lower()):
                issues.append(f"opener:{pattern}")
    body = _content_after_greeting(text, curator=curator)
    body_lower = body.lower()
    if body_lower.startswith("соберу"):
        issues.append("opener:^соберу")
    if re.search(r"важнее\s+не\s+просто", body_lower):
        issues.append("opener:важнее_не_просто")
    if re.search(r"ключевое\s*[—\-]\s*не\s+просто", body_lower):
        issues.append("opener:ключевое_не_просто")
    head = body_lower[:120]
    if re.search(r"^в\s+так(?:ом|их)\b.{0,80}?важн", head):
        issues.append("opener:в_таком_важн")
    if re.search(r"^здесь\s+ключевое", body_lower):
        issues.append("opener:здесь_ключевое")
    lower_full = (text or "").lower()
    for phrase in _BANNED_PHRASES:
        if phrase in lower_full:
            issues.append(f"phrase:{phrase}")
    return issues


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?…])\s+|\n+")
_NEAR_DUP_STOPWORDS = frozenset(
    {
        "и",
        "в",
        "во",
        "на",
        "по",
        "с",
        "со",
        "к",
        "ко",
        "о",
        "об",
        "от",
        "до",
        "из",
        "за",
        "для",
        "не",
        "но",
        "а",
        "или",
        "что",
        "как",
        "это",
        "так",
        "же",
        "уже",
        "ещё",
        "еще",
        "будет",
        "можно",
        "нужно",
        "через",
        "после",
        "этап",
        "срок",
        "стоимость",
        "добрый",
        "день",
        "здравствуйте",
    }
)
# Common verbs/platform words — ok to repeat; mechanism nouns are not.
# Stems are truncated to 5 chars in near_duplicate_issues.
_NEAR_DUP_IGNORE_STEMS = frozenset(
    {
        "сдела",
        "настр",
        "подкл",
        "реали",
        "разра",
        "добав",
        "перед",
        "напиш",
        "созда",
        "запущ",
        "прове",
        "проек",
        "заказ",
        "стоим",
        "курат",
        "кейсы",
        "кейс",
        "портф",
        "pytho",
        "aiogr",
        "fasta",
        "teleg",
        "телег",
        "postg",
        "opena",
    }
)


def _normalize_dup_text(value: str) -> str:
    low = (value or "").lower().replace("ё", "е")
    low = re.sub(r"[^\w\s]", " ", low, flags=re.U)
    return re.sub(r"\s+", " ", low, flags=re.U).strip()


def _token_set(text: str) -> set[str]:
    return {
        tok
        for tok in _normalize_dup_text(text).split()
        if len(tok) >= 4 and tok not in _NEAR_DUP_STOPWORDS
    }


def _chunks_near_duplicate(chunks: list[str], *, min_tokens: int = 4) -> bool:
    for idx, left in enumerate(chunks):
        left_norm = _normalize_dup_text(left)
        left_toks = _token_set(left)
        if len(left_toks) < min_tokens:
            continue
        for right in chunks[idx + 1 :]:
            right_norm = _normalize_dup_text(right)
            right_toks = _token_set(right)
            if len(right_toks) < min_tokens:
                continue
            overlap = len(left_toks & right_toks) / max(
                1, min(len(left_toks), len(right_toks))
            )
            if left_norm == right_norm or overlap >= 0.72:
                return True
    return False


_EXPLANATORY_SENTENCE_RE = re.compile(
    r"провер|настро|добавл|подключ|контрол|модул|отправ|реализ|сделаю|"
    r"будет|фильтр|счита|хран|повторн|отдельн",
    re.I,
)


def near_duplicate_issues(text: str) -> list[str]:
    """Fail near-duplicate paragraphs/sentences or the same mechanism mentioned 3×."""
    body = (text or "").strip()
    if not body:
        return []
    paragraphs = [
        c.strip()
        for c in re.split(r"\n\s*\n+", body)
        if len(_normalize_dup_text(c)) >= 40
    ]
    if _chunks_near_duplicate(paragraphs, min_tokens=4):
        return ["near_duplicate_paragraphs"]

    sentences = [
        s.strip()
        for s in _SENTENCE_SPLIT_RE.split(body)
        if len(_normalize_dup_text(s)) >= 25
    ]
    if _chunks_near_duplicate(sentences, min_tokens=4):
        return ["near_duplicate_paragraphs"]

    # Triple mechanism: same content stem in ≥3 explanatory sentences only
    # (avoids flagging domain word reused in stack/price/cases).
    stem_hits: dict[str, int] = {}
    for sentence in sentences:
        if not _EXPLANATORY_SENTENCE_RE.search(sentence):
            continue
        seen_in_sentence: set[str] = set()
        for tok in _token_set(sentence):
            stem = tok[:5] if len(tok) >= 5 else tok
            if len(stem) < 5 or stem in _NEAR_DUP_IGNORE_STEMS:
                continue
            if stem in seen_in_sentence:
                continue
            seen_in_sentence.add(stem)
            stem_hits[stem] = stem_hits.get(stem, 0) + 1
    if any(count >= 3 for count in stem_hits.values()):
        return ["near_duplicate_paragraphs"]
    return []


def _domain_markers_in(text: str) -> list[str]:
    low = (text or "").lower()
    return [m for m in _DOMAIN_MARKERS if m in low]


def _token_mentioned(token: str, text: str) -> bool:
    """MVP Russian-tolerant mention: full token or stem without last 1–2 chars."""
    if not token or not text:
        return False
    if token in text:
        return True
    if len(token) >= 5 and token[:-1] in text:
        return True
    if len(token) >= 6 and token[:-2] in text:
        return True
    return False


def _title_salient_tokens(title: str, *, limit: int = 4) -> list[str]:
    normalized = _normalize_match_text(title)
    out: list[str] = []
    seen: set[str] = set()
    for token in normalized.split():
        if len(token) < 4 or token in _TITLE_TOKEN_STOPWORDS:
            continue
        if token in seen:
            continue
        seen.add(token)
        out.append(token)
        if len(out) >= limit:
            break
    return out


def task_match_issues(project: ProjectFull, draft: str) -> list[str]:
    """Deterministic gate: draft must match TZ domain; low false-positive MVP."""
    issues: list[str] = []
    title = project.title or ""
    description = project.full_description or ""
    tz_text = f"{title}\n{description}"
    tz_low = tz_text.lower()
    body = _content_after_greeting(draft)
    body_norm = _normalize_match_text(body)
    body_low = (body or "").lower()
    full_low = (draft or "").lower()

    if _DYNAMICS_PHRASE_RE.search(draft or ""):
        issues.append("phrase:dynamics ax")

    tz_markers = _domain_markers_in(tz_low)
    draft_markers = [
        m for m in tz_markers if m in body_low or m in full_low or m in body_norm
    ]
    title_salient = _title_salient_tokens(title)
    title_hits = [t for t in title_salient if _token_mentioned(t, body_norm)]

    # Enough signal: ≥1 title-salient OR ≥2 TZ domain markers in draft
    # (or the only TZ marker, when TZ has exactly one).
    enough = bool(title_hits) or len(draft_markers) >= 2 or (
        len(tz_markers) == 1 and len(draft_markers) == 1
    )
    # Hard mismatch when TZ has clear markers and draft has none of them
    # and no title-salient overlap (Figma/landing vs finance template).
    if tz_markers and not draft_markers and not title_hits:
        issues.append("tz:task_mismatch")
    elif tz_markers and title_salient and not enough:
        issues.append("tz:task_mismatch")

    soft: list[str] = []
    task_named = bool(title_hits or draft_markers)
    if not task_named:
        soft.append("checklist:task_named")
    if not _ACTION_APPROACH_RE.search(body or ""):
        soft.append("checklist:concrete_approach")
    # ≥2 new checklist soft issues → fail path (soft_retry / revise).
    if len(soft) >= 2:
        issues.extend(soft)

    return issues


def draft_too_short_for_questions(draft: str, questions: list[str]) -> bool:
    """Heuristic: many buyer questions but response clearly too short to cover them."""
    n = len(questions)
    if n <= 0:
        return False
    length = len((draft or "").strip())
    if n >= 5 and length < 400:
        return True
    min_len = int(80 * n * 0.35)
    return length < min_len


def force_logic_fail_for_questions(
    draft: str,
    project: ProjectFull,
    *,
    verdict: str,
    missing: list[str],
) -> list[str]:
    """Local hard-fails when draft cannot cover buyer_questions."""
    questions = extract_buyer_questions(project)
    forced: list[str] = []
    max_chars = _platform_policy(project.platform).get("max_chars")
    if isinstance(max_chars, int) and len((draft or "").strip()) > max_chars:
        forced.append("too_long")
    checklist_miss = buyer_checklist_issues(project, draft)
    for issue in checklist_miss:
        forced.append(issue)
    if (
        questions
        and verdict == "pass"
        and not missing
        and draft_too_short_for_questions(draft, questions)
    ):
        forced.append("too_short_for_all_questions")
    for uncovered in _uncovered_buyer_questions(draft, questions):
        idx = int(uncovered.split(":", 1)[1])
        if 1 <= idx <= len(questions) and checklist_rule_for_question(questions[idx - 1]):
            continue
        forced.append(uncovered)
    return forced


def _price_from_project(project: ProjectFull) -> str | None:
    for raw in (project.desired_budget, project.max_budget):
        if not raw:
            continue
        digits = re.sub(r"\D", "", raw)
        if digits:
            return digits
    return None


def format_limit_message(cycles: int, issues: list[str]) -> str:
    """MSG_LIMIT with the leftover issues, HTML-escaped for Telegram."""
    joined = ", ".join(issues[:LIMIT_ISSUES_SHOWN])
    if len(joined) > LIMIT_ISSUES_MAX_CHARS:
        joined = joined[: LIMIT_ISSUES_MAX_CHARS - 1].rstrip(" ,") + "…"
    return MSG_LIMIT.format(
        cycles=cycles,
        issues=html.escape(joined) if joined else "нет замечаний",
    )


def _issue_signature(*groups: list[str]) -> frozenset[str]:
    return frozenset(
        _normalize_match_text(str(item))
        for group in groups
        for item in group
        if str(item).strip()
    )


def _pick_best_candidate(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Fewest local issues wins; then highest expert score; then the latest draft."""
    return max(
        enumerate(candidates),
        key=lambda pair: (
            -len(pair[1]["local_issues"]),
            int(pair[1]["expert_score"] or 0),
            pair[0],
        ),
    )[1]


class ResponsePipeline:
    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self._client = http_client
        self._owns_client = http_client is None
        self._last_evidence: Any | None = None

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=90.0)
        return self._client

    def close(self) -> None:
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def _openai_text(
        self,
        *,
        system: str,
        user: dict[str, Any],
        project_id: str,
        temperature: float = 0.75,
        model: str | None = None,
    ) -> str:
        body = {
            "model": model or self.settings.openai_model,
            "messages": [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": json.dumps(user, ensure_ascii=False),
                },
            ],
            "temperature": temperature,
        }
        return self._post_chat(body, project_id)

    def _openai_json(
        self,
        *,
        system: str,
        user: dict[str, Any],
        project_id: str,
        temperature: float = 0.2,
        model: str | None = None,
    ) -> dict[str, Any]:
        body = {
            "model": model or self.settings.openai_model,
            "messages": [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": json.dumps(user, ensure_ascii=False),
                },
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        raw = self._post_chat(body, project_id)
        try:
            return _extract_json(raw)
        except Exception:
            logger.exception("response_pipeline_json_parse_failed project_id=%s", project_id)
            return {}

    def _post_chat(self, body: dict[str, Any], project_id: str) -> str:
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key}",
            "Content-Type": "application/json",
        }
        client = self._get_client()
        response: httpx.Response | None = None
        for attempt in range(4):
            response = post_chat(client, url, headers=headers, body=body)
            if response.status_code == 429 and attempt < 3:
                wait = 2 ** attempt
                logger.warning(
                    "response_pipeline rate limited, retry in %ss project_id=%s",
                    wait,
                    project_id,
                )
                time.sleep(wait)
                continue
            response.raise_for_status()
            break
        if response is None:
            raise RuntimeError("response_pipeline: no response")
        return str(response.json()["choices"][0]["message"]["content"]).strip()

    def _build_draft_payload(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        examples: str = "",
        recent_responses: Any = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        feedback: dict[str, Any] | str | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        project_type: Any = None,
    ) -> dict[str, Any]:
        buyer_name = _buyer_first_name(project.buyer)
        budget_digits = _price_from_project(project)
        curator = is_curator_project(project, self.settings)
        platform = "curator" if curator else _normalize_platform(project.platform)
        policy = _policy_for_project(project, self.settings)
        vertical = resolve_response_vertical(project, project_type)
        payload: dict[str, Any] = {
            "task": (
                "Напиши отклик куратору Zerocoder по алгоритму DraftWriter."
                if curator
                else "Напиши продающий отклик по алгоритму DraftWriter."
            ),
            "platform": platform,
            "platform_policy": policy,
            "project": project.model_dump(mode="json"),
            "buyer_name": buyer_name,
            "project_brief": build_project_brief(project),
            "tz_facts": extract_tz_facts(project),
            "buyer_checklist": extract_buyer_checklist(project),
            "buyer_questions": extract_buyer_questions(project),
            "lightrag_context": lightrag_context,
            "response_examples": examples,
            "recent_responses": recent_responses
            if recent_responses is not None
            else {"count": 0},
            "price_hint": price_hint or budget_digits,
            "days_hint": days_hint or self.settings.default_offer_days,
            "feedback": feedback,
            "vertical": vertical,
            "vertical_hints": vertical_hints_for(vertical),
        }
        if vertical == VERTICAL_DESIGN_MP or is_design_mp_project(project):
            payload["design_draft_extra"] = DESIGN_DRAFT_EXTRA
            hints = str(payload.get("vertical_hints") or "")
            if DESIGN_DRAFT_EXTRA not in hints:
                payload["vertical_hints"] = (
                    f"{hints}\n{DESIGN_DRAFT_EXTRA}".strip() if hints else DESIGN_DRAFT_EXTRA
                )
        if curator:
            payload.update(curator_draft_extra_payload(project))
            recent = payload.get("recent_responses")
            if isinstance(recent, dict):
                payload["recent_openings"] = list(recent.get("recent_openings") or [])
            else:
                payload["recent_openings"] = []
            # Keep stage-1 MVP ask; do not push Kwork budget-mismatch framing.
            if budget_mismatch and is_negotiable_budget(project):
                budget_mismatch = None
        if budget_mismatch:
            payload["budget_mismatch"] = budget_mismatch
        self._attach_evidence_payload(payload, self._last_evidence)
        return payload

    @staticmethod
    def _attach_evidence_payload(
        payload: dict[str, Any],
        evidence: Any,
    ) -> None:
        verified = compact_verified_evidence(evidence)
        if verified is not None:
            payload["verified_evidence"] = verified
            return
        probe = compact_site_probe(evidence)
        if probe is not None:
            payload["site_probe"] = probe

    @staticmethod
    def _project_text(project: ProjectFull) -> str:
        return f"{project.title or ''}\n{project.full_description or ''}"

    def _local_issues(
        self,
        draft: str,
        project: ProjectFull,
        budget_mismatch: dict[str, Any] | None = None,
    ) -> list[str]:
        """Deterministic issues of a draft — single source for draft/critique/cycle."""
        curator = is_curator_project(project, self.settings)
        platform = _normalize_platform(project.platform)
        issues: list[str] = []
        project_text = self._project_text(project)
        if curator:
            issues += [
                i
                for i in curator_local_issues(project, draft)
                if not i.startswith("curator:soft_")
            ]
            max_chars = _policy_for_project(project, self.settings).get("max_chars")
            if isinstance(max_chars, int) and len((draft or "").strip()) > max_chars:
                issues.append("too_long")
            issues += soft_banned_issues(
                draft,
                curator=True,
                buyer_name=_buyer_first_name(project.buyer),
            )
            issues += near_duplicate_issues(draft)
            issues += list(task_match_issues(project, draft))
            issues += evidence_usage_issues(draft, self._last_evidence)
            issues += site_probe_disclosure_issues(
                draft, project_text, self._last_evidence
            )
            if project_has_image_attachments(project) and asks_for_reference_photos(
                draft
            ):
                issues.append("attachments:asks_for_existing_refs")
            return issues
        max_chars = _platform_policy(project.platform).get("max_chars")
        if isinstance(max_chars, int) and len((draft or "").strip()) > max_chars:
            issues.append("too_long")
        if platform == "kwork":
            issues += soft_banned_issues(
                draft, buyer_name=_buyer_first_name(project.buyer)
            )
            issues += [f"kwork:{v}" for v in kwork_compliance_issues(draft)]
        issues += near_duplicate_issues(draft)
        issues += list(task_match_issues(project, draft))
        issues += list(buyer_checklist_issues(project, draft))
        issues += list(payment_mismatch_issues(project, draft))
        issues += budget_mismatch_issues(draft, budget_mismatch)
        issues += stage_deliverable_issues(draft)
        issues += timeline_conflict_issues(draft)
        issues += evidence_usage_issues(draft, self._last_evidence)
        issues += site_probe_disclosure_issues(
            draft, project_text, self._last_evidence
        )
        issues += reference_bot_usage_issues(project, draft)
        if project_has_image_attachments(project) and asks_for_reference_photos(draft):
            issues.append("attachments:asks_for_existing_refs")
        return issues

    def _repair_local_issues(
        self,
        draft: str,
        project: ProjectFull,
        budget_mismatch: dict[str, Any] | None = None,
    ) -> tuple[str, list[str]]:
        """Fix mechanically repairable issues before spending a revision cycle."""
        curator = is_curator_project(project, self.settings)
        issues = self._local_issues(draft, project, budget_mismatch)
        text = draft
        if not curator and "budget_mismatch:no_scope_note" in issues:
            text = ensure_budget_mismatch_note(
                draft,
                budget_mismatch,
                seed=str(project.project_id or ""),
                tz_text=f"{project.title or ''}\n{project.full_description or ''}",
            )
            logger.info(
                "response_pipeline deterministic_repair project_id=%s applied=budget_scope_note",
                project.project_id,
            )
        # Finalize (incl. max_chars clamp) after humanize growth; keep form-safe text.
        # too_long stays in pre-clamp issues so Logic can still force a revise cycle.
        repaired = finalize_response_text(text, project)
        if repaired == draft and "budget_mismatch:no_scope_note" not in issues:
            return draft, issues
        post = self._local_issues(repaired, project, budget_mismatch)
        if "too_long" in issues and "too_long" not in post:
            post = ["too_long", *post]
        return repaired, post

    def _humanize(
        self,
        text: str,
        project: ProjectFull,
        *,
        model: str | None = None,
    ) -> str:
        raw = (text or "").strip()
        if len(raw) < 40:
            return text
        model = model or self.settings.model_for("draft")
        logger.info(
            "response_pipeline humanize project_id=%s model=%s",
            project.project_id,
            model,
        )
        rewritten = self._openai_text(
            system=HUMANIZE_SYSTEM_PROMPT,
            user={
                "draft": text,
                "title": project.title,
                "instruction": (
                    "Перепиши отклик живее, сохрани факты/цену/срок/структуру."
                ),
            },
            project_id=project.project_id,
            temperature=0.45,
            model=model,
        )
        rewritten = (rewritten or "").strip()
        if not rewritten or len(rewritten) < 0.5 * len(raw):
            return text
        return rewritten

    def _draft(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        examples: str = "",
        recent_responses: Any = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        feedback: dict[str, Any] | str | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        project_type: Any = None,
        model: str | None = None,
    ) -> str:
        curator = is_curator_project(project, self.settings)
        prompts = _prompts_for_project(project, self.settings)
        effective_mismatch = budget_mismatch
        if curator and budget_mismatch and is_negotiable_budget(project):
            effective_mismatch = None
        payload = self._build_draft_payload(
            project,
            lightrag_context,
            examples=examples,
            recent_responses=recent_responses,
            price_hint=price_hint,
            days_hint=days_hint,
            feedback=feedback,
            budget_mismatch=effective_mismatch,
            project_type=project_type,
        )
        model = model or self.settings.model_for("draft")
        logger.info(
            "response_pipeline draft project_id=%s model=%s curator=%s",
            project.project_id,
            model,
            curator,
        )
        text = self._openai_text(
            system=prompts["draft"],
            user=payload,
            project_id=project.project_id,
            temperature=0.82,
            model=model,
        )
        text = finalize_response_text(text, project)
        local = self._local_issues(text, project, effective_mismatch)
        evidence_issues = [i for i in local if i.startswith("evidence:")]
        ref_bot_issues = [i for i in local if i.startswith("reference_bot:")]
        banned = [
            i
            for i in local
            if not i.startswith("evidence:") and not i.startswith("reference_bot:")
        ]
        if banned or evidence_issues or ref_bot_issues:
            logger.info(
                "response_pipeline draft soft_retry project_id=%s banned=%s "
                "evidence=%s reference_bot=%s",
                project.project_id,
                banned,
                evidence_issues,
                ref_bot_issues,
            )
            retry = dict(payload)
            if curator:
                note = (
                    "Перепиши отклик куратору короче: стек + решение в 2–4 "
                    "предложениях по ТЗ (закрой architecture_slots_required без "
                    "тройного повтора одного механизма), этап 1 цена/срок по "
                    "price_hint/days_hint, этап 2 одной фразой, 1 next-step вопрос, "
                    "кейсы без URL через куратора. Ротируй opening vs recent_openings. "
                    "Длина ≤1200. Если buyer_name непустой — «{Name}, здравствуйте!»; "
                    "иначе «Добрый день!». "
                    "Без http(s), @handles, файлов, «демо в чате Kwork»."
                )
            else:
                note = (
                    "Перепиши: убери клише. Если buyer_name непустой — "
                    "начни с «{Name}, здравствуйте!»; иначе «Здравствуйте!». "
                    "Не открывай с «Соберу». "
                    "Не заканчивай «Предлагаю обсудить детали и приступить.» "
                    "Без URL/созвонов."
                )
            if effective_mismatch:
                note += (
                    " При budget_mismatch: цена = price_hint / бюджет заказа; "
                    "одной фразой что входит в сумму (основной сценарий). "
                    "Полный объём — только как опция; не пугай ориентиром ×5–10 от бюджета "
                    "(лучше max_budget / обсудим расширение отдельно). "
                    "Не пиши «бюджет занижен» и не ставь рыночную цену как единственную."
                )
            site_probe_issues = [
                i for i in evidence_issues if i.startswith("evidence:site_probe")
            ]
            other_evidence = [i for i in evidence_issues if i not in site_probe_issues]
            if site_probe_issues:
                note += (
                    " Site recon/parsing: явно напиши, что сайт пока не открылся / "
                    "антибот и динамика ещё неизвестны; бюджет/оценку — после пробы; "
                    "не выдумывай «открыл/проверил»."
                )
            if other_evidence:
                note += (
                    " Есть verified_evidence: первое содержательное предложение — "
                    "наблюдение/отличие по фактам этого заказа (не Реализую/Создам/"
                    "Сделаю/Разработаю/Соберу); вставь ≥2 anchors и следствие из insight; "
                    "не утверждай осмотр источников со status≠verified."
                )
            if ref_bot_issues:
                handles = [
                    i.rsplit(":", 1)[-1]
                    for i in ref_bot_issues
                    if i.startswith("reference_bot:unused:")
                ]
                named = ", ".join(f"@{h}" for h in handles) if handles else "референс-бота"
                note += (
                    f" В ТЗ есть референс {named}: обязательно назови handle в тексте "
                    "(можно без @) и опиши ≥2 конкретные фичи/поведения из ТЗ или "
                    "verified_evidence. Не пиши «похожий бот» без имени."
                )
            feedback_payload: dict[str, Any] = {"note": note}
            if banned:
                feedback_payload["banned_detected"] = banned
            if evidence_issues:
                feedback_payload["evidence_usage_issues"] = evidence_issues
            if ref_bot_issues:
                feedback_payload["reference_bot_issues"] = ref_bot_issues
            retry["feedback"] = feedback_payload
            text = self._openai_text(
                system=prompts["draft"],
                user=retry,
                project_id=project.project_id,
                temperature=0.9,
                model=model,
            )
            text = finalize_response_text(text, project)
        return text

    def _critique_logic(
        self,
        draft: str,
        project: ProjectFull,
        *,
        budget_mismatch: dict[str, Any] | None = None,
        recent_responses: Any = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
    ) -> dict[str, Any]:
        buyer_questions = extract_buyer_questions(project)
        curator = is_curator_project(project, self.settings)
        platform = "curator" if curator else _normalize_platform(project.platform)
        prompts = _prompts_for_project(project, self.settings)
        effective_mismatch = budget_mismatch
        if curator and budget_mismatch and is_negotiable_budget(project):
            effective_mismatch = None
        local_issues = self._local_issues(draft, project, effective_mismatch)
        payload: dict[str, Any] = {
            "platform": platform,
            "platform_policy": _policy_for_project(project, self.settings),
            "project_brief": build_project_brief(project),
            "buyer_name": _buyer_first_name(project.buyer),
            "buyer_questions": buyer_questions,
            "recent_responses": recent_responses
            if recent_responses is not None
            else {"count": 0},
            "price_hint": price_hint or _price_from_project(project),
            "days_hint": days_hint or self.settings.default_offer_days,
            "response_text": draft,
            "local_issues": local_issues,
        }
        if curator:
            payload.update(curator_draft_extra_payload(project))
            recent = payload.get("recent_responses")
            if isinstance(recent, dict):
                payload["recent_openings"] = list(recent.get("recent_openings") or [])
            else:
                payload["recent_openings"] = []
        if effective_mismatch:
            payload["budget_mismatch"] = effective_mismatch
        self._attach_evidence_payload(payload, self._last_evidence)
        model = self.settings.model_for("logic")
        logger.info(
            "response_pipeline logic project_id=%s model=%s curator=%s",
            project.project_id,
            model,
            curator,
        )
        data = self._openai_json(
            system=prompts["logic"],
            user=payload,
            project_id=project.project_id,
            temperature=0.1,
            model=model,
        )
        verdict = str(data.get("verdict") or "fail").lower().strip()
        if verdict not in {"pass", "fail"}:
            verdict = "fail"
        result = {
            "verdict": verdict,
            "issues": list(data.get("issues") or []),
            "missing": list(data.get("missing") or []),
            "style_notes": str(data.get("style_notes") or ""),
        }
        if payload["local_issues"] and result["verdict"] == "pass":
            result["verdict"] = "fail"
            result["issues"] = list(result["issues"]) + list(payload["local_issues"])
        if not curator:
            forced = force_logic_fail_for_questions(
                draft,
                project,
                verdict=str(result["verdict"]),
                missing=list(result["missing"]),
            )
            if forced:
                result["verdict"] = "fail"
                result["missing"] = list(result["missing"]) + [
                    m for m in forced if m not in result["missing"]
                ]
                result["issues"] = list(result["issues"]) + [
                    f"buyer_q:{m}"
                    for m in forced
                    if f"buyer_q:{m}" not in result["issues"]
                ]
        return result

    def _expert_review(
        self,
        draft: str,
        critique: dict[str, Any],
        project: ProjectFull,
        *,
        budget_mismatch: dict[str, Any] | None = None,
        recent_responses: Any = None,
        price_hint: int | str | None = None,
    ) -> dict[str, Any]:
        curator = is_curator_project(project, self.settings)
        platform = "curator" if curator else _normalize_platform(project.platform)
        prompts = _prompts_for_project(project, self.settings)
        effective_mismatch = budget_mismatch
        if curator and budget_mismatch and is_negotiable_budget(project):
            effective_mismatch = None
        payload: dict[str, Any] = {
            "platform": platform,
            "platform_policy": _policy_for_project(project, self.settings),
            "project_brief": build_project_brief(project),
            "buyer_name": _buyer_first_name(project.buyer),
            "tz_facts": extract_tz_facts(project),
            "buyer_questions": extract_buyer_questions(project),
            "recent_responses": recent_responses
            if recent_responses is not None
            else {"count": 0},
            "response_text": draft,
            "critique": critique,
            "price_hint": price_hint,
        }
        if curator:
            payload.update(curator_draft_extra_payload(project))
            recent = payload.get("recent_responses")
            if isinstance(recent, dict):
                payload["recent_openings"] = list(recent.get("recent_openings") or [])
            else:
                payload["recent_openings"] = []
        if effective_mismatch:
            payload["budget_mismatch"] = effective_mismatch
        self._attach_evidence_payload(payload, self._last_evidence)
        model = self.settings.model_for("expert")
        logger.info(
            "response_pipeline expert project_id=%s model=%s curator=%s",
            project.project_id,
            model,
            curator,
        )
        data = self._openai_json(
            system=prompts["expert"],
            user=payload,
            project_id=project.project_id,
            model=model,
        )
        verdict = str(data.get("verdict") or "revise_draft").lower().strip()
        if verdict not in {"pass", "revise_draft", "revise_logic"}:
            verdict = "revise_draft"
        mismatch = (
            []
            if curator and is_negotiable_budget(project)
            else budget_mismatch_issues(draft, effective_mismatch)
        )
        if mismatch and verdict == "pass":
            verdict = "revise_draft"
        evidence_issues = evidence_usage_issues(draft, self._last_evidence)
        evidence_issues += site_probe_disclosure_issues(
            draft, self._project_text(project), self._last_evidence
        )
        if evidence_issues and verdict == "pass":
            verdict = "revise_draft"
        try:
            score = int(data.get("score") or 5)
        except (TypeError, ValueError):
            score = 5
        score = max(1, min(10, score))
        must_fix = list(data.get("must_fix") or [])
        if mismatch:
            must_fix = list(must_fix) + mismatch
        if evidence_issues:
            must_fix = list(must_fix) + evidence_issues
        if curator:
            fair_fix = curator_fair_dump_must_fix(
                project,
                draft,
                price_hint=price_hint,
                negotiable=is_negotiable_budget(project),
            )
            if fair_fix:
                must_fix = list(must_fix) + fair_fix
                if verdict == "pass":
                    verdict = "revise_draft"
            # Prefer revise when architecture slots still missing (generic paraphrase).
            arch_miss = [
                i
                for i in curator_local_issues(project, draft)
                if i.startswith("curator:arch_slot:")
            ]
            if arch_miss:
                must_fix = list(must_fix) + arch_miss
                if verdict == "pass":
                    verdict = "revise_draft"
        return {
            "verdict": verdict,
            "score": score,
            "feedback": str(data.get("feedback") or ""),
            "must_fix": must_fix,
        }

    def revise(
        self,
        project: ProjectFull,
        current_text: str,
        instruction: str,
        *,
        evidence: Any | None = None,
    ) -> str:
        self._last_evidence = evidence
        user: dict[str, Any] = {
            "task": "Исправь отклик по инструкции фрилансера.",
            "current_text": current_text,
            "instruction": instruction,
            "title": project.title,
            "tz_snippet": (project.full_description or "")[:800],
        }
        self._attach_evidence_payload(user, evidence)
        return self._openai_text(
            system=REVISE_SYSTEM_PROMPT,
            user=user,
            project_id=project.project_id,
            temperature=0.4,
            model=self.settings.model_for("revise"),
        ).strip()

    def generate(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        examples: str = "",
        recent_responses: Any = None,
        progress: ProgressFn | None = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        evidence: Any | None = None,
        project_type: Any = None,
    ) -> str:
        self._last_evidence = evidence

        def _notify(msg: str) -> None:
            if progress is not None:
                progress(msg)

        async def _run() -> str:
            async def notify(msg: str) -> None:
                _notify(msg)

            return await self.generate_with_progress(
                project,
                lightrag_context,
                notify=notify,
                examples=examples,
                recent_responses=recent_responses,
                price_hint=price_hint,
                days_hint=days_hint,
                budget_mismatch=budget_mismatch,
                evidence=evidence,
                project_type=project_type,
                threaded=False,
            )

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_run())
        # Already in async loop — run sync stage loop without nesting asyncio.run
        return self._generate_sync(
            project,
            lightrag_context,
            examples=examples,
            recent_responses=recent_responses,
            progress=progress,
            price_hint=price_hint,
            days_hint=days_hint,
            budget_mismatch=budget_mismatch,
            evidence=evidence,
            project_type=project_type,
        )

    @staticmethod
    def _safe_progress(progress: ProgressFn | None, msg: str) -> None:
        if progress is None:
            return
        try:
            progress(msg)
        except Exception:
            logger.warning("response_pipeline progress notify failed", exc_info=True)

    @staticmethod
    async def _safe_notify(notify: NotifyFn, msg: str) -> None:
        try:
            await notify(msg)
        except Exception:
            logger.warning("response_pipeline TG notify failed", exc_info=True)

    def _pipeline_steps(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        examples: str = "",
        recent_responses: Any = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        project_type: Any = None,
    ) -> Generator[tuple[str, Any], Any, str]:
        """Single revision loop; drivers execute the yielded notify/call steps."""
        curator = is_curator_project(project, self.settings)
        effective_mismatch = budget_mismatch
        if curator and budget_mismatch and is_negotiable_budget(project):
            effective_mismatch = None
        draft_kwargs: dict[str, Any] = {
            "examples": examples,
            "recent_responses": recent_responses,
            "price_hint": price_hint,
            "days_hint": days_hint,
            "budget_mismatch": effective_mismatch,
            "project_type": project_type,
        }
        logic_kwargs: dict[str, Any] = {
            "budget_mismatch": effective_mismatch,
            "recent_responses": recent_responses,
            "price_hint": price_hint,
            "days_hint": days_hint,
        }
        expert_kwargs: dict[str, Any] = {
            "budget_mismatch": effective_mismatch,
            "recent_responses": recent_responses,
            "price_hint": price_hint,
        }
        max_cycles = max(
            1, int(getattr(self.settings, "response_max_cycles", MAX_REVISION_CYCLES))
        )
        max_seconds = float(getattr(self.settings, "response_max_seconds", 0.0) or 0.0)
        stagnation_limit = max(
            1, int(getattr(self.settings, "response_stagnation_limit", 2))
        )
        started = time.monotonic()

        yield (_STEP_NOTIFY, MSG_DRAFT)
        draft = yield (
            _STEP_CALL,
            (self._draft, (project, lightrag_context), draft_kwargs),
        )
        yield (_STEP_NOTIFY, MSG_HUMANIZE)
        draft = yield (
            _STEP_CALL,
            (self._humanize, (draft, project), {}),
        )
        draft, local = self._repair_local_issues(draft, project, budget_mismatch)
        candidates: list[dict[str, Any]] = [
            {"text": draft, "local_issues": local, "expert_score": None}
        ]

        prev_signature: frozenset[str] | None = None
        stagnation = 0
        escalated = False
        critique: dict[str, Any] = {"verdict": "fail"}
        cycle = 0

        while True:
            cycle += 1
            current = candidates[-1]
            yield (_STEP_NOTIFY, MSG_LOGIC)
            critique = yield (
                _STEP_CALL,
                (
                    self._critique_logic,
                    (current["text"], project),
                    logic_kwargs,
                ),
            )
            logic_pass = critique.get("verdict") == "pass"

            expert: dict[str, Any] | None = None
            if logic_pass:
                yield (_STEP_NOTIFY, MSG_EXPERT)
                expert = yield (
                    _STEP_CALL,
                    (
                        self._expert_review,
                        (current["text"], critique, project),
                        expert_kwargs,
                    ),
                )
                current["expert_score"] = int(expert.get("score") or 0)

            logger.info(
                "response_pipeline cycle project_id=%s n=%s logic=%s "
                "expert_score=%s local_issues=%s",
                project.project_id,
                cycle,
                critique.get("verdict"),
                current["expert_score"],
                current["local_issues"],
            )

            if expert is not None and expert.get("verdict") == "pass":
                yield (_STEP_NOTIFY, MSG_DONE)
                return finalize_response_text(current["text"], project)

            signature = _issue_signature(
                current["local_issues"],
                list(critique.get("issues") or []),
                list(critique.get("missing") or []),
                list((expert or {}).get("must_fix") or []),
            )
            stagnation = stagnation + 1 if signature == prev_signature else 0
            prev_signature = signature
            stagnant = stagnation >= stagnation_limit
            timed_out = max_seconds > 0 and time.monotonic() - started >= max_seconds

            if stagnant:
                logger.info(
                    "response_pipeline stagnation project_id=%s cycle=%s "
                    "issues=%s escalated=%s",
                    project.project_id,
                    cycle,
                    sorted(signature),
                    "false" if escalated else "true",
                )
            if cycle >= max_cycles or timed_out or (stagnant and escalated):
                break

            model: str | None = None
            if stagnant:
                escalated = True
                model = self.settings.model_for("escalation")
            feedback = (
                {"role": "ExpertReviewer", **expert}
                if expert is not None
                else {"role": "LogicCritic", **critique}
            )
            yield (_STEP_NOTIFY, MSG_REVISE.format(n=cycle, total=max_cycles))
            revised = yield (
                _STEP_CALL,
                (
                    self._draft,
                    (project, lightrag_context),
                    {**draft_kwargs, "feedback": feedback, "model": model},
                ),
            )
            yield (_STEP_NOTIFY, MSG_HUMANIZE)
            revised = yield (
                _STEP_CALL,
                (self._humanize, (revised, project), {}),
            )
            revised, local = self._repair_local_issues(
                revised, project, budget_mismatch
            )
            candidates.append(
                {"text": revised, "local_issues": local, "expert_score": None}
            )

        best = _pick_best_candidate(candidates)
        if best["expert_score"] is None:
            yield (_STEP_NOTIFY, MSG_EXPERT)
            final_expert = yield (
                _STEP_CALL,
                (
                    self._expert_review,
                    (best["text"], critique, project),
                    expert_kwargs,
                ),
            )
            best["expert_score"] = int(final_expert.get("score") or 0)
        yield (_STEP_NOTIFY, format_limit_message(cycle, best["local_issues"]))
        return finalize_response_text(best["text"], project)

    def _generate_sync(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        examples: str = "",
        recent_responses: Any = None,
        progress: ProgressFn | None = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        evidence: Any | None = None,
        project_type: Any = None,
    ) -> str:
        self._last_evidence = evidence
        steps = self._pipeline_steps(
            project,
            lightrag_context,
            examples=examples,
            recent_responses=recent_responses,
            price_hint=price_hint,
            days_hint=days_hint,
            budget_mismatch=budget_mismatch,
            project_type=project_type,
        )
        sent: Any = None
        try:
            while True:
                kind, payload = steps.send(sent)
                sent = None
                if kind == _STEP_NOTIFY:
                    self._safe_progress(progress, payload)
                else:
                    fn, args, kwargs = payload
                    sent = fn(*args, **kwargs)
        except StopIteration as stop:
            return str(stop.value)

    async def generate_with_progress(
        self,
        project: ProjectFull,
        lightrag_context: str,
        *,
        notify: NotifyFn,
        examples: str = "",
        recent_responses: Any = None,
        price_hint: int | str | None = None,
        days_hint: int | None = None,
        budget_mismatch: dict[str, Any] | None = None,
        threaded: bool = True,
        evidence: Any | None = None,
        project_type: Any = None,
    ) -> str:
        self._last_evidence = evidence

        async def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            if threaded:
                return await asyncio.to_thread(fn, *args, **kwargs)
            return fn(*args, **kwargs)

        steps = self._pipeline_steps(
            project,
            lightrag_context,
            examples=examples,
            recent_responses=recent_responses,
            price_hint=price_hint,
            days_hint=days_hint,
            budget_mismatch=budget_mismatch,
            project_type=project_type,
        )
        sent: Any = None
        try:
            while True:
                kind, payload = steps.send(sent)
                sent = None
                if kind == _STEP_NOTIFY:
                    await self._safe_notify(notify, payload)
                else:
                    fn, args, kwargs = payload
                    sent = await _call(fn, *args, **kwargs)
        except StopIteration as stop:
            return str(stop.value)
