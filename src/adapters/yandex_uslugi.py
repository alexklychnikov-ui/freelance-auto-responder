"""Yandex Uslugi (Яндекс Исполнители) adapter — scan + read only (manual reply MVP).

Critical: never reuse Kwork browser storage. This adapter opens its own Playwright
context with ``settings.yandex_storage_state`` and ignores any shared browser passed
from the orchestrator (which is typically bound to Kwork storage).
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from src.adapters.yandex_urls import YANDEX_USLUGI_ORIGIN, yandex_order_url
from src.analyzer.response_text import sanitize_buyer_field
from src.browser.base import BrowserClient
from src.browser.factory import close_browser_client, get_browser_client
from src.config import Settings
from src.models import ProjectFull, ProjectPreview, ReplyEvent, SubmitResult

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.I,
)

LISTING_EXTRACTOR_JS = """
() => {
  const UUID =
    /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  const seen = new Set();
  const cards = [];
  const links = [...document.querySelectorAll('a[href*="/order/"]')];
  for (const link of links) {
    const href = link.getAttribute('href') || '';
    const m = href.match(UUID);
    if (!m) continue;
    const id = m[0].toLowerCase();
    if (seen.has(id)) continue;
    seen.add(id);
    const card =
      link.closest(
        '[data-id], [class*="order"], [class*="Order"], article, li, section'
      ) || link.parentElement;
    const titleEl =
      card?.querySelector('h1, h2, h3, [class*="title"], [class*="Title"]') ||
      link;
    let title = (titleEl?.textContent || '').replace(/\\s+/g, ' ').trim();
    if (!title || title.length < 3) {
      title = (link.textContent || '').replace(/\\s+/g, ' ').trim();
    }
    const budgetEl = card?.querySelector(
      '[class*="price"], [class*="Price"], [class*="budget"], [class*="Budget"]'
    );
    const budget_text = budgetEl
      ? (budgetEl.textContent || '').replace(/\\s+/g, ' ').trim()
      : null;
    const url = href.startsWith('http')
      ? href.split('?')[0]
      : 'https://uslugi.yandex.ru' + href.split('?')[0];
    cards.push({
      project_id: id,
      url,
      title: title.slice(0, 300),
      budget_text: budget_text || null,
      responses_count: null,
      published_at: null,
    });
  }
  return cards;
}
"""

ORDER_EXTRACTOR_JS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const UUID =
    /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  const pathId = (location.pathname.match(UUID) || [])[0] || null;
  const chromeLine = (t) =>
    /^(?:ваши\\s+заказы|поиск\\s+заказов|мой\\s+профиль|продвижение|подписки|настройки|уведомлен|главная\\s+страница|исполнители|выйти\\s+из\\s+аккаунта)$/i.test(
      norm(t)
    ) ||
    /главная\\s+страница\\s+яндекс\\s+исполнител/i.test(t || '');
  const stopLine = (t) =>
    /^(?:по\\s+договор[её]нности|стоим(?:ость|ости)|бюджет|срок|работа\\s+выполняется|заказчик|клиент|откликнутьс|не\\s+интересует)/i.test(
      norm(t)
    );

  const h1 =
    [...document.querySelectorAll('h1')].find((el) => {
      const t = norm(el.textContent);
      return t && !chromeLine(t) && t.length >= 3;
    }) || document.querySelector('h1');
  const title =
    norm(h1?.textContent) ||
    norm(document.querySelector('[class*="title"], [class*="Title"]')?.textContent) ||
    norm(document.title).replace(/\\s*[|·—-].*$/, '');

  // Prefer h1-anchored card. Bare <main> on executor SPA is often nav shell only.
  const pickRoot = () => {
    if (h1) {
      let el = h1.parentElement;
      for (let i = 0; i < 8 && el; i++) {
        const t = norm(el.innerText || '');
        if (t.length >= 80 && !chromeLine(t.slice(0, 60))) return el;
        const closer = el.closest(
          'section, article, [class*="order"], [class*="Order"], [class*="card"], [class*="Card"]'
        );
        if (closer && closer !== el) {
          const ct = norm(closer.innerText || '');
          if (ct.length >= 80) return closer;
        }
        el = el.parentElement;
      }
      if (h1.parentElement) return h1.parentElement;
    }
    for (const sel of ['article', '[role="main"]', 'main']) {
      const el = document.querySelector(sel);
      if (!el) continue;
      const t = norm(el.innerText || '');
      if (t.length >= 80 && !/ваши\\s+заказы.*поиск\\s+заказов.*мой\\s+профиль/i.test(t.slice(0, 200))) {
        return el;
      }
    }
    return document.body;
  };
  const root = pickRoot();

  const inNoise = (el) =>
    !!el?.closest(
      'aside, nav, header, [class*="sidebar"], [class*="Sidebar"], [class*="otherOrder"], [class*="OtherOrder"], [class*="other-order"], [class*="recommend"], [class*="Recommend"], [class*="similar"], [class*="Similar"]'
    );

  const descCandidates = [
    ...root.querySelectorAll(
      '[class*="description"], [class*="Description"], [class*="text"], article p, main p, p'
    ),
  ].filter((el) => !inNoise(el));
  let full_description = '';
  for (const el of descCandidates) {
    const t = norm(el.textContent);
    if (chromeLine(t)) continue;
    if (t.length > full_description.length) full_description = t;
  }
  if (full_description.length < 40 && h1) {
    // Line walk after h1 until budget/terms chrome.
    const lines = (root.innerText || '')
      .split(/\\n+/)
      .map((x) => x.trim())
      .filter(Boolean);
    const titleN = norm(title);
    let start = lines.findIndex((ln) => norm(ln) === titleN);
    if (start < 0) start = 0;
    const parts = [];
    for (let i = start + 1; i < lines.length; i++) {
      const ln = lines[i];
      if (chromeLine(ln)) continue;
      if (stopLine(ln) && parts.length) break;
      if (stopLine(ln) && !parts.length) continue;
      // Skip category crumbs like «Компьютеры и IT · Разработка сайтов»
      if (/^[^.]{3,80}\\s*·\\s*[^.]{3,80}$/.test(ln) && ln.length < 100) continue;
      if (/поиск\\s+исполнителей|создан\\s+\\d/i.test(ln)) continue;
      parts.push(ln);
      if (parts.join('\\n').length > 500) break;
    }
    full_description = parts.join('\\n').trim();
  }
  if (full_description.length < 40) {
    const raw = (root.innerText || '')
      .split(/\\n+/)
      .map((x) => x.trim())
      .filter((ln) => ln && !chromeLine(ln))
      .join('\\n');
    full_description = norm(raw).slice(0, 8000);
  }

  const isNegotiable = (t) =>
    /по\\s+договор[её]нност|договор[её]нност\\w*/i.test(t || '');
  const moneyRe =
    /(?:до\\s*)?\\d[\\d\\s\\u00a0]*\\s*₽|₽\\s*\\d[\\d\\s\\u00a0]*/i;
  const charLimitNoise = (t) => /\\d[\\d\\s]*\\s*символ/i.test(t || '');

  const pickBudgetTexts = () => {
    const nodes = [
      ...root.querySelectorAll(
        '[class*="price"], [class*="Price"], [class*="budget"], [class*="Budget"], [class*="cost"], [class*="Cost"]'
      ),
    ].filter((el) => !inNoise(el));
    const out = [];
    for (const el of nodes) {
      const t = norm(el.textContent);
      if (!t || charLimitNoise(t)) continue;
      out.push(t);
    }
    if (out.length) return out;
    // Fallback: lines near «Стоимость» / «Бюджет» inside the order card only.
    const lines = norm(root.innerText || '')
      .split(/\\n+/)
      .map(norm)
      .filter(Boolean);
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (!/стоим(?:ость|ости)|бюджет|цен[аыуе]/i.test(line)) continue;
      const chunk = [line, lines[i + 1] || ''].join(' ');
      if (charLimitNoise(chunk)) continue;
      out.push(chunk);
      if (out.length >= 2) break;
    }
    return out;
  };

  let desired_budget = null;
  let max_budget = null;
  const budgetTexts = pickBudgetTexts();
  if (budgetTexts.some(isNegotiable) && !budgetTexts.some((t) => moneyRe.test(t))) {
    desired_budget = null;
    max_budget = null;
  } else {
    const moneyBits = [];
    for (const t of budgetTexts) {
      if (isNegotiable(t) && !moneyRe.test(t)) continue;
      const m = t.match(moneyRe);
      if (!m) continue;
      const bit = norm(m[0]);
      if (bit && !moneyBits.includes(bit)) moneyBits.push(bit);
      if (moneyBits.length >= 2) break;
    }
    desired_budget = moneyBits[0] || null;
    max_budget = moneyBits.length > 1 ? moneyBits[1] : desired_budget;
  }

  let buyer = null;
  // Do NOT use [class*="user"] — matches logged-in account menu (own name).
  const buyerEl = document.querySelector(
    '[class*="clientName"], [class*="ClientName"], [class*="customerName"], [class*="CustomerName"], [data-qa*="customer"], [data-qa*="client"]'
  );
  if (buyerEl && !inNoise(buyerEl)) buyer = norm(buyerEl.textContent).slice(0, 80);

  return {
    project_id: pathId,
    title,
    full_description: full_description.slice(0, 8000),
    desired_budget,
    max_budget,
    buyer,
    offers_count: null,
    time_left: null,
  };
}
"""


class YandexAuthError(RuntimeError):
    """Raised when Yandex session is missing or redirected to passport/login."""


def _is_login_url(url: str) -> bool:
    low = (url or "").lower()
    if "passport.yandex" in low:
        return True
    if "login" in low and "yandex" in low:
        return True
    parsed = urlparse(low)
    if "uslugi.yandex" in (parsed.netloc or "") and "/auth" in (parsed.path or ""):
        return True
    return False


def _is_executor_cab_missing(url: str) -> bool:
    """Logged-in Yandex account without executor profile lands on /registration."""
    low = (url or "").lower()
    if "uslugi.yandex" not in low:
        return False
    if "/registration" in low:
        return True
    if "/cab/" not in low and "/order/" not in low:
        return True
    return False


_ORDERS_API_PATH = "/api/orders"
_SPA_FETCH_HEADER_KEYS = frozenset(
    {
        "accept",
        "x-csrf-token",
        "x-app-version",
        "x-expected-puid",
        "x-requested-with",
        "x-retpath-y",
        "referer",
        "user-agent",
    }
)


def build_orders_api_url(
    *,
    captured_url: str | None = None,
    listing_url: str | None = None,
    page: int = 0,
    drop_region: bool = True,
) -> str:
    """Build GET /api/orders URL; pagination uses 0-based ``p`` (not page/offset)."""
    source = (captured_url or "").strip()
    if source and _ORDERS_API_PATH in source:
        parsed = urlparse(source)
    else:
        listing = urlparse((listing_url or "").strip() or f"{YANDEX_USLUGI_ORIGIN}/cab/orders")
        q = parse_qs(listing.query, keep_blank_values=True)
        if "type" not in q:
            q["type"] = ["new"]
        if "completely_moderated" not in q:
            q["completely_moderated"] = ["1"]
        if "with_suggested_to_me" not in q:
            q["with_suggested_to_me"] = ["false"]
        parsed = urlparse(f"{YANDEX_USLUGI_ORIGIN}{_ORDERS_API_PATH}")
        parsed = parsed._replace(query=urlencode(q, doseq=True))

    q = parse_qs(parsed.query, keep_blank_values=True)
    if drop_region:
        q.pop("region", None)
    q["p"] = [str(max(0, int(page)))]
    return urlunparse(parsed._replace(query=urlencode(q, doseq=True)))


def parse_orders_api_payload(
    payload: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], int | None, int | None]:
    """Parse ``/api/orders`` JSON → listing cards + pagesCount/totalCount.

    Expected shape::
      ordersSearch.itemIds / pagesCount / totalCount
      orders.items[uuid] → id, title, createTime, reactionsCount, ...
    """
    if not isinstance(payload, dict):
        return [], None, None
    search = payload.get("ordersSearch")
    if not isinstance(search, dict):
        search = {}
    pages_count = search.get("pagesCount")
    total_count = search.get("totalCount")
    try:
        pages_count_i = int(pages_count) if pages_count is not None else None
    except (TypeError, ValueError):
        pages_count_i = None
    try:
        total_count_i = int(total_count) if total_count is not None else None
    except (TypeError, ValueError):
        total_count_i = None

    item_ids = search.get("itemIds")
    if not isinstance(item_ids, list):
        item_ids = []

    orders_block = payload.get("orders")
    items_map: dict[str, Any] = {}
    if isinstance(orders_block, dict):
        raw_items = orders_block.get("items")
        if isinstance(raw_items, dict):
            items_map = raw_items

    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in item_ids:
        oid = str(raw_id or "").strip().lower()
        if not oid or not _UUID_RE.fullmatch(oid) or oid in seen:
            continue
        seen.add(oid)
        item = items_map.get(raw_id) or items_map.get(oid) or {}
        if not isinstance(item, dict):
            item = {}
        title = str(item.get("title") or "").strip() or f"Заказ {oid[:8]}"
        reactions = item.get("reactionsCount")
        try:
            responses_count = int(reactions) if reactions is not None else None
        except (TypeError, ValueError):
            responses_count = None
        create_time = item.get("createTime")
        published_at: datetime | None = None
        if isinstance(create_time, (int, float)) and create_time > 0:
            published_at = datetime.fromtimestamp(int(create_time), tz=timezone.utc)
        elif isinstance(create_time, str) and create_time.strip().isdigit():
            published_at = datetime.fromtimestamp(
                int(create_time.strip()), tz=timezone.utc
            )
        cards.append(
            {
                "project_id": oid,
                "url": yandex_order_url(oid),
                "title": title[:300],
                "budget_text": None,
                "responses_count": responses_count,
                "published_at": published_at,
            }
        )
    return cards, pages_count_i, total_count_i


def merge_order_cards_unique(
    pages: list[list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Stable merge of paginated card lists by ``project_id``."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for page_cards in pages:
        for card in page_cards:
            pid = str(card.get("project_id") or "").lower()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            out.append(card)
    return out


def spa_orders_fetch_headers(raw_headers: dict[str, str] | None) -> dict[str, str]:
    """Keep only SPA headers needed for authenticated ``/api/orders`` fetch."""
    out: dict[str, str] = {}
    for key, value in (raw_headers or {}).items():
        low = key.lower()
        if low in _SPA_FETCH_HEADER_KEYS and value:
            out[low] = value
    if "accept" not in out:
        out["accept"] = "application/json, text/plain, */*"
    return out


def parse_listing_from_html(html: str) -> list[dict[str, Any]]:
    """Regex fallback when JS evaluate is unavailable (fixtures / FakeBrowser)."""
    seen: set[str] = set()
    cards: list[dict[str, Any]] = []
    for m in re.finditer(
        r'href=["\']([^"\']*/order/'
        r'([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})[^"\']*)["\']',
        html,
        flags=re.I,
    ):
        href, oid = m.group(1), m.group(2).lower()
        if oid in seen:
            continue
        seen.add(oid)
        window = html[max(0, m.start() - 200) : m.end() + 400]
        title = ""
        tm = re.search(r">([^<]{5,200})</a>", window, flags=re.I)
        if tm:
            title = re.sub(r"\s+", " ", tm.group(1)).strip()
        if not title:
            tm = re.search(r"<h[1-3][^>]*>([^<]+)", window, flags=re.I)
            if tm:
                title = re.sub(r"\s+", " ", tm.group(1)).strip()
        budget = None
        bm = re.search(
            r"(\d[\d\s\u00a0]*\s*₽|до\s*\d[\d\s\u00a0]*)",
            window,
            flags=re.I,
        )
        if bm:
            budget = re.sub(r"\s+", " ", bm.group(1)).strip()
        url = href if href.startswith("http") else f"{YANDEX_USLUGI_ORIGIN}{href}"
        url = url.split("?")[0]
        cards.append(
            {
                "project_id": oid,
                "url": url,
                "title": title or f"Заказ {oid[:8]}",
                "budget_text": budget,
                "responses_count": None,
                "published_at": None,
            }
        )
    return cards


_NEGOTIABLE_BUDGET_RE = re.compile(
    r"по\s+договор[её]нност|договор[её]нност\w*",
    re.I,
)
_ORDER_MONEY_RE = re.compile(
    r"(?:до\s*)?\d[\d\s\u00a0]*\s*₽|₽\s*\d[\d\s\u00a0]*",
    re.I,
)
_CHAR_LIMIT_RE = re.compile(r"\d[\d\s]*\s*символ", re.I)

# Executor-cabinet nav chrome often leaks into order description when scrape
# falls back to body.innerText (logged-in shell: «Ваши заказы», «Продвижение»…).
_YANDEX_CAB_CHROME_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Ваши\s+заказы", re.I),
    re.compile(r"Поиск\s+заказов", re.I),
    re.compile(r"Мой\s+профиль", re.I),
    re.compile(r"Продвижение", re.I),
    re.compile(r"Подписки", re.I),
    re.compile(r"Выйти\s+из\s+аккаунта", re.I),
    re.compile(r"Главная\s+страница\s+Яндекс\s+Исполнител", re.I),
)


def is_yandex_executor_cab_chrome(text: str) -> bool:
    """True when text is mostly the Yandex Executors cabinet chrome, not TZ."""
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if len(raw) < 40:
        return False
    hits = sum(1 for pat in _YANDEX_CAB_CHROME_MARKERS if pat.search(raw))
    return hits >= 3


def sanitize_yandex_order_description(desc: str) -> str:
    """Drop executor-cab chrome masquerading as order description."""
    body = (desc or "").strip()
    if not body:
        return ""
    # Strip leading chrome lines when real TZ follows (SPA often prepends nav).
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", body) if ln.strip()]
    chrome_line = re.compile(
        r"^(?:"
        r"ваши\s+заказы|поиск\s+заказов|мой\s+профиль|продвижение|подписки|"
        r"настройки|уведомлен|главная\s+страница|исполнители|выйти\s+из\s+аккаунта"
        r")$",
        re.I,
    )
    while lines and (
        chrome_line.match(lines[0])
        or re.search(r"главная\s+страница\s+яндекс\s+исполнител", lines[0], re.I)
    ):
        lines.pop(0)
    body = "\n".join(lines).strip() if lines else body
    body = re.sub(r"\s+", " ", body).strip() if "\n" not in body else body.strip()
    if is_yandex_executor_cab_chrome(body):
        logger.warning(
            "yandex_desc_rejected_cab_chrome len=%s head=%r",
            len(body),
            body[:120],
        )
        return ""
    return body


def _budgets_from_order_html(scoped_html: str) -> tuple[str | None, str | None]:
    """Extract desired/max budget from order card HTML only (no page-wide scrape)."""
    texts: list[str] = []
    for m in re.finditer(
        r'class="[^"]*(?:price|budget|cost)[^"]*"[^>]*>(.*?)</(?:div|span|p|li|td|dd)>',
        scoped_html,
        flags=re.I | re.DOTALL,
    ):
        raw = re.sub(r"<[^>]+>", " ", m.group(1))
        text = re.sub(r"\s+", " ", raw).strip()
        if text and not _CHAR_LIMIT_RE.search(text):
            texts.append(text)
    if not texts:
        plain = re.sub(r"<script[^>]*>.*?</script>", " ", scoped_html, flags=re.I | re.DOTALL)
        plain = re.sub(r"<style[^>]*>.*?</style>", " ", plain, flags=re.I | re.DOTALL)
        plain = re.sub(r"<[^>]+>", "\n", plain)
        for line in plain.splitlines():
            line = re.sub(r"\s+", " ", line).strip()
            if not line or _CHAR_LIMIT_RE.search(line):
                continue
            if re.search(r"стоим(?:ость|ости)|бюджет|цен[аыуе]", line, flags=re.I):
                texts.append(line)
    if texts and any(_NEGOTIABLE_BUDGET_RE.search(t) for t in texts):
        if not any(_ORDER_MONEY_RE.search(t) for t in texts):
            return None, None
    money: list[str] = []
    for t in texts:
        if _NEGOTIABLE_BUDGET_RE.search(t) and not _ORDER_MONEY_RE.search(t):
            continue
        m = _ORDER_MONEY_RE.search(t)
        if not m:
            continue
        bit = re.sub(r"\s+", " ", m.group(0)).strip()
        if bit and bit not in money:
            money.append(bit)
        if len(money) >= 2:
            break
    if not money:
        return None, None
    desired = money[0]
    max_b = money[1] if len(money) > 1 else desired
    return desired, max_b


def parse_order_from_html(html: str, order_id: str | None = None) -> dict[str, Any]:
    pid = (order_id or "").lower() or None
    if not pid:
        m = _UUID_RE.search(html)
        if m:
            pid = m.group(0).lower()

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

    # Prefer <main>/<article> so sidebar «Другие заказы» cannot leak budgets.
    scoped = html
    for pat in (r"<main[^>]*>(.*?)</main>", r"<article[^>]*>(.*?)</article>"):
        m = re.search(pat, html, flags=re.I | re.DOTALL)
        if m and len(m.group(1)) > 80:
            scoped = m.group(1)
            break

    desc = ""
    for pat in (
        r'class="[^"]*description[^"]*"[^>]*>(.*?)</(?:div|p|section)>',
        r"<article[^>]*>(.*?)</article>",
        r"<main[^>]*>(.*?)</main>",
    ):
        m = re.search(pat, scoped if "description" in pat else html, flags=re.I | re.DOTALL)
        if m:
            raw = re.sub(r"<script[^>]*>.*?</script>", " ", m.group(1), flags=re.I | re.DOTALL)
            raw = re.sub(r"<style[^>]*>.*?</style>", " ", raw, flags=re.I | re.DOTALL)
            text = re.sub(r"<[^>]+>", " ", raw)
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > len(desc):
                desc = text

    desired, max_b = _budgets_from_order_html(scoped)

    buyer = None
    bm = re.search(
        r'(?:заказчик|клиент)[^<]{0,40}</[^>]+>\s*<[^>]+>([^<]{2,80})',
        scoped,
        flags=re.I,
    )
    if bm:
        buyer = re.sub(r"\s+", " ", bm.group(1)).strip()

    return {
        "project_id": pid,
        "title": title,
        "full_description": sanitize_yandex_order_description(desc[:8000]),
        "desired_budget": desired,
        "max_budget": max_b,
        "buyer": buyer,
        "offers_count": None,
        "time_left": None,
    }


def _parse_published(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(int(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(int(text), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class YandexSubmittedOffer:
    description: str = ""
    price: str | None = None
    ok: bool = False
    error: str | None = None


SUBMITTED_OFFER_EXTRACTOR_JS = """
() => {
  const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const isTimeAgo = (t) => /^\\d+\\s*(?:минут|минуту|час|часа|часов|день|дня|дней|недел)\\w*\\s+назад$/i.test(norm(t));
  const isEdit = (t) => /^редактировать$/i.test(norm(t));
  const isStatus = (t) => /^(?:не\\s+)?просмотрен$/i.test(norm(t));
  const isPriceLine = (t) => /^предложенная\\s+цена\\s*:/i.test(norm(t));
  const isHeading = (t) => /^ваш\\s+отклик$/i.test(norm(t));

  const pickPrice = (t) => {
    const m = norm(t).match(/предложенная\\s+цена\\s*:\\s*(.+)$/i);
    if (!m) return null;
    const digits = (m[1].match(/\\d[\\d\\s\\u00a0]*/) || [''])[0].replace(/[^\\d]/g, '');
    return digits || null;
  };

  // Prefer DOM: heading «Ваш отклик» → siblings until time-ago / Редактировать.
  const nodes = [...document.querySelectorAll('h1,h2,h3,h4,div,span,p,button,a,li')];
  const heading = nodes.find((el) => isHeading(el.textContent || ''));
  if (heading) {
    const root = heading.closest('section,article,[class*="offer"],[class*="response"],[class*="Response"]')
      || heading.parentElement;
    let price = null;
    const parts = [];
    const walk = root ? [...root.querySelectorAll('*')] : [];
    let passedHeading = false;
    for (const el of walk) {
      const t = (el.textContent || '').trim();
      if (!t) continue;
      if (isHeading(t)) { passedHeading = true; continue; }
      if (!passedHeading) continue;
      if (isTimeAgo(t) || isEdit(t)) break;
      if (isStatus(t)) continue;
      if (isPriceLine(t)) {
        price = pickPrice(t) || price;
        continue;
      }
      // Skip short chrome lines (price-only leftovers).
      if (/^\\d[\\d\\s\\u00a0]*\\s*₽/.test(t) && t.length < 40) {
        if (!price) {
          const digits = t.replace(/[^\\d]/g, '');
          if (digits) price = digits;
        }
        continue;
      }
      // Prefer leaf-ish text blocks (avoid duplicating parent containers).
      if (el.children && el.children.length > 2 && t.length > 200) continue;
      if (parts.length && parts[parts.length - 1].includes(t)) continue;
      if (parts.some((p) => t.includes(p) && t.length > p.length + 20)) {
        // parent swallowed previous — replace
        while (parts.length && t.includes(parts[parts.length - 1])) parts.pop();
      }
      parts.push(t);
    }
    const description = parts.join('\\n').replace(/\\n{3,}/g, '\\n\\n').trim();
    if (description.length >= 20) {
      return { ok: true, error: null, description, price, via: 'dom' };
    }
  }

  // Fallback: page innerText + cut at first structural chrome line.
  const full = document.body?.innerText || '';
  const start = full.search(/ваш\\s+отклик/i);
  if (start < 0) {
    return { ok: false, error: 'block_missing', description: '', price: null };
  }
  let chunk = full.slice(start);
  const cutRe = /\\n\\s*(?:\\d+\\s*(?:минут|минуту|час|часа|часов|день|дня|дней|недел)\\w*\\s+назад|редактировать|другие\\s+заказы|предложения\\s+исполнителей)/i;
  const cut = chunk.search(cutRe);
  if (cut > 40) chunk = chunk.slice(0, cut);

  let price = null;
  const pm = chunk.match(/предложенная\\s+цена\\s*:\\s*([^\\n]+)/i);
  if (pm) {
    const digits = (pm[1].match(/\\d[\\d\\s\\u00a0]*/) || [''])[0].replace(/[^\\d]/g, '');
    if (digits) price = digits;
  }

  let body = chunk;
  body = body.replace(/^ваш\\s+отклик\\s*/i, '');
  body = body.replace(/^(?:не\\s+)?просмотрен\\s*/i, '');
  body = body.replace(/^предложенная\\s+цена\\s*:[^\\n]*\\n?/i, '');
  body = body.replace(/^\\s*\\d[\\d\\s\\u00a0]*\\s*₽[^\\n]*\\n?/i, '');
  body = body.replace(/\\n{3,}/g, '\\n\\n').trim();
  if (body.length < 20) {
    return { ok: false, error: 'empty_body', description: '', price };
  }
  return { ok: true, error: null, description: body, price, via: 'text' };
}
"""


# Structural page chrome after «Ваш отклик» — same on any order, not promo copy.
_SUBMITTED_OFFER_TAIL_RE = re.compile(
    r"\n\s*(?:"
    r"\d+\s*(?:минут|минуту|час|часа|часов|день|дня|дней|недел)\w*\s+назад|"
    r"редактировать|"
    r"другие\s+заказы|"
    r"предложения\s+исполнителей"
    r")",
    re.I,
)


def parse_submitted_offer_from_text(text: str) -> YandexSubmittedOffer:
    """Parse «Ваш отклик» from page text; stop at first structural UI boundary."""
    full = text or ""
    start = re.search(r"ваш\s+отклик", full, flags=re.I)
    if not start:
        return YandexSubmittedOffer(ok=False, error="block_missing")
    chunk = full[start.start() :]
    cut = _SUBMITTED_OFFER_TAIL_RE.search(chunk)
    if cut and cut.start() > 40:
        chunk = chunk[: cut.start()]

    price: str | None = None
    pm = re.search(r"предложенная\s+цена\s*:\s*([^\n]+)", chunk, flags=re.I)
    if pm:
        digits = re.sub(r"[^\d]", "", pm.group(1))
        if digits:
            price = digits

    body = chunk
    body = re.sub(r"^ваш\s+отклик\s*", "", body, count=1, flags=re.I)
    body = re.sub(r"^(?:не\s+)?просмотрен\s*", "", body, count=1, flags=re.I)
    body = re.sub(r"^предложенная\s+цена\s*:[^\n]*\n?", "", body, count=1, flags=re.I)
    body = re.sub(
        r"^\s*\d[\d\s\u00a0]*\s*₽[^\n]*\n?",
        "",
        body,
        count=1,
        flags=re.I,
    )
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    if len(body) < 20:
        return YandexSubmittedOffer(ok=False, error="empty_body", price=price)
    return YandexSubmittedOffer(description=body, price=price, ok=True)


def read_submitted_offer_text(
    browser: BrowserClient, order_id: str
) -> YandexSubmittedOffer:
    """Open /order/{uuid} and read the «Ваш отклик» block (post-submit)."""
    oid = str(order_id or "").strip().lower()
    if not _UUID_RE.fullmatch(oid):
        return YandexSubmittedOffer(ok=False, error="bad_order_id")
    url = yandex_order_url(oid)
    try:
        browser.navigate(url)
        if hasattr(browser, "wait_ms"):
            browser.wait_ms(2500)
    except Exception as exc:
        return YandexSubmittedOffer(ok=False, error=f"navigate_failed: {exc}")

    try:
        raw = browser.evaluate(SUBMITTED_OFFER_EXTRACTOR_JS)
    except Exception as exc:
        logger.warning("yandex_submitted_js_failed order_id=%s err=%s", oid, exc)
        raw = None

    if isinstance(raw, dict) and raw.get("ok") and str(raw.get("description") or "").strip():
        return YandexSubmittedOffer(
            description=str(raw["description"]).strip(),
            price=(str(raw["price"]) if raw.get("price") else None),
            ok=True,
        )

    snap = browser.snapshot() or ""
    parsed = parse_submitted_offer_from_text(snap)
    if parsed.ok:
        return parsed
    err = None
    if isinstance(raw, dict):
        err = raw.get("error")
    return YandexSubmittedOffer(
        ok=False,
        error=str(err or parsed.error or "read_failed"),
        price=parsed.price,
    )


class YandexUslugiAdapter:
    """Scan cab/orders + read /order/{uuid}. No autofill/submit."""

    platform_id = "yandex_uslugi"

    def __init__(
        self,
        *,
        source_key: str,
        listing_url: str,
        settings: Settings,
        browser: Any | None = None,
    ) -> None:
        # Shared Kwork browser (if any) is intentionally ignored — see module docstring.
        _ = browser
        self.source_key = source_key
        self.listing_url = listing_url
        self.settings = settings
        self._browser: Any | None = None
        self._owns_browser = True

    def _storage_path(self) -> str | None:
        path = (self.settings.yandex_storage_state or "").strip()
        return path or None

    def _get_browser(self) -> Any:
        if self._browser is None:
            storage = self._storage_path()
            self._browser = get_browser_client(
                self.settings, storage_state_path=storage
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
            raise YandexAuthError(
                "not_logged_in: нет сессии Яндекс Услуги — "
                "запусти deploy/yandex_login_interactive.py"
            )
        if _is_executor_cab_missing(url):
            raise YandexAuthError(
                "not_logged_in: нет кабинета исполнителя (редирект на "
                f"{url or '/registration'}) — пройди регистрацию на uslugi.yandex.ru "
                "и перезапусти deploy/yandex_login_interactive.py"
            )
        # Soft probe: cab/orders for guests often redirects to passport
        snap = ""
        try:
            snap = (browser.snapshot() or "")[:2000].lower()
        except Exception:
            pass
        if "passport.yandex" in snap or "войдите" in snap and "passport" in url.lower():
            raise YandexAuthError(
                "not_logged_in: редирект на passport — обнови yandex_storage.json"
            )

    def _scan_via_orders_api(self, browser: Any) -> list[dict[str, Any]] | None:
        """Fetch multi-page ``/api/orders`` feed via Playwright page + SPA CSRF.

        Returns card dicts on success, or ``None`` to trigger DOM fallback.
        """
        ensure_page = getattr(browser, "_ensure_page", None)
        if not callable(ensure_page):
            return None
        try:
            page = ensure_page()
        except Exception as exc:
            logger.warning(
                "yandex_scan_api_no_page source=%s err=%s", self.source_key, exc
            )
            return None

        captured: list[dict[str, Any]] = []

        def on_response(resp: Any) -> None:
            try:
                url = getattr(resp, "url", "") or ""
                if _ORDERS_API_PATH not in url:
                    return
                body = None
                try:
                    body = resp.json()
                except Exception:
                    body = None
                req = getattr(resp, "request", None)
                headers = {}
                if req is not None:
                    try:
                        headers = dict(req.headers)
                    except Exception:
                        headers = {}
                captured.append({"url": url, "headers": headers, "body": body})
            except Exception:
                return

        page.on("response", on_response)
        try:
            if hasattr(browser, "wait_ms"):
                browser.wait_ms(800)
            try:
                page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                logger.warning(
                    "yandex_scan_api_reload_failed source=%s err=%s",
                    self.source_key,
                    exc,
                )
                try:
                    page.goto(
                        self.listing_url,
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                except Exception as goto_exc:
                    logger.warning(
                        "yandex_scan_api_goto_failed source=%s err=%s",
                        self.source_key,
                        goto_exc,
                    )
                    return None
            if hasattr(page, "wait_for_timeout"):
                page.wait_for_timeout(2000)
            # Wait briefly for SPA XHR if reload raced ahead of listener.
            for _ in range(10):
                if captured:
                    break
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(300)
        finally:
            try:
                page.remove_listener("response", on_response)
            except Exception:
                pass

        if not captured:
            logger.warning(
                "yandex_scan_api_no_capture source=%s", self.source_key
            )
            return None

        first = captured[0]
        spa_headers = spa_orders_fetch_headers(first.get("headers"))
        if "x-csrf-token" not in spa_headers:
            logger.warning(
                "yandex_scan_api_no_csrf source=%s keys=%s",
                self.source_key,
                sorted(spa_headers.keys()),
            )
            return None

        drop_region = bool(getattr(self.settings, "yandex_drop_region", True))
        max_pages = max(1, int(getattr(self.settings, "yandex_listing_pages", 5) or 5))
        pages_count: int | None = None
        total_count: int | None = None
        page_cards: list[list[dict[str, Any]]] = []

        # Seed from first captured SPA body (usually p=0 with region).
        seed_cards, pages_count, total_count = parse_orders_api_payload(
            first.get("body") if isinstance(first.get("body"), dict) else None
        )
        # Always re-fetch from p=0 with our query (drop region) for freshness.
        for p in range(max_pages):
            if pages_count is not None and p >= pages_count:
                break
            api_url = build_orders_api_url(
                captured_url=str(first.get("url") or ""),
                listing_url=self.listing_url,
                page=p,
                drop_region=drop_region,
            )
            js = (
                "async () => {\n"
                f"  const url = {json.dumps(api_url)};\n"
                f"  const headers = {json.dumps(spa_headers, ensure_ascii=False)};\n"
                "  const res = await fetch(url, {credentials: 'include', headers});\n"
                "  const text = await res.text();\n"
                "  let json = null;\n"
                "  try { json = JSON.parse(text); } catch (e) {}\n"
                "  return {status: res.status, ok: res.ok, json};\n"
                "}"
            )
            try:
                raw = page.evaluate(js)
            except Exception as exc:
                logger.warning(
                    "yandex_scan_api_fetch_failed source=%s p=%s err=%s",
                    self.source_key,
                    p,
                    exc,
                )
                if p == 0:
                    return None
                break
            if not isinstance(raw, dict) or not raw.get("ok"):
                logger.warning(
                    "yandex_scan_api_http_error source=%s p=%s status=%s",
                    self.source_key,
                    p,
                    (raw or {}).get("status") if isinstance(raw, dict) else None,
                )
                if p == 0:
                    return None
                break
            cards, pc, tc = parse_orders_api_payload(
                raw.get("json") if isinstance(raw.get("json"), dict) else None
            )
            if pc is not None:
                pages_count = pc
            if tc is not None:
                total_count = tc
            if not cards:
                break
            page_cards.append(cards)

        merged = merge_order_cards_unique(page_cards)
        if not merged and seed_cards and not drop_region:
            # Last resort: SPA body without re-fetch (region kept).
            merged = seed_cards
        if not merged:
            return None

        pages_fetched = len(page_cards) or 1
        logger.info(
            "yandex_scan source=%s cards=%d pages=%d total=%s via=api",
            self.source_key,
            len(merged),
            pages_fetched,
            total_count if total_count is not None else "?",
        )
        return merged

    def _scan_via_dom(self, browser: Any) -> list[dict[str, Any]]:
        raw_cards = browser.evaluate(LISTING_EXTRACTOR_JS)
        if not isinstance(raw_cards, list) or not raw_cards:
            snapshot = browser.snapshot()
            raw_cards = parse_listing_from_html(snapshot)
            self._ensure_logged_in(browser)
        return list(raw_cards or [])

    def scan_new(self) -> list[ProjectPreview]:
        browser = self._get_browser()
        via = "dom"
        try:
            browser.navigate(self.listing_url)
            self._ensure_logged_in(browser)
            raw_cards = self._scan_via_orders_api(browser)
            if raw_cards is None:
                logger.warning(
                    "yandex_scan_api_fallback_dom source=%s", self.source_key
                )
                raw_cards = self._scan_via_dom(browser)
                via = "dom"
            else:
                via = "api"
        except YandexAuthError:
            raise
        except Exception as exc:
            logger.exception("yandex_scan_failed source=%s", self.source_key)
            raise YandexAuthError(f"yandex_scan_failed: {exc}") from exc

        previews: list[ProjectPreview] = []
        for item in raw_cards or []:
            pid = str(item.get("project_id") or "").lower()
            if not _UUID_RE.fullmatch(pid):
                continue
            previews.append(
                ProjectPreview(
                    platform=self.platform_id,
                    source_key=self.source_key,
                    project_id=pid,
                    url=str(item.get("url") or yandex_order_url(pid)),
                    title=str(item.get("title") or ""),
                    budget_text=item.get("budget_text"),
                    published_at=_parse_published(item.get("published_at")),
                    responses_count=item.get("responses_count"),
                )
            )
        if via == "dom":
            logger.info(
                "yandex_scan source=%s cards=%d via=dom",
                self.source_key,
                len(previews),
            )
        return previews

    def read_full(self, project_id: str) -> ProjectFull:
        pid = str(project_id).lower().strip()
        url = yandex_order_url(pid)
        browser = self._get_browser()
        try:
            browser.navigate(url)
            self._ensure_logged_in(browser)
            if hasattr(browser, "wait_ms"):
                browser.wait_ms(3000)
            raw = browser.evaluate(ORDER_EXTRACTOR_JS)
            if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
                snapshot = browser.snapshot()
                raw = parse_order_from_html(snapshot, order_id=pid)
            self._ensure_logged_in(browser)
        except YandexAuthError:
            raise
        except Exception as exc:
            logger.exception("yandex_read_failed project_id=%s", pid)
            raise RuntimeError(f"yandex_read_failed: {exc}") from exc

        title = str(raw.get("title") or "").strip()
        desc = sanitize_yandex_order_description(
            str(raw.get("full_description") or "").strip()
        )
        try:
            from src.adapters.yandex_attachments import (
                enrich_description_with_attachments,
            )

            html_snap = None
            try:
                html_snap = browser.snapshot()
            except Exception:
                html_snap = None
            desc = enrich_description_with_attachments(
                desc, html=html_snap, browser=browser
            )
        except Exception:
            logger.exception("yandex_enrich_attachments_outer_failed")
        return ProjectFull(
            platform=self.platform_id,
            source_key=self.source_key,
            project_id=pid,
            url=url,
            title=title or f"Заказ {pid[:8]}",
            full_description=desc,
            desired_budget=raw.get("desired_budget"),
            max_budget=raw.get("max_budget"),
            offers_count=raw.get("offers_count"),
            buyer=sanitize_buyer_field(raw.get("buyer")),
            time_left=raw.get("time_left"),
        )

    def submit_response(
        self, project_id: str, text: str, price: str | None
    ) -> SubmitResult:
        return SubmitResult(
            success=False,
            project_id=project_id,
            message="manual_only: autofill/submit для Яндекс Услуги не реализован",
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
