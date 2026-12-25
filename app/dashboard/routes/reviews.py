"""人工审核 Review API。"""
from __future__ import annotations

import json
import os
from typing import List, Optional

import secrets
from urllib.parse import urlparse

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from ...workbench.disclosure_ai import AIDisclosureError, run_ai_disclosure_check
from ...workbench.exposure_planner import (
    generate_ai_exposure_plan,
    get_saved_hotspot_context,
    list_exposure_plans,
    render_exposure_markdown,
    save_ai_exposure_plan,
    save_hotspot_context,
)
from ...workbench.news_bridge_client import (
    NewsBridgeError,
    fetch_news_bridge_hotspots,
    resolve_news_bridge_config,
    search_news_bridge,
)
from ...workbench.review_export import (
    NoReviewedEmailsError,
    create_review_export_zip,
    normalize_export_statuses,
    normalize_public_filter,
)
from ..db import connect_dashboard
from ..queries import (
    delete_feedback_sample,
    get_review,
    list_disclosure_queue,
    list_feedback_samples,
    save_ai_disclosure_review,
    save_disclosure_review,
    save_review,
    update_feedback_sample,
)
from ..schemas import (
    validate_disclosure_input,
    validate_feedback_input,
    validate_review_input,
)
from ..security_utils import _is_allowed_origin, verify_csrf

router = APIRouter()


@router.post("/emails/{email_id}/review")
def review_post(request: Request, email_id: str,
                status: str = Form(...),
                editor_note: str = Form(""),
                reason_tag: str = Form(""),
                csrf_token: Optional[str] = Form(None)):
    expected = str(getattr(request.app.state, "csrf_token", "") or "")
    if not csrf_token or not expected or not secrets.compare_digest(str(csrf_token), expected):
        raise HTTPException(status_code=403, detail="invalid csrf token")
    # 第二层：若带 Origin，只允许 http://127.0.0.1:<port> / http://localhost:<port>
    origin = request.headers.get("origin") or ""
    if origin and not _is_allowed_origin(request, origin):
        raise HTTPException(status_code=403, detail="invalid origin")
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    try:
        data = validate_review_input(status, editor_note)
        fb = validate_feedback_input(reason_tag)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with connect_dashboard(request.app.state.db_path) as conn:
        # 确认邮件存在，避免写入不存在 email_id。
        exists = conn.execute("SELECT 1 FROM emails WHERE email_id=?", (email_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="not found")
        review = save_review(
            conn, email_id, data["review_status"], data["editor_note"],
            reason_tag=fb["reason_tag"],
        )
        from ...workbench.collab import get_request_editor, log_review_audit
        log_review_audit(conn, email_id, get_request_editor(request), "REVIEW",
                         f"{review.status_label}" + (f"（{data['editor_note'][:60]}）" if data["editor_note"] else ""))
        conn.commit()
    return {
        "email_id": email_id,
        "review_status": review.review_status,
        "review_status_label": review.status_label,
        "updated_at": review.updated_at,
    }


@router.post("/emails/{email_id}/disclosure")
def disclosure_post(request: Request, email_id: str,
                    public_status: str = Form(...),
                    public_evidence_note: str = Form(""),
                    csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    try:
        data = validate_disclosure_input(public_status, public_evidence_note)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    with connect_dashboard(request.app.state.db_path) as conn:
        exists = conn.execute("SELECT 1 FROM emails WHERE email_id=?", (email_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="not found")
        review = save_disclosure_review(
            conn, email_id, data["public_status"], data["public_evidence_note"])
        from ...workbench.collab import get_request_editor, log_review_audit
        log_review_audit(conn, email_id, get_request_editor(request), "DISCLOSURE",
                         review.public_status_label)
        conn.commit()
    return {
        "email_id": email_id,
        "public_status": review.public_status,
        "public_status_label": review.public_status_label,
        "public_evidence_note": review.public_evidence_note,
        "public_checked_at": review.public_checked_at,
    }


@router.get("/api/reviews/{email_id}")
def get_review_api(request: Request, email_id: str):
    with connect_dashboard(request.app.state.db_path) as conn:
        review = get_review(conn, email_id)
    return {
        "email_id": review.email_id,
        "review_status": review.review_status,
        "editor_note": review.editor_note,
        "updated_at": review.updated_at,
        "public_status": review.public_status,
        "public_status_label": review.public_status_label,
        "public_evidence_note": review.public_evidence_note,
        "public_checked_at": review.public_checked_at,
    }


@router.post("/review/export")
def export_reviewed(
    request: Request,
    csrf_token: Optional[str] = Form(None),
    reviewed_status: str = Form("VERIFIED"),
    public_filter: str = Form(""),
    email_ids: Optional[List[str]] = Form(None),
):
    """把人工审核通过（VERIFIED / PRIORITY）且符合公开性条件的邮件打包为 ZIP 下载。"""
    verify_csrf(request, csrf_token)
    statuses = normalize_export_statuses([reviewed_status])
    if not statuses:
        raise HTTPException(status_code=400, detail="invalid review status for export")
    pub_statuses = normalize_public_filter(public_filter)
    selected_ids = [x.strip() for x in (email_ids or []) if str(x or "").strip()] or None
    try:
        zip_path, count, filename = create_review_export_zip(
            request.app.state.db_path,
            request.app.state.import_staging_root,
            statuses,
            public_statuses=pub_statuses,
            email_ids=selected_ids,
        )
    except NoReviewedEmailsError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if count <= 0:
        try:
            os.unlink(zip_path)
        except OSError:
            pass
        raise HTTPException(status_code=404, detail="没有符合条件的人工审核通过邮件")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(lambda p=zip_path: os.path.exists(p) and os.unlink(p)),
    )


def _run_single_ai_disclosure(db_path, email_id: str) -> dict:
    with connect_dashboard(db_path) as conn:
        items, _, _ = list_disclosure_queue(conn, public_filter="ALL", page=1, page_size=500)
        target_item = next((it for it in items if it.email_id == email_id), None)
        row = conn.execute(
            "SELECT subject, body_text FROM emails WHERE email_id=?", (email_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        if target_item is None:
            sc = conn.execute(
                "SELECT priority, final_score FROM scores WHERE email_id=?", (email_id,)
            ).fetchone()
            rq = conn.execute(
                "SELECT summary_zh FROM review_queue WHERE email_id=?", (email_id,)
            ).fetchone()
            dr = conn.execute(
                "SELECT editor_note FROM dashboard_reviews WHERE email_id=?", (email_id,)
            ).fetchone()
            subject = str(row["subject"] or "")
            summary = str(rq["summary_zh"] or "") if rq else ""
            priority = str(sc["priority"] or "D") if sc else "D"
            final_score = float(sc["final_score"] or 0.0) if sc else 0.0
            editor_note = str(dr["editor_note"] or "") if dr else ""
            known_hits = []
            old_signals = []
            new_signals = []
            search_query = subject
        else:
            subject = target_item.subject
            summary = target_item.summary
            priority = target_item.priority
            final_score = target_item.final_score
            editor_note = target_item.editor_note
            known_hits = target_item.known_case_hits
            old_signals = target_item.old_news_signals
            new_signals = target_item.new_info_signals
            search_query = target_item.search_query or subject
        raw_body = str(row["body_text"] or "")

    news_hits = []
    news_bridge_checked = False
    if resolve_news_bridge_config(db_path=db_path).get("available"):
        try:
            res_news = search_news_bridge(db_path, search_query, days=90, limit=5)
            news_hits = res_news.get("articles") or []
            news_bridge_checked = True
        except NewsBridgeError:
            news_bridge_checked = False

    result = run_ai_disclosure_check(
        db_path=db_path,
        subject=subject,
        summary=summary,
        body_text=raw_body,
        priority=priority,
        final_score=final_score,
        editor_note=editor_note,
        known_case_hits=known_hits,
        old_news_signals=old_signals,
        new_info_signals=new_signals,
        news_hits=news_hits,
        news_bridge_checked=news_bridge_checked,
    )
    formatted_note = result.format_note()
    with connect_dashboard(db_path) as conn:
        review = save_ai_disclosure_review(
            conn, email_id, result.suggested_status, formatted_note, ai_model=result.model
        )
        conn.commit()
    return {
        "email_id": email_id,
        "ai_disclosure_status": review.ai_disclosure_status,
        "ai_disclosure_status_label": review.ai_disclosure_status_label,
        "ai_disclosure_note": review.ai_disclosure_note,
        "ai_disclosure_model": review.ai_disclosure_model,
        "ai_disclosure_at": review.ai_disclosure_at,
        "confidence": result.confidence,
        "news_bridge_checked": news_bridge_checked,
        "news_hits_count": len(news_hits),
        "news_hits": news_hits,
    }


@router.post("/emails/{email_id}/disclosure/news-search")
def disclosure_news_search(request: Request, email_id: str,
                           q: str = Form(""),
                           days: int = Form(90),
                           csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    db_path = request.app.state.db_path
    query_str = (q or "").strip()
    if not query_str:
        with connect_dashboard(db_path) as conn:
            items, _, _ = list_disclosure_queue(conn, public_filter="ALL", page=1, page_size=500)
            target = next((it for it in items if it.email_id == email_id), None)
            if target is not None:
                query_str = target.search_query or target.subject
            else:
                row = conn.execute("SELECT subject FROM emails WHERE email_id=?", (email_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="not found")
                query_str = str(row["subject"] or "")
    try:
        res = search_news_bridge(db_path, query_str, days=days, limit=8)
    except NewsBridgeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"email_id": email_id, **res}


@router.post("/emails/{email_id}/disclosure/ai-check")
def disclosure_ai_check(request: Request, email_id: str,
                        csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    try:
        return _run_single_ai_disclosure(request.app.state.db_path, email_id)
    except AIDisclosureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/disclosure/ai-check-batch")
def disclosure_ai_check_batch(request: Request,
                              csrf_token: Optional[str] = Form(None),
                              limit: int = Form(20)):
    verify_csrf(request, csrf_token)
    safe_limit = max(1, min(int(limit or 20), 50))
    db_path = request.app.state.db_path
    with connect_dashboard(db_path) as conn:
        items, _, _ = list_disclosure_queue(
            conn, public_filter="UNCHECKED", page=1, page_size=safe_limit)
    email_ids = [it.email_id for it in items]
    if not email_ids:
        return {"checked": 0, "failed": 0, "results": [], "errors": []}
    results = []
    errors = []
    for eid in email_ids:
        try:
            results.append(_run_single_ai_disclosure(db_path, eid))
        except AIDisclosureError as exc:
            errors.append({"email_id": eid, "error": str(exc)})
            # API Key 缺失或策略未授权时立即中止，避免无意义循环。
            if "API Key" in str(exc) or "安全策略" in str(exc) or "尚未配置" in str(exc):
                break
    return {
        "checked": len(results),
        "failed": len(errors),
        "results": results,
        "errors": errors,
    }


@router.post("/feedback/backtest")
def feedback_backtest_route(request: Request, csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    from ...workbench.feedback_calibrator import run_feedback_backtest
    with connect_dashboard(request.app.state.db_path) as conn:
        return run_feedback_backtest(conn)


@router.post("/feedback/{email_id}")
def feedback_update(request: Request, email_id: str,
                    reason_tag: str = Form(""),
                    editor_note: str = Form(""),
                    csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    try:
        data = validate_feedback_input(reason_tag, editor_note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with connect_dashboard(request.app.state.db_path) as conn:
        ok = update_feedback_sample(conn, email_id, data["reason_tag"], data["editor_note"])
        conn.commit()
    if not ok:
        raise HTTPException(status_code=404, detail="feedback sample not found")
    return {"email_id": email_id, "reason_tag": data["reason_tag"], "ok": True}


@router.post("/feedback/{email_id}/delete")
def feedback_delete(request: Request, email_id: str,
                    csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    with connect_dashboard(request.app.state.db_path) as conn:
        ok = delete_feedback_sample(conn, email_id)
        conn.commit()
    if not ok:
        raise HTTPException(status_code=404, detail="feedback sample not found")
    return {"email_id": email_id, "deleted": True}


@router.get("/feedback/export")
def feedback_export(request: Request,
                    format: str = Query("jsonl"),
                    feedback_type: str = Query("ALL")):
    with connect_dashboard(request.app.state.db_path) as conn:
        samples = list_feedback_samples(conn, feedback_type=feedback_type, limit=1000)
    payload = [s.to_dict() for s in samples]
    fmt = str(format or "jsonl").strip().lower()
    if fmt == "json":
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        return Response(
            content=body,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="feedback_samples.json"'},
        )
    lines = [json.dumps(item, ensure_ascii=False) for item in payload]
    return Response(
        content="\n".join(lines) + ("\n" if lines else ""),
        media_type="application/x-ndjson; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="feedback_samples.jsonl"'},
    )


@router.get("/exposure/export")
def exposure_export(request: Request,
                    scope: str = Query("RECOMMENDED"),
                    profile: str = Query("ALL"),
                    email_id: str = Query("")):
    with connect_dashboard(request.app.state.db_path) as conn:
        plans, _ = list_exposure_plans(
            conn, scope=scope, profile_filter=profile, email_id=(email_id or "").strip())
    md = render_exposure_markdown(plans)
    fname = f"exposure_plan_{email_id[:12]}.md" if email_id else "exposure_plans.md"
    return Response(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


def _run_single_ai_exposure(db_path, email_id: str, hotspot_context: str = "") -> dict:
    with connect_dashboard(db_path) as conn:
        plans, _ = list_exposure_plans(conn, scope="HIGH_VALUE", email_id=email_id)
        if not plans:
            raise HTTPException(status_code=404, detail="not found")
        row = conn.execute("SELECT body_text FROM emails WHERE email_id=?", (email_id,)).fetchone()
        dr = conn.execute("SELECT editor_note FROM dashboard_reviews WHERE email_id=?", (email_id,)).fetchone()
        saved_hotspot = get_saved_hotspot_context(conn)
        body_text = str(row["body_text"] or "") if row else ""
        editor_note = str(dr["editor_note"] or "") if dr else ""

    effective_hotspot = (hotspot_context or "").strip() or saved_hotspot
    if not effective_hotspot and resolve_news_bridge_config(db_path=db_path).get("available"):
        try:
            hs = fetch_news_bridge_hotspots(db_path, hours=72, limit=20)
            if hs.get("summary_text"):
                effective_hotspot = hs["summary_text"]
        except NewsBridgeError:
            pass
    ai_plan = generate_ai_exposure_plan(
        db_path=db_path,
        plan=plans[0],
        body_text=body_text,
        editor_note=editor_note,
        hotspot_context=effective_hotspot,
    )
    with connect_dashboard(db_path) as conn:
        ai_at = save_ai_exposure_plan(conn, email_id, ai_plan, model=str(ai_plan.get("model") or ""))
        conn.commit()
    return {"email_id": email_id, "ai_at": ai_at, **ai_plan}


@router.post("/exposure/sync-hotspots")
def exposure_sync_hotspots(request: Request,
                           hours: int = Form(72),
                           csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    db_path = request.app.state.db_path
    try:
        hs = fetch_news_bridge_hotspots(db_path, hours=hours, limit=20)
    except NewsBridgeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    summary_text = hs.get("summary_text") or ""
    if summary_text:
        with connect_dashboard(db_path) as conn:
            save_hotspot_context(conn, summary_text)
            conn.commit()
    return hs


@router.post("/emails/{email_id}/exposure/ai")
def exposure_ai_generate(request: Request, email_id: str,
                         hotspot_context: str = Form(""),
                         csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    db_path = request.app.state.db_path
    if hotspot_context is not None:
        with connect_dashboard(db_path) as conn:
            save_hotspot_context(conn, hotspot_context)
            conn.commit()
    try:
        return _run_single_ai_exposure(db_path, email_id, hotspot_context=hotspot_context)
    except AIDisclosureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/exposure/ai-batch")
def exposure_ai_batch(request: Request,
                      scope: str = Form("RECOMMENDED"),
                      profile: str = Form("ALL"),
                      hotspot_context: str = Form(""),
                      force: str = Form(""),
                      limit: int = Form(10),
                      csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    safe_limit = max(1, min(int(limit or 10), 20))
    db_path = request.app.state.db_path
    with connect_dashboard(db_path) as conn:
        if hotspot_context is not None:
            save_hotspot_context(conn, hotspot_context)
            conn.commit()
        plans, _ = list_exposure_plans(conn, scope=scope, profile_filter=profile)
    force_all = str(force or "").strip().lower() in ("1", "true", "yes", "on")
    targets = [p.email_id for p in plans if force_all or not p.ai_plan][:safe_limit]
    if not targets:
        return {"generated": 0, "failed": 0, "results": [], "errors": []}
    results = []
    errors = []
    for eid in targets:
        try:
            results.append(_run_single_ai_exposure(db_path, eid, hotspot_context=hotspot_context))
        except AIDisclosureError as exc:
            errors.append({"email_id": eid, "error": str(exc)})
            if "API Key" in str(exc) or "安全策略" in str(exc) or "尚未配置" in str(exc):
                break
    return {
        "generated": len(results),
        "failed": len(errors),
        "results": results,
        "errors": errors,
    }


@router.post("/cases/rebuild")
def cases_rebuild_route(request: Request, csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    from ...workbench.event_clustering import rebuild_event_cases
    with connect_dashboard(request.app.state.db_path) as conn:
        summary = rebuild_event_cases(conn)
    return summary


@router.post("/collab/editor")
def collab_set_editor(request: Request,
                      editor_name: str = Form(""),
                      csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    from urllib.parse import quote
    from fastapi.responses import JSONResponse
    from ...workbench.collab import normalize_editor_name
    clean = normalize_editor_name(editor_name)
    resp = JSONResponse({"editor_name": clean})
    resp.set_cookie(
        key="paodan_editor",
        value=quote(clean, safe=""),
        max_age=60 * 60 * 24 * 90,
        httponly=False,
        samesite="lax",
    )
    return resp


@router.post("/emails/{email_id}/claim")
def email_claim_route(request: Request, email_id: str,
                      editor_name: str = Form(""),
                      force: str = Form(""),
                      csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    from ...workbench.collab import claim_email, get_request_editor
    actor = (editor_name or "").strip() or get_request_editor(request)
    is_force = str(force or "").strip().lower() in ("1", "true", "yes", "on")
    with connect_dashboard(request.app.state.db_path) as conn:
        exists = conn.execute("SELECT 1 FROM emails WHERE email_id=?", (email_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="not found")
        try:
            res = claim_email(conn, email_id, actor, force=is_force)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        conn.commit()
    return {"email_id": email_id, **res}


@router.post("/emails/{email_id}/claim/release")
def email_claim_release_route(request: Request, email_id: str,
                              editor_name: str = Form(""),
                              csrf_token: Optional[str] = Form(None)):
    verify_csrf(request, csrf_token)
    if not email_id or "/" in email_id or "\\" in email_id:
        raise HTTPException(status_code=404, detail="not found")
    from ...workbench.collab import get_request_editor, release_email_claim
    actor = (editor_name or "").strip() or get_request_editor(request)
    with connect_dashboard(request.app.state.db_path) as conn:
        res = release_email_claim(conn, email_id, actor)
        conn.commit()
    return {"email_id": email_id, **res}




