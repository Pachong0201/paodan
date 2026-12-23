"""Sensitive Reader：原始邮件正文 / 来源 reveal / 附件提取文本。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ..view_models import PUBLIC_STATUS_LABELS, REVIEW_STATUS_LABELS, TRACK_LABELS
from ...workbench.reader_service import (
    get_attachment_text,
    get_reader_view,
    get_source,
)
from ..db import connect_dashboard
from ..queries import get_email_detail, get_review, get_workflow_counts

router = APIRouter()


def _valid_email_id(email_id: str) -> bool:
    return bool(email_id) and "/" not in email_id and "\\" not in email_id and email_id not in (".", "..")


@router.get("/emails/{email_id}/reader", response_class=HTMLResponse)
def reader_page(request: Request, email_id: str):
    if not _valid_email_id(email_id):
        raise HTTPException(status_code=404, detail="not found")
    with connect_dashboard(request.app.state.db_path) as conn:
        view = get_reader_view(conn, email_id)
        if view is None:
            raise HTTPException(status_code=404, detail="not found")
        review = get_review(conn, email_id)
        detail = get_email_detail(conn, email_id)
        wf = get_workflow_counts(conn)
    return request.app.state.templates.TemplateResponse(
        request, "email_reader.html",
        {
            "request": request,
            "reader": view,
            "review": review,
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
