"""Layer 2: 事件聚类、近重复折叠与群体投诉自动升格引擎。

核心能力：
1. 近重复折叠：基于 3-gram Shingle + Jaccard 相似度，把改字群发/重复投递自动折叠进同一事件档案；
2. 事件自动归并：结合实体重合（公司/标案/机构/人物）、题材分类与主题词相似度，把多封关联邮件合并为单一 Case；
3. 群体投诉自动升格：同一事件汇聚 ≥3 位独立发件人（按发件人 SHA256 判重，不泄露原始地址）且非垃圾噪音（>=25分）时，
   即使单封被压在 C/D 级，也会把该事件自动升格为 B/A 级系统性事件，防止漏掉群体民生/治理大案。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from ..dashboard.privacy import dashboard_safe_text
from ..dashboard.view_models import PRIORITY_RANK, TRACK_LABELS
from ..rules.negative_engine import PARTY_TERMS

_CLEAN_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_TOPIC_WORD_RE = re.compile(r"[\u4e00-\u9fff]{2,6}|[A-Za-z0-9_-]{3,16}")
_GENERIC_STOP = {
    "爆料", "检举", "陈情", "投诉", "反映", "求助", "请协助", "编辑", "您好", "你好",
    *PARTY_TERMS, "政府", "台湾", "新闻", "媒体", "附件", "照片", "资料", "说明", "问题",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw or "")
    except Exception:
        return default


def _norm_text(text: str) -> str:
    return _CLEAN_RE.sub("", str(text or "").lower())


def shingle_set(text: str, n: int = 3) -> Set[str]:
    s = _norm_text(text)
    if not s:
        return set()
    if len(s) <= n:
        return {s}
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / float(len(a | b))


def _sender_hash(sender: str) -> str:
    clean = str(sender or "").strip().lower()
    if not clean:
        return ""
    return hashlib.sha256(clean.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _score_to_priority(score: float) -> str:
    if score >= 85.0:
        return "S"
    if score >= 75.0:
        return "A"
    if score >= 60.0:
        return "B"
    if score >= 45.0:
        return "C"
    return "D"


def _extract_entities(conn: sqlite3.Connection, email_id: str, unified: Dict[str, Any]) -> Set[str]:
    ents: Set[str] = set()
    try:
        rows = conn.execute(
            "SELECT entity_type, text FROM entities WHERE email_id=?", (email_id,)
        ).fetchall()
        for r in rows:
            val = str(r["text"] or "").strip()
            if len(val) >= 2 and val not in _GENERIC_STOP:
                ents.add(val)
    except sqlite3.Error:
        pass
    for key in ("companies", "projects", "agencies", "persons", "organizations"):
        vals = unified.get(key)
        if isinstance(vals, list):
            for v in vals:
                s = str(v or "").strip()
                if len(s) >= 2 and s not in _GENERIC_STOP:
                    ents.add(s)
    return ents


@dataclass
class _EmailNode:
    email_id: str
    subject: str
    safe_subject: str
    summary: str
    sender_sig: str
    priority: str
    final_score: float
    primary_track: str
    categories: Set[str]
    entities: Set[str]
    subj_shingles: Set[str]
    body_shingles: Set[str]
    processed_at: str


@dataclass
class EventCaseMember:
    email_id: str
    subject: str
    priority: str
    final_score: float
    is_near_duplicate: bool
    similarity: float
    processed_at: str
    review_status: str = "UNREVIEWED"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class EventCaseView:
    case_id: str
    title: str
    primary_track: str
    primary_track_label: str
    categories: List[str] = field(default_factory=list)
    entities: List[str] = field(default_factory=list)
    email_count: int = 1
    distinct_sender_count: int = 1
    near_duplicate_count: int = 0
    max_score: float = 0.0
    case_score: float = 0.0
    case_priority: str = "B"
    escalated: bool = False
    escalation_reason: str = ""
    status: str = "OPEN"
    updated_at: str = ""
    members: List[EventCaseMember] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _match_node_to_cluster(node: _EmailNode, cluster: Dict[str, Any]) -> Tuple[bool, bool, float]:
    """返回 (should_merge, is_near_duplicate, similarity)。"""
    # 1. 近重复检测（标题 + 正文摘要 shingle）
    best_sim = 0.0
    for rep in cluster["nodes"][:8]:
        sim_body = jaccard(node.body_shingles, rep.body_shingles)
        sim_subj = jaccard(node.subj_shingles, rep.subj_shingles)
        sim = max(sim_body, sim_subj * 0.9 + sim_body * 0.1)
        if sim > best_sim:
            best_sim = sim
    if best_sim >= 0.72:
        return True, True, round(best_sim, 3)

    # 2. 实体重合 + 同类题材或主题相似
    shared_ents = node.entities & cluster["entities"]
    shared_cats = node.categories & cluster["categories"]
    if shared_ents and (shared_cats or best_sim >= 0.18):
        return True, False, round(best_sim, 3)

    # 3. 群体民生/治理投诉归并：同分类 + 标题/摘要主题高度相近（无需同一公司名）
    if shared_cats and best_sim >= 0.30:
        return True, False, round(best_sim, 3)

    # 4. 无分类时的高度相似主题（例如未命中规则但同一批投诉）
    if best_sim >= 0.42:
        return True, False, round(best_sim, 3)

    return False, False, round(best_sim, 3)


def rebuild_event_cases(conn: sqlite3.Connection) -> Dict[str, int]:
    """根据当前库中已评分邮件重建事件聚类档案（支持近重复折叠与群体投诉自动升格）。"""
    rows = conn.execute(
        """SELECT e.email_id, e.subject, e.sender, e.body_text, e.processed_at,
                  COALESCE(sc.priority,'D') AS priority,
                  COALESCE(sc.final_score,0) AS final_score,
                  COALESCE(sc.primary_track,'NONE') AS primary_track,
                  sc.unified_json,
                  rq.summary_zh
           FROM emails e
           JOIN scores sc ON sc.email_id=e.email_id
           LEFT JOIN review_queue rq ON rq.email_id=e.email_id
           ORDER BY COALESCE(sc.final_score,0) DESC, e.processed_at DESC
           LIMIT 3000"""
    ).fetchall()

    nodes: List[_EmailNode] = []
    for r in rows:
        unified = _safe_json(r["unified_json"], {})
        if not isinstance(unified, dict):
            unified = {}
        cats = {
            str(x).strip().upper()
            for x in (unified.get("political_categories") or []) + (unified.get("governance_categories") or [])
            if str(x).strip()
        }
        subj = str(r["subject"] or "")
        summary = str(r["summary_zh"] or unified.get("summary") or "")
        body_excerpt = str(r["body_text"] or "")[:600]
        ents = _extract_entities(conn, str(r["email_id"]), unified)
        nodes.append(_EmailNode(
            email_id=str(r["email_id"]),
            subject=subj,
            safe_subject=dashboard_safe_text(subj)[:160],
            summary=dashboard_safe_text(summary)[:300],
            sender_sig=_sender_hash(str(r["sender"] or "")) or f"anon-{r['email_id'][:8]}",
            priority=str(r["priority"] or "D").upper(),
            final_score=float(r["final_score"] or 0.0),
            primary_track=str(r["primary_track"] or "NONE").upper(),
            categories=cats,
            entities=ents,
            subj_shingles=shingle_set(subj, n=3),
            body_shingles=shingle_set(subj + " " + (summary or body_excerpt), n=3),
            processed_at=str(r["processed_at"] or ""),
        ))

    clusters: List[Dict[str, Any]] = []
    for node in nodes:
        matched_cluster = None
        matched_dup = False
        matched_sim = 0.0
        for cl in clusters:
            ok, is_dup, sim = _match_node_to_cluster(node, cl)
            if ok and sim >= matched_sim:
                matched_cluster = cl
                matched_dup = is_dup
                matched_sim = sim
                if is_dup:
                    break
        if matched_cluster is None:
            clusters.append({
                "nodes": [node],
                "meta": [(node, False, 1.0)],
                "entities": set(node.entities),
                "categories": set(node.categories),
            })
        else:
            matched_cluster["nodes"].append(node)
            matched_cluster["meta"].append((node, matched_dup, matched_sim))
            matched_cluster["entities"].update(node.entities)
            matched_cluster["categories"].update(node.categories)

    now = _now_iso()
    conn.execute("DELETE FROM case_emails")
    conn.execute("DELETE FROM event_cases")

    total_cases = 0
    escalated_cases = 0
    near_dups = 0

    for cl in clusters:
        cl_nodes: List[_EmailNode] = cl["nodes"]
        lead = max(cl_nodes, key=lambda n: (n.final_score, PRIORITY_RANK.get(n.priority, 0)))
        distinct_senders = {n.sender_sig for n in cl_nodes if n.sender_sig}
        sender_cnt = max(1, len(distinct_senders))
        non_dup_cnt = sum(1 for _, is_d, _ in cl["meta"] if not is_d)
        max_score = float(lead.final_score)
        case_score = max_score
        case_priority = lead.priority
        escalated = 0
        escalation_reason = ""

        # 群体投诉自动升格：≥3 位独立爆料人反映同类非噪音问题（>=25分），即使单封低分也自动升格为系统性事件
        if sender_cnt >= 3 and max_score >= 25.0 and case_priority in ("C", "D"):
            if sender_cnt >= 5:
                case_score = max(max_score + 22.0, 76.0)
            else:
                case_score = max(max_score + 18.0, 66.0)
            case_score = min(92.0, round(case_score, 1))
            case_priority = _score_to_priority(case_score)
            escalated = 1
            escalated_cases += 1
            escalation_reason = (
                f"汇聚 {sender_cnt} 位独立爆料人反映同类问题（{len(cl_nodes)} 封邮件），"
                f"由单封 {lead.priority} 级（{max_score:.0f}分）自动升格为系统性 {case_priority} 级（{case_score:.0f}分）"
            )
        elif sender_cnt >= 3 and non_dup_cnt >= 2 and max_score >= 60.0 and max_score < 85.0:
            # 原本 B/A 级若有多源印证，温和加分体现多方实锤
            boost = min(8.0, float(sender_cnt) * 2.0)
            case_score = min(95.0, round(max_score + boost, 1))
            new_prio = _score_to_priority(case_score)
            if PRIORITY_RANK.get(new_prio, 0) > PRIORITY_RANK.get(lead.priority, 0):
                escalated = 1
                escalated_cases += 1
                escalation_reason = f"获 {sender_cnt} 位独立来源交叉印证，由 {lead.priority} 级升格为 {new_prio} 级"
                case_priority = new_prio

        # 稳定可追踪的 case_id
        seed = "|".join(sorted(n.email_id for n in cl_nodes))
        cid = f"CASE-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:10].upper()}"
        safe_ents = sorted({dashboard_safe_text(e) for e in cl["entities"] if "[" not in dashboard_safe_text(e)})[:8]
        cats = sorted(cl["categories"])[:8]

        conn.execute(
            """INSERT INTO event_cases
               (case_id, title, cluster_key, primary_track, categories_json, entities_json,
                email_count, distinct_sender_count, max_score, case_score, case_priority,
                escalated, escalation_reason, status, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                lead.safe_subject or "(无标题事件)",
                ",".join(cats[:3] + safe_ents[:2]),
                lead.primary_track,
                json.dumps(cats, ensure_ascii=False),
                json.dumps(safe_ents, ensure_ascii=False),
                len(cl_nodes),
                sender_cnt,
                max_score,
                case_score,
                case_priority,
                escalated,
                escalation_reason,
                "OPEN",
                now,
                now,
            ),
        )
        for node, is_dup, sim in cl["meta"]:
            if is_dup:
                near_dups += 1
            conn.execute(
                """INSERT INTO case_emails (email_id, case_id, is_near_duplicate, similarity, linked_at)
                   VALUES (?,?,?,?,?)""",
                (node.email_id, cid, 1 if is_dup else 0, float(sim), now),
            )
        total_cases += 1

    conn.commit()
    return {
        "total_emails": len(nodes),
        "total_cases": total_cases,
        "escalated_cases": escalated_cases,
        "near_duplicates": near_dups,
    }


def list_event_cases(conn: sqlite3.Connection, view: str = "ALL", limit: int = 80) -> Tuple[List[EventCaseView], Dict[str, int]]:
    try:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_cases'"
        ).fetchone() is not None
    except sqlite3.Error:
        has_tbl = False
    if not has_tbl:
        return [], {"ALL": 0, "ESCALATED": 0, "MULTI": 0, "HIGH": 0}

    def _cnt(where: str) -> int:
        row = conn.execute(f"SELECT COUNT(*) FROM event_cases {where}").fetchone()
        return int(row[0] or 0) if row else 0

    counts = {
        "ALL": _cnt(""),
        "ESCALATED": _cnt("WHERE escalated=1"),
        "MULTI": _cnt("WHERE email_count >= 2"),
        "HIGH": _cnt("WHERE case_priority IN ('S','A','B')"),
    }

    v = str(view or "ALL").strip().upper()
    where_sql = ""
    if v == "ESCALATED":
        where_sql = "WHERE escalated=1"
    elif v == "MULTI":
        where_sql = "WHERE email_count >= 2"
    elif v == "HIGH":
        where_sql = "WHERE case_priority IN ('S','A','B')"

    rows = conn.execute(
        f"""SELECT * FROM event_cases
            {where_sql}
            ORDER BY escalated DESC,
                     CASE case_priority WHEN 'S' THEN 5 WHEN 'A' THEN 4 WHEN 'B' THEN 3 WHEN 'C' THEN 2 ELSE 1 END DESC,
                     case_score DESC, email_count DESC
            LIMIT ?""",
        (max(1, min(int(limit or 80), 200)),),
    ).fetchall()

    out: List[EventCaseView] = []
    for r in rows:
        cid = str(r["case_id"])
        mrows = conn.execute(
            """SELECT ce.email_id, ce.is_near_duplicate, ce.similarity,
                      e.subject, e.processed_at,
                      COALESCE(sc.priority,'D') AS priority,
                      COALESCE(sc.final_score,0) AS final_score,
                      COALESCE(dr.review_status,'UNREVIEWED') AS review_status
               FROM case_emails ce
               JOIN emails e ON e.email_id=ce.email_id
               LEFT JOIN scores sc ON sc.email_id=e.email_id
               LEFT JOIN dashboard_reviews dr ON dr.email_id=e.email_id
               WHERE ce.case_id=?
               ORDER BY ce.is_near_duplicate ASC, COALESCE(sc.final_score,0) DESC, e.processed_at DESC""",
            (cid,),
        ).fetchall()
        members = [
            EventCaseMember(
                email_id=str(m["email_id"]),
                subject=dashboard_safe_text(str(m["subject"] or "")),
                priority=str(m["priority"] or "D"),
                final_score=float(m["final_score"] or 0.0),
                is_near_duplicate=bool(m["is_near_duplicate"]),
                similarity=float(m["similarity"] or 0.0),
                processed_at=str(m["processed_at"] or ""),
                review_status=str(m["review_status"] or "UNREVIEWED"),
            )
            for m in mrows
        ]
        dup_cnt = sum(1 for m in members if m.is_near_duplicate)
        track = str(r["primary_track"] or "NONE").upper()
        out.append(EventCaseView(
            case_id=cid,
            title=dashboard_safe_text(str(r["title"] or "")),
            primary_track=track,
            primary_track_label=TRACK_LABELS.get(track, track),
            categories=list(_safe_json(r["categories_json"], [])),
            entities=list(_safe_json(r["entities_json"], [])),
            email_count=int(r["email_count"] or len(members)),
            distinct_sender_count=int(r["distinct_sender_count"] or 1),
            near_duplicate_count=dup_cnt,
            max_score=float(r["max_score"] or 0.0),
            case_score=float(r["case_score"] or 0.0),
            case_priority=str(r["case_priority"] or "B"),
            escalated=bool(r["escalated"]),
            escalation_reason=str(r["escalation_reason"] or ""),
            status=str(r["status"] or "OPEN"),
            updated_at=str(r["updated_at"] or ""),
            members=members,
        ))
    return out, counts
