"""AI 公开性复核服务：调用用户已配置的 LLM API 对人工通过的高价值邮件做公开性判断。

设计原则：
- 复用工作台「AI 设置」中的 API profile / custom API Key（或环境变量 LLM_API_KEY）；
- 遵守 SecurityPolicy / DestinationClassifier，未授权主机或缺失 API Key 时拒绝调用；
- 送出前强制脱敏（标题/摘要/正文节选），绝不送出发件人地址、手机号、证件号；
- 结果仅作为 AI 建议写入 ai_disclosure_* 字段，不覆盖编辑最终确认的 public_status。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

from ..dashboard.privacy import dashboard_safe_text
from ..dashboard.view_models import PUBLIC_STATUS_LABELS
from ..security.classifier import Destination, DestinationClassifier
from ..security.policy import load_security_policy
from .llm_profiles import _read_custom_api_key, get_profile, load_llm_profiles
from .runtime_settings import get_selected_profile_id

VALID_SUGGESTED_STATUSES = ("UNPUBLIC", "PARTIAL_NEW", "PUBLIC_OLD")
VALID_CONFIDENCES = ("HIGH", "MEDIUM", "LOW")

_SYSTEM_PROMPT = """你是一位资深的调查新闻编辑与事实核查助理，负责帮助报社判断一封已经过人工初筛的高价值爆料邮件所涉及的事件，是否很可能已经被媒体公开报道、属于旧闻重提，还是包含尚未公开的新证据/独家线索。

请你根据提供的（已脱敏）邮件标题、摘要、正文节选、本地旧案库命中记录和规则预检信号，严格返回如下 JSON 对象（不要输出 Markdown 代码块或多余文字）：
{
  "suggested_status": "UNPUBLIC | PARTIAL_NEW | PUBLIC_OLD",
  "confidence": "HIGH | MEDIUM | LOW",
  "reason": "不超过200字的中文判断理由，说明是否命中旧案/反向结果/报道痕迹，或为何属于未公开新线索；如无法联网确认实时报道，请诚实说明。",
  "check_points": ["建议编辑核查的关键点1", "关键点2"],
  "search_queries": ["建议检索词1", "建议检索词2"]
}

判定标准：
- UNPUBLIC：未命中已知旧案，无明显旧闻/转载/结案信号，像是尚未公开的独家爆料或内部材料。
- PARTIAL_NEW：事件可能曾有部分报道或旧案相关，但邮件中提供了新的证据、具体金额/时间/文件、新受害群体或新进展。
- PUBLIC_OLD：明显属于已公开报道、新闻转载、旧闻重提、或已被司法/官方作出不起诉/无罪/查无不法等反向结果且无新证据。
"""


class AIDisclosureError(RuntimeError):
    """公开性 AI 复核配置或调用异常（信息安全可展示给编辑）。"""


@dataclass
class AIDisclosureResult:
    suggested_status: str
    confidence: str
    reason: str
    check_points: List[str] = field(default_factory=list)
    search_queries: List[str] = field(default_factory=list)
    model: str = ""

    @property
    def status_label(self) -> str:
        return PUBLIC_STATUS_LABELS.get(self.suggested_status, self.suggested_status)

    def format_note(self) -> str:
        conf_map = {"HIGH": "高置信度", "MEDIUM": "中置信度", "LOW": "低置信度"}
        parts = [f"[AI复核 · {conf_map.get(self.confidence, self.confidence)}] {self.reason}"]
        if self.check_points:
            parts.append("核查要点：" + "；".join(self.check_points[:4]))
        if self.search_queries:
            parts.append("建议检索词：" + " / ".join(self.search_queries[:3]))
        return "\n".join(parts)[:2000]


def resolve_ai_disclosure_endpoint(db_path: str | Path | None = None,
                                   tier: str = "deep") -> Dict[str, Any]:
    """解析当前可用于公开性复核 / 深度曝光研判的 LLM API 配置。

    当 tier='deep' 且用户在设置页填写了 Tier 2 旗舰模型（deep_llm_model）时，
    自动使用旗舰模型进行高价值线索的深度研判，实现三级算力漏斗。
    """
    policy = load_security_policy()
    profiles = load_llm_profiles(db_path=db_path)
    selected_id = ""
    deep_model = ""
    if db_path and Path(db_path).exists():
        try:
            with sqlite3.connect(str(db_path)) as conn:
                conn.row_factory = sqlite3.Row
                selected_id = get_selected_profile_id(conn)
                if tier == "deep":
                    from .runtime_settings import get_funnel_settings
                    deep_model = str(get_funnel_settings(conn).get("deep_model") or "").strip()
        except sqlite3.Error:
            selected_id = ""

    candidate_ids: List[str] = []
    if selected_id and selected_id in profiles:
        candidate_ids.append(selected_id)
    for fallback in ("custom", "api", "openai"):
        if fallback in profiles and fallback not in candidate_ids:
            candidate_ids.append(fallback)
    for pid, prof in profiles.items():
        if prof.type == "api" and pid not in candidate_ids:
            candidate_ids.append(pid)

    last_err = "尚未配置可用的 LLM API，请先前往「AI 设置」填写 API Base URL、模型名称与 API Key。"
    env_key = os.getenv("LLM_API_KEY", "").strip()
    for pid in candidate_ids:
        prof = get_profile(pid, db_path=db_path)
        if prof.type != "api":
            continue
        url = (prof.resolved_base_url() or "").strip().rstrip("/")
        model = deep_model if (tier == "deep" and deep_model) else (prof.resolved_model() or "").strip()
        if not url or not model:
            continue
        try:
            dest = DestinationClassifier(policy).classify(url)
        except Exception as exc:  # noqa: BLE001
            last_err = f"模型地址未获安全策略授权：{exc}"
            continue
        api_key = env_key
        if not api_key and pid == "custom":
            api_key = _read_custom_api_key(db_path)
        if dest == Destination.EXTERNAL and not api_key:
            last_err = "当前模型未配置 API Key，请先前往「AI 设置」填写并保存。"
            continue
        return {
            "available": True,
            "profile_id": pid,
            "base_url": url,
            "model": model,
            "api_key": api_key,
            "tier": "deep" if (tier == "deep" and deep_model) else "standard",
            "message": "",
        }
    return {"available": False, "profile_id": "", "base_url": "", "model": "", "api_key": "", "tier": "none", "message": last_err}


def test_llm_api_connection(db_path: str | Path | None = None,
                            timeout: int = 15) -> Dict[str, Any]:
    """设置页一键测试当前配置的 LLM API 连通性与鉴权。"""
    cfg = resolve_ai_disclosure_endpoint(db_path=db_path, tier="standard")
    if not cfg["available"]:
        raise AIDisclosureError(cfg["message"])
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    body = {
        "model": cfg["model"],
        "temperature": 0,
        "max_tokens": 8,
        "messages": [{"role": "user", "content": "Reply OK"}],
    }
    try:
        resp = requests.post(_endpoint_url(cfg["base_url"]), headers=headers, json=body, timeout=timeout)
    except requests.RequestException as exc:
        raise AIDisclosureError(f"连接 LLM API 失败：{str(exc)[:180]}") from exc
    if resp.status_code == 401:
        raise AIDisclosureError("LLM API 鉴权失败（HTTP 401），请核对 API Key。")
    if resp.status_code >= 400:
        raise AIDisclosureError(f"LLM API 返回 HTTP {resp.status_code}，请检查模型名称、地址与额度。")
    return {
        "ok": True,
        "model": cfg["model"],
        "profile_id": cfg["profile_id"],
        "message": f"连接成功！模型 {cfg['model']} 响应正常。",
    }


def _endpoint_url(base_url: str) -> str:
    clean = (base_url or "").strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def _extract_json_object(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        raise AIDisclosureError("模型返回内容不是有效 JSON，请稍后重试或切换模型。")
    try:
        parsed = json.loads(m.group(0))
    except json.JSONDecodeError as exc:
        raise AIDisclosureError("模型返回 JSON 解析失败，请稍后重试。") from exc
    if not isinstance(parsed, dict):
        raise AIDisclosureError("模型返回结构异常。")
    return parsed


def _build_user_prompt(payload: Dict[str, Any]) -> str:
    lines = [
        f"邮件标题：{payload.get('subject') or '(无标题)'}",
        f"系统评级：{payload.get('priority') or 'D'}（{payload.get('final_score', 0):.0f} 分）",
        f"摘要：{payload.get('summary') or '无'}",
    ]
    if payload.get("editor_note"):
        lines.append(f"编辑初审备注：{payload['editor_note']}")
    if payload.get("known_case_hits"):
        hit_strs = []
        for h in payload["known_case_hits"][:5]:
            hit_strs.append(f"[{h.get('date') or '日期未知'}] {h.get('events') or ''}（结局：{h.get('outcome') or '未知'}）")
        lines.append("本地旧案库命中：\n- " + "\n- ".join(hit_strs))
    else:
        lines.append("本地旧案库命中：无")
    if payload.get("news_hits"):
        nh_lines = []
        for art in payload["news_hits"][:6]:
            src = art.get("source") or "媒体未知"
            dt = str(art.get("published_at") or "")[:16]
            title = art.get("title") or ""
            snip = art.get("snippet") or ""
            nh_lines.append(f"[{dt} | {src}] {title}" + (f" — {snip[:100]}" if snip else ""))
        lines.append("RackNerd 实时新闻库近90天检索命中：\n- " + "\n- ".join(nh_lines))
    elif payload.get("news_bridge_checked"):
        lines.append("RackNerd 实时新闻库近90天检索结果：未命中相关公开报道。")
    if payload.get("old_news_signals"):
        lines.append("旧闻/反向结果信号：" + "；".join(payload["old_news_signals"][:8]))
    if payload.get("new_info_signals"):
        lines.append("疑似新增信息：" + "；".join(payload["new_info_signals"][:6]))
    if payload.get("body_excerpt"):
        lines.append("正文节选（已脱敏）：\n" + payload["body_excerpt"][:2400])
    return "\n\n".join(lines)


def run_ai_disclosure_check(
    *,
    db_path: str | Path | None,
    subject: str,
    summary: str,
    body_text: str,
    priority: str,
    final_score: float,
    editor_note: str = "",
    known_case_hits: Optional[List[Dict[str, str]]] = None,
    old_news_signals: Optional[List[str]] = None,
    new_info_signals: Optional[List[str]] = None,
    news_hits: Optional[List[Dict[str, Any]]] = None,
    news_bridge_checked: bool = False,
    timeout: int = 45,
) -> AIDisclosureResult:
    cfg = resolve_ai_disclosure_endpoint(db_path=db_path)
    if not cfg["available"]:
        raise AIDisclosureError(cfg["message"])

    safe_payload = {
        "subject": dashboard_safe_text(subject or "")[:240],
        "summary": dashboard_safe_text(summary or "")[:800],
        "body_excerpt": dashboard_safe_text(body_text or "")[:2400],
        "priority": str(priority or "D"),
        "final_score": float(final_score or 0.0),
        "editor_note": dashboard_safe_text(editor_note or "")[:600],
        "known_case_hits": known_case_hits or [],
        "old_news_signals": [dashboard_safe_text(x) for x in (old_news_signals or []) if x],
        "new_info_signals": [dashboard_safe_text(x) for x in (new_info_signals or []) if x],
        "news_hits": news_hits or [],
        "news_bridge_checked": bool(news_bridge_checked),
    }

    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"

    body = {
        "model": cfg["model"],
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(safe_payload)},
        ],
    }

    try:
        resp = requests.post(
            _endpoint_url(cfg["base_url"]),
            headers=headers,
            json=body,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise AIDisclosureError(f"调用模型 API 失败：{str(exc)[:180]}") from exc

    if resp.status_code >= 400:
        raise AIDisclosureError(f"模型 API 返回 HTTP {resp.status_code}，请检查 API Key、模型名称与额度。")

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AIDisclosureError("模型 API 响应格式异常。") from exc

    parsed = _extract_json_object(str(content or ""))
    status = str(parsed.get("suggested_status") or "").strip().upper()
    if status not in VALID_SUGGESTED_STATUSES:
        status = "PARTIAL_NEW" if safe_payload["known_case_hits"] else "UNPUBLIC"
    confidence = str(parsed.get("confidence") or "MEDIUM").strip().upper()
    if confidence not in VALID_CONFIDENCES:
        confidence = "MEDIUM"
    reason = dashboard_safe_text(str(parsed.get("reason") or "模型未提供详细说明。"))[:400]
    check_points = [
        dashboard_safe_text(str(x))[:120]
        for x in (parsed.get("check_points") or [])
        if str(x or "").strip()
    ][:4]
    search_queries = [
        dashboard_safe_text(str(x))[:80]
        for x in (parsed.get("search_queries") or [])
        if str(x or "").strip()
    ][:3]
    return AIDisclosureResult(
        suggested_status=status,
        confidence=confidence,
        reason=reason,
        check_points=check_points,
        search_queries=search_queries,
        model=cfg["model"],
    )
