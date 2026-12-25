from __future__ import annotations

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


OPENAI_MODEL_ROLES = (
    "draft",
    "logic",
    "expert",
    "revise",
    "score",
    "evidence",
    "escalation",
    "estimate",
    "qa",
)


def _nonempty_str(data: dict[str, Any], *keys: str) -> str:
    for key in keys:
        raw = data.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if text:
            return text
    return ""


class SourceConfig(BaseModel):
    id: str
    platform: str
    enabled: bool = False
    url: str | None = None
    channel: str | None = None
    scan_interval_minutes: int = 15
    bootstrap: bool = True
    filters: dict[str, Any] = Field(default_factory=dict)
    last_message_id: int = 0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: str
    openai_base_url: str = "https://api.proxyapi.ru/openai/v1"
    api_base_url: str = ""
    anthropic_api_key: str = ""
    proxy_api_key: str = ""
    proxy_base_url: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_model_draft: str = ""
    openai_model_logic: str = ""
    openai_model_expert: str = ""
    openai_model_revise: str = ""
    openai_model_score: str = ""
    openai_model_evidence: str = ""
    openai_model_escalation: str = ""
    openai_model_estimate: str = ""
    openai_model_qa: str = ""

    telegram_bot_token: str
    telegram_chat_id: str

    browser_adapter: str = "external"
    browsermcp_server: str | None = None
    browser_navigate_wait_seconds: float = 2.0

    response_journal: str
    database_path: str = "data/seen_projects.db"
    sources_config_path: str = "config/sources.yaml"
    lightrag_mcp: str = "user-lightrag"
    lightrag_base_url: str = ""
    lightrag_api_key: str = ""
    headroom_proxy_url: str = "http://127.0.0.1:8787"
    headroom_compress_context: bool = True
    headroom_context_min_chars: int = 2500
    github_username: str = "alexklychnikov-ui"
    github_token: str = ""
    github_stack_cache: str = "data/github_stack_cache.json"

    scan_interval_minutes: int = 15
    min_gpt_score: int = 7
    budget_ceiling_price_multiplier: float = 2.0
    offer_price_competitive_factor: float = 0.8
    # TBD/negotiable budgets: labor MVP ask instead of full-market fair
    negotiable_mvp_pricing: bool = True
    offer_pricing_mode: str = "hungry"  # hungry | normal
    offer_hungry_factor: float = 0.65
    offer_mvp_hourly_rate_rub: int = 3000

    # Zerocoder curator profile (detect + dedicated prompts/gates)
    curator_auto_detect: bool = True
    curator_profile_enabled: bool = True

    quick_win_enabled: bool = True
    quick_win_min_score: int = 5
    quick_win_max_budget_rub: int = 10_000
    quick_win_max_offers_count: int = 40
    quick_win_max_delivery_days: int = 2

    experience_win_enabled: bool = True
    experience_win_min_budget_rub: int = 500
    experience_win_max_budget_rub: int = 1_000
    experience_win_min_score: int = 4
    experience_win_min_matched_skills: int = 1
    max_daily_responses: int = 5
    require_telegram_approval: bool = True
    scan_bootstrap_skip_pipeline: bool = True
    scan_early_exit_known_count: int = 5

    response_examples_dir: str = ""
    dry_run_submit: bool = False
    prepare_only_no_submit: bool = True
    default_offer_days: int = 14
    response_max_cycles: int = 4
    response_max_seconds: float = 240.0
    response_stagnation_limit: int = 2
    prepared_responses_dir: str = "data/prepared_responses"
    pending_timeout_hours: int = 24
    operator_timezone: str = "Asia/Irkutsk"

    # Journal.xlsx → Google Notebook (local Google API; VPS only writes job JSON)
    notebook_spreadsheet_id: str = (
        "1EU0vEbEqxsMtMkMxNS6Drj00smbikG2gbrv3EU8zo94"
    )
    notebook_tz: str = "Asia/Irkutsk"
    notebook_min_date: str = "2026-09-01"
    notebook_job_path: str = "data/notebook_sync_request.json"
    notebook_default_days: int = 10

    evidence_research_enabled: bool = False
    evidence_max_urls: int = 3
    evidence_timeout_seconds: float = 60.0
    evidence_recon_max_pages: int = 3
    evidence_browser_fallback: bool = True


    kwork_login: str | None = None
    kwork_password: str | None = None
    kwork_auto_login: bool = True
    kwork_storage_state: str = ""
    kwork_inbox_mirror_enabled: bool = True
    kwork_inbox_seen_db: str = "data/kwork_inbox_seen.db"
    kwork_inbox_poll_seconds: int = 90
    kwork_fast_scan_enabled: bool = True
    kwork_fast_scan_seconds: int = 90
    yandex_early_scan_enabled: bool = True
    flru_early_scan_enabled: bool = True
    process_concurrency: int = 1
    early_ping_seen_db: str = "data/early_ping_seen.db"
    early_ping_max_per_source: int = 8
    early_listings_dir: str = "data/early_listings"

    yandex_storage_state: str = ""
    yandex_max_daily_responses: int = 7
    yandex_inbox_mirror_enabled: bool = True
    yandex_inbox_seen_db: str = "data/yandex_inbox_seen.db"
    yandex_inbox_poll_seconds: int = 90
    yandex_listing_pages: int = 5
    yandex_drop_region: bool = True

    flru_storage_state: str = ""
    flru_max_daily_responses: int = 10
    flru_inbox_mirror_enabled: bool = True
    flru_inbox_seen_db: str = "data/flru_inbox_seen.db"
    flru_inbox_poll_seconds: int = 90
    flru_proxy: str = ""
    flru_listing_pages: int = 3

    # Telegram USER session (Telethon) — VIP private-group watcher
    tg_user_api_id: int = 0
    tg_user_api_hash: str = ""
    tg_user_watch_enabled: bool = False
    tg_user_session_path: str = "data/tg_user.session"
    tg_user_watch_invite: str = ""
    tg_user_watch_poll_seconds: int = 150
    tg_user_watch_seen_db: str = "data/tg_user_watch_seen.db"
    tg_user_proxy: str = ""

    @model_validator(mode="before")
    @classmethod
    def _env_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        api_base = _nonempty_str(data, "api_base_url", "API_BASE_URL")
        anthropic_key = _nonempty_str(data, "anthropic_api_key", "ANTHROPIC_API_KEY")
        proxy_key = _nonempty_str(data, "proxy_api_key", "PROXY_API_KEY")
        proxy_base = _nonempty_str(data, "proxy_base_url", "PROXY_BASE_URL")
        openai_key = _nonempty_str(data, "openai_api_key", "OPENAI_API_KEY")
        openai_base = _nonempty_str(data, "openai_base_url", "OPENAI_BASE_URL")

        if anthropic_key:
            data["openai_api_key"] = anthropic_key
        elif openai_key:
            data["openai_api_key"] = openai_key
        elif proxy_key and not api_base:
            data["openai_api_key"] = proxy_key

        if api_base:
            data["openai_base_url"] = api_base
        elif openai_base:
            data["openai_base_url"] = openai_base
        elif proxy_base and not api_base:
            data["openai_base_url"] = proxy_base

        if isinstance(data.get("openai_model"), str):
            data["openai_model"] = data["openai_model"].strip()
        return data

    @field_validator(
        "openai_model",
        *[f"openai_model_{role}" for role in OPENAI_MODEL_ROLES],
    )
    @classmethod
    def _strip_model(cls, v: str) -> str:
        return v.strip()

    def model_for(self, role: str) -> str:
        key = role.strip().lower()
        if key not in OPENAI_MODEL_ROLES:
            return self.openai_model
        return getattr(self, f"openai_model_{key}").strip() or self.openai_model

    def kwork_credentials(self) -> tuple[str, str] | None:
        login = (self.kwork_login or "").strip()
        password = self.kwork_password or ""
        if login and password:
            return login, password
        return None

    def early_scan_enabled_for(self, platform: str) -> bool:
        key = (platform or "").strip().lower()
        if key == "kwork":
            return self.kwork_fast_scan_enabled
        if key == "yandex_uslugi":
            return self.yandex_early_scan_enabled
        if key == "flru":
            return self.flru_early_scan_enabled
        return False

    def any_early_scan_enabled(self) -> bool:
        return (
            self.kwork_fast_scan_enabled
            or self.yandex_early_scan_enabled
            or self.flru_early_scan_enabled
        )

    def notebook_min_date_value(self) -> date:
        raw = (self.notebook_min_date or "").strip()
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return date(2026, 9, 1)


def load_sources(config_path: str | Path | None = None) -> list[SourceConfig]:
    path = Path(config_path or "config/sources.yaml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [SourceConfig.model_validate(item) for item in raw.get("sources", [])]


def get_enabled_sources(config_path: str | Path | None = None) -> list[SourceConfig]:
    return [s for s in load_sources(config_path) if s.enabled]


@lru_cache
def get_settings() -> Settings:
    return Settings()
