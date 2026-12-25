"""Workbench 任务中心：启动筛选、进度、取消。"""
from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ...workbench.job_repository import WorkbenchRepository
from ...workbench.llm_profiles import get_profile, load_llm_profiles, profile_status
from ...workbench.models import JobRuntimeConfig
from ...workbench.runtime_settings import get_selected_profile_id
from ..db import connect_dashboard
from ..queries import get_workflow_counts
from ..security_utils import verify_csrf

router = APIRouter()


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request):
    db_path = request.app.state.db_path
    profiles = load_llm_profiles(db_path=db_path)
    statuses = {pid: profile_status(pid, db_path=db_path) for pid in profiles}
    with connect_dashboard(db_path) as conn:
        repo = WorkbenchRepository(conn)
        jobs = repo.list_jobs()
        ready_batches = repo.list_ready_import_batches(limit=20)
        active_job = repo.get_active_job()
        current_profile = get_selected_profile_id(conn)
        workflow_counts = get_workflow_counts(conn)
    return request.app.state.templates.TemplateResponse(
        request, "jobs.html", {
            "request": request,
            "jobs": jobs,
            "ready_batches": ready_batches,
            "active_job": active_job,
            "profiles": [p.safe_dict() for p in profiles.values()],
            "profile_statuses": statuses,
            "current_profile": current_profile,
            "workflow_counts": workflow_counts,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: str):
    with connect_dashboard(request.app.state.db_path) as conn:
        repo = WorkbenchRepository(conn)
        job = repo.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="not found")
        items = repo.list_job_items(job_id)
        workflow_counts = get_workflow_counts(conn)
    return request.app.state.templates.TemplateResponse(
        request, "job_detail.html", {
            "request": request,
            "job": job,
            "items": items,
            "workflow_counts": workflow_counts,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/jobs/{job_id}/status")
def job_status(request: Request, job_id: str):
    with connect_dashboard(request.app.state.db_path) as conn:
        repo = WorkbenchRepository(conn)
        job = repo.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="not found")
        items = repo.list_job_items(job_id)
    out = dict(job)
    out["items"] = items
    return JSONResponse(out)


@router.post("/jobs/start")
def start_job(request: Request, csrf_token: Optional[str] = Form(None),
              import_id: str = Form(...), profile_id: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    with connect_dashboard(request.app.state.db_path) as conn:
        repo = WorkbenchRepository(conn)
        batch = repo.get_import_batch(import_id)
        if batch is None:
            raise HTTPException(status_code=404, detail="import batch not found")
        if str(batch.get("status") or "") != "READY" or int(batch.get("accepted_files") or 0) <= 0:
            raise HTTPException(status_code=409, detail="import batch is not READY")
        profile = get_profile(profile_id or get_selected_profile_id(conn), db_path=request.app.state.db_path)
        status = profile_status(profile.id, db_path=request.app.state.db_path)
        if not status.get("available", False):
            raise HTTPException(status_code=400, detail=status.get("message") or "profile unavailable")
        from ...workbench.runtime_settings import get_funnel_settings
        funnel = get_funnel_settings(conn)
        runtime = JobRuntimeConfig(
            llm_enabled=(profile.type != "off"),
            llm_mode=("api" if profile.type == "api" else "template"),
            llm_profile_id=profile.id,
            llm_model=profile.resolved_model(),
            llm_base_url=profile.resolved_base_url(),
            release_advisor_enabled=True,
            named_advisor_enabled=True,
            llm_concurrency=int(funnel.get("llm_concurrency") or 3),
            ocr_enabled=False,
        )
        try:
            job_id = request.app.state.job_runner.start_job(import_id, runtime)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=409, detail=str(exc))
    if "text/html" in (request.headers.get("accept") or ""):
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)
    return {"job_id": job_id}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(request: Request, job_id: str, csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    request.app.state.job_runner.request_cancel(job_id)
    if "text/html" in (request.headers.get("accept") or ""):
        return RedirectResponse(f"/jobs/{job_id}", status_code=303)
    return {"job_id": job_id, "status": "CANCEL_REQUESTED"}


@router.post("/jobs/{job_id}/retry-failed")
def retry_failed_job_route(request: Request, job_id: str, csrf_token: Optional[str] = Form(None)):
    """仅重试失败或中断项，跳过已完成和重复邮件。"""
    verify_csrf(request, csrf_token)
    try:
        new_job_id = request.app.state.job_runner.retry_failed_job(job_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=409, detail=str(exc))
    if "text/html" in (request.headers.get("accept") or ""):
        return RedirectResponse(f"/jobs/{new_job_id}", status_code=303)
    return {"job_id": new_job_id, "parent_job_id": job_id}
