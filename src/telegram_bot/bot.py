from __future__ import annotations

import html
import logging
from typing import Any
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from src.telegram_bot.project_input import parse_project_command_arg
from src.analyzer.project_tier import resolve_acceptance_tier, tier_label
from src.config import get_settings
from src.models import GptScoreResult, PendingOffer, ProjectFull

logger = logging.getLogger(__name__)

PLATFORM_LABELS = {
    "kwork": "Kwork",
    "flru": "FL.ru",
    "telegram": "Telegram",
    "yandex_uslugi": "Яндекс Услуги",
}

SOURCE_LABELS = {
    "kwork_manual": "Kwork · ручной",
    "yandex_manual": "Яндекс · ручной",
    "flru_manual": "FL.ru · ручной",
    "tz_manual": "ТЗ · ручной",
    "yandex_uslugi_it": "Яндекс IT",
    "flru_orders": "FL.ru заказы",
}

# Short aliases — Telegram callback_data max 64 bytes (UUID project ids).
_CB_PLATFORM = {
    "yandex_uslugi": "ya",
    "kwork": "kwork",
    "flru": "flru",
    "telegram": "tg",
}
_CB_PLATFORM_REV = {v: k for k, v in _CB_PLATFORM.items()}
_CB_PLATFORM_REV.update({k: k for k in _CB_PLATFORM})

_CB_SOURCE = {
    "yandex_uslugi_it": "yai",
    "yandex_manual": "yam",
    "flru_orders": "flo",
    "flru_manual": "flm",
    "tz_manual": "tzm",
    "kwork_dev_it": "kdi",
    "kwork_design_mp": "kdm",
    "kwork_c5": "kc5",
    "kwork_c15": "kc15",
    "kwork_manual": "kwm",
}
_CB_SOURCE_REV = {v: k for k, v in _CB_SOURCE.items()}
_CB_SOURCE_REV.update({k: k for k in _CB_SOURCE})

CALLBACK_APPROVE = "approve"
CALLBACK_REJECT = "reject"
CALLBACK_JOURNAL_CONFIRM = "journal_ok"
CALLBACK_PREPARE_RETRY = "prepare_retry"
CALLBACK_REGENERATE = "regen"
CALLBACK_CORRECT = "corr"
CALLBACK_OPEN = "open"
CALLBACK_EARLY_GO = "ego"
CALLBACK_EARLY_SKIP = "esk"
CALLBACK_COMMAND_REPAIR = "cmd:repair"
CALLBACK_COMMAND_FLCHECK = "cmd:flcheck"
CALLBACK_COMMAND_FLPING = "cmd:flping"
_FL_CHECK_CALLBACKS = {
    CALLBACK_COMMAND_REPAIR,
    CALLBACK_COMMAND_FLCHECK,
    CALLBACK_COMMAND_FLPING,
}


def _chunk_text(text: str, max_len: int = 4000) -> list[str]:
    body = text.strip()
    if len(body) <= max_len:
        return [body]
    chunks: list[str] = []
    start = 0
    while start < len(body):
        end = min(start + max_len, len(body))
        if end < len(body):
            split = body.rfind("\n\n", start, end)
            if split > start + 200:
                end = split
        chunks.append(body[start:end].strip())
        start = end
    return [c for c in chunks if c]


def _project_view_url(url: str) -> str:
    base = url.rstrip("/")
    if "uslugi.yandex.ru" in base:
        return base
    if "fl.ru/projects/" in base:
        return base
    if base.endswith("/view"):
        return base
    return f"{base}/view"


def _public_button_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return url


def _callback_data(action: str, platform: str, source_key: str, project_id: str) -> str:
    p = _CB_PLATFORM.get(platform, platform)
    s = _CB_SOURCE.get(source_key, source_key)
    data = f"{action}:{p}:{s}:{project_id}"
    if len(data.encode("utf-8")) > 64:
        logger.warning("callback_data_too_long len=%s data=%s", len(data), data[:80])
    return data


def parse_callback_data(data: str) -> tuple[str, str, str, str] | None:
    parts = data.split(":", 3)
    if len(parts) != 4:
        return None
    action, platform, source_key, project_id = parts
    platform = _CB_PLATFORM_REV.get(platform, platform)
    source_key = _CB_SOURCE_REV.get(source_key, source_key)
    return action, platform, source_key, project_id


def _format_budget(value: str | None) -> str:
    if not value:
        return "—"
    text = value.strip()
    if "₽" in text:
        return text
    return f"{text} ₽"


def format_review_card(offer: PendingOffer) -> str:
    project = offer.project
    score = offer.score
    settings = get_settings()
    acceptance_tier = offer.acceptance_tier or resolve_acceptance_tier(
        project, score, settings
    )
    tier_badge = tier_label(acceptance_tier)
    platform_label = PLATFORM_LABELS.get(offer.platform, offer.platform)
    source_label = SOURCE_LABELS.get(offer.source_key, offer.source_key)
    desc_preview = (project.full_description or "")[:300]
    skills = ", ".join(score.matched_skills) if score.matched_skills else "—"
    risks = ", ".join(score.risks) if score.risks else "—"
    desired = _format_budget(project.desired_budget)
    max_b = _format_budget(project.max_budget)
    hire = project.buyer_hire_rate or "—"

    header = f"🆕 {platform_label} · {source_label}\n"
    if tier_badge:
        header += f"{tier_badge}\n"

    body = (
        f"📌 {offer.title}\n"
        f"💰 {desired} / {max_b}\n"
        f"👥 Откликов: {project.offers_count if project.offers_count is not None else '—'} · "
        f"Покупатель: {project.buyer or '—'} ({hire})\n"
        f"⏱ {project.time_left or '—'}\n"
    )
    if offer.url:
        body += f"🔗 {offer.url}\n"
    if getattr(project, "requires_paid_response", None) is True:
        body += "\n⚠️ Нужен платный отклик (заказ без «Для всех»)\n"
    if offer.budget_ceiling_warning:
        body += f"\n{offer.budget_ceiling_warning}\n"
    body += (
        f"\n📊 Оценка GPT: {score.score}/10 — {score.reason}\n"
        f"✅ Стек: {skills}\n"
        f"⚠️ Риски: {risks}\n\n"
        f"📝 Кратко:\n{desc_preview}"
    )
    return header + body


def build_early_listing_keyboard(
    platform: str, source_key: str, project_id: str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Откликнуться",
                    callback_data=_callback_data(
                        CALLBACK_EARLY_GO, platform, source_key, project_id
                    ),
                ),
                InlineKeyboardButton(
                    text="⏭ Пропустить",
                    callback_data=_callback_data(
                        CALLBACK_EARLY_SKIP, platform, source_key, project_id
                    ),
                ),
            ]
        ]
    )


def build_start_command_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🛠 /repair",
                    callback_data=CALLBACK_COMMAND_REPAIR,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔎 /flcheck",
                    callback_data=CALLBACK_COMMAND_FLCHECK,
                ),
                InlineKeyboardButton(
                    text="📡 /flping",
                    callback_data=CALLBACK_COMMAND_FLPING,
                ),
            ],
        ]
    )


def build_review_keyboard(offer: PendingOffer) -> InlineKeyboardMarkup:
    p, s, pid = offer.platform, offer.source_key, offer.project_id
    public_url = _public_button_url(offer.url)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✅ Откликнуть",
                callback_data=_callback_data(CALLBACK_APPROVE, p, s, pid),
            ),
            InlineKeyboardButton(
                text="❌ Пропустить",
                callback_data=_callback_data(CALLBACK_REJECT, p, s, pid),
            ),
        ],
    ]
    if public_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👁 Открыть",
                    url=public_url,
                ),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_journal_confirm_keyboard(offer: PendingOffer) -> InlineKeyboardMarkup:
    p, s, pid = offer.platform, offer.source_key, offer.project_id
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подтвердить отклик",
                    callback_data=_callback_data(CALLBACK_JOURNAL_CONFIRM, p, s, pid),
                ),
                InlineKeyboardButton(
                    text="🔄 Перегенерировать",
                    callback_data=_callback_data(CALLBACK_REGENERATE, p, s, pid),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ Корректировка",
                    callback_data=_callback_data(CALLBACK_CORRECT, p, s, pid),
                ),
                InlineKeyboardButton(
                    text="❌ Пропустить",
                    callback_data=_callback_data(CALLBACK_REJECT, p, s, pid),
                ),
            ],
        ]
    )


def build_prepare_retry_keyboard(offer: PendingOffer) -> InlineKeyboardMarkup:
    p, s, pid = offer.platform, offer.source_key, offer.project_id
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔄 Заполнить форму снова",
                    callback_data=_callback_data(CALLBACK_PREPARE_RETRY, p, s, pid),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="👁 Открыть проект",
                    url=_project_view_url(offer.url),
                ),
            ],
        ]
    )


def build_manual_copy_keyboard(offer: PendingOffer) -> InlineKeyboardMarkup:
    """Regenerate + journal confirm for manual-copy platforms."""
    p, s, pid = offer.platform, offer.source_key, offer.project_id
    public_url = _public_button_url(offer.url)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="✅ Подтвердить отклик",
                callback_data=_callback_data(CALLBACK_JOURNAL_CONFIRM, p, s, pid),
            ),
            InlineKeyboardButton(
                text="🔄 Перегенерировать",
                callback_data=_callback_data(CALLBACK_REGENERATE, p, s, pid),
            ),
        ],
        [
            InlineKeyboardButton(
                text="✏️ Корректировка",
                callback_data=_callback_data(CALLBACK_CORRECT, p, s, pid),
            ),
            InlineKeyboardButton(
                text="❌ Пропустить",
                callback_data=_callback_data(CALLBACK_REJECT, p, s, pid),
            ),
        ],
    ]
    if public_url:
        open_label = (
            "👁 Открыть заказ"
            if offer.platform == "yandex_uslugi"
            else "👁 Открыть проект"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text=open_label,
                    url=_project_view_url(public_url),
                ),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_yandex_manual_keyboard(offer: PendingOffer) -> InlineKeyboardMarkup:
    return build_manual_copy_keyboard(offer)


class TelegramReviewBot:
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        bot: Bot | None = None,
    ) -> None:
        self.chat_id = chat_id
        self._bot = bot or Bot(
            token=token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self._dp = Dispatcher()
        self._tz_awaiting_chats: set[str] = set()
        self._corr_awaiting: dict[str, tuple[str, str, str]] = {}

    @property
    def bot(self) -> Bot:
        return self._bot

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dp

    def set_correct_awaiting(
        self, chat_id: str, platform: str, source_key: str, project_id: str
    ) -> None:
        self._corr_awaiting[str(chat_id)] = (platform, source_key, project_id)

    def clear_correct_awaiting(self, chat_id: str) -> None:
        self._corr_awaiting.pop(str(chat_id), None)

    def register_handlers(
        self,
        on_approve: Any,
        on_reject: Any,
        on_response_text: Any | None = None,
        on_export_journal: Any | None = None,
        on_scan_report: Any | None = None,
        on_fl_check: Any | None = None,
        on_notebook_sync: Any | None = None,
        on_journal_confirm: Any | None = None,
        on_prepare_retry: Any | None = None,
        on_regenerate: Any | None = None,
        on_correct: Any | None = None,
        on_correct_instruction: Any | None = None,
        on_manual_project: Any | None = None,
        on_force_project: Any | None = None,
        on_kwork_toggle: Any | None = None,
        on_manual_tz: Any | None = None,
        on_early_go: Any | None = None,
        on_early_skip: Any | None = None,
    ) -> None:
        @self._dp.callback_query(F.data.startswith(f"{CALLBACK_APPROVE}:"))
        async def handle_approve(callback: CallbackQuery) -> None:
            parsed = parse_callback_data(callback.data or "")
            if not parsed:
                await callback.answer("Некорректный callback")
                return
            _, platform, source_key, project_id = parsed
            await on_approve(platform, source_key, project_id, callback)

        @self._dp.callback_query(F.data.startswith(f"{CALLBACK_REJECT}:"))
        async def handle_reject(callback: CallbackQuery) -> None:
            parsed = parse_callback_data(callback.data or "")
            if not parsed:
                await callback.answer("Некорректный callback")
                return
            _, platform, source_key, project_id = parsed
            await on_reject(platform, source_key, project_id, callback)

        if on_early_go is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_EARLY_GO}:"))
            async def handle_early_go(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                _, platform, source_key, project_id = parsed
                await on_early_go(platform, source_key, project_id, callback)

        if on_early_skip is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_EARLY_SKIP}:"))
            async def handle_early_skip(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                _, platform, source_key, project_id = parsed
                await on_early_skip(platform, source_key, project_id, callback)

        if on_journal_confirm is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_JOURNAL_CONFIRM}:"))
            async def handle_journal_confirm(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                if callback.message:
                    self.clear_correct_awaiting(str(callback.message.chat.id))
                _, platform, source_key, project_id = parsed
                await on_journal_confirm(platform, source_key, project_id, callback)

        if on_prepare_retry is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_PREPARE_RETRY}:"))
            async def handle_prepare_retry(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                _, platform, source_key, project_id = parsed
                await callback.answer("Повторяю заполнение формы…")
                await on_prepare_retry(platform, source_key, project_id, callback)

        if on_regenerate is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_REGENERATE}:"))
            async def handle_regenerate(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                if callback.message:
                    self.clear_correct_awaiting(str(callback.message.chat.id))
                _, platform, source_key, project_id = parsed
                await callback.answer("Перегенерирую отклик…")
                await on_regenerate(platform, source_key, project_id, callback)

        if on_correct is not None:

            @self._dp.callback_query(F.data.startswith(f"{CALLBACK_CORRECT}:"))
            async def handle_correct(callback: CallbackQuery) -> None:
                parsed = parse_callback_data(callback.data or "")
                if not parsed:
                    await callback.answer("Некорректный callback")
                    return
                _, platform, source_key, project_id = parsed
                await on_correct(platform, source_key, project_id, callback)

        @self._dp.callback_query(F.data.in_(_FL_CHECK_CALLBACKS))
        async def handle_fl_check_callback(callback: CallbackQuery) -> None:
            if callback.message is None:
                await callback.answer("Сообщение команды недоступно")
                return
            if str(callback.message.chat.id) != self.chat_id:
                await callback.answer("Недоступно", show_alert=True)
                return
            if on_fl_check is None:
                await callback.answer("Команда недоступна", show_alert=True)
                return
            repair = callback.data == CALLBACK_COMMAND_REPAIR
            await callback.answer(
                "Запускаю recovery FL.ru…"
                if repair
                else "Запускаю проверку FL.ru…"
            )
            await on_fl_check(callback.message, repair=repair)

        @self._dp.message(Command("start"))
        async def handle_start(message: Message) -> None:
            self._tz_awaiting_chats.discard(str(message.chat.id))
            self.clear_correct_awaiting(str(message.chat.id))
            await message.answer(
                "Freelance Auto-Responder\n"
                "Kwork: карточка → автозаполнение формы (VPS).\n"
                "Яндекс / FL.ru: карточка → текст в TG → копируй вручную.\n"
                "\nКоманды:\n"
                "/start — показывает эту справку и кнопки быстрой проверки FL.ru. "
                "Используй, чтобы вспомнить доступные действия.\n"
                "/project &lt;id/URL&gt; — вручную загружает проект Kwork, Яндекс Услуг "
                "или FL.ru и запускает обычную обработку. Используй для конкретного "
                "заказа вне ожидания планового скана.\n"
                "/force &lt;id/URL&gt; — обрабатывает проект мимо фильтра стека и score "
                "и отправляет карточку на ревью. Используй, когда обычный фильтр "
                "отклонил нужный заказ.\n"
                "/tz &lt;текст&gt; — создаёт ручной проект прямо из текста ТЗ без ссылки. "
                "Используй для заказа из переписки или другого источника.\n"
                "/kworkoff — ставит автоматический Kwork-пайплайн на паузу. "
                "Используй, чтобы временно остановить сканирование и обработку Kwork.\n"
                "/kworkon — снимает паузу и возобновляет Kwork-пайплайн. "
                "Используй после устранения проблемы или завершения ручных работ.\n"
                "/repair — попытка восстановления FL.ru: strip __ddg + scan "
                "(auth_fetch→auth_http/proxy) + mark_platform_up. "
                "Используй после WAF / Failed to fetch.\n"
                "/flcheck — диагностика: проверяет авторизацию, auth_fetch и early "
                "scan FL.ru, затем сообщает причину сбоя (без strip).\n"
                "/flping — та же диагностика FL.ru, что /flcheck. "
                "Короткий alias для быстрой проверки.\n"
                "/journal — синхронизирует журнал откликов и присылает актуальный "
                "Excel-файл. Используй после подготовки или отправки откликов.\n"
                "/journal_sync — alias команды /journal с тем же результатом. "
                "Используй в старых сценариях и автоматизациях.\n"
                "/notebook [N] — создаёт задачу обновления Google Notebook/таблицы "
                "за последние N дней. Используй для внеплановой синхронизации.\n"
                "/report — показывает последние отчёты сканирования, статистику "
                "и ошибки площадок. Используй для быстрой проверки состояния системы.",
                reply_markup=build_start_command_keyboard(),
            )

        if on_manual_tz is not None:

            @self._dp.message(Command("tz"))
            async def handle_tz_command(message: Message) -> None:
                if str(message.chat.id) != self.chat_id:
                    return
                self.clear_correct_awaiting(str(message.chat.id))
                parts = (message.text or "").split(maxsplit=1)
                if len(parts) >= 2 and parts[1].strip():
                    await on_manual_tz(message, parts[1].strip())
                    return
                self._tz_awaiting_chats.add(str(message.chat.id))
                await message.answer(
                    "Пришли текст ТЗ следующим сообщением (без ссылки).\n"
                    "Или сразу: /tz полный текст заказа"
                )

        if on_manual_project is not None:

            @self._dp.message(Command("project"))
            async def handle_project_command(message: Message) -> None:
                if str(message.chat.id) != self.chat_id:
                    return
                self._tz_awaiting_chats.discard(str(message.chat.id))
                self.clear_correct_awaiting(str(message.chat.id))
                parts = (message.text or "").split(maxsplit=1)
                if len(parts) < 2:
                    await message.answer(
                        "Пришли ссылку или id Kwork:\n"
                        "/project https://kwork.ru/projects/123456/view\n"
                        "/project 3266288\n"
                        "/project https://uslugi.yandex.ru/order/UUID\n"
                        "/project https://www.fl.ru/projects/5514790/..."
                    )
                    return
                parsed = parse_project_command_arg(parts[1])
                if not parsed:
                    await message.answer(
                        "Не распознал ссылку Kwork, Яндекс Услуги или FL.ru"
                    )
                    return
                project_id, platform = parsed
                await on_manual_project(message, project_id, platform)

        if on_force_project is not None:

            @self._dp.message(Command("force"))
            async def handle_force_command(message: Message) -> None:
                if str(message.chat.id) != self.chat_id:
                    return
                self._tz_awaiting_chats.discard(str(message.chat.id))
                self.clear_correct_awaiting(str(message.chat.id))
                parts = (message.text or "").split(maxsplit=1)
                if len(parts) < 2:
                    await message.answer(
                        "⚡ Force — загрузка проекта <b>мимо фильтра стека/score</b>, "
                        "далее карточка на ревью в TG.\n\n"
                        "Примеры:\n"
                        "/force 3266288\n"
                        "/force https://kwork.ru/projects/3266288/view\n"
                        "/force https://uslugi.yandex.ru/order/UUID\n"
                        "/force https://www.fl.ru/projects/5514790/...",
                        parse_mode="HTML",
                    )
                    return
                parsed = parse_project_command_arg(parts[1])
                if not parsed:
                    await message.answer(
                        "Не распознал id/ссылку Kwork, Яндекс Услуги или FL.ru"
                    )
                    return
                project_id, platform = parsed
                await on_force_project(message, project_id, platform)

        if on_kwork_toggle is not None:

            @self._dp.message(Command("kworkoff"))
            async def handle_kworkoff_command(message: Message) -> None:
                if str(message.chat.id) != self.chat_id:
                    return
                self._tz_awaiting_chats.discard(str(message.chat.id))
                self.clear_correct_awaiting(str(message.chat.id))
                await on_kwork_toggle(message, True)

            @self._dp.message(Command("kworkon"))
            async def handle_kworkon_command(message: Message) -> None:
                if str(message.chat.id) != self.chat_id:
                    return
                self._tz_awaiting_chats.discard(str(message.chat.id))
                self.clear_correct_awaiting(str(message.chat.id))
                await on_kwork_toggle(message, False)

        @self._dp.message(Command("report"))
        async def handle_report(message: Message) -> None:
            self._tz_awaiting_chats.discard(str(message.chat.id))
            self.clear_correct_awaiting(str(message.chat.id))
            if on_scan_report is None:
                return
            await on_scan_report(message)

        @self._dp.message(Command("repair", "flcheck", "flping"))
        async def handle_fl_check(message: Message) -> None:
            if str(message.chat.id) != self.chat_id:
                return
            self._tz_awaiting_chats.discard(str(message.chat.id))
            self.clear_correct_awaiting(str(message.chat.id))
            if on_fl_check is None:
                return
            raw_cmd = (message.text or "").split(maxsplit=1)[0].lstrip("/")
            cmd = raw_cmd.split("@", 1)[0].lower()
            await on_fl_check(message, repair=(cmd == "repair"))

        @self._dp.message(Command("journal", "journal_sync"))
        async def handle_journal_sync(message: Message) -> None:
            self._tz_awaiting_chats.discard(str(message.chat.id))
            self.clear_correct_awaiting(str(message.chat.id))
            if on_export_journal is None:
                return
            await on_export_journal(message)

        @self._dp.message(Command("notebook"))
        async def handle_notebook(message: Message) -> None:
            self._tz_awaiting_chats.discard(str(message.chat.id))
            self.clear_correct_awaiting(str(message.chat.id))
            if on_notebook_sync is None:
                return
            if str(message.chat.id) != self.chat_id:
                return
            parts = (message.text or "").split()
            days = 10
            if len(parts) >= 2:
                try:
                    days = int(parts[1])
                except ValueError:
                    await message.answer("Формат: /notebook [N] где N=1..90")
                    return
            days = max(1, min(days, 90))
            await on_notebook_sync(message, days)

        if on_response_text is not None or on_correct_instruction is not None:

            @self._dp.message(F.text)
            async def handle_text_message(message: Message) -> None:
                if message.text and message.text.startswith("/"):
                    return
                if on_correct_instruction is not None and message.text:
                    chat_key = str(message.chat.id)
                    pending = self._corr_awaiting.get(chat_key)
                    if pending is not None:
                        platform, source_key, project_id = pending
                        await on_correct_instruction(
                            message,
                            platform,
                            source_key,
                            project_id,
                            message.text.strip(),
                        )
                        return
                if on_manual_tz is not None and message.text:
                    chat_key = str(message.chat.id)
                    if chat_key in self._tz_awaiting_chats:
                        parsed = parse_project_command_arg(message.text)
                        self._tz_awaiting_chats.discard(chat_key)
                        if parsed is None:
                            await on_manual_tz(message, message.text.strip())
                            return
                if on_manual_project is not None and message.text:
                    parsed = parse_project_command_arg(message.text)
                    if parsed:
                        project_id, platform = parsed
                        await on_manual_project(message, project_id, platform)
                        return
                if on_response_text is not None:
                    await on_response_text(message)

    async def send_review_card(self, offer: PendingOffer) -> int:
        text = format_review_card(offer)
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_markup=build_review_keyboard(offer),
            disable_web_page_preview=True,
        )
        return msg.message_id

    async def send_offer_link(self, offer: PendingOffer) -> int:
        safe_title = html.escape(offer.title, quote=False)
        if offer.url:
            view_url = html.escape(_project_view_url(offer.url), quote=True)
            text = f"✍️ <b>Черновик отклика</b> · {safe_title}\n🔗 {view_url}"
        else:
            text = f"✍️ <b>Черновик отклика</b> · {safe_title}"
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            disable_web_page_preview=True,
        )
        return msg.message_id

    async def send_form_prepared_ready(
        self,
        offer: PendingOffer,
        *,
        price: str,
        delivery_days: int,
        offer_url: str,
        deadline_manual: bool = False,
    ) -> int:
        safe_title = html.escape(offer.title, quote=False)
        text = (
            f"✅ <b>Форма заполнена на Kwork</b> (без отправки)\n"
            f"{safe_title}\n"
            f"Цена: {html.escape(str(price))} ₽ · {delivery_days} дн.\n"
            f"🔗 {html.escape(offer_url, quote=True)}\n"
            "Открой ссылку <b>под тем же аккаунтом Kwork</b>, что на VPS.\n"
            "Проверь форму и нажми «Предложить» на Kwork.\n"
            "Затем <b>Подтвердить отклик</b> — запись в Excel.\n"
            "Или <b>Перегенерировать</b> — новый текст + заполнение формы заново.\n"
            "Или <b>Пропустить</b> — не откликаться."
        )
        if deadline_manual:
            text += "\n⚠️ Срок в форме — выбери вручную в dropdown"
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_markup=build_journal_confirm_keyboard(offer),
            disable_web_page_preview=True,
        )
        return msg.message_id

    async def send_prepare_retry(
        self,
        offer: PendingOffer,
        *,
        error: str,
    ) -> int:
        safe_title = html.escape(offer.title, quote=False)
        safe_error = html.escape(error[:1200], quote=False)
        text = (
            f"⚠️ <b>Форма не заполнена:</b> {safe_title}\n"
            f"{safe_error}\n\n"
            "Нажми <b>«Заполнить форму снова»</b> ниже — повторю автозаполнение на Kwork."
        )
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_markup=build_prepare_retry_keyboard(offer),
            disable_web_page_preview=True,
        )
        return msg.message_id

    async def send_prepared_offer_details(
        self,
        offer: PendingOffer,
        *,
        response_text: str,
        price: str,
        delivery_days: int,
        deadline_manual: bool = False,
    ) -> None:
        view = _project_view_url(offer.url)
        safe_title = html.escape(offer.title, quote=False)
        header = (
            f"✅ <b>Данные для отклика</b>\n"
            f"📌 {safe_title}\n"
            f"💰 {html.escape(str(price))} ₽ · {delivery_days} дн.\n"
            f"🔗 {html.escape(view, quote=True)}\n\n"
            "Открой заказ → <b>Предложить услугу</b> → вставь текст, цену и срок.\n"
            "<i>Автозаполнение на VPS не переносится в твой браузер.</i>"
        )
        if deadline_manual:
            header += "\n⚠️ Срок в dropdown — выбери вручную"
        await self._bot.send_message(
            chat_id=self.chat_id,
            text=header,
            disable_web_page_preview=True,
        )
        for i, chunk in enumerate(_chunk_text(response_text)):
            label = "📝 Текст для поля «Описание»:" if i == 0 else "📝 (продолжение)"
            await self._bot.send_message(
                chat_id=self.chat_id,
                text=f"{label}\n\n{chunk}",
                parse_mode=None,
            )

    async def send_manual_copy(
        self,
        offer: PendingOffer,
        *,
        response_text: str,
        price: str,
        delivery_days: int,
        project_url: str,
        soft_limit: int = 10,
    ) -> int:
        label = PLATFORM_LABELS.get(offer.platform, offer.platform)
        safe_title = html.escape(offer.title, quote=False)
        hint = (
            "Скопируй отклик в Яндекс Услуги вручную."
            if offer.platform == "yandex_uslugi"
            else "Скопируй отклик на площадку вручную."
            if offer.platform == "telegram"
            else "Скопируй отклик на FL.ru вручную (кнопка «Откликнуться»)."
        )
        link_line = (
            f"🔗 {html.escape(project_url, quote=True)}\n\n" if project_url else "\n"
        )
        header = (
            f"📋 <b>{label} — скопируй вручную</b>\n"
            f"📌 {safe_title}\n"
            f"💰 {html.escape(str(price))} ₽ · {delivery_days} дн.\n"
            f"{link_line}"
            f"{hint} Лимит ~{soft_limit}/сутки.\n"
            "Затем <b>Подтвердить отклик</b> — запись в Excel.\n"
            "Или <b>Перегенерировать</b> — новый текст.\n"
            "Или <b>Пропустить</b> — не откликаться."
        )
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=header,
            disable_web_page_preview=True,
        )
        chunks = _chunk_text(response_text)
        last_i = len(chunks) - 1
        text_msg_id = msg.message_id
        for i, chunk in enumerate(chunks):
            link_suffix = f"\n🔗 {project_url}" if project_url else ""
            if i == 0:
                label_txt = (
                    f"📝 Текст отклика\n"
                    f"📌 {offer.title}"
                    f"{link_suffix}\n"
                    f"———"
                )
            else:
                label_txt = (
                    f"📝 (продолжение)\n"
                    f"📌 {offer.title}"
                    f"{link_suffix}\n"
                    f"———"
                )
            # Buttons on the last text chunk — that's what you read/copy.
            kb = build_manual_copy_keyboard(offer) if i == last_i else None
            text_msg = await self._bot.send_message(
                chat_id=self.chat_id,
                text=f"{label_txt}\n\n{chunk}",
                parse_mode=None,
                reply_markup=kb,
            )
            text_msg_id = text_msg.message_id
        return text_msg_id

    async def send_yandex_manual_copy(
        self,
        offer: PendingOffer,
        *,
        response_text: str,
        price: str,
        delivery_days: int,
        order_url: str,
        soft_limit: int = 7,
    ) -> int:
        return await self.send_manual_copy(
            offer,
            response_text=response_text,
            price=price,
            delivery_days=delivery_days,
            project_url=order_url,
            soft_limit=soft_limit,
        )

    async def mark_journal_confirmed(self, callback: CallbackQuery) -> None:
        if callback.message is None:
            return
        base = callback.message.text or callback.message.caption or ""
        await callback.message.edit_text(
            f"{base}\n\n📒 Записано в журнал",
            reply_markup=None,
            parse_mode=None,
            disable_web_page_preview=True,
        )

    async def mark_review_skipped(self, callback: CallbackQuery) -> None:
        if callback.message is None:
            return
        base = callback.message.text or callback.message.caption or ""
        await callback.message.edit_text(
            f"{base}\n\n❌ Пропущено",
            reply_markup=None,
            parse_mode=None,
            disable_web_page_preview=True,
        )

    async def mark_review_approved(self, callback: CallbackQuery) -> None:
        if callback.message is None:
            return
        base = callback.message.text or callback.message.caption or ""
        await callback.message.edit_text(
            f"{base}\n\n✅ Готовлю данные для отклика",
            reply_markup=None,
            parse_mode=None,
            disable_web_page_preview=True,
        )

    async def notify(self, text: str) -> None:
        await self._bot.send_message(chat_id=self.chat_id, text=text)

    async def notify_early_listing(
        self,
        *,
        platform: str,
        source_key: str,
        project_id: str,
        title: str,
        offers: int | None,
        url: str,
        requires_paid_response: bool | None = None,
    ) -> int | None:
        offers_text = str(offers) if offers is not None else "—"
        label = PLATFORM_LABELS.get(platform, platform)
        paid_line = ""
        if requires_paid_response is True:
            paid_line = "\n⚠️ Нужен платный отклик (не «Для всех»)"
        text = (
            f"⚡ Новый {label}\n"
            f"<b>{html.escape(title)}</b>\n"
            f"Откликов: {html.escape(offers_text)}\n"
            f"Источник: {html.escape(source_key)}\n"
            f"{html.escape(url)}"
            f"{paid_line}"
        )
        msg = await self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_markup=build_early_listing_keyboard(
                platform, source_key, project_id
            ),
            disable_web_page_preview=True,
        )
        return getattr(msg, "message_id", None)

    async def edit_early_listing_result(
        self,
        message_id: int,
        *,
        platform: str = "kwork",
        title: str,
        offers: int | None,
        source_key: str,
        url: str,
        footer: str,
    ) -> None:
        offers_text = str(offers) if offers is not None else "—"
        label = PLATFORM_LABELS.get(platform, platform)
        text = (
            f"⚡ Новый {label}\n"
            f"<b>{html.escape(title)}</b>\n"
            f"Откликов: {html.escape(offers_text)}\n"
            f"Источник: {html.escape(source_key)}\n"
            f"{html.escape(url)}\n\n"
            f"{html.escape(footer)}"
        )
        await self._bot.edit_message_text(
            chat_id=self.chat_id,
            message_id=message_id,
            text=text,
            reply_markup=None,
            disable_web_page_preview=True,
        )

    async def send_photo(self, image: bytes, caption: str) -> None:
        await self._bot.send_photo(
            chat_id=self.chat_id,
            photo=BufferedInputFile(image, filename="kwork-form.png"),
            caption=caption,
        )

    async def send_document(self, path: str, caption: str | None = None) -> None:
        await self._bot.send_document(
            chat_id=self.chat_id,
            document=FSInputFile(path),
            caption=caption,
        )

    async def run_polling(self) -> None:
        await self._dp.start_polling(self._bot)

    async def close(self) -> None:
        await self._bot.session.close()
