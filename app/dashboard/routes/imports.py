"""Import Center：本地上传 ZIP / EML，递归发现嵌套目录。

V5.0.1 hardening：
- 浏览器表单与后端统一使用 ``files`` 多文件字段；
- 上传边读边写临时文件、边计算 SHA256，超限立即停止；
- 多 ZIP / EML+ZIP 混合上传合并为同一个 import batch；
- 整个请求的压缩文件总大小与解压后总大小分别受配置限制。
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from ...workbench.import_service import (
    DEFAULT_STAGING_ROOT,
    ImportSecurityError,
    ImportService,
    UploadSource,
)
from ...workbench.job_repository import WorkbenchRepository
from ...workbench.llm_profiles import get_profile, load_llm_profiles, profile_status
from ...workbench.models import JobRuntimeConfig
from ...workbench.runtime_settings import get_funnel_settings, get_selected_profile_id
from ..db import connect_dashboard
from ..queries import get_workflow_counts
from ..security_utils import verify_csrf

router = APIRouter()
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
READ_CHUNK_BYTES = 1024 * 1024
ALLOWED_SUFFIXES = {".zip", ".eml"}


def _source_type(uploads: List[UploadSource]) -> str:
    return ImportService.source_type_for_suffixes(u.suffix for u in uploads)


def _import_context(request: Request, result=None, error: str = "",
                    auto_start_notice: str = "", selected_profile: str = "") -> dict:
    db_path = request.app.state.db_path
    staging_root = Path(getattr(request.app.state, "import_staging_root", DEFAULT_STAGING_ROOT))
    service = ImportService(staging_root=staging_root, db_path=db_path)
    configured_batch_limit = int(service.max_upload_size or 0)
    effective_upload_bytes = configured_batch_limit
    if MAX_UPLOAD_BYTES and configured_batch_limit and int(MAX_UPLOAD_BYTES) < configured_batch_limit:
        effective_upload_bytes = int(MAX_UPLOAD_BYTES)
    profiles = load_llm_profiles(db_path=db_path)
    statuses = {pid: profile_status(pid, db_path=db_path) for pid in profiles}
    with connect_dashboard(db_path) as conn:
        repo = WorkbenchRepository(conn)
        workflow_counts = get_workflow_counts(conn)
        current = selected_profile or get_selected_profile_id(conn)
        ready_batches = repo.list_ready_import_batches(limit=5)
        active_job = repo.get_active_job()
    return {
        "request": request,
        "result": result,
        "error": error,
        "auto_start_notice": auto_start_notice,
        "csrf_token": request.app.state.csrf_token,
        "workflow_counts": workflow_counts,
        "profiles": [p.safe_dict() for p in profiles.values()],
        "profile_statuses": statuses,
        "current_profile": current,
        "ready_batches": ready_batches,
        "active_job": active_job,
        "max_upload_mb": max(1, round(effective_upload_bytes / (1024 * 1024))) if effective_upload_bytes else 0,
        "max_total_mb": max(1, round(int(service.max_total_size or 0) / (1024 * 1024))) if service.max_total_size else 0,
        "max_file_mb": max(1, round(int(service.max_file_size or 0) / (1024 * 1024))) if service.max_file_size else 0,
        "max_files_per_batch": int(service.max_files_per_batch or 0),
    }


@router.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return request.app.state.templates.TemplateResponse(
        request,
        "import_center.html",
        _import_context(request),
    )


@router.post("/import", response_class=HTMLResponse)
async def import_upload(
    request: Request,
    files: list[UploadFile] = File(...),
    csrf_token: str = Form(""),
    auto_start: str = Form(""),
    profile_id: Optional[str] = Form(None),
):
    verify_csrf(request, csrf_token)
    uploads = [uf for uf in (files or []) if uf is not None]
    if not uploads:
        raise HTTPException(status_code=400, detail="no file uploaded")

    staging_root = Path(getattr(request.app.state, "import_staging_root", DEFAULT_STAGING_ROOT))
    service = ImportService(staging_root=staging_root, db_path=request.app.state.db_path)
    max_file_size = int(service.max_file_size or 0)
    # max_batch_size_mb 是上传压缩文件总大小；保留模块常量便于测试/紧急降级。
    configured_batch_limit = int(service.max_upload_size or 0)
    max_upload_bytes = configured_batch_limit
    # 仅当模块常量被测试/紧急降级设置得比配置更小时才收紧；
    # 否则以 config/workbench.yaml 的 max_batch_size_mb 为准。
    if MAX_UPLOAD_BYTES and configured_batch_limit and int(MAX_UPLOAD_BYTES) < configured_batch_limit:
        max_upload_bytes = int(MAX_UPLOAD_BYTES)

    request_id = uuid.uuid4().hex
    upload_dir = staging_root / "_uploads" / request_id
    upload_dir.mkdir(parents=True, exist_ok=True)
    sources: List[UploadSource] = []
    total_uploaded = 0

    try:
        for uf in uploads:
            filename = Path(uf.filename or "upload.bin").name
            suffix = Path(filename).suffix.lower()
            if suffix not in ALLOWED_SUFFIXES:
                raise HTTPException(
                    status_code=400,
                    detail="only .zip / .eml upload is supported",
                )
            target = upload_dir / f"{uuid.uuid4().hex}{suffix}"
            hasher = hashlib.sha256()
            size = 0
            with open(target, "wb") as out:
                while True:
                    # 必须带 size 参数；禁止无参数 UploadFile.read 把大文件整包读入内存。
                    chunk = await uf.read(READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    size += len(chunk)
                    # 单封 EML 上限只作用于直接 .eml；ZIP 本体只受整个请求
                    # max_batch_size 限制，ZIP member 上限由 ImportService 检查。
                    if suffix == ".eml" and max_file_size and size > max_file_size:
                        raise HTTPException(status_code=413, detail="FILE_TOO_LARGE")
                    total_uploaded += len(chunk)
                    if max_upload_bytes and total_uploaded > max_upload_bytes:
                        raise HTTPException(status_code=413, detail="BATCH_TOO_LARGE")
                    hasher.update(chunk)
                    out.write(chunk)
            sources.append(UploadSource(
                path=target,
                filename=filename,
                suffix=suffix,
                size=size,
                sha256=hasher.hexdigest(),
            ))

        result = service.import_upload_batch(sources)
    except HTTPException:
        # finally 会清理 _uploads 临时文件；不创建 READY Batch。
        raise
    except ImportSecurityError as exc:
        return request.app.state.templates.TemplateResponse(
            request,
            "import_center.html",
            _import_context(request, result=None, error=f"导入被安全策略阻断：{str(exc)[:200]}"),
            status_code=400,
        )
    finally:
        shutil.rmtree(upload_dir, ignore_errors=True)

    source_type = _source_type(sources) or "upload"
    with connect_dashboard(request.app.state.db_path) as conn:
        WorkbenchRepository(conn).save_import_result(result, source_type=source_type)

    auto_start_notice = ""
    if str(auto_start or "").strip() == "1":
        if int(getattr(result, "accepted", 0) or 0) <= 0:
            auto_start_notice = "本次上传没有新增可评分邮件（可能全部重复或被拒绝），未自动启动评分任务。"
        else:
            with connect_dashboard(request.app.state.db_path) as conn:
                repo = WorkbenchRepository(conn)
                active_job = repo.get_active_job()
                chosen_id = (profile_id or "").strip() or get_selected_profile_id(conn)
                funnel = get_funnel_settings(conn)
            if active_job is not None:
                auto_start_notice = "当前已有正在运行的评分任务，本批次已保存为待评分，请在「2 一站式评分」中启动。"
            else:
                try:
                    profile = get_profile(chosen_id, db_path=request.app.state.db_path)
                    st = profile_status(profile.id, db_path=request.app.state.db_path)
                    if not st.get("available", False):
                        auto_start_notice = f"所选 AI 引擎暂不可用（{st.get('message') or '请检查设置'}），邮件已导入为待评分状态。"
                    else:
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
                        job_id = request.app.state.job_runner.start_job(result.import_id, runtime)
                        return RedirectResponse(f"/jobs/{job_id}", status_code=303)
                except Exception as exc:  # noqa: BLE001
                    auto_start_notice = f"邮件已导入，但未能自动启动评分：{str(exc)[:120]}"

    return request.app.state.templates.TemplateResponse(
        request,
        "import_center.html",
        _import_context(request, result=result, auto_start_notice=auto_start_notice,
                        selected_profile=(profile_id or "").strip()),
    )
