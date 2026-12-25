"""RackNerd VPS 只读新闻库桥接客户端。

隐私与安全边界：
- 仅向用户配置的只读新闻桥接地址发送「已脱敏关键词」（绝不发送原始邮件正文、发件人邮箱或手机号）；
- 拒绝带账号密码的 URL；仅允许 http/https 协议；
- 返回的新闻链接严格校验 http/https 协议后才保留，避免 XSS 或非法 scheme。
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

from ..dashboard.privacy import dashboard_safe_text
from .runtime_settings import get_news_bridge_settings


class NewsBridgeError(RuntimeError):
    """新闻库桥接配置或请求错误（安全可展示给用户）。"""


def _normalize_bridge_url(raw_url: str) -> str:
    txt = str(raw_url or "").strip().rstrip("/")
    if not txt:
        return ""
    if "://" not in txt:
        txt = "https://" + txt
    parsed = urlparse(txt)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise NewsBridgeError("新闻库接口地址格式无效，请填写有效的 http 或 https 地址。")
    if parsed.username or parsed.password:
        raise NewsBridgeError("新闻库接口地址不得包含账号或密码。")
    return txt


def _safe_http_url(raw: str) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    parsed = urlparse(txt)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return txt[:400]
    return ""


def sanitize_news_query(raw_query: str) -> str:
    """确保发往外部新闻库的检索词完全脱敏且不含占位符。"""
    redacted = dashboard_safe_text(str(raw_query or ""))
    cleaned = re.sub(r"\[REDACTED[^\]]*\]", " ", redacted)
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s\-_]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:120]


def resolve_news_bridge_config(db_path: str | Path | None = None) -> Dict[str, Any]:
    """解析当前有效的新闻库桥接配置（优先本机 SQLite 设置，回退环境变量）。"""
    base_url = ""
    token = ""
    enabled = False
    if db_path and Path(db_path).exists():
        try:
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                cfg = get_news_bridge_settings(conn)
                base_url = cfg["base_url"]
                token = cfg["token"]
                enabled = bool(cfg["enabled"])
        except sqlite3.Error:
            pass
    if not base_url:
        env_url = os.getenv("NEWS_BRIDGE_URL", "").strip()
        if env_url:
            base_url = env_url
            enabled = True
    if not token:
        token = os.getenv("NEWS_BRIDGE_TOKEN", "").strip()

    if not enabled or not base_url:
        return {
            "available": False,
            "enabled": enabled,
            "base_url": base_url,
            "token": "",
            "token_configured": bool(token),
            "message": "尚未启用或配置 RackNerd 新闻库接口，请先前往「AI 设置」填写新闻库地址与访问密钥。",
        }
    try:
        norm_url = _normalize_bridge_url(base_url)
    except NewsBridgeError as exc:
        return {
            "available": False,
            "enabled": enabled,
            "base_url": base_url,
            "token": "",
            "token_configured": bool(token),
            "message": str(exc),
        }
    return {
        "available": True,
        "enabled": True,
        "base_url": norm_url,
        "token": token,
        "token_configured": bool(token),
        "message": "",
    }


def _headers(token: str) -> Dict[str, str]:
    h = {"Accept": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _get_json(url: str, *, token: str, params: Optional[Dict[str, Any]] = None,
              timeout: int = 12) -> Dict[str, Any]:
    try:
        resp = requests.get(url, headers=_headers(token), params=params, timeout=timeout)
    except requests.RequestException as exc:
        raise NewsBridgeError(f"无法连接新闻库接口：{str(exc)[:160]}") from exc
    if resp.status_code == 401:
        raise NewsBridgeError("新闻库鉴权失败（HTTP 401），请核对 Bearer Token 是否与 VPS 一致。")
    if resp.status_code >= 400:
        raise NewsBridgeError(f"新闻库接口返回 HTTP {resp.status_code}。")
    try:
        data = resp.json()
    except ValueError as exc:
        raise NewsBridgeError("新闻库返回了非 JSON 内容，请确认接口地址指向 news_bridge.py。") from exc
    if not isinstance(data, dict):
        raise NewsBridgeError("新闻库响应结构异常。")
    return data


def check_news_bridge_health(
    db_path: str | Path | None = None,
    *,
    base_url: Optional[str] = None,
    token: Optional[str] = None,
    timeout: int = 10,
) -> Dict[str, Any]:
    cfg = resolve_news_bridge_config(db_path=db_path)
    target_url = _normalize_bridge_url(base_url) if base_url is not None and base_url.strip() else cfg.get("base_url", "")
    if not target_url:
        raise NewsBridgeError("请先填写新闻库接口地址。")
    effective_token = token.strip() if token is not None and token.strip() else cfg.get("token", "")
    data = _get_json(f"{target_url}/health", token=effective_token, timeout=timeout)
    return {
        "ok": bool(data.get("ok", True)),
        "schema_mode": str(data.get("schema_mode") or "generic"),
        "capabilities": data.get("capabilities") if isinstance(data.get("capabilities"), dict) else {},
        "total_articles": int(data.get("total_articles") or 0),
        "total_article_texts": int(data.get("total_article_texts") or 0),
        "total_social_posts": int(data.get("total_social_posts") or 0),
        "latest_published_at": str(data.get("latest_published_at") or ""),
        "table": str(data.get("table") or ""),
        "version": str(data.get("version") or ""),
    }


def search_news_bridge(
    db_path: str | Path | None,
    query: str,
    *,
    days: int = 90,
    limit: int = 8,
    timeout: int = 12,
) -> Dict[str, Any]:
    cfg = resolve_news_bridge_config(db_path=db_path)
    if not cfg["available"]:
        raise NewsBridgeError(cfg["message"])
    safe_q = sanitize_news_query(query)
    if not safe_q:
        return {"query": "", "days": days, "total_hits": 0, "social_hits_count": 0, "articles": []}
    data = _get_json(
        f"{cfg['base_url']}/api/news/search",
        token=cfg["token"],
        params={"q": safe_q, "days": int(days), "limit": int(limit)},
        timeout=timeout,
    )
    articles: List[Dict[str, Any]] = []
    for raw in (data.get("articles") or [])[:limit]:
        if not isinstance(raw, dict):
            continue
        articles.append({
            "record_type": str(raw.get("record_type") or "article")[:24],
            "title": str(raw.get("title") or "")[:220],
            "source": str(raw.get("source") or "")[:80],
            "category": str(raw.get("category") or "")[:40],
            "published_at": str(raw.get("published_at") or "")[:32],
            "url": _safe_http_url(str(raw.get("url") or "")),
            "snippet": str(raw.get("snippet") or "")[:240],
            "score": float(raw.get("score") or 0.0),
            "matched_terms": [str(t)[:40] for t in (raw.get("matched_terms") or [])][:6],
            "topics": [str(t)[:60] for t in (raw.get("topics") or [])][:4],
        })
    return {
        "query": safe_q,
        "days": int(data.get("days") or days),
        "total_hits": int(data.get("total_hits") or len(articles)),
        "social_hits_count": int(data.get("social_hits_count") or 0),
        "articles": articles,
    }


def fetch_news_bridge_hotspots(
    db_path: str | Path | None,
    *,
    hours: int = 72,
    limit: int = 20,
    timeout: int = 12,
) -> Dict[str, Any]:
    cfg = resolve_news_bridge_config(db_path=db_path)
    if not cfg["available"]:
        raise NewsBridgeError(cfg["message"])
    data = _get_json(
        f"{cfg['base_url']}/api/news/hotspots",
        token=cfg["token"],
        params={"hours": int(hours), "limit": int(limit)},
        timeout=timeout,
    )
    headlines = []
    for raw in (data.get("recent_headlines") or [])[:limit]:
        if not isinstance(raw, dict):
            continue
        headlines.append({
            "title": str(raw.get("title") or "")[:200],
            "source": str(raw.get("source") or "")[:80],
            "published_at": str(raw.get("published_at") or "")[:32],
            "url": _safe_http_url(str(raw.get("url") or "")),
        })
    return {
        "hours": int(data.get("hours") or hours),
        "article_count": int(data.get("article_count") or 0),
        "top_keywords": list(data.get("top_keywords") or [])[:15],
        "hot_topics": list(data.get("hot_topics") or [])[:8],
        "recent_headlines": headlines,
        "summary_text": str(data.get("summary_text") or "")[:950],
    }
