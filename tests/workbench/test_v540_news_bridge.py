"""V5.4 端到端测试：RackNerd 只读 SQLite 桥接服务 <-> 工作台公开性核验 & 热点同步。"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database
from app.workbench import disclosure_ai, exposure_planner


def _load_bridge_module():
    bridge_path = Path(__file__).resolve().parents[2] / "services" / "news_bridge" / "news_bridge.py"
    spec = importlib.util.spec_from_file_location("paodan_news_bridge", str(bridge_path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_mock_news_sqlite(db_path: Path) -> None:
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE news_articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            media TEXT NOT NULL,
            url TEXT NOT NULL,
            published_at TEXT NOT NULL
        )"""
    )
    rows = [
        (
            "某市校园光电二期标案疑云 议员质疑厂商资格临时修改",
            "市议会今日针对校园屋顶光电二期 3200 万标案展开质询，宏光能源公司得标过程引发关注。",
            "联合报",
            "https://news.example.test/solar-01",
            now_iso,
        ),
        (
            "立法院本周续审能源预算 电价补贴争议持续延烧",
            "立法院经济委员会审查能源预算，电价调涨与绿能补贴流向成为朝野攻防焦点。",
            "中央社",
            "https://news.example.test/energy-02",
            now_iso,
        ),
        (
            "电价调涨冲击民生 中小企业呼吁公开能源预算明细",
            "多个工商团体针对电价调涨与能源预算透明度发声。",
            "中时新闻网",
            "https://news.example.test/energy-03",
            now_iso,
        ),
        (
            "周末气象预报 全台多云到晴适合出游",
            "气象署表示本周末天气稳定。",
            "民视新闻",
            "https://news.example.test/weather-04",
            now_iso,
        ),
    ]
    conn.executemany(
        "INSERT INTO news_articles (title, content, media, url, published_at) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def _seed_workbench_email(db_path: Path) -> None:
    with Database(db_path) as db:
        db.conn.execute(
            "INSERT INTO emails (email_id, message_id, sender, subject, body_text, processed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "e1",
                "<e1@example.test>",
                "tip@example.test",
                "校园光电二期标案宏光能源内幕",
                "预算3200万异常，联系0912-345-678或tip@example.test",
                "2026-12-24T08:00:00+00:00",
            ),
        )
        db.conn.execute(
            "INSERT INTO scores (email_id, final_score, priority, primary_track, unified_json) "
            "VALUES (?, ?, ?, ?, ?)",
            ("e1", 90.0, "S", "POLITICAL", json.dumps({"political_categories": ["A05", "A06"], "summary": "光电标案异常"}, ensure_ascii=False)),
        )
        db.conn.execute(
            "INSERT INTO review_queue (email_id, summary_zh, verification_targets) VALUES (?, ?, ?)",
            ("e1", "光电标案异常", "[]"),
        )
        db.conn.execute(
            "INSERT INTO dashboard_reviews (email_id, review_status, editor_note, reviewed_at, updated_at, created_at, public_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("e1", "PRIORITY", "重点追踪", "2026-12-24T08:00:00+00:00", "2026-12-24T08:00:00+00:00", "2026-12-24T08:00:00+00:00", "UNCHECKED"),
        )
        db.conn.commit()


def test_racknerd_bridge_end_to_end(tmp_path, monkeypatch):
    bridge_mod = _load_bridge_module()
    news_db = tmp_path / "racknerd_news.db"
    _make_mock_news_sqlite(news_db)

    token = "test-racknerd-secret-token-123"
    store = bridge_mod.NewsSQLiteStore(news_db)
    server = bridge_mod.create_server(store, host="127.0.0.1", port=0, token=token)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        wb_db = tmp_path / "workbench.db"
        staging = tmp_path / "staging"
        with Database(wb_db):
            pass
        _seed_workbench_email(wb_db)

        app = create_app(db_path=str(wb_db), import_staging_root=str(staging))
        client = TestClient(app)
        csrf = app.state.csrf_token
        bridge_url = f"http://127.0.0.1:{port}"

        # 1. 错误 Token 必须被 401 拦截
        bad_test = client.post("/settings/news-bridge/test", data={
            "csrf_token": csrf,
            "base_url": bridge_url,
            "token": "wrong-token",
        })
        assert bad_test.status_code == 400
        assert "401" in bad_test.json()["detail"]

        # 2. 保存配置并测试连接成功
        save_resp = client.post("/settings/news-bridge", data={
            "csrf_token": csrf,
            "base_url": bridge_url,
            "token": token,
            "enabled": "1",
        }, follow_redirects=False)
        assert save_resp.status_code == 303

        ok_test = client.post("/settings/news-bridge/test", data={"csrf_token": csrf})
        assert ok_test.status_code == 200
        hdata = ok_test.json()
        assert hdata["ok"] is True
        assert hdata["table"] == "news_articles"
        assert hdata["total_articles"] == 4

        # 3. 第 4 步公开性审查：直接检索 RackNerd 新闻库（且敏感信息被剥离）
        search_resp = client.post("/emails/e1/disclosure/news-search", data={
            "csrf_token": csrf,
            "q": "校园光电 宏光能源 0912-345-678 tip@example.test",
            "days": "90",
        })
        assert search_resp.status_code == 200
        sdata = search_resp.json()
        assert "0912-345-678" not in sdata["query"]
        assert "tip@example.test" not in sdata["query"]
        assert sdata["total_hits"] >= 1
        assert "校园光电" in sdata["articles"][0]["title"]
        assert sdata["articles"][0]["source"] == "联合报"

        # 4. AI 公开性复核自动带入 RackNerd 新闻库检索命中
        captured_disc = []

        def fake_disc_post(url, headers=None, json=None, timeout=45):
            import json as _json
            captured_disc.append(json)
            m = MagicMock()
            m.status_code = 200
            m.json.return_value = {"choices": [{"message": {"content": _json.dumps({
                "suggested_status": "PARTIAL_NEW",
                "confidence": "HIGH",
                "reason": "RackNerd 新闻库显示联合报已提及该标案，但本邮件含额外内部线索。",
                "check_points": ["比对联合报原报道"],
                "search_queries": ["校园光电 宏光能源"],
            }, ensure_ascii=False)}}]}
            return m

        monkeypatch.setattr(disclosure_ai, "resolve_ai_disclosure_endpoint", lambda db_path=None: {
            "available": True, "profile_id": "custom", "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini", "api_key": "sk-mock", "message": "",
        })
        monkeypatch.setattr(disclosure_ai.requests, "post", fake_disc_post)

        ai_disc = client.post("/emails/e1/disclosure/ai-check", data={"csrf_token": csrf})
        assert ai_disc.status_code == 200
        adata = ai_disc.json()
        assert adata["news_bridge_checked"] is True
        assert adata["news_hits_count"] >= 1
        sent_disc = json.dumps(captured_disc[0], ensure_ascii=False)
        assert "RackNerd 实时新闻库" in sent_disc
        assert "联合报" in sent_disc

        # 5. 曝光方案：从 RackNerd 新闻库同步近 72h 热点，并自动喂给 AI 曝光方案
        sync_resp = client.post("/exposure/sync-hotspots", data={"csrf_token": csrf, "hours": "72"})
        assert sync_resp.status_code == 200
        hs = sync_resp.json()
        assert hs["article_count"] == 4
        assert "能源预算" in hs["summary_text"] or "电价调涨" in hs["summary_text"]

        exp_html = client.get("/exposure?scope=APPROVED").text
        assert "从新闻库同步近 72h 热点" in exp_html
        assert hs["summary_text"][:15] in exp_html

        captured_exp = []

        def fake_exp_post(url, headers=None, json=None, timeout=60):
            import json as _json
            captured_exp.append(json)
            m = MagicMock()
            m.status_code = 200
            m.json.return_value = {"choices": [{"message": {"content": _json.dumps({
                "timing_verdict": "RIDE_HOTSPOT",
                "timing_label": "建议借势当下热点",
                "timing_window": "趁本周立院能源预算审查期间发布",
                "opinion_assessment": "新闻库热点显示电价与能源预算正处舆论风口。",
                "hotspot_hook": "关联能源预算审查",
                "headlines": ["校园光电标案疑云"],
                "sensitive_audiences": ["纳税上班族"],
                "channels": ["深度调查媒体"],
                "formats": ["长图文"],
                "action_plan": "首日抛证，次日追问。",
                "risk_mitigation": "双源核验。",
            }, ensure_ascii=False)}}]}
            return m

        monkeypatch.setattr(exposure_planner, "resolve_ai_disclosure_endpoint", lambda db_path=None: {
            "available": True, "profile_id": "custom", "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini", "api_key": "sk-mock", "message": "",
        })
        monkeypatch.setattr(exposure_planner.requests, "post", fake_exp_post)

        exp_ai = client.post("/emails/e1/exposure/ai", data={"csrf_token": csrf, "hotspot_context": ""})
        assert exp_ai.status_code == 200
        sent_exp = json.dumps(captured_exp[0], ensure_ascii=False)
        assert "新闻库" in sent_exp
    finally:
        server.shutdown()
        server.server_close()
