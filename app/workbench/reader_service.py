"""V5.0 Sensitive Reader：只读原始邮件正文、来源 reveal、附件原文件预览/下载与提取文本。

Reader 与 Safe Dashboard 严格分离：Reader 允许展示 raw body 与原始附件，普通 ViewModel 不允许。
安全约束：
- 绝不向模板或 JSON 返回本机绝对路径（cached_path / source_path）；
- 仅对严格白名单（jpg/png/gif/webp/bmp/pdf/txt/csv/md/json）允许 inline 预览；
- 禁止 inline 渲染 SVG/HTML/脚本，其余格式强制 attachment 下载并带 nosniff。
"""
from __future__ import annotations

import email
import hashlib
import json
import sqlite3
from email import policy as email_policy
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .review_export import _resolve_source_eml

SAFE_INLINE_TYPES: Dict[str, Tuple[str, str]] = {
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".png": ("image", "image/png"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
    ".bmp": ("image", "image/bmp"),
    ".pdf": ("pdf", "application/pdf"),
    ".txt": ("text", "text/plain; charset=utf-8"),
    ".csv": ("text", "text/plain; charset=utf-8"),
    ".md": ("text", "text/plain; charset=utf-8"),
    ".log": ("text", "text/plain; charset=utf-8"),
    ".json": ("text", "text/plain; charset=utf-8"),
}


def classify_attachment_preview(filename: str, file_type: str = "") -> Tuple[str, str]:
    """返回 (preview_kind, media_type)，preview_kind in {'image','pdf','text','file'}。"""
    ext = Path(str(filename or "")).suffix.lower()
    if not ext and file_type:
        ft = str(file_type or "").strip().lower().lstrip(".")
        if ft:
            ext = f".{ft}"
    return SAFE_INLINE_TYPES.get(ext, ("file", "application/octet-stream"))


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _resolve_cached_file(row_dict: Dict[str, Any]) -> Optional[Path]:
    candidates = []
    direct = str(row_dict.get("cached_path") or "").strip()
    if direct:
        candidates.append(direct)
    raw_meta = row_dict.get("metadata")
    if raw_meta:
        try:
            meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
            if isinstance(meta, dict):
                mp = str(meta.get("cached_path") or "").strip()
                if mp:
                    candidates.append(mp)
        except Exception:
            pass
    for c in candidates:
        try:
            p = Path(c)
            if p.exists() and p.is_file():
                return p
        except OSError:
            continue
    return None


def _extract_attachment_from_eml(
    eml_path: Path,
    *,
    filename: str = "",
    source_sha256: str = "",
) -> Optional[bytes]:
    try:
        raw = eml_path.read_bytes()
        msg = email.message_from_bytes(raw, policy=email_policy.default)
    except Exception:
        return None
    target_sha = str(source_sha256 or "").strip().lower()
    target_name = Path(str(filename or "")).name.lower()
    fallback_bytes: Optional[bytes] = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = str(part.get_content_disposition() or "").lower()
        part_name = str(part.get_filename() or "").strip()
        if disp != "attachment" and not part_name:
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        if target_sha and hashlib.sha256(payload).hexdigest().lower() == target_sha:
            return payload
        if target_name and Path(part_name).name.lower() == target_name and fallback_bytes is None:
            fallback_bytes = payload
    return fallback_bytes


def get_reader_view(
    conn: sqlite3.Connection,
    email_id: str,
    *,
    staging_root: Optional[Path] = None,
    db_path: Optional[Path | str] = None,
) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """SELECT e.email_id, e.subject, e.body_text, e.processed_at, e.source_path,
                  s.priority, s.final_score, s.primary_track
           FROM emails e
           LEFT JOIN scores s ON s.email_id=e.email_id
           WHERE e.email_id=?""",
        (email_id,),
    ).fetchone()
    if row is None:
        return None

    att_cols = _table_columns(conn, "attachments")
    extra_cols = []
    for col in ("cached_path", "source_sha256", "metadata"):
        extra_cols.append(col if col in att_cols else f"'' AS {col}")

    raw_atts = conn.execute(
        f"""SELECT id, filename, file_type, extraction_status, warnings,
                   LENGTH(COALESCE(text,'')) AS text_len,
                   {', '.join(extra_cols)}
            FROM attachments WHERE email_id=? ORDER BY id""",
        (email_id,),
    ).fetchall()

    eml_fallback: Optional[Path] = None
    if staging_root is not None and db_path is not None:
        eml_fallback = _resolve_source_eml(
            {"email_id": email_id, "source_path": row["source_path"]},
            Path(staging_root),
            db_path,
        )

    attachments = []
    for a in raw_atts:
        ad = dict(a)
        cached = _resolve_cached_file(ad)
        has_raw = cached is not None or eml_fallback is not None
        file_size = 0
        if cached is not None:
            try:
                file_size = cached.stat().st_size
            except OSError:
                file_size = 0
        preview_kind, _ = classify_attachment_preview(ad.get("filename") or "", ad.get("file_type") or "")
        # 绝不把 cached_path / metadata 传给模板
        attachments.append({
            "id": ad["id"],
            "filename": ad.get("filename") or "",
            "file_type": ad.get("file_type") or "",
            "extraction_status": ad.get("extraction_status") or "",
            "warnings": ad.get("warnings") or "[]",
            "text_len": int(ad.get("text_len") or 0),
            "has_raw": has_raw,
            "preview_kind": preview_kind,
            "file_size": file_size,
        })

    return {
        "email_id": row["email_id"],
        "subject": row["subject"] or "",
        "body_text": row["body_text"] or "",
        "processed_at": row["processed_at"] or "",
        "priority": row["priority"] or "D",
        "final_score": float(row["final_score"] or 0.0),
        "primary_track": row["primary_track"] or "NONE",
        "attachments": attachments,
    }


def get_source(conn: sqlite3.Connection, email_id: str) -> Optional[Dict[str, str]]:
    row = conn.execute("SELECT sender FROM emails WHERE email_id=?", (email_id,)).fetchone()
    if row is None:
        return None
    return {"sender": str(row["sender"] or "")}


def get_attachment_text(conn: sqlite3.Connection, email_id: str,
                        attachment_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """SELECT id, filename, file_type, extraction_status, text, metadata, warnings
           FROM attachments WHERE id=? AND email_id=?""",
        (int(attachment_id), email_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "filename": row["filename"] or "",
        "file_type": row["file_type"] or "",
        "extraction_status": row["extraction_status"] or "",
        "text": row["text"] or "",
        "warnings": row["warnings"] or "[]",
    }


def get_attachment_raw(
    conn: sqlite3.Connection,
    email_id: str,
    attachment_id: int,
    *,
    staging_root: Optional[Path] = None,
    db_path: Optional[Path | str] = None,
) -> Optional[Dict[str, Any]]:
    """获取附件原始字节或缓存文件路径（支持 cached_path 优先 + 原 .eml 回退提取）。"""
    att_cols = _table_columns(conn, "attachments")
    extra_cols = []
    for col in ("cached_path", "source_sha256", "metadata"):
        extra_cols.append(col if col in att_cols else f"'' AS {col}")

    row = conn.execute(
        f"""SELECT id, filename, file_type, {', '.join(extra_cols)}
            FROM attachments WHERE id=? AND email_id=?""",
        (int(attachment_id), email_id),
    ).fetchone()
    if row is None:
        return None

    ad = dict(row)
    filename = Path(str(ad.get("filename") or f"attachment_{attachment_id}")).name
    preview_kind, media_type = classify_attachment_preview(filename, ad.get("file_type") or "")

    cached = _resolve_cached_file(ad)
    if cached is not None:
        return {
            "id": ad["id"],
            "filename": filename,
            "preview_kind": preview_kind,
            "media_type": media_type,
            "file_path": cached,
            "content": None,
        }

    if staging_root is not None and db_path is not None:
        email_row = conn.execute("SELECT source_path FROM emails WHERE email_id=?", (email_id,)).fetchone()
        source_path = str(email_row["source_path"] or "") if email_row else ""
        eml_path = _resolve_source_eml(
            {"email_id": email_id, "source_path": source_path},
            Path(staging_root),
            db_path,
        )
        if eml_path is not None:
            data = _extract_attachment_from_eml(
                eml_path,
                filename=filename,
                source_sha256=str(ad.get("source_sha256") or ""),
            )
            if data is not None:
                return {
                    "id": ad["id"],
                    "filename": filename,
                    "preview_kind": preview_kind,
                    "media_type": media_type,
                    "file_path": None,
                    "content": data,
                }
    return None
