"""Workbench 运行设置：只把 last_llm_profile 写入 DB，不写 .env。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .llm_profiles import get_profile, load_llm_profiles


def get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM workbench_settings WHERE key=?", (key,)).fetchone()
    return str(row["value"] if row is not None else default)


def set_setting(conn, key: str, value: str) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO workbench_settings(key, value, updated_at) VALUES (?,?,?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
        (key, value, now))
    conn.commit()


CUSTOM_LLM_BASE_URL_KEY = "custom_llm_base_url"
CUSTOM_LLM_MODEL_KEY = "custom_llm_model"
CUSTOM_LLM_API_KEY_KEY = "custom_llm_api_key"


def get_custom_llm_settings(conn) -> dict:
    """读取设置页自定义 LLM 配置；api_key 仅在本地 SQLite 中使用。"""
    return {
        "base_url": get_setting(conn, CUSTOM_LLM_BASE_URL_KEY, ""),
        "model": get_setting(conn, CUSTOM_LLM_MODEL_KEY, ""),
        "api_key": get_setting(conn, CUSTOM_LLM_API_KEY_KEY, ""),
    }


def set_custom_llm_settings(conn, base_url: str, model: str,
                            api_key: str = "", clear_api_key: bool = False) -> None:
    set_setting(conn, CUSTOM_LLM_BASE_URL_KEY, base_url.strip())
    set_setting(conn, CUSTOM_LLM_MODEL_KEY, model.strip())
    if clear_api_key:
        set_setting(conn, CUSTOM_LLM_API_KEY_KEY, "")
    elif api_key and api_key.strip():
        set_setting(conn, CUSTOM_LLM_API_KEY_KEY, api_key.strip())


def get_selected_profile_id(conn) -> str:
    value = get_setting(conn, "last_llm_profile", "template")
    try:
        get_profile(value)
        return value
    except Exception:
        return "template"


def set_selected_profile_id(conn, profile_id: str) -> None:
    get_profile(profile_id)
    set_setting(conn, "last_llm_profile", profile_id)


NEWS_BRIDGE_BASE_URL_KEY = "news_bridge_base_url"
NEWS_BRIDGE_TOKEN_KEY = "news_bridge_token"
NEWS_BRIDGE_ENABLED_KEY = "news_bridge_enabled"


def get_news_bridge_settings(conn) -> dict:
    """读取 RackNerd 新闻库只读桥接配置；token 仅在本地 SQLite 中使用。"""
    raw_enabled = get_setting(conn, NEWS_BRIDGE_ENABLED_KEY, "")
    base_url = get_setting(conn, NEWS_BRIDGE_BASE_URL_KEY, "").strip()
    enabled = (raw_enabled == "1") if raw_enabled != "" else bool(base_url)
    return {
        "base_url": base_url,
        "token": get_setting(conn, NEWS_BRIDGE_TOKEN_KEY, "").strip(),
        "enabled": enabled,
    }


def set_news_bridge_settings(conn, base_url: str, *,
                             token: str = "", clear_token: bool = False,
                             enabled: bool = True) -> None:
    set_setting(conn, NEWS_BRIDGE_BASE_URL_KEY, base_url.strip().rstrip("/"))
    set_setting(conn, NEWS_BRIDGE_ENABLED_KEY, "1" if enabled else "0")
    if clear_token:
        set_setting(conn, NEWS_BRIDGE_TOKEN_KEY, "")
    elif token and token.strip():
        set_setting(conn, NEWS_BRIDGE_TOKEN_KEY, token.strip())


DEEP_LLM_MODEL_KEY = "deep_llm_model"
LLM_CONCURRENCY_KEY = "llm_concurrency"
FEEDBACK_FEWSHOT_KEY = "feedback_fewshot_enabled"


def get_funnel_settings(conn) -> dict:
    """读取三级算力漏斗与自进化闭环设置。"""
    raw_conc = get_setting(conn, LLM_CONCURRENCY_KEY, "3")
    try:
        conc = max(1, min(int(raw_conc or 3), 8))
    except ValueError:
        conc = 3
    raw_fs = get_setting(conn, FEEDBACK_FEWSHOT_KEY, "1")
    fewshot = raw_fs not in ("0", "false", "no", "off")
    return {
        "deep_model": get_setting(conn, DEEP_LLM_MODEL_KEY, "").strip(),
        "llm_concurrency": conc,
        "feedback_fewshot_enabled": fewshot,
    }


def set_funnel_settings(conn, *, deep_model: str = "",
                        llm_concurrency: int = 3,
                        feedback_fewshot_enabled: bool = True) -> None:
    set_setting(conn, DEEP_LLM_MODEL_KEY, str(deep_model or "").strip())
    conc = max(1, min(int(llm_concurrency or 3), 8))
    set_setting(conn, LLM_CONCURRENCY_KEY, str(conc))
    set_setting(conn, FEEDBACK_FEWSHOT_KEY, "1" if feedback_fewshot_enabled else "0")


