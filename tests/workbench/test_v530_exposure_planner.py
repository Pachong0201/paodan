"""V5.3 回归测试：高价值邮件曝光方案设计模块（题材匹配、人群、渠道、形式、导出、AI定制）。"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database
from app.workbench import disclosure_ai, exposure_planner


def _seed(db_path: Path, email_id: str, subject: str, priority: str, score: float,
          track: str, pol_cats: list[str], gov_cats: list[str],
          review_status: str = "PRIORITY", public_status: str = "UNPUBLIC") -> None:
    with Database(db_path) as db:
        db.conn.execute(
            "INSERT INTO emails (email_id, message_id, sender, subject, body_text, processed_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (email_id, f"<{email_id}@example.test>", "tip@example.test", subject, "测试正文", "2026-12-24T08:00:00+00:00"),
        )
        db.conn.execute(
            "INSERT INTO scores (email_id, final_score, priority, primary_track, unified_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (email_id, score, priority, track, json.dumps({
                "political_categories": pol_cats,
                "governance_categories": gov_cats,
                "summary": f"{subject} 摘要",
            }, ensure_ascii=False)),
        )
        db.conn.execute(
            "INSERT INTO review_queue (email_id, summary_zh, verification_targets) VALUES (?, ?, ?)",
            (email_id, f"{subject} 摘要", "[]"),
        )
        db.conn.execute(
            "INSERT INTO dashboard_reviews (email_id, review_status, editor_note, reviewed_at, updated_at, created_at, public_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (email_id, review_status, "", "2026-12-24T08:00:00+00:00", "2026-12-24T08:00:00+00:00", "2026-12-24T08:00:00+00:00", public_status),
        )
        db.conn.commit()


def test_exposure_plan_matches_categories_and_exports_md(tmp_path):
    db_path = tmp_path / "exp.db"
    staging = tmp_path / "staging"
    with Database(db_path):
        pass
    _seed(db_path, "e1", "标案围标独厚特定厂商", "S", 91.0, "POLITICAL", ["A06", "A09"], [])
    _seed(db_path, "e2", "急诊塞车与危险路口隐患", "A", 78.0, "GOVERNANCE", [], ["G06", "G07"])

    app = create_app(db_path=str(db_path), import_staging_root=str(staging))
    client = TestClient(app)

    r = client.get("/exposure?scope=RECOMMENDED")
    assert r.status_code == 200
    assert "贪腐采购与官商利益" in r.text
    assert "医疗等候、交通安全与治安警政" in r.text
    assert "高敏感人群" in r.text
    assert "最合适曝光渠道" in r.text
    assert "最合适曝光形式" in r.text

    # 按题材过滤
    r_filt = client.get("/exposure?scope=RECOMMENDED&profile=medical_traffic_safety")
    assert r_filt.status_code == 200
    assert "急诊塞车" in r_filt.text
    assert "标案围标" not in r_filt.text

    # 导出 Markdown
    exp = client.get("/exposure/export?scope=RECOMMENDED")
    assert exp.status_code == 200
    assert "高价值爆料曝光方案汇总" in exp.text
    assert "推进节奏" in exp.text
    assert "风险与合规提醒" in exp.text

    # 单篇导出
    single_exp = client.get("/exposure/export?email_id=e1")
    assert single_exp.status_code == 200
    assert "标案围标" in single_exp.text
    assert "急诊塞车" not in single_exp.text


def test_exposure_ai_hotspot_timing_persistence_and_batch(tmp_path, monkeypatch):
    from app.storage.migrations import SCHEMA_VERSION

    db_path = tmp_path / "exp_ai.db"
    staging = tmp_path / "staging"
    with Database(db_path) as db:
        ver = db.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert ver == SCHEMA_VERSION and ver >= 8
    _seed(db_path, "e1", "光电开发疑似利益输送", "S", 90.0, "POLITICAL", ["A05"], [])
    with Database(db_path) as db:
        db.conn.execute(
            "UPDATE emails SET body_text=? WHERE email_id='e1'",
            ("内部预算3200万异常，请联络0911-222-333或secret@example.test",),
        )
        db.conn.commit()
    _seed(db_path, "e2", "电价调涨下的基层供电争议", "A", 80.0, "GOVERNANCE", [], ["G08"])

    app = create_app(db_path=str(db_path), import_staging_root=str(staging))
    client = TestClient(app)

    monkeypatch.setattr(exposure_planner, "resolve_ai_disclosure_endpoint", lambda db_path=None: {
        "available": True, "profile_id": "custom", "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini", "api_key": "test-key", "message": "",
    })

    captured = []

    def fake_post(url, headers=None, json=None, timeout=60):
        import json as _json
        captured.append(json)
        m = MagicMock()
        m.status_code = 200
        m.json.return_value = {
            "choices": [{
                "message": {
                    "content": _json.dumps({
                        "timing_verdict": "RIDE_HOTSPOT",
                        "timing_label": "建议借势当下热点",
                        "timing_window": "建议明早 08:30 趁立院能源预算质询前首发",
                        "opinion_assessment": "近期电价与绿能补贴争议处于舆论高点，公众对能源公帑去向极度敏感。",
                        "hotspot_hook": "借势本周立法院审查能源预算议程，将个案嵌入公共电价负担讨论。",
                        "headlines": ["光电开发案疑点重重", "地方能源补贴流向何方"],
                        "sensitive_audiences": ["在地农渔民", "纳税上班族"],
                        "channels": ["调查媒体首发", "立院党团联合质询"],
                        "formats": ["关系图解长文", "90秒预算拆解短视频"],
                        "action_plan": "首日抛证据，次日追问主管机关，后续盯审计立案。",
                        "risk_mitigation": "提前完成股权双源核对，严防对方以商业秘密名义转移焦点。",
                    }, ensure_ascii=False)
                }
            }]
        }
        return m

    monkeypatch.setattr(exposure_planner.requests, "post", fake_post)
    hotspot_txt = "本周立法院审能源预算，近期电价与绿能补贴讨论热度高"
    resp = client.post("/emails/e1/exposure/ai", data={
        "csrf_token": app.state.csrf_token,
        "hotspot_context": hotspot_txt,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["model"] == "gpt-4o-mini"
    assert body["timing_verdict"] == "RIDE_HOTSPOT"
    assert "立院能源预算质询" in body["timing_window"]
    assert "电价与绿能补贴" in body["opinion_assessment"]

    # 发送给外部模型的内容必须包含热点背景且已脱敏
    sent_str = json.dumps(captured[0], ensure_ascii=False)
    assert "立法院审能源预算" in sent_str
    assert "0911-222-333" not in sent_str
    assert "secret@example.test" not in sent_str

    # 刷新页面后应直接渲染已持久化的 AI 评估与记忆的热点输入框
    page_html = client.get("/exposure?scope=RECOMMENDED").text
    assert hotspot_txt in page_html
    assert "建议借势当下热点" in page_html
    assert "立院能源预算质询" in page_html

    # 导出 Markdown 必须包含 AI 综合研判（时机、舆论、风险对冲）
    md = client.get("/exposure/export?email_id=e1").text
    assert "AI 综合曝光研判" in md
    assert "建议借势当下热点" in md
    assert "社会热点与舆论动向研判" in md
    assert "舆论反噬与合规对冲" in md

    # 批量接口只评估尚未生成 AI 方案的 e2
    batch = client.post("/exposure/ai-batch", data={
        "csrf_token": app.state.csrf_token,
        "scope": "RECOMMENDED",
        "hotspot_context": hotspot_txt,
    })
    assert batch.status_code == 200
    bdata = batch.json()
    assert bdata["generated"] == 1
    assert bdata["results"][0]["email_id"] == "e2"

