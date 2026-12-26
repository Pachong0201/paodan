"""Layer 4: 自进化误判反馈闭环 —— 动态 Few-shot 注入 + 历史样本一键回测沙盒。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List

from ..config import NEWS_SIGNAL_DIR
from ..dashboard.privacy import dashboard_safe_text
from ..dashboard.view_models import FEEDBACK_REASON_LABELS
from ..models import EmailDocument
from ..pipeline.screening_pipeline import ScreeningPipeline
from ..rules.config_loader import RuleConfig
from ..security.body_redactor import redact_body
from ..security.models import PrivacyViolation


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _fewshot_text(value: Any) -> str:
    """校准范例会拼进系统提示词随请求外发，须与正文同等脱敏；复检不过则整段舍弃。"""
    try:
        return dashboard_safe_text(redact_body(str(value or "")))[:90]
    except PrivacyViolation:
        return ""


def build_feedback_fewshot_block(conn: sqlite3.Connection,
                                 max_fp: int = 4,
                                 max_fn: int = 4) -> str:
    """从 feedback_samples 抽取近期典型误报/漏报脱敏案例，生成可注入 LLM Prompt 的 Few-shot 校准块。"""
    if not _table_exists(conn, "feedback_samples"):
        return ""
    fp_rows = conn.execute(
        """SELECT subject_snapshot, summary_snapshot, reason_tag, editor_note, system_priority
           FROM feedback_samples
           WHERE feedback_type='FALSE_POSITIVE'
           ORDER BY (reason_tag != '') DESC, updated_at DESC
           LIMIT ?""",
        (max(0, int(max_fp)),),
    ).fetchall()
    fn_rows = conn.execute(
        """SELECT subject_snapshot, summary_snapshot, reason_tag, editor_note, system_priority
           FROM feedback_samples
           WHERE feedback_type='FALSE_NEGATIVE'
           ORDER BY (reason_tag != '') DESC, updated_at DESC
           LIMIT ?""",
        (max(0, int(max_fn)),),
    ).fetchall()
    if not fp_rows and not fn_rows:
        return ""

    lines = [
        "\n\n## 本报社近期人工校准范例（请严格参考以下真实误判与漏报案例调整你的 verdict 与评分）",
    ]
    if fp_rows:
        lines.append("### 典型误报（以下案例编辑确认价值低/应压低，避免给出 ACTIONABLE 或高分）：")
        for r in fp_rows:
            subj = _fewshot_text(r["subject_snapshot"])
            rlabel = FEEDBACK_REASON_LABELS.get(str(r["reason_tag"] or ""), "")
            note = _fewshot_text(r["editor_note"])
            detail = "；".join(x for x in (rlabel, note) if x)
            lines.append(f"- 标题：「{subj}」 → 人工判定为误报（原因：{detail or '非公共利益或无实锤'}）")
    if fn_rows:
        lines.append("### 典型漏报（以下案例系统曾压低，但编辑捞回为高价值，请重点警惕勿误杀）：")
        for r in fn_rows:
            subj = _fewshot_text(r["subject_snapshot"])
            rlabel = FEEDBACK_REASON_LABELS.get(str(r["reason_tag"] or ""), "")
            note = _fewshot_text(r["editor_note"])
            detail = "；".join(x for x in (rlabel, note) if x)
            lines.append(f"- 标题：「{subj}」 → 人工捞回为高价值线索（说明：{detail or '含重要公共监督价值'}）")
    return "\n".join(lines)


def run_feedback_backtest(conn: sqlite3.Connection, limit: int = 100) -> Dict[str, Any]:
    """用当前完整生产规则链路（双轨规则+噪音闸门+快车道，不写库不调外网）对 feedback_samples 离线回测。"""
    if not _table_exists(conn, "feedback_samples"):
        return {"total": 0, "fp_total": 0, "fp_fixed": 0, "fn_total": 0, "fn_recovered": 0, "items": []}

    rows = conn.execute(
        """SELECT fs.email_id, fs.feedback_type, fs.reason_tag,
                  fs.system_priority, fs.system_score, fs.subject_snapshot,
                  e.subject, e.body_text
           FROM feedback_samples fs
           LEFT JOIN emails e ON e.email_id=fs.email_id
           ORDER BY fs.updated_at DESC
           LIMIT ?""",
        (max(1, min(int(limit or 100), 300)),),
    ).fetchall()

    if not rows:
        return {"total": 0, "fp_total": 0, "fp_fixed": 0, "fn_total": 0, "fn_recovered": 0, "items": []}

    rule_cfg = RuleConfig(NEWS_SIGNAL_DIR).load_all()
    pipeline = ScreeningPipeline(
        config=rule_cfg,
        db=None,
        ocr_enabled=False,
        allow_llm=False,
        release_advisor=None,
        named_advisor=None,
    )

    fp_total = 0
    fp_fixed = 0
    fn_total = 0
    fn_recovered = 0
    items: List[Dict[str, Any]] = []

    for r in rows:
        subj = str(r["subject"] or r["subject_snapshot"] or "")
        body = str(r["body_text"] or "")
        doc = EmailDocument(
            email_id=str(r["email_id"]),
            subject=subj,
            sender="backtest@example.local",
            body_text=body,
        )
        rec = pipeline._process_document(doc)

        new_score = float(rec.score.final_score if rec.score else 0.0)
        new_prio = str(rec.score.priority if rec.score else "D")
        ftype = str(r["feedback_type"] or "")
        old_prio = str(r["system_priority"] or "D")
        old_score = float(r["system_score"] or 0.0)

        improved = False
        if ftype == "FALSE_POSITIVE":
            fp_total += 1
            if new_prio in ("C", "D"):
                fp_fixed += 1
                improved = True
        elif ftype == "FALSE_NEGATIVE":
            fn_total += 1
            if new_prio in ("S", "A", "B"):
                fn_recovered += 1
                improved = True

        items.append({
            "email_id": str(r["email_id"]),
            "feedback_type": ftype,
            "reason_label": FEEDBACK_REASON_LABELS.get(str(r["reason_tag"] or ""), "未标注"),
            "subject": dashboard_safe_text(subj)[:100],
            "old_priority": old_prio,
            "old_score": round(old_score, 1),
            "new_priority": new_prio,
            "new_score": round(new_score, 1),
            "delta": round(new_score - old_score, 1),
            "improved": improved,
        })

    return {
        "total": len(items),
        "fp_total": fp_total,
        "fp_fixed": fp_fixed,
        "fp_fix_rate": round(fp_fixed / fp_total * 100.0, 1) if fp_total else 0.0,
        "fn_total": fn_total,
        "fn_recovered": fn_recovered,
        "fn_recovery_rate": round(fn_recovered / fn_total * 100.0, 1) if fn_total else 0.0,
        "items": items,
    }
