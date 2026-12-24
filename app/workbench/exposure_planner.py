"""高价值邮件曝光方案设计引擎。

根据邮件题材类型（A01-A18 / G01-G12 / primary_track），自动匹配：
- 高敏感人群（主受众与痛点）
- 最合适曝光渠道（首发 / 扩散 / 制度承接 + 既有具名渠道推荐）
- 最合适曝光形式（主形式 / 辅助形式 / 标题切角）
- 分阶段推进节奏与风险提示

同时支持可选调用已配置的 LLM API 生成针对该封邮件的深度定制曝光方案。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests
import yaml

from ..dashboard.privacy import dashboard_safe_text
from ..dashboard.view_models import (
    PUBLIC_STATUS_LABELS,
    REVIEW_STATUS_LABELS,
    TRACK_LABELS,
)
from ..paths import bundle_root
from .disclosure_ai import AIDisclosureError, _endpoint_url, _extract_json_object, resolve_ai_disclosure_endpoint

_STRATEGY_CACHE: Optional[Dict[str, Any]] = None
HOTSPOT_SETTING_KEY = "exposure_hotspot_context"
TIMING_VERDICT_LABELS = {
    "IMMEDIATE": "建议立即引爆",
    "RIDE_HOTSPOT": "建议借势当下热点",
    "WAIT_WINDOW": "建议等待更佳窗口",
}


def _load_strategy() -> Dict[str, Any]:
    global _STRATEGY_CACHE
    if _STRATEGY_CACHE is not None:
        return _STRATEGY_CACHE
    path = bundle_root() / "config" / "exposure_strategy.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    _STRATEGY_CACHE = data if isinstance(data, dict) else {}
    return _STRATEGY_CACHE


def list_strategy_profiles() -> List[Dict[str, str]]:
    data = _load_strategy()
    return [
        {"id": str(p.get("id") or ""), "name": str(p.get("name") or "")}
        for p in (data.get("profiles") or [])
        if p.get("id")
    ]


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default


def _categories_from_unified(unified: Any) -> tuple[List[str], List[str]]:
    if not isinstance(unified, dict):
        return [], []
    pol = [str(x).strip().upper() for x in (unified.get("political_categories") or []) if str(x).strip()]
    gov = [str(x).strip().upper() for x in (unified.get("governance_categories") or []) if str(x).strip()]
    return pol, gov


def _dedupe_keep_order(items: List[str], limit: int = 8) -> List[str]:
    out: List[str] = []
    for it in items:
        s = str(it or "").strip()
        if s and s not in out:
            out.append(s)
            if len(out) >= limit:
                break
    return out


@dataclass
class ExposurePlan:
    email_id: str
    subject: str
    priority: str
    final_score: float
    primary_track: str
    primary_track_label: str
    review_status: str
    review_status_label: str
    public_status: str
    public_status_label: str
    summary: str
    categories: List[str] = field(default_factory=list)
    profile_id: str = ""
    profile_name: str = ""
    secondary_profile_names: List[str] = field(default_factory=list)
    anchor: str = ""
    sensitive_audiences: List[Dict[str, str]] = field(default_factory=list)
    primary_channels: List[str] = field(default_factory=list)
    amplify_channels: List[str] = field(default_factory=list)
    institutional_channels: List[str] = field(default_factory=list)
    named_channels: List[str] = field(default_factory=list)
    primary_format: str = ""
    secondary_formats: List[str] = field(default_factory=list)
    cadence: List[str] = field(default_factory=list)
    angle_hints: List[str] = field(default_factory=list)
    risk_notes: List[str] = field(default_factory=list)
    release_route: str = ""
    ai_plan: Optional[Dict[str, Any]] = None
    ai_model: str = ""
    ai_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _match_profiles(categories: List[str], primary_track: str) -> List[Dict[str, Any]]:
    data = _load_strategy()
    profiles = data.get("profiles") or []
    defaults = data.get("defaults") or {}
    cat_set = {c.upper() for c in categories}

    scored: List[tuple[int, int, Dict[str, Any]]] = []
    for idx, prof in enumerate(profiles):
        p_cats = {str(c).upper() for c in (prof.get("categories") or [])}
        hits = len(cat_set & p_cats)
        if hits > 0:
            scored.append((hits, -idx, prof))
    scored.sort(reverse=True)
    if scored:
        return [p for _, _, p in scored[:2]]

    default_id = str(defaults.get(primary_track.upper()) or defaults.get("POLITICAL") or "")
    for prof in profiles:
        if prof.get("id") == default_id:
            return [prof]
    return profiles[:1]


def _format_channel_role(raw_role: Any) -> str:
    txt = str(raw_role or "").strip()
    if not txt:
        return ""
    role_map = {
        "INVESTIGATIVE": "深度调查",
        "DATA_ANALYSIS": "数据分析",
        "EXCLUSIVE": "独家首发",
        "POLITICAL": "政经评论",
        "SOCIAL_MEDIA": "社群扩散",
        "VIDEO": "视频解析",
        "LEGAL": "法务监督",
        "OVERSIGHT": "制度监督",
    }
    parsed = _safe_json(txt, None)
    if isinstance(parsed, list):
        labels = [role_map.get(str(x).strip().upper(), str(x).strip()) for x in parsed if str(x).strip()]
        return " / ".join(labels)
    return role_map.get(txt.upper(), dashboard_safe_text(txt))


def _load_named_channels(conn: sqlite3.Connection, email_id: str) -> List[str]:
    try:
        rows = conn.execute(
            """SELECT entity_name, channel_group, channel_role
               FROM named_channel_recommendations
               WHERE email_id=?
               ORDER BY rank ASC LIMIT 8""",
            (email_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: List[str] = []
    for r in rows:
        name = str(r[0] or "").strip()
        if not name or "@" in name:
            continue
        role = _format_channel_role(r[2] or r[1] or "")
        out.append(f"{name}（{role}）" if role else name)
    return _dedupe_keep_order(out, limit=6)


def _load_release_route(conn: sqlite3.Connection, email_id: str) -> str:
    try:
        row = conn.execute(
            "SELECT primary_route FROM release_recommendations WHERE email_id=? LIMIT 1",
            (email_id,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0] or "") if row else ""


def build_exposure_plan_from_row(conn: sqlite3.Connection, row: sqlite3.Row) -> ExposurePlan:
    unified = _safe_json(row["unified_json"], {})
    pol_cats, gov_cats = _categories_from_unified(unified)
    categories = _dedupe_keep_order(pol_cats + gov_cats, limit=10)
    track = str(row["primary_track"] or "NONE").upper()
    matched = _match_profiles(categories, track)
    main = matched[0] if matched else {}
    secondary = matched[1:] if len(matched) > 1 else []

    audiences: List[Dict[str, str]] = list(main.get("sensitive_audiences") or [])
    primary_ch = list((main.get("channels") or {}).get("primary") or [])
    amplify_ch = list((main.get("channels") or {}).get("amplify") or [])
    inst_ch = list((main.get("channels") or {}).get("institutional") or [])
    sec_fmt = list((main.get("formats") or {}).get("secondary") or [])
    angle_hints = list(main.get("angle_hints") or [])
    risk_notes = list(main.get("risk_notes") or [])

    for sp in secondary:
        for aud in (sp.get("sensitive_audiences") or [])[:1]:
            if aud not in audiences:
                audiences.append(aud)
        primary_ch.extend(((sp.get("channels") or {}).get("primary") or [])[:1])
        amplify_ch.extend(((sp.get("channels") or {}).get("amplify") or [])[:1])
        sec_fmt.extend(((sp.get("formats") or {}).get("secondary") or [])[:1])
        angle_hints.extend((sp.get("angle_hints") or [])[:1])

    email_id = str(row["email_id"])
    review_status = str(row["review_status"] or "UNREVIEWED")
    public_status = str(row["public_status"] or "UNCHECKED")
    summary_raw = row["summary_zh"] or (unified.get("summary") if isinstance(unified, dict) else "") or ""

    row_keys = set(row.keys()) if hasattr(row, "keys") else set()
    ai_raw = row["ai_exposure_json"] if "ai_exposure_json" in row_keys else ""
    ai_parsed = _safe_json(ai_raw, None)
    ai_plan = ai_parsed if isinstance(ai_parsed, dict) and ai_parsed else None
    ai_model = str(row["ai_exposure_model"] or "") if "ai_exposure_model" in row_keys else ""
    ai_at = str(row["ai_exposure_at"] or "") if "ai_exposure_at" in row_keys else ""

    return ExposurePlan(
        email_id=email_id,
        subject=dashboard_safe_text(str(row["subject"] or "")),
        priority=str(row["priority"] or "B"),
        final_score=float(row["final_score"] or 0.0),
        primary_track=track,
        primary_track_label=TRACK_LABELS.get(track, track),
        review_status=review_status,
        review_status_label=REVIEW_STATUS_LABELS.get(review_status, review_status),
        public_status=public_status,
        public_status_label=PUBLIC_STATUS_LABELS.get(public_status, public_status),
        summary=dashboard_safe_text(str(summary_raw))[:360],
        categories=categories,
        profile_id=str(main.get("id") or ""),
        profile_name=str(main.get("name") or "综合公共议题"),
        secondary_profile_names=[str(s.get("name") or "") for s in secondary if s.get("name")],
        anchor=str(main.get("anchor") or ""),
        sensitive_audiences=audiences[:5],
        primary_channels=_dedupe_keep_order(primary_ch, 4),
        amplify_channels=_dedupe_keep_order(amplify_ch, 4),
        institutional_channels=_dedupe_keep_order(inst_ch, 4),
        named_channels=_load_named_channels(conn, email_id),
        primary_format=str((main.get("formats") or {}).get("primary") or "深度图文报道 + 核心图表"),
        secondary_formats=_dedupe_keep_order(sec_fmt, 4),
        cadence=list(main.get("cadence") or []),
        angle_hints=_dedupe_keep_order(angle_hints, 4),
        risk_notes=_dedupe_keep_order(risk_notes, 4),
        release_route=_load_release_route(conn, email_id),
        ai_plan=ai_plan,
        ai_model=ai_model,
        ai_at=ai_at,
    )


def get_saved_hotspot_context(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM workbench_settings WHERE key=?",
            (HOTSPOT_SETTING_KEY,),
        ).fetchone()
        return str(row[0] or "") if row else ""
    except sqlite3.Error:
        return ""


def save_hotspot_context(conn: sqlite3.Connection, hotspot_context: str) -> str:
    clean = dashboard_safe_text(str(hotspot_context or "").strip())[:1000]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        conn.execute(
            """INSERT INTO workbench_settings(key, value, updated_at)
               VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
            (HOTSPOT_SETTING_KEY, clean, now),
        )
    except sqlite3.Error:
        pass
    return clean


def save_ai_exposure_plan(conn: sqlite3.Connection, email_id: str,
                          ai_plan: Dict[str, Any], model: str = "") -> str:
    """持久化 AI 曝光方案，不覆盖已有人工复核与公开性审查字段。"""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    serialized = json.dumps(ai_plan, ensure_ascii=False)
    conn.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at,
            ai_exposure_json, ai_exposure_model, ai_exposure_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             ai_exposure_json=excluded.ai_exposure_json,
             ai_exposure_model=excluded.ai_exposure_model,
             ai_exposure_at=excluded.ai_exposure_at,
             updated_at=excluded.updated_at""",
        (email_id, "UNREVIEWED", "", now, now, now, serialized, model, now),
    )
    return now


def _has_ai_exposure_columns(conn: sqlite3.Connection) -> bool:
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(dashboard_reviews)").fetchall()}
        return "ai_exposure_json" in cols
    except sqlite3.Error:
        return False


def list_exposure_plans(conn: sqlite3.Connection,
                        scope: str = "RECOMMENDED",
                        profile_filter: str = "ALL",
                        email_id: str = "") -> tuple[List[ExposurePlan], Dict[str, int]]:
    """按范围列出高价值邮件及其自动生成的曝光方案。"""
    scope_norm = str(scope or "RECOMMENDED").strip().upper()
    if scope_norm not in ("RECOMMENDED", "APPROVED", "HIGH_VALUE"):
        scope_norm = "RECOMMENDED"

    def _cnt(where_sql: str) -> int:
        row = conn.execute(
            f"""SELECT COUNT(*) FROM emails e
                LEFT JOIN scores sc ON sc.email_id=e.email_id
                LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
                WHERE {where_sql}"""
        ).fetchone()
        return int(row[0] or 0) if row else 0

    counts = {
        "RECOMMENDED": _cnt(
            "dr.review_status IN ('PRIORITY','VERIFIED') "
            "AND COALESCE(dr.public_status,'UNCHECKED') IN ('UNPUBLIC','PARTIAL_NEW')"
        ),
        "APPROVED": _cnt("dr.review_status IN ('PRIORITY','VERIFIED')"),
        "HIGH_VALUE": _cnt("sc.priority IN ('S','A','B')"),
    }

    if email_id:
        where_sql = "e.email_id=?"
        params: tuple = (email_id,)
    elif scope_norm == "RECOMMENDED":
        where_sql = (
            "dr.review_status IN ('PRIORITY','VERIFIED') "
            "AND COALESCE(dr.public_status,'UNCHECKED') IN ('UNPUBLIC','PARTIAL_NEW')"
        )
        params = ()
    elif scope_norm == "APPROVED":
        where_sql = "dr.review_status IN ('PRIORITY','VERIFIED')"
        params = ()
    else:
        where_sql = "sc.priority IN ('S','A','B')"
        params = ()

    ai_cols_sql = (
        """COALESCE(dr.ai_exposure_json,'') AS ai_exposure_json,
           COALESCE(dr.ai_exposure_model,'') AS ai_exposure_model,
           COALESCE(dr.ai_exposure_at,'') AS ai_exposure_at"""
        if _has_ai_exposure_columns(conn)
        else "'' AS ai_exposure_json, '' AS ai_exposure_model, '' AS ai_exposure_at"
    )

    rows = conn.execute(
        f"""SELECT e.email_id, e.subject,
                   COALESCE(sc.priority,'D') AS priority,
                   COALESCE(sc.final_score,0) AS final_score,
                   COALESCE(sc.primary_track,'NONE') AS primary_track,
                   sc.unified_json,
                   rq.summary_zh,
                   COALESCE(dr.review_status,'UNREVIEWED') AS review_status,
                   COALESCE(dr.public_status,'UNCHECKED') AS public_status,
                   {ai_cols_sql}
            FROM emails e
            LEFT JOIN scores sc ON sc.email_id=e.email_id
            LEFT JOIN review_queue rq ON rq.email_id=e.email_id
            LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
            WHERE {where_sql}
            ORDER BY CASE COALESCE(sc.priority,'D')
                       WHEN 'S' THEN 5 WHEN 'A' THEN 4 WHEN 'B' THEN 3 WHEN 'C' THEN 2 ELSE 1 END DESC,
                     COALESCE(sc.final_score,0) DESC, e.processed_at DESC
            LIMIT 100""",
        params,
    ).fetchall()

    plans = [build_exposure_plan_from_row(conn, r) for r in rows]
    pf = str(profile_filter or "ALL").strip()
    if pf and pf.upper() != "ALL":
        plans = [p for p in plans if p.profile_id == pf]
    return plans, counts


def render_exposure_markdown(plans: List[ExposurePlan]) -> str:
    lines = ["# 高价值爆料曝光方案汇总", ""]
    if not plans:
        lines.append("当前筛选下暂无可导出的曝光方案。")
        return "\n".join(lines) + "\n"
    for idx, p in enumerate(plans, 1):
        lines.extend([
            f"## {idx}. [{p.priority}级 · {p.final_score:.0f}分] {p.subject or '(无标题)'}",
            "",
            f"- **题材归类**：{p.profile_name}" + (f"（兼涉：{'、'.join(p.secondary_profile_names)}）" if p.secondary_profile_names else ""),
            f"- **赛道/状态**：{p.primary_track_label} ｜ {p.review_status_label} ｜ {p.public_status_label}",
            f"- **分类代码**：{', '.join(p.categories) if p.categories else '未标注'}",
            f"- **核心传播锚点**：{p.anchor}",
            "",
        ])
        if p.ai_plan:
            ai = p.ai_plan
            lines.extend([
                f"### AI 综合曝光研判（模型：{p.ai_model or ai.get('model') or 'LLM'}）",
                f"- **曝光时机判定**：{ai.get('timing_label') or TIMING_VERDICT_LABELS.get(str(ai.get('timing_verdict') or ''), '综合评估')}",
            ])
            if ai.get("timing_window"):
                lines.append(f"- **建议发布窗口**：{ai['timing_window']}")
            if ai.get("opinion_assessment"):
                lines.append(f"- **社会热点与舆论动向研判**：{ai['opinion_assessment']}")
            if ai.get("hotspot_hook"):
                lines.append(f"- **热点借势切角**：{ai['hotspot_hook']}")
            if ai.get("headlines"):
                lines.append("- **备选标题切角**：" + " ／ ".join(ai["headlines"]))
            if ai.get("sensitive_audiences"):
                lines.append("- **AI 锁定高敏感人群**：" + "；".join(ai["sensitive_audiences"]))
            if ai.get("channels"):
                lines.append("- **AI 推荐曝光途径**：" + "；".join(ai["channels"]))
            if ai.get("formats"):
                lines.append("- **AI 推荐曝光形式**：" + "；".join(ai["formats"]))
            if ai.get("action_plan"):
                lines.append(f"- **三步执行节奏**：{ai['action_plan']}")
            if ai.get("risk_mitigation"):
                lines.append(f"- **舆论反噬与合规对冲**：{ai['risk_mitigation']}")
            lines.append("")

        lines.append("### 高敏感人群（规则基准）")
        for aud in p.sensitive_audiences:
            lines.append(f"- **{aud.get('group', '')}**：{aud.get('pain_point', '')}")
        lines.extend([
            "",
            "### 推荐曝光渠道",
            f"- **首发渠道**：{'、'.join(p.primary_channels)}",
            f"- **扩散放大**：{'、'.join(p.amplify_channels)}",
            f"- **制度/权威承接**：{'、'.join(p.institutional_channels)}",
        ])
        if p.named_channels:
            lines.append(f"- **具名渠道参考**：{'、'.join(p.named_channels)}")
        lines.extend([
            "",
            "### 推荐曝光形式",
            f"- **主力形式**：{p.primary_format}",
            f"- **配套形式**：{'、'.join(p.secondary_formats)}",
            "",
            "### 推进节奏",
        ])
        for step in p.cadence:
            lines.append(f"- {step}")
        if p.angle_hints:
            lines.extend(["", "### 传播切角建议"])
            for h in p.angle_hints:
                lines.append(f"- {h}")
        if p.risk_notes:
            lines.extend(["", "### 风险与合规提醒"])
            for r in p.risk_notes:
                lines.append(f"- {r}")
        lines.append("\n---\n")
    return "\n".join(lines)


_AI_EXPOSURE_SYSTEM = """你是一位资深的调查新闻总编、舆情分析师与全媒体传播策略师。
请你结合【当前日期/周期】、【编辑补充的当下社会热点与舆论背景】、以及这封【已脱敏的高价值爆料邮件】，综合评估最佳的**曝光时机、借势策略、高敏感人群、曝光途径、曝光形式与舆论风险对冲**。

严格返回如下 JSON 对象（不要输出 Markdown 代码块或任何多余文字）：
{
  "timing_verdict": "IMMEDIATE | RIDE_HOTSPOT | WAIT_WINDOW",
  "timing_label": "建议立即引爆 / 建议借势当下热点 / 建议等待更佳窗口",
  "timing_window": "具体建议发布时段与窗口（例如工作日早8-10点、议会质询前夕或避开重大赛事/假日）及简明理由",
  "opinion_assessment": "不超过180字的中文研判：分析当下社会情绪、议题敏感度、舆论饱和度与公众共鸣点；若未提供外部热点，请结合邮件题材与当前时间周期说明如何判断窗口。",
  "hotspot_hook": "如何与当下社会热点或公众关切建立关联（如无直接热点则说明独立破圈钩子）",
  "headlines": ["备选标题切角1（克制事实硬核型）", "备选标题切角2（公共痛点共鸣型）"],
  "sensitive_audiences": ["最敏感的具体人群与痛点1", "人群2", "人群3"],
  "channels": ["首选首发途径与理由", "扩散放大途径与理由", "制度/议会/监管承接途径"],
  "formats": ["最合适的曝光形式与内容结构1", "配套二次传播形式2"],
  "action_plan": "不超过240字的中文三步执行节奏（首日引爆、次日追击、后续监督）",
  "risk_mitigation": "针对当前舆论环境的反噬、公关灭火、事实核查与吹哨人保护对冲建议"
}
要求：判断客观克制、注重事实核验与吹哨人保护，不得编造未发生的实时新闻，不得输出任何个人隐私信息。"""


def generate_ai_exposure_plan(
    *,
    db_path: str | Path | None,
    plan: ExposurePlan,
    body_text: str = "",
    editor_note: str = "",
    hotspot_context: str = "",
    timeout: int = 60,
) -> Dict[str, Any]:
    cfg = resolve_ai_disclosure_endpoint(db_path=db_path)
    if not cfg["available"]:
        raise AIDisclosureError(cfg["message"])

    try:
        now_local = datetime.now(ZoneInfo("Asia/Taipei"))
    except Exception:
        now_local = datetime.now(timezone.utc)
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    date_str = f"{now_local.strftime('%Y-%m-%d')}（{weekdays[now_local.weekday()]}）"

    clean_hotspot = dashboard_safe_text(str(hotspot_context or "").strip())[:1000]
    prompt_parts = [
        f"当前日期：{date_str}",
        f"编辑补充的当下社会热点与舆论动向：{clean_hotspot or '（编辑未额外填写，请结合当前时间周期与题材属性做综合时机与舆论评估）'}",
        f"邮件标题（已脱敏）：{dashboard_safe_text(plan.subject)}",
        f"级别与赛道：{plan.priority}级（{plan.final_score:.0f}分） / {plan.primary_track_label}",
        f"题材归类：{plan.profile_name}（分类代码：{', '.join(plan.categories) or '无'}）",
        f"公开性状态：{plan.public_status_label}",
        f"核心传播锚点：{plan.anchor}",
        f"脱敏摘要：{dashboard_safe_text(plan.summary)}",
    ]
    if editor_note:
        prompt_parts.append(f"编辑复核备注：{dashboard_safe_text(editor_note)[:500]}")
    if body_text:
        prompt_parts.append("正文关键节选（已脱敏）：\n" + dashboard_safe_text(body_text)[:1800])
    if plan.named_channels:
        prompt_parts.append(f"系统匹配的具名渠道参考：{'、'.join(plan.named_channels)}")
    prompt_parts.append(f"规则基础草案：首发={'、'.join(plan.primary_channels)}；扩散={'、'.join(plan.amplify_channels)}；形式={plan.primary_format}")

    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    body = {
        "model": cfg["model"],
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": _AI_EXPOSURE_SYSTEM},
            {"role": "user", "content": "\n\n".join(prompt_parts)},
        ],
    }
    try:
        resp = requests.post(_endpoint_url(cfg["base_url"]), headers=headers, json=body, timeout=timeout)
    except requests.RequestException as exc:
        raise AIDisclosureError(f"调用模型 API 失败：{str(exc)[:180]}") from exc
    if resp.status_code >= 400:
        raise AIDisclosureError(f"模型 API 返回 HTTP {resp.status_code}，请检查 API Key、模型名称与额度。")
    try:
        content = resp.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AIDisclosureError("模型 API 响应格式异常。") from exc
    parsed = _extract_json_object(str(content or ""))
    verdict = str(parsed.get("timing_verdict") or "IMMEDIATE").strip().upper()
    if verdict not in TIMING_VERDICT_LABELS:
        verdict = "RIDE_HOTSPOT" if clean_hotspot else "IMMEDIATE"
    timing_label = dashboard_safe_text(str(parsed.get("timing_label") or TIMING_VERDICT_LABELS[verdict]))[:40]
    return {
        "model": cfg["model"],
        "timing_verdict": verdict,
        "timing_label": timing_label,
        "timing_window": dashboard_safe_text(str(parsed.get("timing_window") or ""))[:220],
        "opinion_assessment": dashboard_safe_text(str(parsed.get("opinion_assessment") or ""))[:420],
        "hotspot_hook": dashboard_safe_text(str(parsed.get("hotspot_hook") or ""))[:260],
        "headlines": [dashboard_safe_text(str(x))[:120] for x in (parsed.get("headlines") or []) if str(x).strip()][:3],
        "sensitive_audiences": [dashboard_safe_text(str(x))[:160] for x in (parsed.get("sensitive_audiences") or []) if str(x).strip()][:4],
        "channels": [dashboard_safe_text(str(x))[:160] for x in (parsed.get("channels") or []) if str(x).strip()][:4],
        "formats": [dashboard_safe_text(str(x))[:160] for x in (parsed.get("formats") or []) if str(x).strip()][:4],
        "action_plan": dashboard_safe_text(str(parsed.get("action_plan") or ""))[:520],
        "risk_mitigation": dashboard_safe_text(str(parsed.get("risk_mitigation") or ""))[:320],
        "hotspot_context": clean_hotspot,
    }

