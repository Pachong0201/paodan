"""V5.2 回归测试：误判反馈闭环 + AI 公开性复核 + 上传实时进度条。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database
from app.storage.migrations import SCHEMA_VERSION
from app.workbench import disclosure_ai


def _seed_email(db_path: Path, email_id: str, subject: str, body: str,
                priority: str = "A", score: float = 82.0, summary: str = "摘要内容") -> None:
    with Database(db_path) as db:
        db.conn.execute(
            "INSERT INTO emails (email_id, message_id, sender, subject, body_text, processed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (email_id, f"<{email_id}@example.test>", "tipster@example.test", subject, body, "2026-12-24T08:00:00+00:00"),
        )
        db.conn.execute(
            "INSERT INTO scores (email_id, final_score, priority, primary_track, unified_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (email_id, score, priority, "POLITICAL", json.dumps({"summary": summary}, ensure_ascii=False)),
        )
        db.conn.execute(
            "INSERT INTO review_queue (email_id, summary_zh, verification_targets) VALUES (?, ?, ?)",
            (email_id, summary, "[]"),
        )
        db.conn.commit()


def _create_test_client(tmp_path: Path):
    db_path = tmp_path / "workbench.db"
    staging = tmp_path / "staging"
    with Database(db_path):
        pass
    app = create_app(db_path=str(db_path), import_staging_root=str(staging))
    return TestClient(app), app, db_path


def test_migration_007_schema(tmp_path):
    db_path = tmp_path / "mig.db"
    with Database(db_path) as db:
        ver = db.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert ver == SCHEMA_VERSION and ver >= 7
        cols = {r[1] for r in db.conn.execute("PRAGMA table_info(dashboard_reviews)").fetchall()}
        assert {"ai_disclosure_status", "ai_disclosure_note", "ai_disclosure_model", "ai_disclosure_at"} <= cols
        tbl = db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='feedback_samples'"
        ).fetchone()
        assert tbl is not None


def test_feedback_loop_auto_capture_update_export_delete(tmp_path):
    client, app, db_path = _create_test_client(tmp_path)
    _seed_email(db_path, "fp1", "促销广告联系0912-345-678", "纯促销内容", priority="A", score=80.0)
    _seed_email(db_path, "fn1", "重大标案异常凭证", "内部核销表附件", priority="C", score=52.0)

    # 高分误报自动入库（携带归因标签）
    r1 = client.post("/emails/fp1/review", data={
        "csrf_token": app.state.csrf_token,
        "status": "FALSE_POSITIVE",
        "reason_tag": "NOISE_MISSED",
        "editor_note": "广告信未拦住",
    })
    assert r1.status_code == 200

    # 低分漏报自动入库
    r2 = client.post("/emails/fn1/review", data={
        "csrf_token": app.state.csrf_token,
        "status": "PRIORITY",
        "editor_note": "含具体付款明细",
    })
    assert r2.status_code == 200

    page = client.get("/feedback")
    assert page.status_code == 200
    assert "高分误报（FP）" in page.text
    assert "低分漏报（FN）" in page.text
    assert "广告/垃圾/推广未拦截" in page.text
    # 脱敏确认：手机号不应原样出现
    assert "0912-345-678" not in page.text

    # 更新 fn1 的归因标签
    u = client.post("/feedback/fn1", data={
        "csrf_token": app.state.csrf_token,
        "reason_tag": "MISSED_EVIDENCE",
        "editor_note": "附件金额未识别",
    })
    assert u.status_code == 200

    # 导出 JSONL 与 JSON
    exp_jsonl = client.get("/feedback/export?format=jsonl")
    assert exp_jsonl.status_code == 200
    rows = [json.loads(line) for line in exp_jsonl.text.strip().splitlines() if line.strip()]
    assert len(rows) == 2
    assert {r["feedback_type"] for r in rows} == {"FALSE_POSITIVE", "FALSE_NEGATIVE"}
    assert all("0912-345-678" not in r["subject_snapshot"] for r in rows)

    exp_json = client.get("/feedback/export?format=json&feedback_type=FALSE_POSITIVE")
    assert exp_json.status_code == 200
    fp_only = json.loads(exp_json.text)
    assert len(fp_only) == 1 and fp_only[0]["email_id"] == "fp1"

    # 删除样本
    d = client.post("/feedback/fp1/delete", data={"csrf_token": app.state.csrf_token})
    assert d.status_code == 200
    assert len(json.loads(client.get("/feedback/export?format=json").text)) == 1


def test_ai_disclosure_check_single_and_batch(tmp_path, monkeypatch):
    client, app, db_path = _create_test_client(tmp_path)
    _seed_email(
        db_path, "d1", "市政标案新线索",
        "联系邮箱 leak@example.test 电话 0911-222-333，附新流水说明。",
        priority="S", score=92.0, summary="标案疑有围标",
    )
    client.post("/emails/d1/review", data={
        "csrf_token": app.state.csrf_token,
        "status": "PRIORITY",
        "editor_note": "值得跟进",
    })

    # 未配置 API Key 时返回 400 友好提示
    monkeypatch.setattr(disclosure_ai, "resolve_ai_disclosure_endpoint", lambda db_path=None: {
        "available": False, "profile_id": "", "base_url": "", "model": "", "api_key": "",
        "message": "尚未配置可用的 LLM API",
    })
    err_resp = client.post("/emails/d1/disclosure/ai-check", data={"csrf_token": app.state.csrf_token})
    assert err_resp.status_code == 400
    assert "尚未配置" in err_resp.json()["detail"]

    # Mock 可用 API 并验证脱敏、结果持久化且不覆盖人工 public_status
    captured_payloads = []

    def fake_post(url, headers=None, json=None, timeout=45):
        import json as _json
        captured_payloads.append({"url": url, "headers": headers, "json": json})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{
                "message": {
                    "content": _json.dumps({
                        "suggested_status": "PARTIAL_NEW",
                        "confidence": "HIGH",
                        "reason": "事件曾有讨论，但本信提供新流水证据，建议进一步核实。",
                        "check_points": ["核对流水日期", "比对标案公告"],
                        "search_queries": ["市政标案 围标"],
                    }, ensure_ascii=False)
                }
            }]
        }
        return mock_resp

    monkeypatch.setattr(disclosure_ai, "resolve_ai_disclosure_endpoint", lambda db_path=None: {
        "available": True, "profile_id": "custom", "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini", "api_key": "test-key", "message": "",
    })
    monkeypatch.setattr(disclosure_ai.requests, "post", fake_post)

    single = client.post("/emails/d1/disclosure/ai-check", data={"csrf_token": app.state.csrf_token})
    assert single.status_code == 200
    data = single.json()
    assert data["ai_disclosure_status"] == "PARTIAL_NEW"
    assert data["ai_disclosure_model"] == "gpt-4o-mini"
    assert "新流水证据" in data["ai_disclosure_note"]

    # 发送给外部模型的正文必须已脱敏
    sent_text = json.dumps(captured_payloads[0]["json"], ensure_ascii=False)
    assert "leak@example.test" not in sent_text
    assert "0911-222-333" not in sent_text

    # 人工 public_status 未被覆盖（仍为 UNCHECKED）
    rev = client.get("/api/reviews/d1").json()
    assert rev["public_status"] == "UNCHECKED"

    # 批量复核接口
    batch = client.post("/disclosure/ai-check-batch", data={"csrf_token": app.state.csrf_token, "limit": "5"})
    assert batch.status_code == 200
    assert batch.json()["checked"] == 1

    # /disclosure 页面渲染包含 AI 建议与按钮
    html = client.get("/disclosure").text
    assert "AI 公开性复核" in html
    assert "AI 批量复核待查" in html
    assert "一键采纳此判断" in html


def test_import_page_has_live_upload_progress_bar(tmp_path):
    client, _, _ = _create_test_client(tmp_path)
    html = client.get("/import").text
    assert 'id="import-progress-box"' in html
    assert 'id="import-progress-fill"' in html
    assert 'id="import-progress-pct"' in html
    assert 'id="import-cancel-btn"' in html
    assert 'name="files"' in html
    assert "multiple" in html
