"""Dashboard 查询层：只读现有 paodan SQLite；只写 dashboard_reviews。

统计口径说明：
- “今日/最近 N 日”统一按 emails.processed_at 的日期（本机日期）计算；
- “待人工审核” = scores.priority in (S,A,B) 且 dashboard_review_status in
  (UNREVIEWED, VERIFY, PRIORITY)；无 dashboard_reviews 行视为 UNREVIEWED。
- Dashboard 不触发任何 RuleEngine/LLM/GovernanceEngine/重新评分。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional

from .privacy import dashboard_safe_list, dashboard_safe_text
from .view_models import (
    AttachmentInfo,
    DashboardStats,
    DisclosureReviewItem,
    EmailDetail,
    EmailListItem,
    FEEDBACK_REASON_LABELS,
    FEEDBACK_RULE_HINTS,
    FEEDBACK_TYPE_LABELS,
    FeedbackSampleItem,
    NamedChannelInfo,
    PRIORITY_RANK,
    PUBLIC_STATUS_LABELS,
    ReviewState,
    REVIEW_STATUS_LABELS,
    TRACK_LABELS,
    category_label,
)
from ..scoring.known_news_matcher import KnownNewsMatcher

REVIEW_STATUSES = set(REVIEW_STATUS_LABELS.keys())
PUBLIC_STATUSES = set(PUBLIC_STATUS_LABELS.keys())
SAFE_ENTITY_TYPES = {
    "TARGET", "PUBLIC_PERSON", "PUBLIC_ORGANIZATION",
    "ORGANIZATION", "COMPANY", "GOVERNMENT_AGENCY",
    "POLITICAL_PARTY", "PROJECT", "LOCATION", "ROLE",
}
PRIORITY_CASE = "CASE sc.priority WHEN 'S' THEN 5 WHEN 'A' THEN 4 WHEN 'B' THEN 3 WHEN 'C' THEN 2 ELSE 1 END"


def safe_json_loads(value: Any, default: Any = None) -> Any:
    if not value:
        return default
    try:
        data = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default
    return data


def _today_local() -> str:
    return date.today().isoformat()


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return dict(row)


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------
def get_dashboard_stats(conn: sqlite3.Connection, today: str | None = None,
                        default_days: int = 7,
                        timezone_name: str = "Asia/Shanghai") -> DashboardStats:
    local_tz = ZoneInfo(timezone_name)
    today_date = date.fromisoformat(today) if today else datetime.now(local_tz).date()
    start_local = datetime.combine(today_date, time.min, tzinfo=local_tz)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    end_utc = end_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    start7_local = start_local - timedelta(days=default_days - 1)
    start7_utc = start7_local.astimezone(timezone.utc).isoformat(timespec="seconds")

    def one(sql: str, params: tuple) -> int:
        row = conn.execute(sql, params).fetchone()
        return int(row[0] or 0) if row else 0

    today_total = one(
        "SELECT COUNT(*) FROM emails WHERE processed_at >= ? AND processed_at < ?",
        (start_utc, end_utc))
    today_sa = one(
        """SELECT COUNT(*) FROM emails e JOIN scores sc ON sc.email_id=e.email_id
           WHERE e.processed_at >= ? AND e.processed_at < ? AND sc.priority IN ('S','A')""",
        (start_utc, end_utc))
    today_gov = one(
        """SELECT COUNT(*) FROM emails e JOIN scores sc ON sc.email_id=e.email_id
           WHERE e.processed_at >= ? AND e.processed_at < ?
             AND (sc.governance_score > 0 OR sc.primary_track IN ('GOVERNANCE','MIXED'))""",
        (start_utc, end_utc))
    pending = one(
        """SELECT COUNT(*) FROM emails e
           JOIN scores sc ON sc.email_id=e.email_id
           LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
           WHERE sc.priority IN ('S','A','B')
             AND COALESCE(dr.review_status,'UNREVIEWED') IN ('UNREVIEWED','VERIFY','PRIORITY')""",
        ())
    recent7_total = one(
        "SELECT COUNT(*) FROM emails WHERE processed_at >= ? AND processed_at < ?",
        (start7_utc, end_utc))
    recent7_sab = one(
        """SELECT COUNT(*) FROM emails e JOIN scores sc ON sc.email_id=e.email_id
           WHERE e.processed_at >= ? AND e.processed_at < ? AND sc.priority IN ('S','A','B')""",
        (start7_utc, end_utc))

    rows = conn.execute(
        """SELECT COALESCE(sc.primary_track,'NONE') AS track, COUNT(*) AS n
           FROM emails e LEFT JOIN scores sc ON sc.email_id=e.email_id
           GROUP BY COALESCE(sc.primary_track,'NONE')""").fetchall()
    track_counts = {row["track"]: int(row["n"]) for row in rows}
    for track in ("POLITICAL", "GOVERNANCE", "MIXED", "NONE"):
        track_counts.setdefault(track, 0)

    return DashboardStats(
        today_total=today_total,
        today_sa=today_sa,
        today_governance=today_gov,
        pending_review=pending,
        recent7_total=recent7_total,
        recent7_sab=recent7_sab,
        track_counts=track_counts,
    )


# ---------------------------------------------------------------------------
# List / filters / pagination
# ---------------------------------------------------------------------------
def _build_list_sql(filters: Dict[str, Any], for_review: bool = False) -> tuple[str, list]:
    where: List[str] = []
    params: list = []

    if for_review:
        default_statuses = ["UNREVIEWED", "VERIFY", "PRIORITY"]
        if not filters.get("review_status"):
            where.append("COALESCE(dr.review_status,'UNREVIEWED') IN (%s)" % ",".join("?" * len(default_statuses)))
            params.extend(default_statuses)
    if filters.get("priorities"):
        where.append("sc.priority IN (%s)" % ",".join("?" * len(filters["priorities"])))
        params.extend(filters["priorities"])
    if filters.get("track"):
        where.append("COALESCE(sc.primary_track,'NONE')=?")
        params.append(filters["track"])
    if filters.get("review_status"):
        where.append("COALESCE(dr.review_status,'UNREVIEWED')=?")
        params.append(filters["review_status"])
    if filters.get("review_statuses"):
        rs_list = [str(s).upper() for s in filters["review_statuses"] if s]
        if rs_list:
            where.append("COALESCE(dr.review_status,'UNREVIEWED') IN (%s)" % ",".join("?" * len(rs_list)))
            params.extend(rs_list)
    if filters.get("public_status"):
        where.append("COALESCE(dr.public_status,'UNCHECKED')=?")
        params.append(filters["public_status"])
    if filters.get("date_from_utc"):
        where.append("e.processed_at >= ?")
        params.append(filters["date_from_utc"])
    if filters.get("date_to_utc"):
        where.append("e.processed_at < ?")
        params.append(filters["date_to_utc"])
    category = (filters.get("category") or "").strip().upper()
    if category:
        where.append("(COALESCE(sc.unified_json,'') LIKE ? OR COALESCE(gr.categories_json,'') LIKE ? OR "
                     "COALESCE(sc.primary_track,'') LIKE ?)")
        like = f"%{category}%"
        params.extend([like, like, like])
    search = (filters.get("q") or "").strip()
    if search:
        # 只搜 subject / summary_zh / LLM one_sentence_summary，不搜整个 llm_json。
        where.append("(e.subject LIKE ? OR COALESCE(rq.summary_zh,'') LIKE ? OR "
                     "COALESCE(json_extract(ll.llm_json, '$.one_sentence_summary'),'') LIKE ?)")
        like = f"%{search}%"
        params.extend([like, like, like])

    sql = f"""
        SELECT e.email_id, e.subject, e.processed_at,
               sc.priority, sc.final_score, sc.primary_track, sc.unified_json,
               rq.summary_zh, rq.verification_targets,
               dr.review_status, dr.editor_note, dr.reviewed_at, dr.updated_at, dr.created_at,
               COALESCE(dr.public_status,'UNCHECKED') AS public_status,
               COALESCE(dr.public_evidence_note,'') AS public_evidence_note,
               COALESCE(dr.public_checked_at,'') AS public_checked_at,
               COALESCE(dr.claimed_by,'') AS claimed_by,
               COALESCE(dr.claimed_at,'') AS claimed_at,
               ll.llm_json,
               CASE WHEN rq.email_id IS NOT NULL THEN 1 ELSE 0 END AS in_review
        FROM emails e
        LEFT JOIN scores sc ON sc.email_id=e.email_id
        LEFT JOIN review_queue rq ON rq.email_id=e.email_id
        LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
        LEFT JOIN llm_results ll ON ll.email_id=e.email_id
        LEFT JOIN governance_results gr ON gr.email_id=e.email_id
    """
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY " + PRIORITY_CASE + " DESC, sc.final_score DESC, e.processed_at DESC"
    return sql, params


def _summary_from_row(row: sqlite3.Row) -> str:
    if row["summary_zh"]:
        return str(row["summary_zh"])
    llm = safe_json_loads(row["llm_json"], {})
    if isinstance(llm, dict):
        return str(llm.get("one_sentence_summary") or llm.get("reason_for_attention") or "")
    return ""


def _categories_from_unified(unified: Any) -> tuple[list, list]:
    if isinstance(unified, dict):
        return (
            [str(x) for x in (unified.get("political_categories") or []) if x],
            [str(x) for x in (unified.get("governance_categories") or []) if x],
        )
    return [], []


def _row_to_list_item(row: sqlite3.Row) -> EmailListItem:
    unified = safe_json_loads(row["unified_json"], {})
    pol_cats, gov_cats = _categories_from_unified(unified)
    status = str(row["review_status"] or "UNREVIEWED")
    pub_status = str(row["public_status"] or "UNCHECKED")
    rkeys = set(row.keys()) if hasattr(row, "keys") else set()
    return EmailListItem(
        email_id=str(row["email_id"]),
        subject=dashboard_safe_text(row["subject"] or ""),
        priority=str(row["priority"] or "D"),
        final_score=float(row["final_score"] or 0.0),
        primary_track=str(row["primary_track"] or "NONE"),
        political_categories=pol_cats,
        governance_categories=gov_cats,
        summary=dashboard_safe_text(_summary_from_row(row)),
        review_status=status,
        review_status_label=REVIEW_STATUS_LABELS.get(status, status),
        processed_at=str(row["processed_at"] or ""),
        in_system_review_queue=bool(row["in_review"]),
        public_status=pub_status,
        public_status_label=PUBLIC_STATUS_LABELS.get(pub_status, pub_status),
        public_evidence_note=dashboard_safe_text(row["public_evidence_note"] or ""),
        editor_note=dashboard_safe_text(row["editor_note"] or ""),
        claimed_by=str(row["claimed_by"] or "") if "claimed_by" in rkeys else "",
        claimed_at=str(row["claimed_at"] or "") if "claimed_at" in rkeys else "",
    )


def list_emails(conn: sqlite3.Connection, filters: Optional[Dict[str, Any]] = None,
                page: int = 1, page_size: int = 30) -> tuple[List[EmailListItem], int]:
    filters = filters or {}
    sql, params = _build_list_sql(filters)
    count_sql = "SELECT COUNT(*) FROM (" + sql.replace(
        "ORDER BY " + PRIORITY_CASE + " DESC, sc.final_score DESC, e.processed_at DESC", "") + ")"
    count = int(conn.execute(count_sql, params).fetchone()[0] or 0)
    total_pages = max(1, (count + page_size - 1) // page_size)
    page = min(max(1, page), total_pages)
    offset = (page - 1) * page_size
    rows = conn.execute(sql + " LIMIT ? OFFSET ?", params + [page_size, offset]).fetchall()
    return [_row_to_list_item(r) for r in rows], count


def list_review_queue(conn: sqlite3.Connection, filters: Optional[Dict[str, Any]] = None,
                      page: int = 1, page_size: int = 30) -> tuple[List[EmailListItem], int]:
    filters = dict(filters or {})
    filters.setdefault("review_status", "")
    sql, params = _build_list_sql(filters, for_review=True)
    count_sql = "SELECT COUNT(*) FROM (" + sql.replace(
        "ORDER BY " + PRIORITY_CASE + " DESC, sc.final_score DESC, e.processed_at DESC", "") + ")"
    count = int(conn.execute(count_sql, params).fetchone()[0] or 0)
    total_pages = max(1, (count + page_size - 1) // page_size)
    page = min(max(1, page), total_pages)
    offset = (page - 1) * page_size
    order_sql = (
        "CASE COALESCE(dr.review_status,'UNREVIEWED') WHEN 'PRIORITY' THEN 0 ELSE 1 END, "
        + PRIORITY_CASE + " DESC, sc.final_score DESC, e.processed_at DESC"
    )
    base = sql.split(" ORDER BY ")[0]
    rows = conn.execute(base + " ORDER BY " + order_sql + " LIMIT ? OFFSET ?",
                        params + [page_size, offset]).fetchall()
    return [_row_to_list_item(r) for r in rows], count


# ---------------------------------------------------------------------------
# Detail
# ---------------------------------------------------------------------------
def _entity_text_safe(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    if any(x in s.lower() for x in ("@", "\\", "/home/", "c:\\", "sk-", "line-", "http://", "https://")):
        return False
    if any(ch.isdigit() for ch in s) and len([c for c in s if c.isdigit()]) >= 6:
        return False
    return True


def _resolve_political_score(unified: Any, score: Any) -> float:
    if isinstance(unified, dict) and unified.get("political_score") is not None:
        try:
            return float(unified["political_score"])
        except (TypeError, ValueError):
            pass
    if score is not None:
        # 仅在 POLITICAL-only 且没有 unified 分数时才回退 final_score。
        if str(score["primary_track"] or "") == "POLITICAL":
            try:
                return float(score["final_score"] or 0.0)
            except (TypeError, ValueError):
                pass
    return 0.0


def _resolve_governance_score(unified: Any, score: Any, gov: Any) -> float:
    if isinstance(unified, dict) and unified.get("governance_score") is not None:
        try:
            return float(unified["governance_score"])
        except (TypeError, ValueError):
            pass
    if score is not None and score["governance_score"] is not None:
        try:
            return float(score["governance_score"])
        except (TypeError, ValueError):
            pass
    if gov is not None and gov["score"] is not None:
        try:
            return float(gov["score"])
        except (TypeError, ValueError):
            pass
    return 0.0


def get_email_detail(conn: sqlite3.Connection, email_id: str) -> Optional[EmailDetail]:
    email = conn.execute("SELECT email_id, subject, processed_at FROM emails WHERE email_id=?",
                         (email_id,)).fetchone()
    if email is None:
        return None
    eid = email["email_id"]

    score = conn.execute("SELECT * FROM scores WHERE email_id=?", (eid,)).fetchone()
    review_q = conn.execute("SELECT * FROM review_queue WHERE email_id=?", (eid,)).fetchone()
    llm = conn.execute("SELECT * FROM llm_results WHERE email_id=?", (eid,)).fetchone()
    gov = conn.execute("SELECT * FROM governance_results WHERE email_id=?", (eid,)).fetchone()
    rule = conn.execute("SELECT * FROM rule_matches WHERE email_id=?", (eid,)).fetchone()
    release = conn.execute("SELECT * FROM release_recommendations WHERE email_id=?", (eid,)).fetchone()
    named_rows = conn.execute(
        """SELECT entity_id, entity_name, entity_type, channel_group, channel_role,
                  fit_score, rank, reason
           FROM named_channel_recommendations WHERE email_id=?
           ORDER BY channel_group, rank""", (eid,)).fetchall()
    att_rows = conn.execute(
        """SELECT filename, file_type, extraction_status, warnings
           FROM attachments WHERE email_id=? ORDER BY id""", (eid,)).fetchall()
    analysis = conn.execute(
        """SELECT pipeline_version, analysis_finished_at FROM analysis_runs
           WHERE email_id=? ORDER BY id DESC LIMIT 1""", (eid,)).fetchone()
    dr = conn.execute("SELECT * FROM dashboard_reviews WHERE email_id=?", (eid,)).fetchone()

    unified = safe_json_loads(score["unified_json"] if score else None, {})
    if not isinstance(unified, dict):
        unified = {}

    pol_cats = [str(x) for x in (unified.get("political_categories") or []) if x]
    gov_cats = [str(x) for x in (unified.get("governance_categories") or []) if x]
    pol_patterns = [str(x) for x in (unified.get("political_patterns") or []) if x]
    gov_patterns = [str(x) for x in (unified.get("governance_patterns") or []) if x]

    rule_json = safe_json_loads(rule["result_json"] if rule else None, {})
    if isinstance(rule_json, dict):
        if not pol_cats:
            pol_cats = [str(x) for x in (rule_json.get("matched_categories") or []) if x]
        if not pol_patterns:
            for p in (rule_json.get("matched_patterns") or []):
                pid = str(p.get("pattern_id") or "") if isinstance(p, dict) else str(p)
                if pid and pid not in pol_patterns:
                    pol_patterns.append(pid)
    gov_json = safe_json_loads(gov["categories_json"] if gov else None, [])
    if isinstance(gov_json, list):
        gov_cats = [str(x) for x in gov_json if x] or gov_cats

    llm_json = safe_json_loads(llm["llm_json"] if llm else None, {})
    if not isinstance(llm_json, dict):
        llm_json = {}

    summary = dashboard_safe_text((review_q["summary_zh"] if review_q and review_q["summary_zh"] else "")
                                 or llm_json.get("one_sentence_summary") or "")
    reason = dashboard_safe_text(llm_json.get("reason_for_attention") or "")
    verification = []
    if review_q and review_q["verification_targets"]:
        verification = dashboard_safe_list(safe_json_loads(review_q["verification_targets"], []) or [])
    else:
        verification = dashboard_safe_list(llm_json.get("verification_targets") or [])

    evidence_shapes = [str(x) for x in (unified.get("evidence_shapes") or []) if x]
    money = []
    for m in (unified.get("money") or []) if isinstance(unified, dict) else []:
        if isinstance(m, dict):
            amount = m.get("amount")
            cur = m.get("currency") or "TWD"
            if amount is not None:
                money.append({"amount": float(amount), "currency": str(cur)})

    entities: List[str] = []

    def _add_entity(typ: str, text: str) -> None:
        if typ not in SAFE_ENTITY_TYPES:
            return
        if not _entity_text_safe(text):
            return
        safe = dashboard_safe_text(text)
        if safe and safe not in entities:
            entities.append(safe)

    raw_entities = (unified.get("entities") or []) if isinstance(unified, dict) else []
    for item in raw_entities:
        if isinstance(item, dict):
            _add_entity(str(item.get("type") or ""), str(item.get("text") or ""))
        else:
            _add_entity("", str(item))
    if isinstance(rule_json, dict):
        for item in (rule_json.get("entities") or []):
            if isinstance(item, dict):
                _add_entity(str(item.get("type") or ""), str(item.get("text") or ""))
            else:
                _add_entity("", str(item))
    pattern_ids = list(dict.fromkeys(pol_patterns + gov_patterns))

    release_dict = None
    if release:
        release_dict = dict(release)
        for col in ("secondary_routes", "avoid_routes", "verification_before_release",
                    "formal_referral_type", "release_risks", "recommended_release_sequence",
                    "rule_hits"):
            release_dict[col] = safe_json_loads(release[col], [])
        for col in ("reason", "headline_angle", "editor_note"):
            if release_dict.get(col) is not None:
                release_dict[col] = dashboard_safe_text(release_dict[col])
        for col in ("verification_before_release", "release_risks", "secondary_routes",
                    "avoid_routes", "formal_referral_type", "rule_hits"):
            release_dict[col] = dashboard_safe_list(release_dict[col] or [])
        # sequence 内 action/reason 自由文本脱敏
        seq = []
        for item in release_dict.get("recommended_release_sequence") or []:
            if isinstance(item, dict):
                item = dict(item)
                for k in ("action", "reason", "route"):
                    if item.get(k) is not None:
                        item[k] = dashboard_safe_text(item[k])
            seq.append(item)
        release_dict["recommended_release_sequence"] = seq

    named_infos = []
    for r in named_rows:
        roles = safe_json_loads(r["channel_role"], [])
        if not isinstance(roles, list):
            roles = []
        named_infos.append(NamedChannelInfo(
            group=str(r["channel_group"] or ""),
            entity_name=str(r["entity_name"] or r["entity_id"] or ""),
            entity_type=str(r["entity_type"] or ""),
            fit_score=float(r["fit_score"] or 0.0),
            reason=dashboard_safe_text(r["reason"] or ""),
            roles=dashboard_safe_list(roles),
        ))

    att_infos = []
    for a in att_rows:
        try:
            warn = len(safe_json_loads(a["warnings"], []) or [])
        except Exception:
            warn = 0
        att_infos.append(AttachmentInfo(
            filename=dashboard_safe_text(a["filename"] or ""),
            file_type=str(a["file_type"] or ""),
            extraction_status=str(a["extraction_status"] or ""),
            warnings_count=int(warn),
        ))

    status = "UNREVIEWED"
    note = ""
    pub_status = "UNCHECKED"
    pub_note = ""
    pub_checked = ""
    if dr:
        status = str(dr["review_status"] or "UNREVIEWED")
        note = str(dr["editor_note"] or "")
        dr_keys = dr.keys()
        if "public_status" in dr_keys:
            pub_status = str(dr["public_status"] or "UNCHECKED")
        if "public_evidence_note" in dr_keys:
            pub_note = str(dr["public_evidence_note"] or "")
        if "public_checked_at" in dr_keys:
            pub_checked = str(dr["public_checked_at"] or "")
    review = ReviewState(email_id=eid, review_status=status, editor_note=note,
                         reviewed_at=str(dr["reviewed_at"] or "") if dr else "",
                         updated_at=str(dr["updated_at"] or "") if dr else "",
                         created_at=str(dr["created_at"] or "") if dr else "",
                         public_status=pub_status,
                         public_evidence_note=pub_note,
                         public_checked_at=pub_checked)

    return EmailDetail(
        email_id=eid,
        subject=dashboard_safe_text(email["subject"] or ""),
        processed_at=str(email["processed_at"] or ""),
        priority=str(score["priority"] if score else "D"),
        final_score=float(score["final_score"] if score else 0.0),
        primary_track=str(score["primary_track"] if score else "NONE"),
        political_score=_resolve_political_score(unified, score),
        governance_score=_resolve_governance_score(unified, score, gov),
        political_categories=pol_cats,
        governance_categories=gov_cats,
        political_patterns=pol_patterns,
        governance_patterns=gov_patterns,
        summary=summary,
        reason=reason,
        evidence_stage=str(llm_json.get("evidence_stage") or unified.get("evidence_stage") or ""),
        evidence_shapes=evidence_shapes,
        money_facts=money,
        entities=entities,
        pattern_ids=pattern_ids,
        verification_targets=verification,
        release=release_dict,
        named_channels=named_infos,
        attachments=att_infos,
        review=review,
        in_system_review_queue=review_q is not None,
        analysis_pipeline_version=str(analysis["pipeline_version"] or "") if analysis else "",
        analysis_finished_at=str(analysis["analysis_finished_at"] or "") if analysis else "",
    )


# ---------------------------------------------------------------------------
# Review & Disclosure
# ---------------------------------------------------------------------------
def get_review(conn: sqlite3.Connection, email_id: str) -> ReviewState:
    dr = conn.execute("SELECT * FROM dashboard_reviews WHERE email_id=?", (email_id,)).fetchone()
    if dr is None:
        return ReviewState(email_id=email_id)
    dr_keys = dr.keys()
    return ReviewState(
        email_id=email_id,
        review_status=str(dr["review_status"] or "UNREVIEWED"),
        editor_note=str(dr["editor_note"] or ""),
        reviewed_at=str(dr["reviewed_at"] or ""),
        updated_at=str(dr["updated_at"] or ""),
        created_at=str(dr["created_at"] or ""),
        public_status=str(dr["public_status"] or "UNCHECKED") if "public_status" in dr_keys else "UNCHECKED",
        public_evidence_note=str(dr["public_evidence_note"] or "") if "public_evidence_note" in dr_keys else "",
        public_checked_at=str(dr["public_checked_at"] or "") if "public_checked_at" in dr_keys else "",
        ai_disclosure_status=str(dr["ai_disclosure_status"] or "") if "ai_disclosure_status" in dr_keys else "",
        ai_disclosure_note=str(dr["ai_disclosure_note"] or "") if "ai_disclosure_note" in dr_keys else "",
        ai_disclosure_model=str(dr["ai_disclosure_model"] or "") if "ai_disclosure_model" in dr_keys else "",
        ai_disclosure_at=str(dr["ai_disclosure_at"] or "") if "ai_disclosure_at" in dr_keys else "",
        claimed_by=str(dr["claimed_by"] or "") if "claimed_by" in dr_keys else "",
        claimed_at=str(dr["claimed_at"] or "") if "claimed_at" in dr_keys else "",
    )


def _auto_record_feedback(conn: sqlite3.Connection, email_id: str,
                          review_status: str, editor_note: str,
                          reason_tag: str = "") -> None:
    """当人工复核结论与系统分级明显冲突（高分误报 / 低分漏报）或显式提供原因时，自动沉淀到 feedback_samples。"""
    if not _table_exists(conn, "feedback_samples"):
        return
    row = conn.execute(
        """SELECT e.subject,
                  COALESCE(sc.priority,'D') AS priority,
                  COALESCE(sc.final_score,0) AS final_score,
                  rq.summary_zh
           FROM emails e
           LEFT JOIN scores sc ON sc.email_id=e.email_id
           LEFT JOIN review_queue rq ON rq.email_id=e.email_id
           WHERE e.email_id=?""",
        (email_id,),
    ).fetchone()
    if row is None:
        return
    prio = str(row["priority"] or "D").upper()
    score = float(row["final_score"] or 0.0)
    feedback_type = ""
    if review_status in ("FALSE_POSITIVE", "LOW_VALUE") and prio in ("S", "A", "B"):
        feedback_type = "FALSE_POSITIVE"
    elif review_status in ("PRIORITY", "VERIFIED") and prio in ("C", "D"):
        feedback_type = "FALSE_NEGATIVE"
    elif review_status == "FALSE_POSITIVE":
        feedback_type = "FALSE_POSITIVE"
    elif not reason_tag:
        return
    else:
        feedback_type = "CONFIRMED_HIT"

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    safe_subj = dashboard_safe_text(str(row["subject"] or ""))[:240]
    safe_summary = dashboard_safe_text(str(row["summary_zh"] or ""))[:600]
    safe_note = dashboard_safe_text(str(editor_note or ""))[:2000]
    tag = str(reason_tag or "").strip().upper()
    conn.execute(
        """INSERT INTO feedback_samples
           (email_id, feedback_type, reason_tag, system_priority, system_score,
            review_status, editor_note, subject_snapshot, summary_snapshot, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             feedback_type=excluded.feedback_type,
             reason_tag=CASE WHEN excluded.reason_tag != '' THEN excluded.reason_tag ELSE feedback_samples.reason_tag END,
             system_priority=excluded.system_priority,
             system_score=excluded.system_score,
             review_status=excluded.review_status,
             editor_note=excluded.editor_note,
             subject_snapshot=excluded.subject_snapshot,
             summary_snapshot=excluded.summary_snapshot,
             updated_at=excluded.updated_at""",
        (email_id, feedback_type, tag, prio, score,
         review_status, safe_note, safe_subj, safe_summary, now, now),
    )


def save_review(conn: sqlite3.Connection, email_id: str, review_status: str,
                editor_note: str, reason_tag: str = "") -> ReviewState:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # 原子 UPSERT：并发 POST 不会因先查后写产生 UNIQUE 冲突；不覆盖已有公开性审查字段。
    conn.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             review_status=excluded.review_status,
             editor_note=excluded.editor_note,
             reviewed_at=excluded.reviewed_at,
             updated_at=excluded.updated_at""",
        (email_id, review_status, editor_note, now, now, now))
    _auto_record_feedback(conn, email_id, review_status, editor_note, reason_tag=reason_tag)
    return get_review(conn, email_id)


def save_disclosure_review(conn: sqlite3.Connection, email_id: str,
                           public_status: str, public_evidence_note: str) -> ReviewState:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # 原子 UPSERT：只更新公开性审查字段，保留现有 review_status 和 editor_note。
    conn.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at,
            public_status, public_evidence_note, public_checked_at)
           VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             public_status=excluded.public_status,
             public_evidence_note=excluded.public_evidence_note,
             public_checked_at=excluded.public_checked_at,
             updated_at=excluded.updated_at""",
        (email_id, "PRIORITY", "", now, now, now,
         public_status, public_evidence_note, now))
    return get_review(conn, email_id)


def save_ai_disclosure_review(conn: sqlite3.Connection, email_id: str,
                              ai_status: str, ai_note: str,
                              ai_model: str = "") -> ReviewState:
    """保存 LLM API 公开性复核建议，不覆盖编辑最终确认的 public_status。"""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at,
            ai_disclosure_status, ai_disclosure_note, ai_disclosure_model, ai_disclosure_at)
           VALUES (?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             ai_disclosure_status=excluded.ai_disclosure_status,
             ai_disclosure_note=excluded.ai_disclosure_note,
             ai_disclosure_model=excluded.ai_disclosure_model,
             ai_disclosure_at=excluded.ai_disclosure_at,
             updated_at=excluded.updated_at""",
        (email_id, "PRIORITY", "", now, now, now,
         ai_status, ai_note, ai_model, now))
    return get_review(conn, email_id)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def get_workflow_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """轻量汇总 5 步导航徽章与首页智能引导计数。"""
    def one(sql: str, params: tuple = ()) -> int:
        try:
            row = conn.execute(sql, params).fetchone()
            return int(row[0] or 0) if row else 0
        except sqlite3.Error:
            return 0

    ready_import_files = 0
    if _table_exists(conn, "import_batches"):
        ready_import_files = one(
            "SELECT COALESCE(SUM(accepted_files), 0) FROM import_batches "
            "WHERE status='READY' AND accepted_files > 0"
        )
    active_jobs = 0
    if _table_exists(conn, "analysis_jobs"):
        active_jobs = one(
            "SELECT COUNT(*) FROM analysis_jobs "
            "WHERE status IN ('PENDING','RUNNING','CANCEL_REQUESTED')"
        )
    pending_review = one(
        """SELECT COUNT(*) FROM emails e
           JOIN scores sc ON sc.email_id=e.email_id
           LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
           WHERE sc.priority IN ('S','A','B')
             AND COALESCE(dr.review_status,'UNREVIEWED') IN ('UNREVIEWED','VERIFY')"""
    )
    approved_total = one(
        """SELECT COUNT(*) FROM dashboard_reviews dr
           JOIN emails e ON e.email_id=dr.email_id
           WHERE dr.review_status IN ('PRIORITY','VERIFIED')"""
    )
    pending_disclosure = one(
        """SELECT COUNT(*) FROM dashboard_reviews dr
           JOIN emails e ON e.email_id=dr.email_id
           WHERE dr.review_status IN ('PRIORITY','VERIFIED')
             AND COALESCE(dr.public_status,'UNCHECKED')='UNCHECKED'"""
    )
    ready_export = one(
        """SELECT COUNT(*) FROM dashboard_reviews dr
           JOIN emails e ON e.email_id=dr.email_id
           WHERE dr.review_status IN ('PRIORITY','VERIFIED')
             AND COALESCE(dr.public_status,'UNCHECKED') IN ('UNPUBLIC','PARTIAL_NEW')"""
    )
    public_old_count = one(
        """SELECT COUNT(*) FROM dashboard_reviews dr
           JOIN emails e ON e.email_id=dr.email_id
           WHERE dr.review_status IN ('PRIORITY','VERIFIED')
             AND dr.public_status='PUBLIC_OLD'"""
    )
    feedback_total = 0
    if _table_exists(conn, "feedback_samples"):
        feedback_total = one("SELECT COUNT(*) FROM feedback_samples")
    cases_escalated = 0
    if _table_exists(conn, "event_cases"):
        cases_escalated = one("SELECT COUNT(*) FROM event_cases WHERE escalated=1")
    return {
        "ready_import_files": ready_import_files,
        "active_jobs": active_jobs,
        "pending_review": pending_review,
        "approved_total": approved_total,
        "pending_disclosure": pending_disclosure,
        "ready_export": ready_export,
        "public_old_count": public_old_count,
        "feedback_total": feedback_total,
        "cases_escalated": cases_escalated,
    }


def _extract_safe_entities_for_disclosure(unified: Any, rule_json: Any) -> tuple[list[str], list[str], list[str], list[str]]:
    """返回 (companies, projects, persons_for_match_only, safe_display_entities)。"""
    companies: List[str] = []
    projects: List[str] = []
    persons_match: List[str] = []
    safe_entities: List[str] = []

    def _visit(item: Any) -> None:
        if not isinstance(item, dict):
            return
        typ = str(item.get("type") or "").upper()
        txt = str(item.get("text") or "").strip()
        if not txt:
            return
        if typ in ("COMPANY", "ORGANIZATION", "GOVERNMENT_AGENCY", "POLITICAL_PARTY"):
            if txt not in companies:
                companies.append(txt)
        elif typ == "PROJECT":
            if txt not in projects:
                projects.append(txt)
        elif typ == "PERSON":
            if txt not in persons_match:
                persons_match.append(txt)
        if typ in SAFE_ENTITY_TYPES and _entity_text_safe(txt):
            safe = dashboard_safe_text(txt)
            if safe and safe not in safe_entities:
                safe_entities.append(safe)

    if isinstance(unified, dict):
        for it in (unified.get("entities") or []):
            _visit(it)
    if isinstance(rule_json, dict):
        for it in (rule_json.get("entities") or []):
            _visit(it)
    return companies, projects, persons_match, safe_entities


def _build_disclosure_search_query(safe_subject: str, safe_entities: List[str],
                                   pol_cats: List[str], gov_cats: List[str]) -> str:
    import re
    parts: List[str] = []
    subj = (safe_subject or "").strip()
    if subj:
        cleaned = re.sub(r"\[REDACTED[^\]]*\]", " ", subj)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned:
            parts.append(cleaned[:36])
    for ent in safe_entities[:3]:
        if ent and ent not in parts and "[" not in ent:
            parts.append(ent)
    if len(parts) < 2:
        for cid in (pol_cats + gov_cats)[:2]:
            lbl = category_label(cid)
            name = lbl.split(" ", 1)[1] if " " in lbl else lbl
            if name and name not in parts:
                parts.append(name[:10])
    return dashboard_safe_text(" ".join(parts).strip()[:100])


def list_disclosure_queue(conn: sqlite3.Connection,
                          public_filter: str = "ALL",
                          q: str = "",
                          page: int = 1,
                          page_size: int = 30) -> tuple[List[DisclosureReviewItem], int, Dict[str, int]]:
    """第 4 步：仅针对人工复核通过（PRIORITY/VERIFIED）的邮件做离线公开性预检与审查。"""
    pub_filter = str(public_filter or "ALL").strip().upper()
    if pub_filter not in ("ALL", *PUBLIC_STATUSES):
        pub_filter = "ALL"

    base_rows = conn.execute(
        """SELECT e.email_id, e.subject, e.processed_at,
                  sc.priority, sc.final_score, sc.primary_track, sc.unified_json,
                  rq.summary_zh,
                  dr.review_status, dr.editor_note,
                  COALESCE(dr.public_status,'UNCHECKED') AS public_status,
                  COALESCE(dr.public_evidence_note,'') AS public_evidence_note,
                  COALESCE(dr.public_checked_at,'') AS public_checked_at,
                  COALESCE(dr.ai_disclosure_status,'') AS ai_disclosure_status,
                  COALESCE(dr.ai_disclosure_note,'') AS ai_disclosure_note,
                  COALESCE(dr.ai_disclosure_model,'') AS ai_disclosure_model,
                  COALESCE(dr.ai_disclosure_at,'') AS ai_disclosure_at,
                  ll.llm_json,
                  rm.result_json
           FROM dashboard_reviews dr
           JOIN emails e ON e.email_id=dr.email_id
           LEFT JOIN scores sc ON sc.email_id=e.email_id
           LEFT JOIN review_queue rq ON rq.email_id=e.email_id
           LEFT JOIN llm_results ll ON ll.email_id=e.email_id
           LEFT JOIN rule_matches rm ON rm.email_id=e.email_id
           WHERE dr.review_status IN ('PRIORITY','VERIFIED')
           ORDER BY CASE COALESCE(dr.public_status,'UNCHECKED')
                      WHEN 'UNCHECKED' THEN 0
                      WHEN 'PARTIAL_NEW' THEN 1
                      WHEN 'UNPUBLIC' THEN 2
                      ELSE 3 END,
                    CASE COALESCE(sc.priority,'D')
                      WHEN 'S' THEN 5 WHEN 'A' THEN 4 WHEN 'B' THEN 3 WHEN 'C' THEN 2 ELSE 1 END DESC,
                    COALESCE(sc.final_score,0) DESC, e.processed_at DESC"""
    ).fetchall()

    counts: Dict[str, int] = {
        "ALL": len(base_rows),
        "UNCHECKED": 0,
        "UNPUBLIC": 0,
        "PARTIAL_NEW": 0,
        "PUBLIC_OLD": 0,
    }
    for r in base_rows:
        ps = str(r["public_status"] or "UNCHECKED")
        if ps in counts:
            counts[ps] += 1

    search = str(q or "").strip().lower()
    matcher = KnownNewsMatcher()
    filtered_rows = []
    for r in base_rows:
        ps = str(r["public_status"] or "UNCHECKED")
        if pub_filter != "ALL" and ps != pub_filter:
            continue
        if search:
            subj = str(r["subject"] or "").lower()
            summ = str(_summary_from_row(r) or "").lower()
            note = str(r["editor_note"] or "").lower()
            if search not in subj and search not in summ and search not in note:
                continue
        filtered_rows.append(r)

    total = len(filtered_rows)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    slice_rows = filtered_rows[(page - 1) * page_size: page * page_size]

    items: List[DisclosureReviewItem] = []
    for r in slice_rows:
        unified = safe_json_loads(r["unified_json"], {})
        if not isinstance(unified, dict):
            unified = {}
        llm_json = safe_json_loads(r["llm_json"], {})
        if not isinstance(llm_json, dict):
            llm_json = {}
        rule_json = safe_json_loads(r["result_json"], {})
        if not isinstance(rule_json, dict):
            rule_json = {}

        pol_cats, gov_cats = _categories_from_unified(unified)
        companies, projects, persons_match, safe_entities = _extract_safe_entities_for_disclosure(unified, rule_json)
        match_res = matcher.match(persons=persons_match, companies=companies, projects=projects)
        known_hits: List[Dict[str, str]] = []
        for ev in (match_res.get("matched_events") or [])[:5]:
            events_txt = "、".join(str(x) for x in (ev.get("events") or []))
            known_hits.append({
                "date": dashboard_safe_text(ev.get("date") or ""),
                "events": dashboard_safe_text(events_txt),
                "outcome": dashboard_safe_text(ev.get("outcome") or ""),
                "matched_keys": dashboard_safe_text("、".join(str(x) for x in (ev.get("matched_keys") or [])
                                                              if "[" not in dashboard_safe_text(x))),
            })

        old_signals: List[str] = []
        for x in (unified.get("old_news") or []):
            s = dashboard_safe_text(x)
            if s and s not in old_signals:
                old_signals.append(s)
        for x in (llm_json.get("known_old_information") or []):
            s = dashboard_safe_text(x)
            if s and s not in old_signals:
                old_signals.append(s)

        risk_flags = [str(x) for x in (unified.get("risk_flags") or [])]
        if "N05" in risk_flags:
            old_signals.append("命中反向结果规则（N05：不起诉/无罪/查无不法）")
        if "N08" in risk_flags:
            old_signals.append("命中旧闻转发规则（N08：无新增证据）")
        if "LLM_CAP_NEWS_REPOST" in risk_flags or str(llm_json.get("verdict") or "").upper() == "NEWS_REPOST":
            old_signals.append("AI 提示可能为公开新闻转载")
        if rule_json.get("ex_present"):
            old_signals.append("正文包含司法/调查反向结果词（EX）")
        if rule_json.get("no_new_evidence"):
            old_signals.append("规则判定未见新增证据")

        stage = str(llm_json.get("evidence_stage") or unified.get("evidence_stage") or "")
        if stage == "EX" and "证据阶段为 EX（反向结果）" not in old_signals:
            old_signals.append("证据阶段为 EX（反向结果）")

        new_signals: List[str] = []
        for x in (unified.get("new_information") or []) + (llm_json.get("new_information") or []):
            s = dashboard_safe_text(x)
            if s and s not in new_signals:
                new_signals.append(s)

        safe_subj = dashboard_safe_text(r["subject"] or "")
        status = str(r["review_status"] or "UNREVIEWED")
        ps = str(r["public_status"] or "UNCHECKED")
        query_str = _build_disclosure_search_query(safe_subj, safe_entities, pol_cats, gov_cats)

        items.append(DisclosureReviewItem(
            email_id=str(r["email_id"]),
            subject=safe_subj,
            priority=str(r["priority"] or "D"),
            final_score=float(r["final_score"] or 0.0),
            primary_track=str(r["primary_track"] or "NONE"),
            political_categories=pol_cats,
            governance_categories=gov_cats,
            summary=dashboard_safe_text(_summary_from_row(r)),
            review_status=status,
            review_status_label=REVIEW_STATUS_LABELS.get(status, status),
            editor_note=dashboard_safe_text(r["editor_note"] or ""),
            public_status=ps,
            public_status_label=PUBLIC_STATUS_LABELS.get(ps, ps),
            public_evidence_note=dashboard_safe_text(r["public_evidence_note"] or ""),
            public_checked_at=str(r["public_checked_at"] or ""),
            ai_disclosure_status=str(r["ai_disclosure_status"] or ""),
            ai_disclosure_status_label=PUBLIC_STATUS_LABELS.get(str(r["ai_disclosure_status"] or ""), ""),
            ai_disclosure_note=dashboard_safe_text(r["ai_disclosure_note"] or ""),
            ai_disclosure_model=str(r["ai_disclosure_model"] or ""),
            ai_disclosure_at=str(r["ai_disclosure_at"] or ""),
            processed_at=str(r["processed_at"] or ""),
            evidence_stage=stage,
            old_news_signals=old_signals[:8],
            new_info_signals=new_signals[:6],
            known_case_hits=known_hits,
            search_query=query_str,
            has_public_warning=bool(known_hits or old_signals),
        ))

    return items, total, counts


def list_export_candidates(conn: sqlite3.Connection,
                           scope: str = "RECOMMENDED") -> tuple[List[EmailListItem], Dict[str, int]]:
    """第 5 步：按公开性审查结果筛选可导出精选邮件。"""
    scope_norm = str(scope or "RECOMMENDED").strip().upper()
    if scope_norm not in ("RECOMMENDED", "UNPUBLIC", "ALL_APPROVED"):
        scope_norm = "RECOMMENDED"

    def _cnt(extra_where: str = "") -> int:
        row = conn.execute(
            f"""SELECT COUNT(*) FROM dashboard_reviews dr
                JOIN emails e ON e.email_id=dr.email_id
                WHERE dr.review_status IN ('PRIORITY','VERIFIED') {extra_where}"""
        ).fetchone()
        return int(row[0] or 0) if row else 0

    scope_counts = {
        "RECOMMENDED": _cnt("AND COALESCE(dr.public_status,'UNCHECKED') IN ('UNPUBLIC','PARTIAL_NEW')"),
        "UNPUBLIC": _cnt("AND COALESCE(dr.public_status,'UNCHECKED')='UNPUBLIC'"),
        "ALL_APPROVED": _cnt(""),
    }

    extra_sql = ""
    if scope_norm == "RECOMMENDED":
        extra_sql = "AND COALESCE(dr.public_status,'UNCHECKED') IN ('UNPUBLIC','PARTIAL_NEW')"
    elif scope_norm == "UNPUBLIC":
        extra_sql = "AND COALESCE(dr.public_status,'UNCHECKED')='UNPUBLIC'"

    rows = conn.execute(
        f"""SELECT e.email_id, e.subject, e.processed_at,
                   sc.priority, sc.final_score, sc.primary_track, sc.unified_json,
                   rq.summary_zh, rq.verification_targets,
                   dr.review_status, dr.editor_note, dr.reviewed_at, dr.updated_at, dr.created_at,
                   COALESCE(dr.public_status,'UNCHECKED') AS public_status,
                   COALESCE(dr.public_evidence_note,'') AS public_evidence_note,
                   COALESCE(dr.public_checked_at,'') AS public_checked_at,
                   ll.llm_json,
                   CASE WHEN rq.email_id IS NOT NULL THEN 1 ELSE 0 END AS in_review
            FROM dashboard_reviews dr
            JOIN emails e ON e.email_id=dr.email_id
            LEFT JOIN scores sc ON sc.email_id=e.email_id
            LEFT JOIN review_queue rq ON rq.email_id=e.email_id
            LEFT JOIN llm_results ll ON ll.email_id=e.email_id
            WHERE dr.review_status IN ('PRIORITY','VERIFIED') {extra_sql}
            ORDER BY {PRIORITY_CASE} DESC, COALESCE(sc.final_score,0) DESC, e.processed_at DESC"""
    ).fetchall()
    return [_row_to_list_item(r) for r in rows], scope_counts


def get_categories() -> List[str]:
    from .view_models import _load_category_labels
    return sorted(_load_category_labels().keys())


def list_feedback_samples(conn: sqlite3.Connection,
                          feedback_type: str = "ALL",
                          reason_tag: str = "",
                          limit: int = 200) -> List[FeedbackSampleItem]:
    if not _table_exists(conn, "feedback_samples"):
        return []
    where: List[str] = []
    params: List[Any] = []
    ft = str(feedback_type or "ALL").strip().upper()
    if ft and ft != "ALL":
        where.append("feedback_type=?")
        params.append(ft)
    rt = str(reason_tag or "").strip().upper()
    if rt and rt != "ALL":
        where.append("reason_tag=?")
        params.append(rt)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(max(1, min(int(limit or 200), 1000)))
    rows = conn.execute(
        f"""SELECT id, email_id, feedback_type, reason_tag, system_priority, system_score,
                   review_status, editor_note, subject_snapshot, summary_snapshot,
                   created_at, updated_at
            FROM feedback_samples
            {where_sql}
            ORDER BY updated_at DESC, id DESC
            LIMIT ?""",
        tuple(params),
    ).fetchall()
    out: List[FeedbackSampleItem] = []
    for r in rows:
        ftype = str(r["feedback_type"] or "")
        rtag = str(r["reason_tag"] or "")
        rstatus = str(r["review_status"] or "")
        out.append(FeedbackSampleItem(
            id=int(r["id"]),
            email_id=str(r["email_id"]),
            feedback_type=ftype,
            feedback_type_label=FEEDBACK_TYPE_LABELS.get(ftype, ftype),
            reason_tag=rtag,
            reason_tag_label=FEEDBACK_REASON_LABELS.get(rtag, rtag or "待标注原因"),
            system_priority=str(r["system_priority"] or ""),
            system_score=float(r["system_score"] or 0.0),
            review_status=rstatus,
            review_status_label=REVIEW_STATUS_LABELS.get(rstatus, rstatus),
            editor_note=dashboard_safe_text(str(r["editor_note"] or "")),
            subject_snapshot=dashboard_safe_text(str(r["subject_snapshot"] or "")),
            summary_snapshot=dashboard_safe_text(str(r["summary_snapshot"] or "")),
            created_at=str(r["created_at"] or ""),
            updated_at=str(r["updated_at"] or ""),
        ))
    return out


def get_feedback_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    stats: Dict[str, Any] = {
        "total": 0,
        "fp_count": 0,
        "fn_count": 0,
        "confirmed_count": 0,
        "untagged_count": 0,
        "reason_counts": [],
        "recommendations": [],
    }
    if not _table_exists(conn, "feedback_samples"):
        return stats
    rows = conn.execute(
        "SELECT feedback_type, reason_tag, COUNT(*) AS cnt "
        "FROM feedback_samples GROUP BY feedback_type, reason_tag"
    ).fetchall()
    by_reason: Dict[str, int] = {}
    for r in rows:
        cnt = int(r["cnt"] or 0)
        ftype = str(r["feedback_type"] or "")
        rtag = str(r["reason_tag"] or "")
        stats["total"] += cnt
        if ftype == "FALSE_POSITIVE":
            stats["fp_count"] += cnt
        elif ftype == "FALSE_NEGATIVE":
            stats["fn_count"] += cnt
        else:
            stats["confirmed_count"] += cnt
        if not rtag:
            stats["untagged_count"] += cnt
        else:
            by_reason[rtag] = by_reason.get(rtag, 0) + cnt
    sorted_reasons = sorted(by_reason.items(), key=lambda kv: (-kv[1], kv[0]))
    stats["reason_counts"] = [
        {
            "tag": k,
            "label": FEEDBACK_REASON_LABELS.get(k, k),
            "count": v,
            "hint": FEEDBACK_RULE_HINTS.get(k, ""),
        }
        for k, v in sorted_reasons
    ]
    stats["recommendations"] = stats["reason_counts"][:3]
    return stats


def update_feedback_sample(conn: sqlite3.Connection, email_id: str,
                           reason_tag: str, editor_note: str) -> bool:
    if not _table_exists(conn, "feedback_samples"):
        return False
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    safe_note = dashboard_safe_text(str(editor_note or ""))[:2000]
    cur = conn.execute(
        """UPDATE feedback_samples
           SET reason_tag=?, editor_note=?, updated_at=?
           WHERE email_id=?""",
        (str(reason_tag or "").strip().upper(), safe_note, now, email_id),
    )
    return cur.rowcount > 0


def delete_feedback_sample(conn: sqlite3.Connection, email_id: str) -> bool:
    if not _table_exists(conn, "feedback_samples"):
        return False
    cur = conn.execute("DELETE FROM feedback_samples WHERE email_id=?", (email_id,))
    return cur.rowcount > 0

