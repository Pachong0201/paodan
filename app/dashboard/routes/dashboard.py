"""首页和 Review Queue 页面路由。"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from ..config import load_dashboard_config
from ..db import connect_dashboard
from ..queries import (
    get_dashboard_stats,
    get_feedback_stats,
    get_workflow_counts,
    list_disclosure_queue,
    list_emails,
    list_export_candidates,
    list_feedback_samples,
    list_review_queue,
)
from ..schemas import normalize_search
from ..view_models import (
    FEEDBACK_REASON_LABELS,
    FEEDBACK_TYPE_LABELS,
    PRIORITY_RANK,
    PUBLIC_STATUS_LABELS,
    REVIEW_STATUS_LABELS,
    TRACK_LABELS,
)
from ...workbench.disclosure_ai import resolve_ai_disclosure_endpoint
from ...workbench.exposure_planner import (
    get_saved_hotspot_context,
    list_exposure_plans,
    list_strategy_profiles,
)
from ...workbench.job_repository import WorkbenchRepository
from ...workbench.llm_profiles import load_llm_profiles, profile_status
from ...workbench.news_bridge_client import resolve_news_bridge_config
from ...workbench.review_export import count_exportable_emails
from ...workbench.runtime_settings import get_selected_profile_id

router = APIRouter()


def _parse_priorities(values: List[str]) -> List[str]:
    out: List[str] = []
    for raw in values:
        for p in str(raw or "").split(","):
            p = p.strip().upper()
            if p in ("S", "A", "B", "C", "D") and p not in out:
                out.append(p)
    return out


def _page_context(request: Request, filters: Dict[str, Any], page: int,
                  page_size: int, days: int, total: int, items: list,
                  page_title: str = "总览",
                  workflow_counts: Dict[str, int] | None = None) -> Dict[str, Any]:
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    return {
        "request": request,
        "filters": filters,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "items": items,
        "review_statuses": REVIEW_STATUS_LABELS,
        "public_statuses": PUBLIC_STATUS_LABELS,
        "track_labels": TRACK_LABELS,
        "page_title": page_title,
        "workflow_counts": workflow_counts or {},
        "csrf_token": request.app.state.csrf_token,
    }


def _common_params(request: Request, days_default: int, timezone_name: str = "Asia/Shanghai") -> Dict[str, Any]:
    qp = request.query_params
    days_raw = qp.get("days")
    if days_raw in ("today",):
        days = 1
    elif days_raw in ("all",):
        days = None
    elif days_raw is not None:
        try:
            days = max(1, int(days_raw))
        except ValueError:
            days = days_default
    else:
        days = days_default

    date_from = None
    date_to = None
    date_from_utc = None
    date_to_utc = None
    if days is not None:
        tz = ZoneInfo(timezone_name)
        local_today = datetime.now(tz).date()
        date_to = local_today.isoformat()
        date_from = (local_today - timedelta(days=days - 1)).isoformat()
        start_local = datetime.combine(local_today - timedelta(days=days - 1), time.min, tzinfo=tz)
        end_local = datetime.combine(local_today + timedelta(days=1), time.min, tzinfo=tz)
        date_from_utc = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
        date_to_utc = end_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    return {
        "priorities": _parse_priorities(qp.getlist("priority") or ["S", "A", "B"]),
        "track": str(qp.get("track") or "").upper(),
        "category": str(qp.get("category") or "").strip().upper(),
        "review_status": str(qp.get("review_status") or "").upper(),
        "public_status": str(qp.get("public_status") or "").upper(),
        "date_from": date_from,
        "date_to": date_to,
        "date_from_utc": date_from_utc,
        "date_to_utc": date_to_utc,
        "q": normalize_search(qp.get("q") or ""),
        "days": "all" if days is None else str(days),
    }


def _compute_next_step(wf: Dict[str, int], ready_import, active_job) -> Dict[str, str]:
    if active_job is not None:
        return {
            "step": "2",
            "title": "正在进行一站式邮件评分",
            "desc": "系统正在逐封解析、双轨评分与过滤噪声，完成后即可进入人工复核。",
            "cta": "查看实时进度",
            "url": f"/jobs/{active_job['job_id']}",
            "kind": "job",
        }
    if ready_import is not None:
        cnt = int(ready_import.get("accepted_files") or 0)
        return {
            "step": "2",
            "title": f"有 {cnt} 封已上传邮件等待评分",
            "desc": "点击右侧按钮即可一键启动双轨筛选与评分，过程可在评分中心实时查看。",
            "cta": "立即开始评分",
            "url": "/jobs",
            "kind": "start_job",
        }
    if wf.get("pending_review", 0) > 0:
        return {
            "step": "3",
            "title": f"有 {wf['pending_review']} 封高价值邮件待人工复核",
            "desc": "请逐封阅读原文与核查建议，通过复核的线索将自动进入第 4 步公开性审查。",
            "cta": "前往人工复核",
            "url": "/leads",
            "kind": "link",
        }
    if wf.get("pending_disclosure", 0) > 0:
        return {
            "step": "4",
            "title": f"有 {wf['pending_disclosure']} 封已复核邮件待查公开性",
            "desc": "请结合系统本地旧案比对与检索关键词，确认事件是否已被公开报道。",
            "cta": "前往公开性审查",
            "url": "/disclosure",
            "kind": "link",
        }
    if wf.get("ready_export", 0) > 0:
        return {
            "step": "5",
            "title": f"有 {wf['ready_export']} 封精选邮件可打包导出",
            "desc": "已完成人工复核与公开性审查，可直接生成含原始 EML 与清单的 ZIP 压缩包。",
            "cta": "前往打包导出",
            "url": "/export",
            "kind": "link",
        }
    return {
        "step": "1",
        "title": "上传新的爆料邮件压缩包",
        "desc": "支持拖拽上传单个或多个 .zip / .eml 文件，系统会自动去重并准备评分。",
        "cta": "上传压缩包",
        "url": "/import",
        "kind": "link",
    }


@router.get("/", response_class=HTMLResponse)
def homepage(request: Request, page: int = Query(1, ge=1),
             page_size: int = Query(0)):
    cfg = load_dashboard_config()
    page_size = page_size or cfg.page_size
    page_size = max(1, min(page_size, cfg.max_page_size))
    filters = _common_params(request, cfg.default_days, cfg.timezone)
    with connect_dashboard(request.app.state.db_path) as conn:
        stats = get_dashboard_stats(conn, default_days=cfg.default_days,
                                    today=datetime.now(ZoneInfo(cfg.timezone)).date().isoformat(),
                                    timezone_name=cfg.timezone)
        items, total = list_emails(conn, filters=filters, page=page, page_size=page_size)
        wf = get_workflow_counts(conn)
    with connect_dashboard(request.app.state.db_path) as conn2:
        repo = WorkbenchRepository(conn2)
        ready_batches = repo.list_ready_import_batches(limit=1)
        active_job = repo.get_active_job()
        selected_profile = get_selected_profile_id(conn2)
        selected_status = profile_status(selected_profile, db_path=request.app.state.db_path)
    profiles = load_llm_profiles()
    ready_import = ready_batches[0] if ready_batches else None
    context = _page_context(request, filters, page, page_size, filters.get("days", cfg.default_days),
                            total, items, page_title="工作台总览", workflow_counts=wf)
    context["stats"] = stats
    context["next_step"] = _compute_next_step(wf, ready_import, active_job)
    context["workbench"] = {
        "ready_import": ready_import,
        "active_job": active_job,
        "selected_profile": selected_profile,
        "selected_profile_name": profiles[selected_profile].name if selected_profile in profiles else selected_profile,
        "selected_profile_status": selected_status,
    }
    return request.app.state.templates.TemplateResponse(request, "dashboard.html", context)


@router.get("/leads", response_class=HTMLResponse)
def leads_page(request: Request, page: int = Query(1, ge=1),
               page_size: int = Query(0)):
    cfg = load_dashboard_config()
    page_size = page_size or cfg.page_size
    page_size = max(1, min(page_size, cfg.max_page_size))
    qp = request.query_params
    view = str(qp.get("view") or "").strip().lower()
    # 未指定 days 且未指定其他搜索条件时，默认展示全部高价值待复核以便编辑不漏看历史邮件
    default_days = cfg.default_days if qp.get("days") is not None else None
    filters = _common_params(request, cfg.default_days, cfg.timezone)
    if default_days is None and qp.get("days") is None:
        filters["days"] = "all"
        filters["date_from"] = None
        filters["date_to"] = None
        filters["date_from_utc"] = None
        filters["date_to_utc"] = None

    if view == "pending":
        filters["priorities"] = ["S", "A", "B"]
        filters["review_statuses"] = ["UNREVIEWED", "VERIFY"]
    elif view == "sa":
        filters["priorities"] = ["S", "A"]
    elif view == "approved":
        filters["priorities"] = ["S", "A", "B", "C", "D"]
        filters["review_statuses"] = ["PRIORITY", "VERIFIED"]
    elif view == "rejected":
        filters["priorities"] = ["S", "A", "B", "C", "D"]
        filters["review_statuses"] = ["LOW_VALUE", "FALSE_POSITIVE", "ARCHIVED"]
    elif view == "all":
        filters["priorities"] = ["S", "A", "B", "C", "D"]
    elif not view and not qp.get("priority") and not qp.get("review_status"):
        view = "pending"
        filters["priorities"] = ["S", "A", "B"]
        filters["review_statuses"] = ["UNREVIEWED", "VERIFY"]

    with connect_dashboard(request.app.state.db_path) as conn:
        items, total = list_emails(conn, filters=filters, page=page, page_size=page_size)
        wf = get_workflow_counts(conn)
    context = _page_context(request, filters, page, page_size, filters.get("days", "all"),
                            total, items, page_title="人工复核高价值邮件", workflow_counts=wf)
    context["view"] = view or "custom"
    context["feedback_reasons"] = FEEDBACK_REASON_LABELS
    return request.app.state.templates.TemplateResponse(request, "leads.html", context)


@router.get("/disclosure", response_class=HTMLResponse)
def disclosure_page(request: Request,
                    public_status: str = Query("ALL"),
                    q: str = Query(""),
                    page: int = Query(1, ge=1),
                    page_size: int = Query(20, ge=1, le=100)):
    pub_filter = str(public_status or "ALL").strip().upper()
    query_text = normalize_search(q)
    db_path = request.app.state.db_path
    with connect_dashboard(db_path) as conn:
        items, total, counts = list_disclosure_queue(
            conn, public_filter=pub_filter, q=query_text, page=page, page_size=page_size)
        wf = get_workflow_counts(conn)
    ai_cfg = resolve_ai_disclosure_endpoint(db_path=db_path)
    nb_cfg = resolve_news_bridge_config(db_path=db_path)
    total_pages = max(1, (total + page_size - 1) // page_size)
    return request.app.state.templates.TemplateResponse(
        request, "disclosure_check.html", {
            "request": request,
            "items": items,
            "total": total,
            "page": max(1, min(page, total_pages)),
            "total_pages": total_pages,
            "counts": counts,
            "public_filter": pub_filter if pub_filter in ("ALL", *PUBLIC_STATUS_LABELS.keys()) else "ALL",
            "q": query_text,
            "public_statuses": PUBLIC_STATUS_LABELS,
            "track_labels": TRACK_LABELS,
            "review_statuses": REVIEW_STATUS_LABELS,
            "workflow_counts": wf,
            "ai_status": {
                "available": bool(ai_cfg.get("available")),
                "model": str(ai_cfg.get("model") or ""),
                "message": str(ai_cfg.get("message") or ""),
            },
            "news_bridge_status": {
                "available": bool(nb_cfg.get("available")),
                "message": str(nb_cfg.get("message") or ""),
            },
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/feedback", response_class=HTMLResponse)
def feedback_page(request: Request,
                  feedback_type: str = Query("ALL"),
                  reason_tag: str = Query("ALL")):
    ft = str(feedback_type or "ALL").strip().upper()
    if ft not in ("ALL", *FEEDBACK_TYPE_LABELS.keys()):
        ft = "ALL"
    rt = str(reason_tag or "ALL").strip().upper()
    if rt not in ("ALL", *FEEDBACK_REASON_LABELS.keys()):
        rt = "ALL"
    with connect_dashboard(request.app.state.db_path) as conn:
        items = list_feedback_samples(conn, feedback_type=ft, reason_tag=rt)
        stats = get_feedback_stats(conn)
        wf = get_workflow_counts(conn)
    return request.app.state.templates.TemplateResponse(
        request, "feedback_samples.html", {
            "request": request,
            "items": items,
            "stats": stats,
            "feedback_type_filter": ft,
            "reason_tag_filter": rt,
            "feedback_types": FEEDBACK_TYPE_LABELS,
            "feedback_reasons": FEEDBACK_REASON_LABELS,
            "workflow_counts": wf,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/exposure", response_class=HTMLResponse)
def exposure_page(request: Request,
                  scope: str = Query("RECOMMENDED"),
                  profile: str = Query("ALL"),
                  email_id: str = Query("")):
    scope_norm = str(scope or "RECOMMENDED").strip().upper()
    if scope_norm not in ("RECOMMENDED", "APPROVED", "HIGH_VALUE"):
        scope_norm = "RECOMMENDED"
    profile_norm = str(profile or "ALL").strip() or "ALL"
    db_path = request.app.state.db_path
    with connect_dashboard(db_path) as conn:
        plans, scope_counts = list_exposure_plans(
            conn, scope=scope_norm, profile_filter=profile_norm, email_id=(email_id or "").strip())
        saved_hotspot = get_saved_hotspot_context(conn)
        wf = get_workflow_counts(conn)
    ai_cfg = resolve_ai_disclosure_endpoint(db_path=db_path)
    nb_cfg = resolve_news_bridge_config(db_path=db_path)
    ai_pending_count = sum(1 for p in plans if not p.ai_plan)
    return request.app.state.templates.TemplateResponse(
        request, "exposure_plans.html", {
            "request": request,
            "plans": plans,
            "scope": scope_norm,
            "scope_counts": scope_counts,
            "profile_filter": profile_norm,
            "strategy_profiles": list_strategy_profiles(),
            "saved_hotspot_context": saved_hotspot,
            "ai_pending_count": ai_pending_count,
            "ai_status": {
                "available": bool(ai_cfg.get("available")),
                "model": str(ai_cfg.get("model") or ""),
                "message": str(ai_cfg.get("message") or ""),
            },
            "news_bridge_status": {
                "available": bool(nb_cfg.get("available")),
                "message": str(nb_cfg.get("message") or ""),
            },
            "workflow_counts": wf,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/cases", response_class=HTMLResponse)
def cases_page(request: Request, view: str = Query("ALL")):
    from ...workbench.event_clustering import list_event_cases
    v = str(view or "ALL").strip().upper()
    if v not in ("ALL", "ESCALATED", "MULTI", "HIGH"):
        v = "ALL"
    db_path = request.app.state.db_path
    with connect_dashboard(db_path) as conn:
        cases, counts = list_event_cases(conn, view=v)
        wf = get_workflow_counts(conn)
    nb_cfg = resolve_news_bridge_config(db_path=db_path)
    return request.app.state.templates.TemplateResponse(
        request, "cases.html", {
            "request": request,
            "cases": cases,
            "counts": counts,
            "view": v,
            "news_bridge_status": {
                "available": bool(nb_cfg.get("available")),
                "message": str(nb_cfg.get("message") or ""),
            },
            "workflow_counts": wf,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/export", response_class=HTMLResponse)
def export_page(request: Request, scope: str = Query("RECOMMENDED")):
    scope_norm = str(scope or "RECOMMENDED").strip().upper()
    if scope_norm not in ("RECOMMENDED", "UNPUBLIC", "ALL_APPROVED"):
        scope_norm = "RECOMMENDED"
    with connect_dashboard(request.app.state.db_path) as conn:
        items, scope_counts = list_export_candidates(conn, scope=scope_norm)
        wf = get_workflow_counts(conn)
    return request.app.state.templates.TemplateResponse(
        request, "export_center.html", {
            "request": request,
            "items": items,
            "scope": scope_norm,
            "scope_counts": scope_counts,
            "public_statuses": PUBLIC_STATUS_LABELS,
            "review_statuses": REVIEW_STATUS_LABELS,
            "track_labels": TRACK_LABELS,
            "workflow_counts": wf,
            "csrf_token": request.app.state.csrf_token,
        })


@router.get("/review", response_class=HTMLResponse)
def review_page(request: Request, page: int = Query(1, ge=1),
                page_size: int = Query(0)):
    cfg = load_dashboard_config()
    page_size = page_size or cfg.page_size
    page_size = max(1, min(page_size, cfg.max_page_size))
    filters = _common_params(request, cfg.default_days, cfg.timezone)
    if not filters.get("review_status"):
        filters["review_status"] = ""
    with connect_dashboard(request.app.state.db_path) as conn:
        items, total = list_review_queue(conn, filters=filters, page=page, page_size=page_size)
        wf = get_workflow_counts(conn)
        export_counts = {
            "VERIFIED": count_exportable_emails(conn, ["VERIFIED"]),
            "PRIORITY": count_exportable_emails(conn, ["PRIORITY"]),
            "VERIFIED,PRIORITY": count_exportable_emails(conn, ["VERIFIED", "PRIORITY"]),
        }
    context = _page_context(request, filters, page, page_size, filters.get("days", cfg.default_days),
                            total, items, page_title="全部审核记录", workflow_counts=wf)
    context["export_counts"] = export_counts
    return request.app.state.templates.TemplateResponse(request, "review_queue.html", context)
