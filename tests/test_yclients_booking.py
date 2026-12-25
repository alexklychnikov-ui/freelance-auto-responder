from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

import httpx

from src.evidence.collector import EvidenceService, _resolve_browser_fallback
from src.evidence.fetcher import SourceContent
from src.evidence.yclients_booking import (
    DEFAULT_WIDGET_BEARER,
    extract_form_and_company,
    fetch_yclients_booking_content,
    flatten_booking_text,
    is_yclients_booking_url,
)
from src.models import ProjectFull


BOOKING_URL = "https://n2275524.yclients.com/company/19754467/personal/select-services"
SERVICE_TITLE = "Мужская стрижка"


def test_detect_yclients_booking_urls() -> None:
    assert is_yclients_booking_url(BOOKING_URL) is True
    assert is_yclients_booking_url(
        "https://n1091550.yclients.com/company/1"
    ) is True
    assert is_yclients_booking_url("https://b123.yclients.ru/company/9") is True
    assert is_yclients_booking_url("https://n99.yclients.ru/") is True
    assert is_yclients_booking_url("https://example.com/company/1") is False
    assert is_yclients_booking_url("https://yclients.com/") is False
    assert is_yclients_booking_url("https://app.yclients.com/") is False


def test_extract_form_and_company() -> None:
    form_id, company = extract_form_and_company(BOOKING_URL)
    assert form_id == "2275524"
    assert company == "19754467"


def test_flatten_includes_service_title() -> None:
    text = flatten_booking_text(
        form_payload={"data": {"title": "Салон Тест", "company_id": 1975467}},
        services_payload={
            "data": {
                "services": [
                    {
                        "id": 1,
                        "title": SERVICE_TITLE,
                        "category_id": 10,
                        "price_min": 500,
                        "price_max": 900,
                    }
                ]
            }
        },
        company_id="1975467",
        form_id="2275524",
        path_company_id="19754467",
    )
    assert SERVICE_TITLE in text
    assert "company_id: 1975467" in text
    assert "path_company_id: 19754467" in text
    assert "category_id=10" in text
    assert "price_min=500" in text


def test_fetch_yclients_booking_content_mocked() -> None:
    form_json = {"data": {"company_id": 1975467, "title": "Demo Salon"}}
    services_json = {
        "data": {
            "services": [
                {
                    "title": SERVICE_TITLE,
                    "category_id": 42,
                    "price_min": 1000,
                    "price_max": 1500,
                }
            ]
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        auth = request.headers.get("Authorization", "")
        assert auth == f"Bearer {DEFAULT_WIDGET_BEARER}"
        if "booking-form/2275524" in url:
            return httpx.Response(200, json=form_json)
        if "book_services/1975467" in url:
            return httpx.Response(200, json=services_json)
        return httpx.Response(404, json={"error": "nope"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        out = fetch_yclients_booking_content(BOOKING_URL, client=client, timeout=5.0)

    assert out is not None
    assert out.error_code is None
    assert out.method == "http"
    assert out.text is not None
    assert SERVICE_TITLE in out.text
    assert "1975467" in out.text


def test_fetch_yclients_fail_open_on_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as client:
        assert fetch_yclients_booking_content(BOOKING_URL, client=client) is None
        assert (
            fetch_yclients_booking_content("https://example.com/", client=client)
            is None
        )


def test_collect_yclients_uses_booking_api_when_http_empty() -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="yc-1",
        url="https://kwork.ru/projects/yc-1",
        title="Парсер yclients услуг",
        full_description=f"Нужен парсер прайса {BOOKING_URL}",
    )
    http_empty = SourceContent(
        final_url=BOOKING_URL,
        status_code=200,
        content_type="text/html",
        text=None,
        error_code="empty_content",
        method="http",
    )
    yc_ok = SourceContent(
        final_url=BOOKING_URL,
        status_code=200,
        content_type="application/json",
        text=f"YClients booking\nservices:\n- {SERVICE_TITLE} | price_min=500",
        error_code=None,
        method="http",
        title="YClients booking services",
    )
    with (
        patch("src.evidence.collector.fetch_url", return_value=http_empty),
        patch(
            "src.evidence.collector.fetch_yclients_booking_content",
            return_value=yc_ok,
        ) as m_yc,
        patch("src.evidence.collector.fetch_with_browser") as m_browser,
    ):
        bundle = EvidenceService().collect(
            project,
            fetch=True,
            max_urls=1,
            use_browser_fallback=False,
            recon_max_pages=0,
        )

    m_yc.assert_called()
    m_browser.assert_not_called()
    verified = [s for s in bundle.sources if s.status == "verified"]
    assert len(verified) == 1
    assert verified[0].fetch_method == "http"
    assert SERVICE_TITLE in (yc_ok.text or "")
    assert verified[0].content_hash == hashlib.sha256(
        (yc_ok.text or "").encode("utf-8")
    ).hexdigest()
    assert bundle.status in ("complete", "partial")


def test_collect_non_yclients_unchanged_no_yclients_helper() -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="plain-1",
        url="https://kwork.ru/projects/plain-1",
        title="Обычный сайт",
        full_description="Смотри https://spa-shell.example.com/",
    )
    http_empty = SourceContent(
        final_url="https://spa-shell.example.com/",
        status_code=200,
        content_type="text/html",
        text=None,
        error_code="empty_content",
        method="http",
    )
    with (
        patch("src.evidence.collector.fetch_url", return_value=http_empty),
        patch(
            "src.evidence.collector.fetch_yclients_booking_content",
        ) as m_yc,
        patch("src.evidence.collector.fetch_with_browser") as m_browser,
    ):
        bundle = EvidenceService().collect(
            project,
            fetch=True,
            max_urls=1,
            use_browser_fallback=False,
            recon_max_pages=0,
        )

    m_yc.assert_not_called()
    m_browser.assert_not_called()
    assert bundle.sources[0].status == "unavailable"
    assert bundle.sources[0].error_code == "empty_content"


def test_resolve_browser_fallback_from_settings() -> None:
    settings = MagicMock()
    settings.evidence_browser_fallback = True
    assert _resolve_browser_fallback(None, settings) is True
    settings.evidence_browser_fallback = False
    assert _resolve_browser_fallback(None, settings) is False
    assert _resolve_browser_fallback(True, settings) is True
    assert _resolve_browser_fallback(False, settings) is False
    assert _resolve_browser_fallback(None, None) is True


def test_collect_settings_enables_browser_fallback() -> None:
    project = ProjectFull(
        platform="kwork",
        source_key="kwork_dev_it",
        project_id="spa-settings",
        url="https://kwork.ru/projects/spa-settings",
        title="SPA",
        full_description="Сайт https://spa-shell.example.com/",
    )
    http_empty = SourceContent(
        final_url="https://spa-shell.example.com/",
        status_code=200,
        content_type="text/html",
        text=None,
        error_code="empty_content",
        method="http",
    )
    browser_ok = SourceContent(
        final_url="https://spa-shell.example.com/",
        status_code=200,
        content_type="text/html",
        text="Заголовок страницы и достаточно текста для verified source content here",
        error_code=None,
        method="browser",
    )
    settings = MagicMock()
    settings.evidence_browser_fallback = True
    settings.evidence_max_urls = 3
    settings.evidence_timeout_seconds = 30.0
    settings.evidence_recon_max_pages = 0

    with (
        patch("src.evidence.collector.fetch_url", return_value=http_empty),
        patch(
            "src.evidence.collector.fetch_with_browser",
            return_value=browser_ok,
        ) as m_browser,
    ):
        bundle = EvidenceService().collect(
            project,
            settings=settings,
            fetch=True,
            max_urls=1,
            recon_max_pages=0,
            # use_browser_fallback left as None → from settings
        )

    m_browser.assert_called()
    assert any(s.fetch_method == "browser" for s in bundle.sources)
