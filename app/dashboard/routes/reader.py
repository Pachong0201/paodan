"""Sensitive Reader：原始邮件正文 / 来源 reveal / 原始附件预览下载 / 附件提取文本。"""
from __future__ import annotations

import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from ..view_models import PUBLIC_STATUS_LABELS, REVIEW_STATUS_LABELS, TRACK_LABELS
from ...workbench.reader_service import (
    get_attachment_raw,
    get_attachment_text,
    get_reader_view,
    get_source,
)
from ..db import connect_dashboard
from ..queries import get_email_detail, get_review, get_workflow_counts

router = APIRouter()


def _valid_email_id(email_id: str) -> bool:
    return bool(email_id) and "/" not in email_id and "\\" not in email_id and email_id not in (".", "..")


def _content_disposition(disposition: str, filename: str) -> str:
    clean = re.sub(r"[\r\n\"\\]+", "_", str(filename or "attachment")).strip() or "attachment"
    ascii_fallback = re.sub(r"[^\x20-\x7e]+", "_", clean).strip("._") or "attachment"
    encoded = quote(clean, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


@router.get("/emails/{email_id}/reader", response_class=HTMLResponse)
def reader_page(request: Request, email_id: str):
    if not _valid_email_id(email_id):
        raise HTTPException(status_code=404, detail="not found")
    db_path = request.app.state.db_path
    staging_root = getattr(request.app.state, "import_staging_root", None)
    with connect_dashboard(db_path) as conn:
        view = get_reader_view(conn, email_id, staging_root=staging_root, db_path=db_path)
        if view is None:
            raise HTTPException(status_code=404, detail="not found")
        review = get_review(conn, email_id)
        detail = get_email_detail(conn, email_id)
        wf = get_workflow_counts(conn)
        from ...workbench.collab import list_email_audit_logs
        audit_logs = list_email_audit_logs(conn, email_id, limit=15)
    return request.app.state.templates.TemplateResponse(
        request, "email_reader.html",
        {
            "request": request,
            "reader": view,
            "review": review,
            "audit_logs": audit_logs,
            "detail_safe": {
                "summary": detail.summary if detail else "",
                "verification_targets": detail.verification_targets if detail else [],
                "political_categories": detail.political_categories if detail else [],
                "governance_categories": detail.governance_categories if detail else [],
                "evidence_stage": detail.evidence_stage if detail else "",
            },
            "review_statuses": REVIEW_STATUS_LABELS,
            "public_statuses": PUBLIC_STATUS_LABELS,
            "track_labels": TRACK_LABELS,
            "workflow_counts": wf,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/emails/{email_id}/reader/source")
def reader_source(request: Request, email_id: str):
    if not _valid_email_id(email_id):
        raise HTTPException(status_code=404, detail="not found")
    with connect_dashboard(request.app.state.db_path) as conn:
        source = get_source(conn, email_id)
    if source is None:
        raise HTTPException(status_code=404, detail="not found")
    resp = JSONResponse(source)
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@router.get("/emails/{email_id}/reader/attachments/{attachment_id}/raw")
def reader_attachment_raw(
    request: Request,
    email_id: str,
    attachment_id: int,
    download: int = Query(0),
):
    """安全返回附件原始文件：白名单图片/PDF/文本支持在线预览，其余格式强制下载。"""
    if not _valid_email_id(email_id):
        raise HTTPException(status_code=404, detail="not found")
    db_path = request.app.state.db_path
    staging_root = getattr(request.app.state, "import_staging_root", None)
    with connect_dashboard(db_path) as conn:
        raw_att = get_attachment_raw(
            conn, email_id, attachment_id,
            staging_root=staging_root, db_path=db_path,
        )
    if raw_att is None:
        raise HTTPException(status_code=404, detail="original attachment file not available")

    force_download = bool(download) or raw_att["preview_kind"] == "file"
    media_type = "application/octet-stream" if force_download else raw_att["media_type"]
    disposition = "attachment" if force_download else "inline"
    headers = {
        "Content-Disposition": _content_disposition(disposition, raw_att["filename"]),
        "Cache-Control": "no-store, max-age=0",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
    }
    if raw_att["file_path"] is not None:
        return FileResponse(str(raw_att["file_path"]), media_type=media_type, headers=headers)
    return Response(content=raw_att["content"], media_type=media_type, headers=headers)


@router.get("/emails/{email_id}/reader/attachments/{attachment_id}", response_class=HTMLResponse)
def reader_attachment(request: Request, email_id: str, attachment_id: int):
    if not _valid_email_id(email_id):
        raise HTTPException(status_code=404, detail="not found")
    with connect_dashboard(request.app.state.db_path) as conn:
        att = get_attachment_text(conn, email_id, attachment_id)
        wf = get_workflow_counts(conn)
    if att is None:
        raise HTTPException(status_code=404, detail="not found")
    resp = request.app.state.templates.TemplateResponse(
        request, "attachment_text.html", {
            "request": request,
            "att": att,
            "email_id": email_id,
            "workflow_counts": wf,
        })
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp
