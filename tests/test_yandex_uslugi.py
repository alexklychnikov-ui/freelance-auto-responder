from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from src.adapters.yandex_uslugi import (
    YandexUslugiAdapter,
    _is_executor_cab_missing,
    _is_login_url,
    build_orders_api_url,
    is_yandex_executor_cab_chrome,
    merge_order_cards_unique,
    parse_listing_from_html,
    parse_order_from_html,
    parse_orders_api_payload,
    parse_submitted_offer_from_text,
    sanitize_yandex_order_description,
    spa_orders_fetch_headers,
)
from src.config import Settings

FIXTURES = Path(__file__).parent / "fixtures"
UUID1 = "11111111-2222-3333-4444-555555555555"
UUID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
UUID_FRESH = "a5ec3f5d-6c83-4fc6-9034-56902af9a0ab"


def test_is_login_url_passport() -> None:
    assert _is_login_url("https://passport.yandex.ru/auth")
    assert not _is_login_url("https://uslugi.yandex.ru/cab/orders")


def test_reject_executor_cab_chrome_as_description() -> None:
    chrome = (
        "Главная страница Яндекс Исполнителей Главная страница Яндекса "
        "Ваши заказы Поиск заказов Мой профиль Продвижение Подписки "
        "Настройки Уведомлений 1 Выйти из аккаунта"
    )
    assert is_yandex_executor_cab_chrome(chrome)
    assert sanitize_yandex_order_description(chrome) == ""
    real = (
        "Нужен Telegram-бот на aiogram: заявки, админка, уведомления. "
        "Бюджет до 15 000 ₽."
    )
    assert not is_yandex_executor_cab_chrome(real)
    assert sanitize_yandex_order_description(real) == real
    mixed = (
        "Ваши заказы\nПоиск заказов\nМой профиль\n"
        "Доработка сайта, сделать то чего не хватает на 3dzabor.pro, Joomla."
    )
    cleaned = sanitize_yandex_order_description(mixed)
    assert "3dzabor" in cleaned
    assert "Ваши заказы" not in cleaned


def test_is_executor_cab_missing_registration() -> None:
    assert _is_executor_cab_missing("https://uslugi.yandex.ru/registration")
    assert not _is_executor_cab_missing(
        "https://uslugi.yandex.ru/cab/orders?type=new"
    )
    assert not _is_executor_cab_missing(
        f"https://uslugi.yandex.ru/order/{UUID1}"
    )


def test_parse_listing_from_html_fixture() -> None:
    html = (FIXTURES / "yandex_cab_orders.html").read_text(encoding="utf-8")
    cards = parse_listing_from_html(html)
    ids = {c["project_id"] for c in cards}
    assert UUID1 in ids
    assert UUID2 in ids
    assert len(cards) == 2
    by_id = {c["project_id"]: c for c in cards}
    assert "Telegram" in by_id[UUID1]["title"] or "бот" in by_id[UUID1]["title"].lower()


def test_parse_order_from_html_fixture() -> None:
    html = (FIXTURES / "yandex_order_page.html").read_text(encoding="utf-8")
    raw = parse_order_from_html(html, order_id=UUID1)
    assert "Telegram" in raw["title"] or "бот" in raw["title"].lower()
    assert "aiogram" in (raw["full_description"] or "").lower()
    assert raw["desired_budget"]
    assert "15 000" in (raw["desired_budget"] or "")
    assert "₽" in (raw["desired_budget"] or "")
    # Sidebar noise must not leak into order budget.
    assert "199" not in (raw["desired_budget"] or "")
    assert "1000" not in (raw["desired_budget"] or "")
    assert "1000" not in (raw["max_budget"] or "")


def test_parse_order_negotiable_ignores_sidebar_money() -> None:
    html = (FIXTURES / "yandex_order_negotiable.html").read_text(encoding="utf-8")
    raw = parse_order_from_html(html, order_id=UUID1)
    assert "лендинг" in (raw["title"] or "").lower()
    assert raw["desired_budget"] is None
    assert raw["max_budget"] is None


def test_submit_response_manual_only() -> None:
    settings = Settings(
        openai_api_key="k",
        telegram_bot_token="t",
        telegram_chat_id="1",
        response_journal="j.xlsx",
        yandex_storage_state="data/yandex_storage.json",
        _env_file=None,
    )
    adapter = YandexUslugiAdapter(
        source_key="yandex_uslugi_it",
        listing_url="https://uslugi.yandex.ru/cab/orders",
        settings=settings,
        browser=MagicMock(),
    )
    result = adapter.submit_response(UUID1, "text", "5000")
    assert result.success is False
    assert "manual_only" in (result.message or "")


def test_parse_submitted_offer_from_fixture_text() -> None:
    html = (FIXTURES / "yandex_submitted_offer.html").read_text(encoding="utf-8")
    text = re.sub(r"<[^>]+>", "\n", html)
    text = re.sub(r"\n{2,}", "\n", text)
    snap = parse_submitted_offer_from_text(text)
    assert snap.ok
    assert snap.price == "4500"
    assert snap.description.startswith("Мария, здравствуйте!")
    assert "парсер прайсов" in snap.description
    # Structural chrome after the offer body — never part of description.
    assert "Редактировать" not in snap.description
    assert "назад" not in snap.description
    assert "Другие заказы" not in snap.description
    assert "логотип" not in snap.description
    assert "Безлимитные" not in snap.description


def test_parse_submitted_offer_cuts_at_time_ago_not_promo_copy() -> None:
    """Any order: cut at «N … назад», independent of promo / other-order titles."""
    text = (
        "Ваш отклик\nНе просмотрен\nПредложенная цена: 800 ₽\n"
        "Анна, здравствуйте! Сделаю лендинг за 3 дня.\n"
        "2 дня назад\nРедактировать\n"
        "Случайный промо-блок с любым текстом\n"
        "Другие заказы\nЗаказ про космос и единорогов\n"
    )
    snap = parse_submitted_offer_from_text(text)
    assert snap.ok
    assert snap.price == "800"
    assert snap.description.startswith("Анна, здравствуйте!")
    assert "лендинг" in snap.description
    assert "промо-блок" not in snap.description
    assert "единорогов" not in snap.description


def test_parse_submitted_offer_missing_block() -> None:
    snap = parse_submitted_offer_from_text("Нужен бот без секции отклика")
    assert not snap.ok
    assert snap.error == "block_missing"


def test_parse_orders_api_payload_fixture() -> None:
    payload = json.loads(
        (FIXTURES / "yandex_orders_api.json").read_text(encoding="utf-8")
    )
    cards, pages, total = parse_orders_api_payload(payload)
    assert pages == 32
    assert total == 315
    assert [c["project_id"] for c in cards] == [UUID_FRESH, UUID1]
    by_id = {c["project_id"]: c for c in cards}
    assert "чат-виджет" in by_id[UUID_FRESH]["title"]
    assert by_id[UUID_FRESH]["responses_count"] == 2
    assert by_id[UUID1]["responses_count"] == 0
    pub = by_id[UUID_FRESH]["published_at"]
    assert isinstance(pub, datetime)
    assert pub == datetime.fromtimestamp(1765100400, tz=timezone.utc)
    assert by_id[UUID_FRESH]["url"].endswith(f"/order/{UUID_FRESH}")


def test_build_orders_api_url_drops_region_and_sets_p() -> None:
    captured = (
        "https://uslugi.yandex.ru/api/orders?"
        "completely_moderated=1&region=63&rubric=4479&rubric=4772"
        "&type=new&with_suggested_to_me=false&p=0"
    )
    url = build_orders_api_url(
        captured_url=captured, page=1, drop_region=True
    )
    q = parse_qs(urlparse(url).query)
    assert "region" not in q
    assert q["p"] == ["1"]
    assert q["type"] == ["new"]
    assert q["rubric"] == ["4479", "4772"]
    assert q["completely_moderated"] == ["1"]

    kept = build_orders_api_url(
        captured_url=captured, page=0, drop_region=False
    )
    assert parse_qs(urlparse(kept).query)["region"] == ["63"]


def test_build_orders_api_url_from_listing_defaults() -> None:
    listing = (
        "https://uslugi.yandex.ru/cab/orders?"
        "completely_moderated=1&rubric=4479&type=new"
    )
    url = build_orders_api_url(listing_url=listing, page=2, drop_region=True)
    parsed = urlparse(url)
    assert parsed.path == "/api/orders"
    q = parse_qs(parsed.query)
    assert q["p"] == ["2"]
    assert q["rubric"] == ["4479"]
    assert q["with_suggested_to_me"] == ["false"]
    assert "region" not in q


def test_merge_order_cards_unique_stable() -> None:
    p0 = [
        {"project_id": UUID_FRESH, "title": "fresh"},
        {"project_id": UUID1, "title": "one"},
    ]
    p1 = [
        {"project_id": UUID1, "title": "dup"},
        {"project_id": UUID2, "title": "two"},
    ]
    merged = merge_order_cards_unique([p0, p1])
    assert [c["project_id"] for c in merged] == [UUID_FRESH, UUID1, UUID2]
    assert merged[1]["title"] == "one"


def test_spa_orders_fetch_headers_filters() -> None:
    hdrs = spa_orders_fetch_headers(
        {
            "Accept": "application/json",
            "x-csrf-token": "tok",
            "x-app-version": "1.2.3",
            "cookie": "secret",
            "x-expected-puid": "42",
            "x-requested-with": "XMLHttpRequest",
        }
    )
    assert "cookie" not in hdrs
    assert hdrs["x-csrf-token"] == "tok"
    assert hdrs["accept"] == "application/json"
    assert hdrs["x-expected-puid"] == "42"


def test_settings_yandex_listing_pages_defaults() -> None:
    settings = Settings(
        openai_api_key="k",
        telegram_bot_token="t",
        telegram_chat_id="1",
        response_journal="j.xlsx",
        _env_file=None,
    )
    assert settings.yandex_listing_pages == 5
    assert settings.yandex_drop_region is True
