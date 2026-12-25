"""V6.0 JobRunner：支持 Tier 1 并发执行、失败项一键续跑、完成后自动事件聚类。"""
from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..paths import user_data_root
from ..storage.database import Database
from .event_clustering import rebuild_event_cases
from .job_repository import WorkbenchRepository
from .models import JobRuntimeConfig
from .pipeline_factory import PipelineFactory

logger = logging.getLogger(__name__)


class JobRunnerError(RuntimeError):
    pass


class JobRunner:
    def __init__(self, db_path: str | Path, staging_root: str | Path | None = None):
        self.db_path = str(db_path)
        self.staging_root = Path(staging_root) if staging_root else (user_data_root() / "data" / "import_staging")
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paodan-job")
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    def recover_on_startup(self) -> int:
        with Database(self.db_path) as db:
            repo = WorkbenchRepository(db.conn)
            return repo.recover_interrupted_jobs()

    def start_job(self, import_id: str, runtime_config: JobRuntimeConfig) -> str:
        with self._lock:
            with Database(self.db_path) as db:
                repo = WorkbenchRepository(db.conn)
                try:
                    # 原子校验 batch.status == READY、防重复启动、写 Job + Items、
                    # READY→PROCESSING；单 worker 锁只是额外保护，不是唯一保护。
                    job_id = repo.start_job_for_batch(import_id, runtime_config)
                except ValueError as exc:
                    raise JobRunnerError(str(exc)) from exc
        self.executor.submit(self._run_job, job_id, import_id, runtime_config)
        return job_id

    def retry_failed_job(self, job_id: str) -> str:
        """仅针对失败/未完成项创建续跑任务，跳过已完成和重复邮件。"""
        with self._lock:
            with Database(self.db_path) as db:
                repo = WorkbenchRepository(db.conn)
                old_job = repo.get_job(job_id)
                if old_job is None:
                    raise JobRunnerError("原任务不存在")
                if old_job.get("status") in ("PENDING", "RUNNING", "CANCEL_REQUESTED"):
                    raise JobRunnerError("该任务仍在运行中，无法重试")
                import_id = str(old_job.get("import_id") or "")
                items = repo.list_job_items(job_id)
                retry_file_ids = [
                    int(it["import_file_id"])
                    for it in items
                    if it.get("status") in ("FAILED", "PENDING", "RUNNING") and it.get("import_file_id")
                ]
                if not retry_file_ids:
                    raise JobRunnerError("该任务没有需要重试的失败或中断项")
                for fid in retry_file_ids:
                    db.conn.execute(
                        "UPDATE import_files SET status='accepted' WHERE id=? AND status != 'completed'",
                        (fid,),
                    )
                db.conn.commit()
                repo.refresh_batch_status(import_id)
                try:
                    rc_data = json.loads(old_job.get("runtime_config_json") or "{}")
                except Exception:
                    rc_data = {}
                runtime_config = JobRuntimeConfig.from_dict(rc_data)
                try:
                    new_job_id = repo.start_job_for_batch(import_id, runtime_config)
                except ValueError as exc:
                    raise JobRunnerError(str(exc)) from exc
        self.executor.submit(self._run_job, new_job_id, import_id, runtime_config)
        return new_job_id

    def request_cancel(self, job_id: str) -> None:
        with Database(self.db_path) as db:
            WorkbenchRepository(db.conn).request_cancel(job_id)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with Database(self.db_path) as db:
            return WorkbenchRepository(db.conn).get_job(job_id)

    # ------------------------------------------------------------------
    def _staged_path(self, import_id: str, f: Dict[str, Any]) -> Path:
        sha = str(f.get("source_sha256") or "")
        name = Path(str(f.get("stored_filename") or "message.eml")).name
        return self.staging_root / import_id / "files" / sha / name

    def _priority_counter(self, priority: str) -> str:
        return {"S": "s_count", "A": "a_count", "B": "b_count",
                "C": "c_count", "D": "d_count"}.get(str(priority or "").upper(), "d_count")

    def _process_one_file(
        self,
        *,
        job_id: str,
        import_id: str,
        f: Dict[str, Any],
        config,
        runtime_config: JobRuntimeConfig,
        db_lock: threading.Lock,
        shared_pipeline=None,
        shared_db: Optional[Database] = None,
    ) -> None:
        own_db = None
        try:
            if shared_db is not None and shared_pipeline is not None:
                db = shared_db
                pipeline = shared_pipeline
            else:
                own_db = Database(self.db_path)
                db = own_db
                pipeline = PipelineFactory.create(config, runtime_config, db=db)

            with db_lock:
                repo = WorkbenchRepository(db.conn)
                if repo.cancel_requested(job_id):
                    return
                job_item = repo.get_job_item_for_import_file(job_id, int(f.get("id") or 0))
                item_id = job_item.get("id") if job_item else None
                if job_item is None or int(job_item.get("import_file_id") or 0) != int(f.get("id") or 0):
                    repo.increment_job(job_id, "failed_count")
                    if item_id is not None:
                        repo.update_job_item(item_id, "FAILED", error_code="JOB_ITEM_MAPPING_MISMATCH")
                    return
                repo.update_job_item(item_id, "RUNNING", error_code="")
                repo.update_job_progress(job_id, Path(str(f.get("stored_filename") or "")).name)

            path = self._staged_path(import_id, f)
            try:
                rec = pipeline.process_file(path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Job %s 单封处理失败: %s", job_id, type(exc).__name__)
                with db_lock:
                    repo = WorkbenchRepository(db.conn)
                    repo.increment_job(job_id, "failed_count")
                    if item_id is not None:
                        repo.update_job_item(item_id, "FAILED", error_code=type(exc).__name__)
                return

            with db_lock:
                repo = WorkbenchRepository(db.conn)
                if rec is None:
                    repo.increment_job(job_id, "duplicate_count")
                    repo.mark_import_file_duplicate(f.get("id"))
                    if item_id is not None:
                        repo.update_job_item(item_id, "DUPLICATE", error_code="DUPLICATE")
                    return
                if getattr(rec, "error", ""):
                    repo.increment_job(job_id, "failed_count")
                    if item_id is not None:
                        repo.update_job_item(item_id, "FAILED", error_code="EML_PARSE_ERROR")
                    return
                priority = str(rec.score.priority if rec.score else "D")
                score = float(rec.score.final_score if rec.score else 0.0)
                repo.increment_job(job_id, "success_count")
                repo.increment_job(job_id, self._priority_counter(priority), count_processed=False)
                if item_id is not None:
                    repo.update_job_item(item_id, "COMPLETED", email_id=rec.email_id,
                                         priority=priority, final_score=score)
                repo.mark_import_file_completed(f.get("id"), rec.email_id)
                try:
                    db.execute("UPDATE analysis_runs SET job_id=? WHERE email_id=?",
                               (job_id, rec.email_id))
                except Exception:
                    pass
        finally:
            if own_db is not None:
                own_db.close()

    def _run_job(self, job_id: str, import_id: str, runtime_config: JobRuntimeConfig) -> None:
        db = Database(self.db_path)
        repo = WorkbenchRepository(db.conn)
        db_lock = threading.Lock()
        try:
            repo.set_job_status(job_id, "RUNNING")
            config = PipelineFactory.load_rule_config()
            files: List[Dict[str, Any]] = repo.list_ready_files(import_id)
            workers = 1
            if runtime_config.llm_enabled and runtime_config.llm_mode == "api":
                workers = max(1, min(int(getattr(runtime_config, "llm_concurrency", 3) or 3), 6))

            if workers <= 1 or len(files) <= 1:
                pipeline = PipelineFactory.create(config, runtime_config, db=db)
                for f in files:
                    if repo.cancel_requested(job_id):
                        repo.set_job_status(job_id, "CANCELLED")
                        repo.refresh_batch_status(import_id)
                        return
                    self._process_one_file(
                        job_id=job_id, import_id=import_id, f=f,
                        config=config, runtime_config=runtime_config,
                        db_lock=db_lock, shared_pipeline=pipeline, shared_db=db,
                    )
            else:
                # 先校验 API 配置可用（避免多 worker 同时抛出初始化错）
                PipelineFactory.create(config, runtime_config, db=db)
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="paodan-tier1") as pool:
                    futures = [
                        pool.submit(
                            self._process_one_file,
                            job_id=job_id, import_id=import_id, f=f,
                            config=config, runtime_config=runtime_config,
                            db_lock=db_lock,
                        )
                        for f in files
                    ]
                    for fut in as_completed(futures):
                        fut.result()

            if repo.cancel_requested(job_id):
                repo.set_job_status(job_id, "CANCELLED")
                repo.refresh_batch_status(import_id)
                return
            repo.set_job_status(job_id, "COMPLETED")
            repo.refresh_batch_status(import_id)
            # Layer 2: 评分完成后自动执行事件聚类与群体投诉升格
            try:
                rebuild_event_cases(db.conn)
            except Exception as exc:  # noqa: BLE001
                logger.warning("事件聚类更新失败（不影响已完成评分）: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Job %s failed", job_id)
            try:
                repo.set_job_status(job_id, "FAILED", error=type(exc).__name__)
                repo.refresh_batch_status(import_id)
            except Exception:
                pass
        finally:
            db.close()
