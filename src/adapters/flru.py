"""FL.ru adapter — scan + read only (manual reply MVP, like Yandex Uslugi)."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from src.adapters.flru_urls import (
    FLRU_ORIGIN,
    ensure_flru_for_all,
    flru_listing_page_url,
    flru_project_url,
)
from src.browser.base import BrowserClient
from src.browser.factory import close_browser_client, get_browser_client
from src.config import Settings
from src.models import ProjectFull, ProjectPreview, ReplyEvent, SubmitResult

logger = logging.getLogger(__name__)

_PROJECT_ID_RE = re.compile(r"^\d{5,9}$")

# Logged-in project HTML: paid modal vs «Для всех» / no-pay badge.
_PAID_RESPONSE_RE = re.compile(
    r"купить\s*1\s*отклик|покупать\s+отклики\s+только\s+пакетами|"
    r"вы\s+можете\s+купить\s+\d+\s+отклик",
    re.I,
)
_FREE_RESPONSE_RE = re.compile(
    r"не\s+требуется\s+оплат|"
    r"опци(?:я|и)\s*[«\"]?\s*для\s+всех|"
    r"проекты?\s*[«\"]?\s*для\s+всех",
    re.I,
)


def detect_flru_requires_paid_response(html: str) -> bool | None:
    """True = нужен платный отклик; False = «Для всех»; None = неизвестно."""
    if not html:
        return None
    if _PAID_RESPONSE_RE.search(html):
        return True
    if _FREE_RESPONSE_RE.search(html):
        return False
    # Soft free marker on auth pages without the buy modal.
    if re.search(r"для\s+всех", html, flags=re.I) and not re.search(
        r"купить\s+отклик", html, flags=re.I
    ):
        return False
    return None


def flru_paid_response_tg_mark(*, title: str, url: str) -> str:
    safe_title = (title or "").strip() or "проект"
    return (
        "⚠️ FL.ru · нужен платный отклик\n"
        f"📌 {safe_title}\n"
        f"🔗 {url}\n"
        "Заказ без «Для всех» — без оплаты отклика ответить нельзя. "
        "Пайплайн не гоняю."
    )

# FL.ru: баннер «Заказчик выбрал исполнителя» ≠ старое «Исполнитель определён»
_CLOSED_RE = re.compile(
    r"(?:исполнитель\s+определ|выбрал\s+исполнител|исполнитель\s+выбран)",
    re.I,
)


def is_flru_project_closed(text: str) -> bool:
    return bool(_CLOSED_RE.search(text or ""))


class FlruProjectClosed(RuntimeError):
    """Project page shows performer already chosen / order closed."""


def flru_project_closed_scope(html_or_text: str) -> str:
    """Main-project text for closed checks — exclude related feed / aside.

    Whole ``document.body.innerText`` false-positives when related cards say
    «Заказчик выбрал исполнителя». Scope to head before «Другие заказы» and
    drop ``<aside>`` blocks in HTML.
    """
    raw = html_or_text or ""
    if "<" in raw and ">" in raw:
        cleaned = re.sub(
            r"<aside\b[^>]*>.*?</aside>", " ", raw, flags=re.I | re.DOTALL
        )
        cleaned = re.sub(
            r"<script\b[^>]*>.*?</script>", " ", cleaned, flags=re.I | re.DOTALL
        )
        text = re.sub(r"<[^>]+>", " ", cleaned)
        text = re.sub(r"\s+", " ", text).strip()
    else:
        text = re.sub(r"\s+", " ", raw).strip()
    cut = re.search(
        r"другие\s+заказ|похожие\s+(?:заказ|проект)|рекоменд",
        text,
        flags=re.I,
    )
    if cut:
        return text[: cut.start()].strip()
    return text


def is_flru_project_page_closed(html_or_text: str) -> bool:
    return is_flru_project_closed(flru_project_closed_scope(html_or_text))


# Money: «Оплата: 5 000 ₽ – 10 000 ₽» / «5000 руб» / «по договоренности»
_FLRU_CURRENCY = r"(?:₽|руб\.?)"
_FLRU_AMOUNT = r"(\d[\d\s\u00a0]*)"
_FLRU_RANGE_SEP = r"(?:\s*[–—−-]\s*|\s+до\s+)"
_FLRU_NEGO_RE = re.compile(r"по\s+договоренности", re.I)
_FLRU_RANGE_BOTH_CUR_RE = re.compile(
    rf"{_FLRU_AMOUNT}\s*{_FLRU_CURRENCY}{_FLRU_RANGE_SEP}{_FLRU_AMOUNT}\s*{_FLRU_CURRENCY}",
    re.I,
)
_FLRU_RANGE_ONE_CUR_RE = re.compile(
    rf"{_FLRU_AMOUNT}{_FLRU_RANGE_SEP}{_FLRU_AMOUNT}\s*{_FLRU_CURRENCY}",
    re.I,
)
_FLRU_SINGLE_RE = re.compile(rf"{_FLRU_AMOUNT}\s*{_FLRU_CURRENCY}", re.I)
# JS snippet shared by listing/detail extractors (keep in sync with Python helpers).
_FLRU_MONEY_JS = r"""
  const normMoney = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const digitsOnly = (s) => String(s || '').replace(/[^\d]/g, '');
  const fmtRub = (s) => {
    const d = digitsOnly(s);
    return d ? (d + ' руб') : null;
  };
  const parseMoneyPair = (text) => {
    const t = normMoney(text || '');
    if (!t) return { desired: null, max: null, display: null };
    if (/по\s+договоренности/i.test(t)) {
      return { desired: 'по договоренности', max: 'по договоренности', display: 'по договоренности' };
    }
    let m = t.match(/(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)\s*[–—−-]\s*(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)/i)
      || t.match(/(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)\s+до\s+(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)/i)
      || t.match(/(\d[\d\s\u00a0]*)\s*[–—−-]\s*(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)/i)
      || t.match(/(\d[\d\s\u00a0]*)\s+до\s+(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)/i);
    if (m) {
      const lo = fmtRub(m[1]);
      const hi = fmtRub(m[2]);
      return { desired: lo, max: hi || lo, display: normMoney(m[0]) };
    }
    m = t.match(/(\d[\d\s\u00a0]*)\s*(?:₽|руб\.?)/i);
    if (m) {
      const one = fmtRub(m[1]);
      return { desired: one, max: one, display: normMoney(m[0]) };
    }
    return { desired: null, max: null, display: null };
  };
"""


def _flru_norm_amount(raw: str) -> str | None:
    digits = re.sub(r"[^\d]", "", raw or "")
    if not digits:
        return None
    return f"{digits} руб"


def parse_flru_money_fields(text: str) -> tuple[str | None, str | None]:
    """Parse FL payment text → (desired_budget, max_budget).

    Range with ₽/руб and separators –—−- / «до» → desired=lo, max=hi.
    Single amount → desired=max. Keeps «по договоренности».
    """
    raw = re.sub(r"[\s\u00a0]+", " ", (text or "")).strip()
    if not raw:
        return None, None
    if _FLRU_NEGO_RE.search(raw):
        return "по договоренности", "по договоренности"
    m = _FLRU_RANGE_BOTH_CUR_RE.search(raw) or _FLRU_RANGE_ONE_CUR_RE.search(raw)
    if m:
        lo = _flru_norm_amount(m.group(1))
        hi = _flru_norm_amount(m.group(2))
        if lo and hi:
            return lo, hi
        return lo or hi, hi or lo
    m = _FLRU_SINGLE_RE.search(raw)
    if m:
        one = _flru_norm_amount(m.group(1))
        return one, one
    return None, None


def parse_flru_budget_display(text: str) -> str | None:
    """Single budget_text for listing cards (range or single or negotiable)."""
    desired, max_b = parse_flru_money_fields(text)
    if desired and max_b and desired != max_b:
        # Keep human-readable range in card budget_text when both ends present.
        lo = desired.replace(" руб", "")
        hi = max_b.replace(" руб", "")
        return f"{lo} – {hi} руб"
    return desired


def extract_project_offers_count(text: str) -> int | None:
    """Project-page offers: prefer «Откликнулись: N».

    «N отклик*» / «N ответ*» only inside a «Статистика» window —
    related feed cards must not steal the first whole-body match.
    """
    if not text:
        return None
    m = re.search(r"Откликнулись:\s*(\d+)", text, flags=re.I)
    if m:
        return int(m.group(1))
    stats = re.search(r"Статистика.{0,400}", text, flags=re.I | re.DOTALL)
    if not stats:
        return None
    region = stats.group(0)
    m = re.search(r"(\d+)\s+отклик\w*", region, flags=re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s+ответ\w*", region, flags=re.I)
    if m:
        return int(m.group(1))
    return None


LISTING_EXTRACTOR_JS = (
    "() => {\n"
    + _FLRU_MONEY_JS
    + r"""
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const isClosed = (t) => /(?:исполнитель\s+определ|выбрал\s+исполнител|исполнитель\s+выбран)/i.test(t || '');
  const seen = new Set();
  const cards = [];
  const links = [...document.querySelectorAll('a[href*="/projects/"]')];
  for (const link of links) {
    const href = link.getAttribute('href') || '';
    const m = href.match(/\/projects\/(\d{5,9})/);
    if (!m) continue;
    const id = m[1];
    if (seen.has(id)) continue;
    const card =
      link.closest('article, section, li, [class*="post"], [class*="project"]') ||
      link.parentElement?.parentElement ||
      link.parentElement;
    const cardText = norm(card?.innerText || '');
    const low = cardText.toLowerCase();
    if (isClosed(cardText)) continue;
    if (low.includes('вакансия')) continue;
    seen.add(id);
    const titleEl =
      card?.querySelector('h2, h3, [class*="title"]') || link;
    let title = norm(titleEl?.textContent || link.textContent);
    if (!title || title.length < 3) title = `Проект ${id}`;
    const money = parseMoneyPair(cardText);
    let budget_text = money.display;
    if (money.desired && money.max && money.desired !== money.max) {
      budget_text = money.desired.replace(' руб', '') + ' – ' + money.max.replace(' руб', '') + ' руб';
    } else if (money.desired) {
      budget_text = money.desired;
    }
    const respMatch =
      cardText.match(/(\d+)\s+ответ/i) ||
      cardText.match(/(\d+)\s+отклик/i);
    const responses_count = respMatch ? parseInt(respMatch[1], 10) : null;
    const url = href.startsWith('http')
      ? href.split('?')[0]
      : 'https://www.fl.ru' + href.split('?')[0];
    cards.push({
      project_id: id,
      url,
      title: title.slice(0, 300),
      budget_text,
      responses_count,
      published_at: null,
    });
  }
  return cards;
}
"""
)

PROJECT_EXTRACTOR_JS = (
    "() => {\n"
    + _FLRU_MONEY_JS
    + r"""
  const norm = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const pathId = (location.pathname.match(/\/projects\/(\d{5,9})/) || [])[1] || null;
  const title =
    norm(document.querySelector('h1')?.textContent) ||
    norm(document.querySelector('[class*="title"]')?.textContent) ||
    norm(document.title).replace(/\s*[|·—-].*$/i, '');

  const closedRe = /(?:исполнитель\s+определ|выбрал\s+исполнител|исполнитель\s+выбран)/i;
  const scopeRoot = document.body ? document.body.cloneNode(true) : null;
  if (scopeRoot) {
    scopeRoot.querySelectorAll(
      'aside, [class*="related"], [class*="similar"], [class*="recommend"]'
    ).forEach((el) => el.remove());
  }
  let closedScope = (scopeRoot?.innerText || document.body?.innerText || '');
  const relatedCut = closedScope.search(/другие\s+заказ|похожие\s+(?:заказ|проект)|рекоменд/i);
  if (relatedCut > 0) closedScope = closedScope.slice(0, relatedCut);
  const closed = closedRe.test(closedScope);
  const descCandidates = [
    ...document.querySelectorAll(
      '[class*="description"], [class*="text-qa"], article p, .b-layout__txt p, main p'
    ),
  ];
  let full_description = '';
  for (const el of descCandidates) {
    const t = norm(el.textContent);
    if (t.length > full_description.length) full_description = t;
  }
  if (full_description.length < 40) {
    const main = document.querySelector('main, article, [class*="layout"]') || document.body;
    full_description = norm(main?.innerText || '').slice(0, 12000);
  }

  const bodyText = document.body?.innerText || '';
  const money = parseMoneyPair(bodyText);
  const desired_budget = money.desired;
  const max_budget = money.max || money.desired;

  let offers_count = null;
  const otkliknulis = bodyText.match(/Откликнулись:\s*(\d+)/i);
  if (otkliknulis) {
    offers_count = parseInt(otkliknulis[1], 10);
  } else {
    const statsWin = bodyText.match(/Статистика[\s\S]{0,400}/i);
    if (statsWin) {
      const region = statsWin[0];
      const otklik = region.match(/(\d+)\s+отклик\w*/i);
      if (otklik) {
        offers_count = parseInt(otklik[1], 10);
      } else {
        const otvet = region.match(/(\d+)\s+ответ\w*/i);
        if (otvet) offers_count = parseInt(otvet[1], 10);
      }
    }
  }

  let buyer = null;
  const buyerCandidates = [
    ...document.querySelectorAll(
      'a[href*="/users/"], a[href*="/freelancer/"], [class*="customer-name"], [class*="CustomerName"], [data-qa*="customer"]'
    ),
  ];
  for (const el of buyerCandidates) {
    const t = norm(el.textContent);
    if (t && t.length >= 2 && t.length <= 40 && !/войти|чат|отклик/i.test(t)) {
      buyer = t.slice(0, 80);
      break;
    }
  }

  return {
    project_id: pathId,
    title,
    full_description: full_description.slice(0, 12000),
    desired_budget,
    max_budget,
    buyer,
    offers_count,
    time_left: null,
    closed,
  };
}
"""
)


class FlruAuthError(RuntimeError):
    """Raised when FL.ru session is missing or login is required."""


def _is_login_url(url: str) -> bool:
    low = (url or "").lower()
    if "fl.ru/login" in low or "fl.ru/account/login" in low:
        return True
    if "/login" in low and "fl.ru" in low:
        return True
    return False


_FLRU_HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def cookie_header_from_storage(storage_state_path: str | Path | None) -> str:
    """Build Cookie header for fl.ru from Playwright storage_state.

    Skips stale DDoS-Guard ``__ddg*`` cookies — they hang/break auth requests
    from VPS until the browser mints a fresh pair.
    """
    if not storage_state_path:
        return ""
    path = Path(storage_state_path)
    if not path.exists():
        return ""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    parts: list[str] = []
    for c in state.get("cookies") or []:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "")
        if "fl.ru" not in dom:
            continue
        name = str(c.get("name") or "").strip()
        if not name or name.startswith("__ddg"):
            continue
        parts.append(f"{name}={c.get('value', '')}")
    return "; ".join(parts)


def fetch_flru_html(
    url: str,
    *,
    storage_state_path: str | Path | None = None,
    timeout_s: float = 40.0,
    use_cookies: bool = True,
    proxy_url: str | None = None,
) -> str:
    """HTTP GET fl.ru HTML (Chromium page.goto often hangs on /projects/*)."""
    headers = {
        "User-Agent": _FLRU_HTTP_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    if use_cookies:
        cookie = cookie_header_from_storage(storage_state_path)
        if cookie:
            headers["Cookie"] = cookie
    proxy = (proxy_url or "").strip() or None
    with httpx.Client(
        timeout=timeout_s, follow_redirects=True, proxy=proxy
    ) as client:
        resp = client.get(url, headers=headers)
        final = str(resp.url)
        if _is_login_url(final):
            raise FlruAuthError(
                "not_logged_in: HTTP редирект на login — "
                "запусти deploy/flru_login_interactive.py"
            )
        resp.raise_for_status()
        return resp.text


def fetch_flru_html_resilient(
    url: str,
    *,
    storage_state_path: str | Path | None = None,
    timeout_s: float = 40.0,
    prefer_anonymous: bool = False,
    proxy_url: str | None = None,
) -> str:
    """GET listing/project HTML; anonymous first when cookies stall on VPS."""
    order = (False, True) if prefer_anonymous else (True, False)
    last_exc: BaseException | None = None
    for use_cookies in order:
        try:
            return fetch_flru_html(
                url,
                storage_state_path=storage_state_path,
                timeout_s=timeout_s,
                use_cookies=use_cookies,
                proxy_url=proxy_url,
            )
        except FlruAuthError:
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "flru_http_get_failed cookies=%s err=%s",
                use_cookies,
                str(exc)[:160],
            )
            continue
    assert last_exc is not None
    raise last_exc


ENSURE_FOR_ALL_FILTER_JS = """
() => {
  const el = document.querySelector('#ui-checkbox-check-for-all');
  if (!el) {
    return { ok: false, reason: 'checkbox_missing' };
  }
  if (el.checked) {
    return { ok: true, already: true };
  }
  el.click();
  return { ok: true, clicked: true };
}
"""


def parse_listing_from_html(html: str, *, skip_closed: bool = True) -> list[dict[str, Any]]:
    seen: set[str] = set()
    cards: list[dict[str, Any]] = []
    for m in re.finditer(
        r'href=["\']([^"\']*/projects/(\d{5,9})[^"\']*)["\']',
        html,
        flags=re.I,
    ):
        href, pid = m.group(1), m.group(2)
        if pid in seen:
            continue
        window = html[max(0, m.start() - 300) : m.end() + 800]
        low = window.lower()
        if skip_closed and is_flru_project_closed(window):
            continue
        if "вакансия" in low:
            continue
        seen.add(pid)
        title = ""
        tm = re.search(r">([^<]{5,200})</a>", window, flags=re.I)
        if tm:
            title = re.sub(r"\s+", " ", tm.group(1)).strip()
        budget = parse_flru_budget_display(window)
        responses = None
        rm = re.search(r"(\d+)\s+(?:ответ|отклик)", window, flags=re.I)
        if rm:
            responses = int(rm.group(1))
        url = href if href.startswith("http") else f"{FLRU_ORIGIN}{href}"
        url = url.split("?")[0]
        cards.append(
            {
                "project_id": pid,
                "url": url,
                "title": title or f"Проект {pid}",
                "budget_text": budget,
                "responses_count": responses,
                "published_at": None,
            }
        )
    return cards


def parse_project_from_html(html: str, project_id: str | None = None) -> dict[str, Any]:
    pid = (project_id or "").strip() or None
    if not pid:
        m = re.search(r"/projects/(\d{5,9})", html, flags=re.I)
        if m:
            pid = m.group(1)

    title = ""
    for pat in (
        r"<h1[^>]*>(.*?)</h1>",
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)',
        r"<title[^>]*>([^<]+)</title>",
    ):
        m = re.search(pat, html, flags=re.I | re.DOTALL)
        if m:
            title = re.sub(r"<[^>]+>", " ", m.group(1))
            title = re.sub(r"\s+", " ", title).strip()
            title = re.sub(r"\s*[|·—-].*$", "", title).strip()
            if title:
                break

    desc = ""
    for pat in (
        r'class="[^"]*description[^"]*"[^>]*>(.*?)</(?:div|section)>',
        r'class="[^"]*text-qa[^"]*"[^>]*>(.*?)</(?:div|section)>',
        r"<article[^>]*>(.*?)</article>",
    ):
        m = re.search(pat, html, flags=re.I | re.DOTALL)
        if m:
            raw = re.sub(r"<script[^>]*>.*?</script>", " ", m.group(1), flags=re.I | re.DOTALL)
            text = re.sub(r"<[^>]+>", " ", raw)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > len(desc):
                desc = text

    # Prefer visible text over raw HTML attrs (avoids JS noise).
    plain = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.DOTALL)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"\s+", " ", plain)
    desired, max_b = parse_flru_money_fields(plain)

    offers = extract_project_offers_count(html)

    closed = is_flru_project_page_closed(html)
    paid = detect_flru_requires_paid_response(html)

    return {
        "project_id": pid,
        "title": title,
        "full_description": desc[:12000],
        "desired_budget": desired,
        "max_budget": max_b,
        "buyer": None,
        "offers_count": offers,
        "time_left": None,
        "closed": closed,
        "requires_paid_response": paid,
    }


def _parse_published(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class FlruAdapter:
    """Scan projects feed + read /projects/{id}. No autofill/submit."""

    platform_id = "flru"

    def __init__(
        self,
        *,
        source_key: str,
        listing_url: str,
        settings: Settings,
        filters: dict[str, Any] | None = None,
        browser: Any | None = None,
    ) -> None:
        self.source_key = source_key
        self.listing_url = listing_url
        self.settings = settings
        self.filters = filters or {}
        self._browser = browser
        self._owns_browser = browser is None
        self.last_scan_via: str | None = None

    def _storage_path(self) -> str | None:
        path = (self.settings.flru_storage_state or "").strip()
        return path or None

    def _proxy_url(self) -> str | None:
        return (
            (self.settings.flru_proxy or "").strip()
            or (self.settings.tg_user_proxy or "").strip()
            or None
        )

    def _get_browser(self) -> Any:
        if self._browser is None:
            storage = self._storage_path()
            self._browser = get_browser_client(
                self.settings,
                storage_state_path=storage,
                proxy_url=self._proxy_url(),
            )
            self._owns_browser = True
        return self._browser

    def close(self) -> None:
        if self._browser is not None and self._owns_browser:
            close_browser_client(self._browser)
        self._browser = None

    def _current_url(self, browser: Any) -> str:
        try:
            return str(browser.evaluate("() => location.href") or "")
        except Exception:
            return ""

    def _ensure_logged_in(self, browser: Any) -> None:
        url = self._current_url(browser)
        if _is_login_url(url):
            raise FlruAuthError(
                "not_logged_in: нет сессии FL.ru — "
                "запусти deploy/flru_login_interactive.py"
            )

    def _listing_url(self) -> str:
        url = self.listing_url
        if bool(self.filters.get("for_all", True)):
            url = ensure_flru_for_all(url)
        return url

    def _listing_pages(self) -> int:
        raw = self.filters.get("listing_pages")
        if isinstance(raw, int):
            pages = raw
        else:
            pages = int(getattr(self.settings, "flru_listing_pages", 3))
        return max(1, min(5, pages))

    def _ensure_for_all_filter(self, browser: Any) -> None:
        if not bool(self.filters.get("for_all", True)):
            return
        try:
            result = browser.evaluate(ENSURE_FOR_ALL_FILTER_JS)
        except Exception:
            logger.warning(
                "flru_for_all_filter_failed source=%s", self.source_key, exc_info=True
            )
            return
        if isinstance(result, dict) and result.get("clicked"):
            if hasattr(browser, "wait_ms"):
                browser.wait_ms(2000)
            logger.info("flru_for_all_filter_applied source=%s", self.source_key)

    def _previews_from_cards(
        self,
        raw_cards: list[dict[str, Any]] | list[Any] | None,
        *,
        requires_paid_response: bool | None = None,
    ) -> list[ProjectPreview]:
        previews: list[ProjectPreview] = []
        for item in raw_cards or []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("project_id") or "").strip()
            if not _PROJECT_ID_RE.fullmatch(pid):
                continue
            paid = item.get("requires_paid_response")
            if paid is None:
                paid = requires_paid_response
            previews.append(
                ProjectPreview(
                    platform=self.platform_id,
                    source_key=self.source_key,
                    project_id=pid,
                    url=str(item.get("url") or flru_project_url(pid)),
                    title=str(item.get("title") or ""),
                    budget_text=item.get("budget_text"),
                    published_at=_parse_published(item.get("published_at")),
                    responses_count=item.get("responses_count"),
                    requires_paid_response=paid
                    if isinstance(paid, bool) or paid is None
                    else None,
                )
            )
        return previews

    def _auth_fetch_html(self, url: str) -> str:
        # Skip APIRequestContext: DDoS-Guard JS hangs request_get ~25s on fl.ru.
        # Warm origin + same-origin fetch; auth_http is scan_new fallback.
        try:
            return self._page_auth_fetch_html(url)
        except FlruAuthError:
            raise
        except Exception as exc:
            msg = str(exc).splitlines()[0].strip() or exc.__class__.__name__
            raise RuntimeError(f"flru_auth_fetch_failed: {msg[:200]}") from exc

    def _warm_auth_origin(self, browser: Any) -> None:
        """Warm site origin (not /messages/).

        Inbox warm + same-origin fetch trips WAF (Failed to fetch) on some
        proxy exits; root origin still lets login cookies / ddg mint work.
        """
        browser.navigate(f"{FLRU_ORIGIN}/")
        if hasattr(browser, "wait_ms"):
            browser.wait_ms(1500)
        self._ensure_logged_in(browser)
        cur = self._current_url(browser).lower()
        if "fl.ru" not in cur or cur.startswith("about:"):
            raise FlruAuthError(
                f"flru_auth_fetch_bad_origin: {cur[:120] or 'empty'}"
            )

    def _same_origin_fetch_html(self, browser: Any, url: str) -> str:
        """Same-origin fetch from already-warmed page (no re-navigate)."""
        fetch_target = url
        if url.startswith(FLRU_ORIGIN):
            fetch_target = url[len(FLRU_ORIGIN) :] or "/"
        elif url.startswith("https://fl.ru"):
            fetch_target = url[len("https://fl.ru") :] or "/"
        payload = json.dumps(fetch_target)
        result = browser.evaluate(
            f"""async () => {{
              try {{
                const r = await fetch({payload}, {{
                  credentials: 'include',
                  redirect: 'follow',
                }});
                const text = await r.text();
                return {{
                  ok: true,
                  status: r.status,
                  final: String(r.url || ''),
                  text,
                  href: String(location.href || ''),
                }};
              }} catch (e) {{
                return {{
                  ok: false,
                  error: String((e && e.message) || e),
                  name: String((e && e.name) || ''),
                  href: String(location.href || ''),
                }};
              }}
            }}"""
        )
        if not isinstance(result, dict):
            raise RuntimeError("flru_auth_fetch_bad_payload")
        if result.get("ok") is False:
            raise RuntimeError(
                f"flru_auth_fetch_failed: {result.get('error') or 'fetch error'} "
                f"(href={str(result.get('href') or '')[:80]})"
            )
        final = str(result.get("final") or "")
        if _is_login_url(final):
            raise FlruAuthError(
                "not_logged_in: auth fetch → login — "
                "запусти deploy/flru_login_interactive.py"
            )
        text = result.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError(
                f"flru_auth_fetch_empty status={result.get('status')}"
            )
        return text

    def _page_auth_fetch_html(self, url: str) -> str:
        """Logged-in fetch via warmed origin (page.goto /projects/* hangs on VPS).

        Re-opens site root so DDoS-Guard can mint fresh ``__ddg*`` cookies;
        stale ones make ``fetch`` throw ``TypeError: Failed to fetch``.
        Uses a same-origin path when possible and catches JS fetch errors.
        """
        browser = self._get_browser()
        self._warm_auth_origin(browser)
        text = self._same_origin_fetch_html(browser, url)
        # Persist refreshed DDoS-Guard cookies after a successful auth fetch.
        save = getattr(browser, "save_storage_state", None)
        if callable(save):
            try:
                save()
            except Exception:
                logger.warning("flru_storage_save_after_auth_failed", exc_info=True)
        return text

    def _merge_raw_cards(
        self, batches: list[list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Dedupe by project_id, preserve first-seen order (page1 first)."""
        seen: set[str] = set()
        merged: list[dict[str, Any]] = []
        for batch in batches:
            for item in batch:
                if not isinstance(item, dict):
                    continue
                pid = str(item.get("project_id") or "").strip()
                if not pid or pid in seen:
                    continue
                seen.add(pid)
                merged.append(item)
        return merged

    def _scan_via_auth_fetch(self, *, skip_closed: bool) -> list[ProjectPreview]:
        # Auth + for_all listing excludes paid-response projects.
        # Warm inbox once, then same-origin fetch pages 1..N.
        pages = self._listing_pages()
        base = self._listing_url()
        browser = self._get_browser()
        try:
            self._warm_auth_origin(browser)
            batches: list[list[dict[str, Any]]] = []
            for page in range(1, pages + 1):
                page_url = flru_listing_page_url(base, page)
                html = self._same_origin_fetch_html(browser, page_url)
                batches.append(parse_listing_from_html(html, skip_closed=skip_closed))
            save = getattr(browser, "save_storage_state", None)
            if callable(save):
                try:
                    save()
                except Exception:
                    logger.warning(
                        "flru_storage_save_after_auth_failed", exc_info=True
                    )
        except FlruAuthError:
            raise
        except Exception as exc:
            msg = str(exc).splitlines()[0].strip() or exc.__class__.__name__
            raise RuntimeError(f"flru_auth_fetch_failed: {msg[:200]}") from exc

        raw_cards = self._merge_raw_cards(batches)
        free_default = True if bool(self.filters.get("for_all", True)) else None
        previews = self._previews_from_cards(
            raw_cards, requires_paid_response=False if free_default else None
        )
        self.last_scan_via = "auth_fetch"
        logger.info(
            "flru_scan source=%s cards=%d pages=%d via=auth_fetch",
            self.source_key,
            len(previews),
            pages,
        )
        return previews

    def _scan_via_auth_http(self, *, skip_closed: bool) -> list[ProjectPreview]:
        # Logged-in cookies + proxy; never anonymous. for_all → paid=False.
        pages = self._listing_pages()
        base = self._listing_url()
        batches: list[list[dict[str, Any]]] = []
        for page in range(1, pages + 1):
            page_url = flru_listing_page_url(base, page)
            html = fetch_flru_html_resilient(
                page_url,
                storage_state_path=self._storage_path(),
                prefer_anonymous=False,
                proxy_url=self._proxy_url(),
            )
            batches.append(parse_listing_from_html(html, skip_closed=skip_closed))
        raw_cards = self._merge_raw_cards(batches)
        free_default = True if bool(self.filters.get("for_all", True)) else None
        previews = self._previews_from_cards(
            raw_cards, requires_paid_response=False if free_default else None
        )
        self.last_scan_via = "auth_http"
        logger.info(
            "flru_scan source=%s cards=%d pages=%d via=auth_http",
            self.source_key,
            len(previews),
            pages,
        )
        return previews

    def _scan_via_http(self, *, skip_closed: bool) -> list[ProjectPreview]:
        # Guest for_all=1 does NOT filter paid projects — mark unknown.
        prefer_anon = bool(self.filters.get("for_all", True))
        pages = self._listing_pages()
        base = self._listing_url()
        batches: list[list[dict[str, Any]]] = []
        for page in range(1, pages + 1):
            page_url = flru_listing_page_url(base, page)
            html = fetch_flru_html_resilient(
                page_url,
                storage_state_path=self._storage_path(),
                prefer_anonymous=prefer_anon,
                proxy_url=self._proxy_url(),
            )
            batches.append(parse_listing_from_html(html, skip_closed=skip_closed))
        raw_cards = self._merge_raw_cards(batches)
        previews = self._previews_from_cards(raw_cards, requires_paid_response=None)
        self.last_scan_via = "http"
        logger.info(
            "flru_scan source=%s cards=%d pages=%d via=http",
            self.source_key,
            len(previews),
            pages,
        )
        return previews

    def _scan_via_browser(self, *, skip_closed: bool) -> list[ProjectPreview]:
        browser = self._get_browser()
        browser.navigate(self._listing_url())
        if hasattr(browser, "wait_ms"):
            browser.wait_ms(2500)
        self._ensure_logged_in(browser)
        self._ensure_for_all_filter(browser)
        raw_cards = browser.evaluate(LISTING_EXTRACTOR_JS)
        if not isinstance(raw_cards, list) or not raw_cards:
            snapshot = browser.snapshot()
            raw_cards = parse_listing_from_html(
                snapshot, skip_closed=skip_closed
            )
        free_default = True if bool(self.filters.get("for_all", True)) else None
        previews = self._previews_from_cards(
            raw_cards if isinstance(raw_cards, list) else [],
            requires_paid_response=False if free_default else None,
        )
        self.last_scan_via = "browser"
        return previews

    def scan_new(
        self, *, allow_guest_fallback: bool = True
    ) -> list[ProjectPreview]:
        skip_closed = bool(self.filters.get("skip_closed", True))
        # Prefer page auth fetch; on WAF/Failed to fetch → auth HTTP+proxy;
        # guest HTTP only when allow_guest_fallback (early_scan keeps False).
        auth_fetch_err: BaseException | None = None
        try:
            previews = self._scan_via_auth_fetch(skip_closed=skip_closed)
            if previews:
                return previews
            logger.warning(
                "flru_scan_auth_empty source=%s — try auth_http",
                self.source_key,
            )
        except FlruAuthError:
            raise
        except Exception as auth_exc:
            auth_fetch_err = auth_exc
            logger.warning(
                "flru_scan_auth_failed source=%s err=%s — try auth_http",
                self.source_key,
                str(auth_exc)[:200],
            )

        try:
            previews = self._scan_via_auth_http(skip_closed=skip_closed)
            if previews:
                return previews
            if not allow_guest_fallback:
                raise FlruAuthError(
                    "flru_auth_fetch_empty"
                    if auth_fetch_err is None
                    else f"flru_auth_fetch_failed: {auth_fetch_err}"
                )
            logger.warning(
                "flru_scan_auth_http_empty source=%s — fallback http",
                self.source_key,
            )
        except FlruAuthError:
            raise
        except Exception as auth_http_exc:
            if not allow_guest_fallback:
                raise FlruAuthError(
                    f"flru_auth_fetch_failed: {auth_fetch_err or auth_http_exc}"
                ) from auth_http_exc
            logger.warning(
                "flru_scan_auth_http_failed source=%s err=%s — fallback http",
                self.source_key,
                str(auth_http_exc)[:200],
            )

        try:
            previews = self._scan_via_http(skip_closed=skip_closed)
            if previews:
                return previews
            logger.warning(
                "flru_scan_http_empty source=%s — fallback browser",
                self.source_key,
            )
        except FlruAuthError:
            raise
        except Exception as http_exc:
            logger.warning(
                "flru_scan_http_failed source=%s err=%s — fallback browser",
                self.source_key,
                str(http_exc)[:200],
            )

        try:
            previews = self._scan_via_browser(skip_closed=skip_closed)
        except FlruAuthError:
            raise
        except Exception as exc:
            logger.exception("flru_scan_failed source=%s", self.source_key)
            raise FlruAuthError(f"flru_scan_failed: {exc}") from exc

        logger.info(
            "flru_scan source=%s cards=%d via=browser",
            self.source_key,
            len(previews),
        )
        return previews

    def _enrich_desc(
        self,
        desc: str,
        *,
        html: str | None = None,
        browser: Any | None = None,
    ) -> str:
        try:
            from src.adapters.flru_attachments import (
                enrich_description_with_attachments,
            )

            return enrich_description_with_attachments(
                desc,
                html=html,
                browser=browser,
                storage_state_path=self._storage_path(),
                proxy_url=self._proxy_url(),
            )
        except Exception:
            logger.exception("flru_enrich_attachments_outer_failed")
            return desc

    def _project_full_from_raw(
        self,
        pid: str,
        url: str,
        raw: dict[str, Any],
        *,
        html: str | None = None,
        browser: Any | None = None,
    ) -> ProjectFull:
        if raw.get("closed"):
            raise FlruProjectClosed(
                "flru_project_closed: исполнитель уже определён"
            )
        title = str(raw.get("title") or "").strip()
        desc = str(raw.get("full_description") or "").strip()
        desc = self._enrich_desc(desc, html=html, browser=browser)
        paid = raw.get("requires_paid_response")
        if not isinstance(paid, bool):
            paid = None
        return ProjectFull(
            platform=self.platform_id,
            source_key=self.source_key,
            project_id=pid,
            url=url,
            title=title or f"Проект {pid}",
            full_description=desc,
            desired_budget=raw.get("desired_budget"),
            max_budget=raw.get("max_budget") or raw.get("desired_budget"),
            offers_count=raw.get("offers_count"),
            buyer=raw.get("buyer"),
            time_left=raw.get("time_left"),
            requires_paid_response=paid,
        )

    def _read_full_via_auth_fetch(self, pid: str, url: str) -> ProjectFull:
        html = self._auth_fetch_html(url)
        raw = parse_project_from_html(html, project_id=pid)
        if raw.get("requires_paid_response") is None:
            raw["requires_paid_response"] = detect_flru_requires_paid_response(html)
        browser = None
        try:
            browser = self._browser
        except Exception:
            browser = None
        return self._project_full_from_raw(
            pid, url, raw, html=html, browser=browser
        )

    def _read_full_via_http(self, pid: str, url: str) -> ProjectFull:
        html = fetch_flru_html_resilient(
            url,
            storage_state_path=self._storage_path(),
            prefer_anonymous=True,
        )
        raw = parse_project_from_html(html, project_id=pid)
        return self._project_full_from_raw(pid, url, raw, html=html)

    def read_full(self, project_id: str) -> ProjectFull:
        pid = str(project_id).strip()
        url = flru_project_url(pid)
        try:
            full = self._read_full_via_auth_fetch(pid, url)
            if str(full.title or "").strip() and str(full.full_description or "").strip():
                logger.info(
                    "flru_read project_id=%s via=auth_fetch paid=%s",
                    pid,
                    full.requires_paid_response,
                )
                return full
            logger.warning(
                "flru_read_auth_thin project_id=%s — fallback http", pid
            )
        except FlruProjectClosed:
            raise
        except FlruAuthError:
            raise
        except Exception as auth_exc:
            logger.warning(
                "flru_read_auth_failed project_id=%s err=%s — fallback http",
                pid,
                str(auth_exc)[:200],
            )

        try:
            full = self._read_full_via_http(pid, url)
            if str(full.title or "").strip() and str(full.full_description or "").strip():
                logger.info(
                    "flru_read project_id=%s via=http paid=%s",
                    pid,
                    full.requires_paid_response,
                )
                return full
            logger.warning(
                "flru_read_http_thin project_id=%s — fallback browser", pid
            )
        except FlruProjectClosed:
            raise
        except FlruAuthError:
            raise
        except Exception as http_exc:
            logger.warning(
                "flru_read_http_failed project_id=%s err=%s — fallback browser",
                pid,
                str(http_exc)[:200],
            )

        browser = self._get_browser()
        html: str | None = None
        try:
            # Avoid hung goto /projects/* — reuse auth fetch when possible.
            try:
                html = self._auth_fetch_html(url)
                raw = parse_project_from_html(html, project_id=pid)
            except Exception:
                browser.navigate(url)
                if hasattr(browser, "wait_ms"):
                    browser.wait_ms(2000)
                self._ensure_logged_in(browser)
                raw = browser.evaluate(PROJECT_EXTRACTOR_JS)
                try:
                    html = browser.snapshot() or None
                except Exception:
                    html = None
                if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
                    snapshot = html or browser.snapshot()
                    html = snapshot
                    raw = parse_project_from_html(snapshot, project_id=pid)
                self._ensure_logged_in(browser)
        except FlruAuthError:
            raise
        except Exception as exc:
            logger.exception("flru_read_failed project_id=%s", pid)
            raise RuntimeError(f"flru_read_failed: {exc}") from exc

        if not isinstance(raw, dict):
            raise RuntimeError("flru_read_failed: empty project payload")
        if raw.get("requires_paid_response") is None and isinstance(
            raw.get("_html"), str
        ):
            raw["requires_paid_response"] = detect_flru_requires_paid_response(
                str(raw.get("_html"))
            )
        logger.info(
            "flru_read project_id=%s via=browser paid=%s",
            pid,
            raw.get("requires_paid_response"),
        )
        return self._project_full_from_raw(
            pid, url, raw, html=html, browser=browser
        )

    def submit_response(
        self, project_id: str, text: str, price: str | None
    ) -> SubmitResult:
        return SubmitResult(
            success=False,
            project_id=project_id,
            message="manual_only: autofill/submit для FL.ru не реализован",
        )

    def prepare_response(self, *args: Any, **kwargs: Any) -> SubmitResult:
        project_id = str(kwargs.get("project_id") or (args[0] if args else ""))
        return SubmitResult(
            success=False,
            project_id=project_id,
            message="manual_only: prepare на сайте не поддерживается",
        )

    def monitor_replies(self) -> list[ReplyEvent]:
        return []


@dataclass
class FlruSubmittedOffer:
    description: str = ""
    price: str | None = None
    delivery_days: int | None = None
    ok: bool = False
    error: str | None = None


_FLRU_LOGGED_IN_NAV_RE = re.compile(
    r"(?:выйти|личный\s+кабинет|мо[йи]\s+профиль|настройки\s+аккаунта)",
    re.I,
)
_FLRU_GUEST_VHOD_RE = re.compile(r"(?:^|[\s|/])вход(?:[\s|/]|$)", re.I)


def flru_page_looks_logged_out(inner_text_or_html: str) -> bool:
    """True when FL.ru project page looks like a guest session.

    Guest pages show «Регистрация / Вход / Откликнуться» and no «Ваш отклик».
    Logged-in pages without an offer still keep profile/logout chrome — those
    must stay ``block_missing``, not ``not_logged_in``.
    """
    raw = inner_text_or_html or ""
    if "<" in raw and ">" in raw:
        cleaned = re.sub(
            r"<script\b[^>]*>.*?</script>", " ", raw, flags=re.I | re.DOTALL
        )
        text = re.sub(r"<[^>]+>", "\n", cleaned)
    else:
        text = raw
    low = text.lower()
    if re.search(r"ваш\s+отклик", low):
        return False
    if _FLRU_LOGGED_IN_NAV_RE.search(low):
        return False
    has_vhod = bool(_FLRU_GUEST_VHOD_RE.search(low))
    has_reg = "регистрация" in low
    if has_vhod and has_reg:
        return True
    if (has_vhod or has_reg) and "откликнуться" in low:
        return True
    return False


SUBMITTED_OFFER_EXTRACTOR_JS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const isHeading = (t) => /^ваш\\s+отклик$/i.test(norm(t));
  const isEdit = (t) => /^редактировать$/i.test(norm(t));
  const isRefuse = (t) => /^отказаться/i.test(norm(t));
  const isDate = (t) => /^\\d{2}\\.\\d{2}\\.\\d{4}\\s+в\\s+\\d{1,2}:\\d{2}/.test(norm(t));
  const isTerm = (t) => /^срок\\s*:/i.test(norm(t));
  const isPrice = (t) => /^стоимость\\s+работ\\s*:/i.test(norm(t));
  const isChat = (t) => /^чат$/i.test(norm(t));
  const isOther = (t) => /^другие\\s+заказы/i.test(norm(t));
  const isStats = (t) => /^статистика\\s+откликов/i.test(norm(t));
  const isTail = (t) => isChat(t) || isOther(t) || isStats(t);

  const pickDays = (t) => {
    const m = norm(t).match(/срок\\s*:\\s*(\\d+)\\s*дн/i);
    return m ? parseInt(m[1], 10) : null;
  };
  const pickPrice = (t) => {
    const m = norm(t).match(/стоимость\\s+работ\\s*:\\s*([\\d\\s\\u00a0]+)/i);
    if (!m) return null;
    const digits = m[1].replace(/[^\\d]/g, '');
    return digits || null;
  };

  const nodes = [...document.querySelectorAll('h1,h2,h3,h4,div,span,p,button,a,li')];
  const heading = nodes.find((el) => isHeading(el.textContent || ''));
  if (heading) {
    const root = heading.closest(
      'section,article,[class*="proposal"],[class*="offer"],[class*="response"],[class*="Response"]'
    ) || heading.parentElement;
    let price = null;
    let delivery_days = null;
    const parts = [];
    const walk = root ? [...root.querySelectorAll('*')] : [];
    let passedHeading = false;
    let pendingAuthor = null;
    for (const el of walk) {
      const raw = (el.textContent || '').trim();
      if (!raw) continue;
      const t = norm(raw);
      if (isHeading(t)) { passedHeading = true; continue; }
      if (!passedHeading) continue;
      if (isTail(t)) break;
      if (isEdit(t) || isRefuse(t)) continue;
      if (isDate(t)) { pendingAuthor = null; continue; }
      if (isTerm(t)) {
        delivery_days = pickDays(t) ?? delivery_days;
        continue;
      }
      if (isPrice(t)) {
        price = pickPrice(t) || price;
        continue;
      }
      if (el.children && el.children.length > 2 && t.length > 200) continue;
      if (parts.length && parts[parts.length - 1].includes(t)) continue;
      if (parts.some((p) => t.includes(p) && t.length > p.length + 20)) {
        while (parts.length && t.includes(parts[parts.length - 1])) parts.pop();
      }
      // Short name line before date — hold, drop if next is date.
      if (t.length < 60 && !/[.!?…]$/.test(t) && !isTerm(t) && !isPrice(t)) {
        if (pendingAuthor) parts.push(pendingAuthor);
        pendingAuthor = raw.includes('\\n') ? t : raw;
        continue;
      }
      if (pendingAuthor) { parts.push(pendingAuthor); pendingAuthor = null; }
      parts.push(raw.includes('\\n') ? t : raw);
    }
    if (pendingAuthor) parts.push(pendingAuthor);
    const description = parts.join('\\n').replace(/\\n{3,}/g, '\\n\\n').trim();
    if (description.length >= 20) {
      return { ok: true, error: null, description, price, delivery_days, via: 'dom' };
    }
  }

  const full = document.body?.innerText || '';
  const start = full.search(/ваш\\s+отклик/i);
  if (start < 0) {
    return { ok: false, error: 'block_missing', description: '', price: null, delivery_days: null };
  }
  let chunk = full.slice(start);
  const cutRe = /\\n\\s*(?:чат|другие\\s+заказы|статистика\\s+откликов)/i;
  const cut = chunk.search(cutRe);
  if (cut > 40) chunk = chunk.slice(0, cut);

  let price = null;
  let delivery_days = null;
  const dm = chunk.match(/срок\\s*:\\s*(\\d+)\\s*дн/i);
  if (dm) delivery_days = parseInt(dm[1], 10);
  const pm = chunk.match(/стоимость\\s+работ\\s*:\\s*([\\d\\s\\u00a0]+)/i);
  if (pm) {
    const digits = pm[1].replace(/[^\\d]/g, '');
    if (digits) price = digits;
  }

  const lines = chunk.split(/\\n/);
  const body = [];
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i].trim();
    if (!raw) continue;
    const t = norm(raw);
    if (isHeading(t) || isEdit(t) || isRefuse(t) || isDate(t) || isTerm(t) || isPrice(t)) continue;
    if (isTail(t)) break;
    let j = i + 1;
    while (j < lines.length && !lines[j].trim()) j++;
    if (t.length < 60 && !/[.!?…]$/.test(t) && j < lines.length && isDate(norm(lines[j]))) {
      continue;
    }
    body.push(raw);
  }
  const description = body.join('\\n').replace(/\\n{3,}/g, '\\n\\n').trim();
  if (description.length < 20) {
    return { ok: false, error: 'empty_body', description: '', price, delivery_days };
  }
  return { ok: true, error: null, description, price, delivery_days, via: 'text' };
}
"""


_SUBMITTED_OFFER_TAIL_RE = re.compile(
    r"\n\s*(?:"
    r"чат|"
    r"другие\s+заказы|"
    r"статистика\s+откликов"
    r")",
    re.I,
)
_SUBMITTED_DATE_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}\s+в\s+\d{1,2}:\d{2}")
_SUBMITTED_DATE_INLINE_RE = re.compile(
    r"^.+?\d{2}\.\d{2}\.\d{4}\s+в\s+\d{1,2}:\d{2}\s+"
)
_SUBMITTED_TERM_RE = re.compile(r"срок\s*:\s*(\d+)\s*дн", re.I)
_SUBMITTED_PRICE_RE = re.compile(r"стоимость\s+работ\s*:\s*([\d\s\u00a0]+)", re.I)
_SUBMITTED_CHROME_LINE_RE = re.compile(
    r"^(?:"
    r"ваш\s+отклик|"
    r"редактировать(?:\s+отказаться.*)?"
    r"|отказаться.*"
    r"|показать\s+весь\s+текст"
    r"|сделаю\s+за\s+\d+\s+дн\w*"
    r")$",
    re.I,
)
_SUBMITTED_COLLAPSE_RE = re.compile(r"показать\s+весь\s+текст", re.I)
_EXPAND_SUBMITTED_OFFER_JS = """() => {
  const re = /показать\\s+весь\\s+текст/i;
  const nodes = Array.from(
    document.querySelectorAll('a, button, [role="button"], span, div')
  );
  for (const el of nodes) {
    const t = String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
    if (re.test(t) && t.length < 80) {
      el.click();
      return true;
    }
  }
  return false;
}"""
# «чат» не режем здесь: \b срабатывает перед дефисом («чат-агенты») и
# обрезает тело отклика. UI-кнопка «Чат» уже отсекается по ^чат$ в цикле строк.
_SUBMITTED_META_CUT_RE = re.compile(
    r"\s*(?:срок\s*:\s*\d+\s*дн\w*|стоимость\s+работ\s*:)\b.*$",
    re.I | re.S,
)


def _clean_submitted_description(body: str) -> str:
    """Strip FL.ru chrome that DOM/text extractors sometimes leave in."""
    text = (body or "").strip()
    if not text:
        return text
    # Drop mashed leading chrome / author+date prefix on first line(s).
    lines: list[str] = []
    for i, line in enumerate(text.splitlines()):
        raw = line.strip()
        if not raw:
            continue
        if _SUBMITTED_CHROME_LINE_RE.match(raw):
            continue
        if _SUBMITTED_DATE_RE.match(raw):
            continue
        if i < 3:
            raw2 = _SUBMITTED_DATE_INLINE_RE.sub("", raw).strip()
            if raw2 != raw:
                raw = raw2
            if re.match(r"^редактировать\b", raw, flags=re.I):
                continue
        if re.match(r"^срок\s*:", raw, flags=re.I):
            break
        if re.match(r"^стоимость\s+работ\s*:", raw, flags=re.I):
            break
        if re.match(r"^чат$", raw, flags=re.I):
            break
        lines.append(raw)
    cleaned = "\n".join(lines).strip()
    cleaned = _SUBMITTED_META_CUT_RE.sub("", cleaned).strip()
    return cleaned


def parse_submitted_offer_from_text(text: str) -> FlruSubmittedOffer:
    """Parse «Ваш отклик» from FL.ru page text; stop at Чат / Другие заказы."""
    full = text or ""
    start = re.search(r"ваш\s+отклик", full, flags=re.I)
    if not start:
        if flru_page_looks_logged_out(full):
            return FlruSubmittedOffer(ok=False, error="not_logged_in")
        return FlruSubmittedOffer(ok=False, error="block_missing")
    chunk = full[start.start() :]
    cut = _SUBMITTED_OFFER_TAIL_RE.search(chunk)
    if cut and cut.start() > 40:
        chunk = chunk[: cut.start()]

    delivery_days: int | None = None
    dm = _SUBMITTED_TERM_RE.search(chunk)
    if dm:
        try:
            delivery_days = int(dm.group(1))
        except ValueError:
            delivery_days = None

    price: str | None = None
    pm = _SUBMITTED_PRICE_RE.search(chunk)
    if pm:
        digits = re.sub(r"[^\d]", "", pm.group(1))
        if digits:
            price = digits

    saw_collapse_control = bool(_SUBMITTED_COLLAPSE_RE.search(chunk))
    body_lines: list[str] = []
    lines = chunk.splitlines()
    for i, line in enumerate(lines):
        raw = line.strip()
        if not raw:
            continue
        if _SUBMITTED_CHROME_LINE_RE.match(raw):
            continue
        if _SUBMITTED_DATE_RE.match(raw):
            continue
        if re.match(r"^срок\s*:", raw, flags=re.I):
            continue
        if re.match(r"^стоимость\s+работ\s*:", raw, flags=re.I):
            continue
        if re.match(r"^чат$", raw, flags=re.I):
            break
        if re.match(r"^другие\s+заказы", raw, flags=re.I):
            break
        if re.match(r"^статистика\s+откликов", raw, flags=re.I):
            break
        if len(raw) < 60 and not re.search(r"[.!?…]$", raw):
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and _SUBMITTED_DATE_RE.match(lines[j].strip()):
                continue
        # Author+date mashed into first body line.
        raw = _SUBMITTED_DATE_INLINE_RE.sub("", raw).strip()
        if not raw or _SUBMITTED_CHROME_LINE_RE.match(raw):
            continue
        body_lines.append(raw)

    body = _clean_submitted_description(
        re.sub(r"\n{3,}", "\n\n", "\n".join(body_lines)).strip()
    )
    if saw_collapse_control or _submitted_looks_truncated(body):
        return FlruSubmittedOffer(
            ok=False,
            error="collapsed_preview",
            description=body,
            price=price,
            delivery_days=delivery_days,
        )
    if len(body) < 20:
        return FlruSubmittedOffer(
            ok=False, error="empty_body", price=price, delivery_days=delivery_days
        )
    return FlruSubmittedOffer(
        description=body, price=price, delivery_days=delivery_days, ok=True
    )


def _submitted_looks_truncated(description: str) -> bool:
    return bool(_SUBMITTED_COLLAPSE_RE.search(description or ""))


def _submitted_looks_dirty(description: str) -> bool:
    if _submitted_looks_truncated(description):
        return True
    low = (description or "").lower()
    # Не флагаем «чат-агенты»/«чат-бот»: \bчат\b матчит префикс до дефиса.
    return bool(
        re.search(r"редактировать|отказаться от заказа|стоимость работ\s*:", low)
    )


def _gate_submitted_offer(offer: FlruSubmittedOffer) -> FlruSubmittedOffer:
    """Reject collapsed UI preview so callers never treat it as a full body."""
    if not offer.ok:
        return offer
    if _submitted_looks_truncated(offer.description):
        return FlruSubmittedOffer(
            ok=False,
            error="collapsed_preview",
            description=offer.description,
            price=offer.price,
            delivery_days=offer.delivery_days,
        )
    return offer


def _try_expand_submitted_offer(browser: BrowserClient) -> bool:
    """Click FL.ru «Показать весь текст» if the submitted offer is collapsed."""
    try:
        clicked = browser.evaluate(_EXPAND_SUBMITTED_OFFER_JS)
    except Exception as exc:
        logger.info("flru_submitted_expand_failed err=%s", exc)
        return False
    if not clicked:
        return False
    if hasattr(browser, "wait_ms"):
        try:
            browser.wait_ms(900)
        except Exception:
            pass
    return True


def read_submitted_offer_text(
    browser: BrowserClient, project_id: str
) -> FlruSubmittedOffer:
    """Open /projects/{id}/ and read the submitted «Ваш отклик» block."""
    pid = str(project_id or "").strip()
    if not _PROJECT_ID_RE.fullmatch(pid):
        return FlruSubmittedOffer(ok=False, error="bad_project_id")
    url = flru_project_url(pid)
    try:
        browser.navigate(url)
        if hasattr(browser, "wait_ms"):
            browser.wait_ms(3500)
    except Exception as exc:
        return FlruSubmittedOffer(ok=False, error=f"navigate_failed: {exc}")

    expanded = _try_expand_submitted_offer(browser)
    if expanded:
        logger.info("flru_submitted_expanded project_id=%s", pid)

    # Prefer line-oriented innerText — DOM walk often swallows chrome into parents.
    inner = ""
    try:
        inner = str(browser.evaluate("() => document.body?.innerText || ''") or "")
    except Exception:
        inner = ""
    if flru_page_looks_logged_out(inner):
        logger.warning(
            "flru_submitted_not_logged_in project_id=%s hint=deploy/flru_login_interactive.py",
            pid,
        )
        return FlruSubmittedOffer(ok=False, error="not_logged_in")
    parsed = parse_submitted_offer_from_text(inner)
    if parsed.ok and not _submitted_looks_dirty(parsed.description):
        return _gate_submitted_offer(parsed)

    try:
        raw = browser.evaluate(SUBMITTED_OFFER_EXTRACTOR_JS)
    except Exception as exc:
        logger.warning("flru_submitted_js_failed project_id=%s err=%s", pid, exc)
        raw = None

    if isinstance(raw, dict) and raw.get("ok") and str(raw.get("description") or "").strip():
        days = raw.get("delivery_days")
        try:
            delivery_days = int(days) if days is not None else None
        except (TypeError, ValueError):
            delivery_days = None
        desc = _clean_submitted_description(str(raw["description"]))
        if desc and not _submitted_looks_dirty(desc):
            return _gate_submitted_offer(
                FlruSubmittedOffer(
                    description=desc,
                    price=(str(raw["price"]) if raw.get("price") else None),
                    delivery_days=delivery_days,
                    ok=True,
                )
            )
        # Dirty DOM → re-parse cleaned blob / innerText.
        reparsed = parse_submitted_offer_from_text(
            "Ваш отклик\n" + str(raw.get("description") or "")
        )
        if reparsed.ok and not _submitted_looks_dirty(reparsed.description):
            if not reparsed.price and raw.get("price"):
                reparsed = FlruSubmittedOffer(
                    description=reparsed.description,
                    price=str(raw["price"]),
                    delivery_days=reparsed.delivery_days or delivery_days,
                    ok=True,
                )
            elif reparsed.delivery_days is None and delivery_days is not None:
                reparsed = FlruSubmittedOffer(
                    description=reparsed.description,
                    price=reparsed.price,
                    delivery_days=delivery_days,
                    ok=True,
                )
            return _gate_submitted_offer(reparsed)

    if parsed.ok:
        cleaned = _clean_submitted_description(parsed.description)
        if cleaned and not _submitted_looks_dirty(cleaned):
            return _gate_submitted_offer(
                FlruSubmittedOffer(
                    description=cleaned,
                    price=parsed.price,
                    delivery_days=parsed.delivery_days,
                    ok=True,
                )
            )

    if parsed.error == "collapsed_preview":
        return FlruSubmittedOffer(
            ok=False,
            error="collapsed_preview",
            description=parsed.description,
            price=parsed.price,
            delivery_days=parsed.delivery_days,
        )

    snap = ""
    try:
        snap_raw = browser.snapshot()
        snap = snap_raw if isinstance(snap_raw, str) else ""
    except Exception:
        snap = ""
    if snap:
        if flru_page_looks_logged_out(snap):
            logger.warning(
                "flru_submitted_not_logged_in project_id=%s via=snapshot "
                "hint=deploy/flru_login_interactive.py",
                pid,
            )
            return FlruSubmittedOffer(ok=False, error="not_logged_in")
        html_parsed = parse_submitted_offer_from_text(snap)
        if html_parsed.ok and not _submitted_looks_dirty(html_parsed.description):
            return _gate_submitted_offer(html_parsed)
        if html_parsed.error == "not_logged_in":
            return html_parsed
        if html_parsed.error == "collapsed_preview":
            return html_parsed

    err = None
    if isinstance(raw, dict):
        err = raw.get("error")
    final_err = str(err or parsed.error or "read_failed")
    if final_err == "block_missing" and flru_page_looks_logged_out(
        "\n".join(x for x in (inner, snap) if x)
    ):
        final_err = "not_logged_in"
    return FlruSubmittedOffer(
        ok=False,
        error=final_err,
        price=parsed.price,
        delivery_days=parsed.delivery_days,
    )
