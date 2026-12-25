from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from src.adapters.kwork_auth import (
    KWORK_HOME_URL,
    KWORK_LOGIN_URL,
    KworkAuthError,
    KworkCredentials,
    ensure_logged_in,
    is_logged_in,
    login,
)


def _kwork_session_visible(url: str) -> bool:
    current = (url or "").strip().lower()
    if not current or current == "about:blank":
        return False
    return "kwork.ru" in current


class AuthBrowser:
    def __init__(self, logged_in: bool = False) -> None:
        self.logged_in = logged_in
        self.current_url = "about:blank"
        self.urls: list[str] = []
        self.eval_calls: list[str] = []

    def navigate(self, url: str) -> None:
        self.urls.append(url)
        self.current_url = url
        if self.logged_in and (
            url.rstrip("/") in {KWORK_HOME_URL.rstrip("/"), "https://kwork.ru"}
            or "/login" in url
            or url.rstrip("/").endswith("/seller")
        ):
            self.logged_in = True

    def evaluate(self, js: str):
        self.eval_calls.append(js)
        if "location.pathname.startsWith" in js or "Вход" in js:
            if not _kwork_session_visible(self.current_url):
                return False
            return self.logged_in
        if "btn.click()" in js:
            if self.logged_in and _kwork_session_visible(self.current_url):
                return {"ok": False, "reason": "inputs_not_found"}
            self.logged_in = True
            return {"ok": True}
        return None

    def snapshot(self) -> str:
        return ""

    def click(self, _sel: str) -> None:
        pass

    def fill(self, _sel: str, _text: str) -> None:
        pass

    def screenshot(self) -> bytes:
        return b""


def test_is_logged_in_false() -> None:
    browser = AuthBrowser(logged_in=False)
    assert is_logged_in(browser) is False


def test_is_logged_in_true() -> None:
    browser = AuthBrowser(logged_in=True)
    assert is_logged_in(browser) is False
    browser.navigate(KWORK_HOME_URL)
    assert is_logged_in(browser) is True


def test_blank_browser_hides_live_session_until_kwork_navigate() -> None:
    browser = AuthBrowser(logged_in=True)
    assert browser.current_url == "about:blank"
    assert is_logged_in(browser) is False
    browser.navigate(KWORK_HOME_URL)
    assert is_logged_in(browser) is True


def test_ensure_logged_in_skips_when_session_active() -> None:
    browser = AuthBrowser(logged_in=True)
    creds = KworkCredentials(login="user@test.ru", password="secret")
    ensure_logged_in(browser, creds)
    assert KWORK_HOME_URL in browser.urls
    assert KWORK_LOGIN_URL not in browser.urls


def test_ensure_logged_in_fresh_logged_in_does_not_open_login() -> None:
    browser = AuthBrowser(logged_in=True)
    creds = KworkCredentials(login="user@test.ru", password="secret")
    ensure_logged_in(browser, creds)
    assert browser.urls[0] == KWORK_HOME_URL
    assert KWORK_LOGIN_URL not in browser.urls


def test_ensure_logged_in_performs_login() -> None:
    browser = AuthBrowser(logged_in=False)
    creds = KworkCredentials(login="user@test.ru", password="secret")
    ensure_logged_in(browser, creds)
    assert KWORK_HOME_URL in browser.urls
    assert KWORK_LOGIN_URL in browser.urls
    assert browser.logged_in is True


def test_ensure_logged_in_without_creds_raises() -> None:
    browser = AuthBrowser(logged_in=False)
    with pytest.raises(KworkAuthError, match="KWORK_LOGIN"):
        ensure_logged_in(browser, None)


def test_login_already_logged_in_skips_form() -> None:
    browser = AuthBrowser(logged_in=True)
    login(browser, KworkCredentials(login="user@test.ru", password="secret"))
    assert KWORK_LOGIN_URL in browser.urls
    assert not any("btn.click()" in js for js in browser.eval_calls)
    assert browser.logged_in is True


def test_login_inputs_not_found_succeeds_when_session_active() -> None:
    browser = MagicMock()
    logged_checks = {"n": 0}

    def _evaluate(js: str):
        if "location.pathname.startsWith" in js or "Вход" in js:
            logged_checks["n"] += 1
            return logged_checks["n"] >= 2
        return {"ok": False, "reason": "inputs_not_found"}

    browser.evaluate.side_effect = _evaluate
    login(browser, KworkCredentials(login="user@test.ru", password="secret"))
    browser.navigate.assert_called_with(KWORK_LOGIN_URL)
    assert logged_checks["n"] >= 2


def test_login_inputs_not_found_raises_when_still_logged_out() -> None:
    browser = MagicMock()

    def _evaluate(js: str):
        if "location.pathname.startsWith" in js or "Вход" in js:
            return False
        return {"ok": False, "reason": "inputs_not_found"}

    browser.evaluate.side_effect = _evaluate
    with pytest.raises(KworkAuthError, match="inputs_not_found"):
        login(browser, KworkCredentials(login="a", password="b"))


def test_login_captcha_raises() -> None:
    browser = MagicMock()

    def _evaluate(js: str):
        if "location.pathname.startsWith" in js or "Вход" in js:
            return False
        return {"ok": False, "reason": "captcha"}

    browser.evaluate.side_effect = _evaluate
    with pytest.raises(KworkAuthError, match="CAPTCHA"):
        login(browser, KworkCredentials(login="a", password="b"))
