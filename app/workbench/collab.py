"""Layer 4: 编辑部轻量多人协作（署名身份、认领防重审锁、审稿流转审计与内网团队模式）。"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List
from urllib.parse import unquote

_SAFE_NAME_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9_\-· ]+")


def is_team_mode() -> bool:
    """是否处于编辑部内网多人协作模式（通过环境变量 PAODAN_TEAM_MODE=1 或监听非回环地址开启）。"""
    flag = os.getenv("PAODAN_TEAM_MODE", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    host = os.getenv("PAODAN_HOST", "").strip().lower()
    return host not in ("", "127.0.0.1", "localhost", "::1")


def normalize_editor_name(raw: str) -> str:
    clean = _SAFE_NAME_RE.sub("", unquote(str(raw or ""))).strip()
    return clean[:30]


def get_request_editor(request) -> str:
    raw = request.cookies.get("paodan_editor", "") if hasattr(request, "cookies") else ""
    return normalize_editor_name(raw)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_review_audit(conn: sqlite3.Connection, email_id: str,
                     editor_name: str, action: str, detail: str = "") -> None:
    try:
        conn.execute(
            """INSERT INTO review_audit_logs (email_id, editor_name, action, detail, created_at)
               VALUES (?,?,?,?,?)""",
            (email_id, normalize_editor_name(editor_name) or "未署名编辑",
             str(action or "").upper()[:32], str(detail or "")[:300], _now_iso()),
        )
    except sqlite3.Error:
        pass


def claim_email(conn: sqlite3.Connection, email_id: str,
                editor_name: str, *, force: bool = False) -> Dict[str, Any]:
    editor = normalize_editor_name(editor_name)
    if not editor:
        raise ValueError("请先在右上角填写你的编辑署名后再认领审阅。")
    row = conn.execute(
        "SELECT claimed_by, claimed_at FROM dashboard_reviews WHERE email_id=?", (email_id,)
    ).fetchone()
    existing = str(row["claimed_by"] or "").strip() if row else ""
    if existing and existing != editor and not force:
        return {
            "ok": False,
            "conflict": True,
            "claimed_by": existing,
            "claimed_at": str(row["claimed_at"] or ""),
            "message": f"该邮件正由「{existing}」认领审阅中，如需接手请确认强制接管。",
        }
    now = _now_iso()
    conn.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at,
            claimed_by, claimed_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(email_id) DO UPDATE SET
             claimed_by=excluded.claimed_by,
             claimed_at=excluded.claimed_at,
             updated_at=excluded.updated_at""",
        (email_id, "UNREVIEWED", "", now, now, now, editor, now),
    )
    detail = f"接管原认领人「{existing}」" if (existing and existing != editor) else "认领审阅"
    log_review_audit(conn, email_id, editor, "CLAIM", detail)
    return {"ok": True, "conflict": False, "claimed_by": editor, "claimed_at": now}


def release_email_claim(conn: sqlite3.Connection, email_id: str, editor_name: str = "") -> Dict[str, Any]:
    now = _now_iso()
    conn.execute(
        """UPDATE dashboard_reviews
           SET claimed_by='', claimed_at=NULL, updated_at=?
           WHERE email_id=?""",
        (now, email_id),
    )
    log_review_audit(conn, email_id, editor_name, "RELEASE", "释放审阅认领")
    return {"ok": True, "claimed_by": "", "claimed_at": ""}


def list_email_audit_logs(conn: sqlite3.Connection, email_id: str, limit: int = 20) -> List[Dict[str, str]]:
    try:
        rows = conn.execute(
            """SELECT editor_name, action, detail, created_at
               FROM review_audit_logs
               WHERE email_id=?
               ORDER BY id DESC LIMIT ?""",
            (email_id, max(1, min(int(limit or 20), 50))),
        ).fetchall()
    except sqlite3.Error:
        return []
    action_labels = {
        "CLAIM": "认领审阅",
        "RELEASE": "释放认领",
        "REVIEW": "人工复核",
        "DISCLOSURE": "公开性标记",
        "FEEDBACK": "误判归因",
    }
    return [
        {
            "editor_name": str(r["editor_name"] or "未署名编辑"),
            "action": str(r["action"] or ""),
            "action_label": action_labels.get(str(r["action"] or ""), str(r["action"] or "")),
            "detail": str(r["detail"] or ""),
            "created_at": str(r["created_at"] or ""),
        }
        for r in rows
    ]
