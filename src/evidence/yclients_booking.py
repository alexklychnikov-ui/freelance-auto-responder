"""YClients widget booking → public book_services JSON (SPA empty-DOM fallback).

The booking SPA (`n{formId}.yclients.com/company/...`) often renders an empty
shell forever under plain HTTP / headless Playwright. The widget uses a
**public frontend Bearer** (same token the browser SPA sends). Override via
``YCLIENTS_WIDGET_BEARER`` if needed; default is the known public widget token.
"""

from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from src.evidence.fetcher import SourceContent

# Public frontend widget bearer (YClients B2C booking SPA). Not a secret.
DEFAULT_WIDGET_BEARER = "gtcwf654agufy25gsadh"
MAX_TEXT_CHARS = 15_000

_YCLIENTS_HOST_RE = re.compile(r"(?:^|\.)yclients\.(?:com|ru)$", re.IGNORECASE)
_FORM_SUBDOMAIN_RE = re.compile(r"^n(\d+)$", re.IGNORECASE)
_COMPANY_PATH_RE = re.compile(r"/company/(\d+)", re.IGNORECASE)

_BOOKING_FORM_URL = (
    "https://platform.yclients.com/api/v1/b2c/channel/widget/booking-form/{form_id}/"
)
_BOOK_SERVICES_URLS = (
    "https://api.yclients.ru/api/v1/book_services/{company_id}",
    (
        "https://platform.yclients.com/api/v1/b2c/booking/availability/"
        "book_services/{company_id}?without_seances=1"
    ),
)


def _widget_bearer() -> str:
    raw = (os.getenv("YCLIENTS_WIDGET_BEARER") or "").strip()
    return raw or DEFAULT_WIDGET_BEARER


def is_yclients_booking_url(url: str) -> bool:
    """True for yclients.com/ru hosts with /company/ path or n{{digits}} form subdomain."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if not host or not _YCLIENTS_HOST_RE.search(host):
        return False
    path = parsed.path or ""
    if _COMPANY_PATH_RE.search(path):
        return True
    sub = host.split(".", 1)[0]
    return bool(_FORM_SUBDOMAIN_RE.match(sub))


def extract_form_and_company(url: str) -> tuple[str | None, str | None]:
    """Return (form_id, path_company_id) from booking URL. Either may be None."""
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None, None
    host = (parsed.hostname or "").lower()
    form_id: str | None = None
    sub = host.split(".", 1)[0] if host else ""
    m_form = _FORM_SUBDOMAIN_RE.match(sub)
    if m_form:
        form_id = m_form.group(1)
    path_company: str | None = None
    m_co = _COMPANY_PATH_RE.search(parsed.path or "")
    if m_co:
        path_company = m_co.group(1)
    return form_id, path_company


def _as_mapping(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    return {}


def _pick_company_id(form_payload: dict[str, Any]) -> str | None:
    data = form_payload.get("data", form_payload)
    if not isinstance(data, dict):
        data = form_payload
    for key in ("company_id", "companyId", "id"):
        val = data.get(key)
        if val is None and key == "id":
            continue
        if val is not None and str(val).strip().isdigit():
            # Prefer explicit company_id keys; bare "id" only if named company_id missing
            if key == "id" and (
                data.get("company_id") is not None or data.get("companyId") is not None
            ):
                continue
            if key == "id":
                # booking-form "id" is usually form id, not company — skip
                continue
            return str(int(val)) if isinstance(val, float) else str(val).strip()
    # nested company object
    company = data.get("company")
    if isinstance(company, dict):
        for key in ("id", "company_id", "companyId"):
            val = company.get(key)
            if val is not None and str(val).strip().isdigit():
                return str(val).strip()
    return None


def _salon_meta(form_payload: dict[str, Any]) -> list[str]:
    data = form_payload.get("data", form_payload)
    if not isinstance(data, dict):
        data = form_payload
    lines: list[str] = []
    for key in ("title", "name", "salon_title", "company_title"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            lines.append(f"salon: {val.strip()}")
            break
    company = data.get("company")
    if isinstance(company, dict):
        for key in ("title", "name"):
            val = company.get(key)
            if isinstance(val, str) and val.strip():
                lines.append(f"company: {val.strip()}")
                break
    steps = data.get("steps") or data.get("booking_steps")
    if isinstance(steps, list) and steps:
        titles: list[str] = []
        for step in steps:
            if isinstance(step, dict):
                t = step.get("title") or step.get("name") or step.get("type")
                if t:
                    titles.append(str(t).strip())
            elif isinstance(step, str) and step.strip():
                titles.append(step.strip())
        if titles:
            lines.append("steps: " + " → ".join(titles))
    return lines


def _iter_services(services_payload: dict[str, Any]) -> list[dict[str, Any]]:
    data = services_payload.get("data", services_payload)
    if not isinstance(data, dict):
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        return []
    services = data.get("services")
    if isinstance(services, list):
        return [x for x in services if isinstance(x, dict)]
    # some payloads nest under categories
    out: list[dict[str, Any]] = []
    categories = data.get("category") or data.get("categories")
    if isinstance(categories, list):
        for cat in categories:
            if not isinstance(cat, dict):
                continue
            nested = cat.get("services")
            if isinstance(nested, list):
                for svc in nested:
                    if isinstance(svc, dict):
                        if "category_id" not in svc and cat.get("id") is not None:
                            svc = {**svc, "category_id": cat.get("id")}
                        out.append(svc)
    return out


def _format_service(svc: dict[str, Any]) -> str:
    title = (
        svc.get("title")
        or svc.get("name")
        or svc.get("service_name")
        or f"service#{svc.get('id', '?')}"
    )
    parts = [str(title).strip()]
    cat = svc.get("category_id")
    if cat is None:
        cat = svc.get("categoryId")
    if cat is not None:
        parts.append(f"category_id={cat}")
    pmin = svc.get("price_min")
    pmax = svc.get("price_max")
    if pmin is None:
        pmin = svc.get("priceMin")
    if pmax is None:
        pmax = svc.get("priceMax")
    if pmin is None and svc.get("price") is not None:
        pmin = svc.get("price")
        pmax = pmax if pmax is not None else pmin
    if pmin is not None or pmax is not None:
        parts.append(f"price_min={pmin if pmin is not None else '?'}")
        parts.append(f"price_max={pmax if pmax is not None else '?'}")
    return " | ".join(parts)


def flatten_booking_text(
    *,
    form_payload: dict[str, Any],
    services_payload: dict[str, Any],
    company_id: str,
    form_id: str | None = None,
    path_company_id: str | None = None,
    max_chars: int = MAX_TEXT_CHARS,
) -> str:
    lines: list[str] = ["YClients booking"]
    if form_id:
        lines.append(f"form_id: {form_id}")
    if path_company_id and path_company_id != company_id:
        lines.append(f"path_company_id: {path_company_id}")
    lines.append(f"company_id: {company_id}")
    lines.extend(_salon_meta(form_payload))
    services = _iter_services(services_payload)
    lines.append(f"services_count: {len(services)}")
    lines.append("services:")
    for svc in services:
        lines.append(f"- {_format_service(svc)}")
    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def _auth_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_widget_bearer()}",
        "Accept": "application/json",
        "User-Agent": "FreelanceAutoResponder-Evidence/1.0",
    }


def _get_json(
    client: httpx.Client,
    url: str,
    *,
    timeout: float,
) -> dict[str, Any] | None:
    try:
        resp = client.get(url, headers=_auth_headers(), timeout=timeout)
        if resp.status_code >= 400:
            return None
        data = resp.json()
    except Exception:
        return None
    return _as_mapping(data) or None


def fetch_yclients_booking_content(
    url: str,
    *,
    timeout: float = 30.0,
    client: httpx.Client | None = None,
) -> SourceContent | None:
    """Fetch booking-form + book_services; return SourceContent or None (fail-open)."""
    if not is_yclients_booking_url(url):
        return None
    form_id, path_company = extract_form_and_company(url)
    if not form_id and not path_company:
        return None

    owns = client is None
    http = client
    try:
        if http is None:
            http = httpx.Client(timeout=timeout, follow_redirects=True)

        form_payload: dict[str, Any] = {}
        company_id: str | None = None
        if form_id:
            form_url = _BOOKING_FORM_URL.format(form_id=form_id)
            form_payload = _get_json(http, form_url, timeout=timeout) or {}
            company_id = _pick_company_id(form_payload)

        # Prefer form company_id; path company is often wrong for services API.
        if not company_id:
            company_id = path_company
        if not company_id:
            return None

        services_payload: dict[str, Any] | None = None
        for tmpl in _BOOK_SERVICES_URLS:
            services_payload = _get_json(
                http, tmpl.format(company_id=company_id), timeout=timeout
            )
            if services_payload and _iter_services(services_payload):
                break
            if services_payload:
                # got JSON but maybe empty services — keep last and try next
                continue
        if not services_payload:
            return None

        text = flatten_booking_text(
            form_payload=form_payload,
            services_payload=services_payload,
            company_id=company_id,
            form_id=form_id,
            path_company_id=path_company,
        )
        if not text.strip():
            return None
        return SourceContent(
            final_url=url,
            status_code=200,
            content_type="application/json",
            text=text,
            error_code=None,
            method="http",
            title="YClients booking services",
        )
    except Exception:
        return None
    finally:
        if owns and http is not None:
            http.close()
