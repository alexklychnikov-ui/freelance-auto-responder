from __future__ import annotations

from src.adapters import kwork as kwork_mod
from src.adapters.kwork import _stages_dom_ok, _wait_offer_form_ready


class _RecordingBrowser:
    def __init__(self, ready_after: int) -> None:
        self.ready_after = ready_after
        self.evaluate_calls = 0
        self.waited_ms = 0
        self.wait_calls: list[int] = []

    def wait_ms(self, ms: int) -> None:
        self.wait_calls.append(ms)
        self.waited_ms += ms


def test_wait_offer_form_ready_exits_early(monkeypatch) -> None:
    browser = _RecordingBrowser(ready_after=3)

    def fake_ready(b: _RecordingBrowser) -> bool:
        b.evaluate_calls += 1
        return b.evaluate_calls >= b.ready_after

    monkeypatch.setattr(kwork_mod, "_offer_form_looks_ready", fake_ready)
    assert _wait_offer_form_ready(browser, timeout_ms=3000, interval_ms=250) is True
    assert browser.evaluate_calls == 3
    assert browser.waited_ms == 500
    assert browser.waited_ms < 6000


def test_wait_offer_form_ready_timeout_continues_style(monkeypatch) -> None:
    browser = _RecordingBrowser(ready_after=99)

    def never_ready(b: _RecordingBrowser) -> bool:
        b.evaluate_calls += 1
        return False

    monkeypatch.setattr(kwork_mod, "_offer_form_looks_ready", never_ready)
    assert _wait_offer_form_ready(browser, timeout_ms=3000, interval_ms=250) is False
    assert browser.waited_ms == 3000
    assert browser.waited_ms < 6000
    assert browser.evaluate_calls == 13  # initial + after each of 12 waits


def test_wait_offer_form_ready_immediate(monkeypatch) -> None:
    browser = _RecordingBrowser(ready_after=1)

    def ready_now(b: _RecordingBrowser) -> bool:
        b.evaluate_calls += 1
        return True

    monkeypatch.setattr(kwork_mod, "_offer_form_looks_ready", ready_now)
    assert _wait_offer_form_ready(browser, timeout_ms=3000, interval_ms=250) is True
    assert browser.waited_ms == 0
    assert browser.evaluate_calls == 1


def test_stages_dom_ok_accepts_matching_rows() -> None:
    stages = [("Этап 1", 55000), ("Этап 2", 45000)]
    read = {
        "prices": ["55000", "45000"],
        "rows": [{"title": "Этап 1"}, {"title": "Этап 2"}],
        "vueStages": [],
    }
    assert _stages_dom_ok(stages, read) is True


def test_stages_dom_ok_rejects_missing_prices() -> None:
    stages = [("Этап 1", 55000), ("Этап 2", 45000)]
    read = {
        "prices": ["55000"],
        "rows": [{"title": "Этап 1"}, {"title": "Этап 2"}],
        "vueStages": [],
    }
    assert _stages_dom_ok(stages, read) is False


def test_stages_dom_ok_rejects_undefined_titles() -> None:
    stages = [("Этап 1", 5000), ("Этап 2", 5000)]
    read = {
        "prices": ["5000", "5000"],
        "rows": [{"title": "Этап 1"}, {"title": "undefined"}],
        "vueStages": [],
    }
    assert _stages_dom_ok(stages, read) is False


def test_stages_dom_ok_rejects_wrong_title() -> None:
    stages = [("Этап 1", 55000), ("Этап 2", 45000)]
    read = {
        "prices": ["55000", "45000"],
        "rows": [{"title": "Старый этап"}, {"title": "Этап 2"}],
        "vueStages": [],
    }
    assert _stages_dom_ok(stages, read) is False


def test_stage_title_matches_partial() -> None:
    from src.adapters.kwork import _stage_title_matches

    assert _stage_title_matches(
        "Анализ ТЗ и реализация основной части",
        "Анализ ТЗ и реализация основной части",
    )
    assert not _stage_title_matches("Этап 1", "undefined")


def test_order_title_required_when_milestone(monkeypatch) -> None:
    from src.adapters import kwork as kwork_mod

    monkeypatch.setattr(kwork_mod, "_is_milestone_payment_selected", lambda _b: True)
    assert kwork_mod._order_title_required(object()) is False

    monkeypatch.setattr(kwork_mod, "_is_milestone_payment_selected", lambda _b: False)
    assert kwork_mod._order_title_required(object()) is True


def test_stages_dom_ok_accepts_vue_titles() -> None:
    stages = [("Анализ", 7000), ("Сдача", 3000)]
    read = {
        "prices": ["7000", "3000"],
        "rows": [{"title": ""}, {"title": ""}],
        "vueStages": [
            {"title": "Анализ", "price": 7000},
            {"title": "Сдача", "price": 3000},
        ],
    }
    assert _stages_dom_ok(stages, read) is True
