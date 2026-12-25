from __future__ import annotations

from pathlib import Path

import pytest

from src.config import Settings, get_enabled_sources, get_settings, load_sources

_LLM_ENV_KEYS = (
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "API_BASE_URL",
    "ANTHROPIC_API_KEY",
    "PROXY_API_KEY",
    "PROXY_BASE_URL",
)

_REQUIRED_ENV = {
    "TELEGRAM_BOT_TOKEN": "test-token",
    "TELEGRAM_CHAT_ID": "123456",
    "RESPONSE_JOURNAL": "data/test_journal.xlsx",
}


def _clear_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)


def _settings_from_env(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    _clear_llm_env(monkeypatch)
    _required_env(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return Settings(_env_file=None)


@pytest.fixture
def env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_llm_env(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.proxyapi.ru/openai/v1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123456")
    monkeypatch.setenv("RESPONSE_JOURNAL", "data/test_journal.xlsx")
    monkeypatch.setenv("BROWSER_ADAPTER", "cursor")
    get_settings.cache_clear()


def test_load_sources_yaml() -> None:
    config_path = Path("config/sources.yaml")
    sources = load_sources(config_path)
    kwork_sources = [s for s in sources if s.platform == "kwork"]
    assert len(kwork_sources) == 3
    by_id = {s.id: s for s in kwork_sources}
    assert by_id["kwork_dev_it"].url == "https://kwork.ru/projects?c=11"
    assert by_id["kwork_c5"].url == "https://kwork.ru/projects?c=5"
    assert by_id["kwork_c15"].url == "https://kwork.ru/projects?c=15"
    yandex = next(s for s in sources if s.id == "yandex_uslugi_it")
    assert yandex.platform == "yandex_uslugi"
    assert yandex.enabled is True
    assert "cab/orders" in (yandex.url or "")
    assert "rubric=4479" in (yandex.url or "")


def test_enabled_sources_include_kwork_and_yandex() -> None:
    enabled = get_enabled_sources("config/sources.yaml")
    ids = {s.id for s in enabled}
    assert {"kwork_dev_it", "kwork_c5", "kwork_c15", "yandex_uslugi_it", "flru_orders"} <= ids
    flru = next(s for s in enabled if s.id == "flru_orders")
    assert flru.platform == "flru"
    assert "kind=5" in (flru.url or "")
    assert "for_all=1" in (flru.url or "")
    assert flru.filters.get("for_all") is True


def test_settings_from_env(env_vars: None) -> None:
    settings = Settings(_env_file=None)
    assert settings.openai_api_key == "test-key"
    assert settings.telegram_bot_token == "test-token"
    assert settings.min_gpt_score == 7
    assert settings.scan_bootstrap_skip_pipeline is True
    assert settings.browser_adapter == "cursor"


def test_settings_missing_required_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings.cache_clear()
    _clear_llm_env(monkeypatch)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("RESPONSE_JOURNAL", raising=False)
    with pytest.raises(Exception):
        Settings(_env_file=None)


def test_kosareva_aliases_win_over_openai_and_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_from_env(
        monkeypatch,
        API_BASE_URL="https://api.kosareva.cloud/v1",
        ANTHROPIC_API_KEY="kosareva-test-key",
        OPENAI_API_KEY="openai-leftover-key",
        OPENAI_BASE_URL="https://api.openai.com/v1",
        PROXY_API_KEY="proxy-leftover-key",
        PROXY_BASE_URL="https://api.proxyapi.ru/openai/v1",
    )
    assert settings.openai_base_url == "https://api.kosareva.cloud/v1"
    assert settings.openai_api_key == "kosareva-test-key"


def test_api_base_url_ignores_proxy_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings_from_env(
        monkeypatch,
        API_BASE_URL="https://api.kosareva.cloud/v1",
        OPENAI_API_KEY="openai-test-key",
        PROXY_API_KEY="proxy-leftover-key",
        PROXY_BASE_URL="https://api.proxyapi.ru/openai/v1",
    )
    assert settings.openai_base_url == "https://api.kosareva.cloud/v1"
    assert settings.openai_api_key == "openai-test-key"


def test_api_base_url_does_not_fall_back_to_proxy_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_llm_env(monkeypatch)
    _required_env(monkeypatch)
    monkeypatch.setenv("API_BASE_URL", "https://api.kosareva.cloud/v1")
    monkeypatch.setenv("PROXY_API_KEY", "proxy-leftover-key")
    monkeypatch.setenv("PROXY_BASE_URL", "https://api.proxyapi.ru/openai/v1")
    with pytest.raises(Exception):
        Settings(_env_file=None)


def test_anthropic_key_wins_over_leftover_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_from_env(
        monkeypatch,
        ANTHROPIC_API_KEY="kosareva-test-key",
        OPENAI_API_KEY="openai-leftover-key",
        OPENAI_BASE_URL="https://api.proxyapi.ru/openai/v1",
    )
    assert settings.openai_api_key == "kosareva-test-key"
    assert settings.openai_base_url == "https://api.proxyapi.ru/openai/v1"


def test_openai_and_proxy_fallback_when_anthropic_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_from_env(
        monkeypatch,
        OPENAI_API_KEY="openai-test-key",
        OPENAI_BASE_URL="https://api.proxyapi.ru/openai/v1",
        PROXY_API_KEY="proxy-leftover-key",
        PROXY_BASE_URL="https://proxy.example/v1",
    )
    assert settings.openai_api_key == "openai-test-key"
    assert settings.openai_base_url == "https://api.proxyapi.ru/openai/v1"


def test_proxy_aliases_when_openai_and_anthropic_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_from_env(
        monkeypatch,
        PROXY_API_KEY="proxy-test-key",
        PROXY_BASE_URL="https://proxy.example/v1",
    )
    assert settings.openai_api_key == "proxy-test-key"
    assert settings.openai_base_url == "https://proxy.example/v1"


def test_anthropic_key_satisfies_required_without_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings_from_env(
        monkeypatch,
        API_BASE_URL="https://api.kosareva.cloud/v1",
        ANTHROPIC_API_KEY="kosareva-test-key",
    )
    assert settings.openai_api_key == "kosareva-test-key"
    assert settings.openai_base_url == "https://api.kosareva.cloud/v1"
