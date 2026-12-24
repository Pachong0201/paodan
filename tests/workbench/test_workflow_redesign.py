# -*- coding: utf-8 -*-
"""V5.1 报社爆料筛选操作台五步工作流端到端与安全测试。"""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import time
import zipfile
from datetime import date
from email import policy
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database
from app.storage.migrations import SCHEMA_VERSION
from app.workbench.job_repository import WorkbenchRepository


def _eml(subject: str, body: str, sender: str = "secret.whistle@example.com") -> bytes:
    msg = EmailMessage(policy=policy.default)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = "tips@newsroom.local"
    msg["Message-ID"] = f"<wf-{abs(hash(subject + body))}@example.com>"
    msg.set_content(body)
    return msg.as_bytes()


def _zip_with_emails(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def test_migration_006_adds_disclosure_columns_and_preserves_data(tmp_path):
    db_path = tmp_path / "mig6.db"
    db = Database(db_path)
    today = date.today().isoformat()
    db.execute(
        "INSERT INTO emails(email_id, subject, processed_at) VALUES (?,?,?)",
        ("m1", "旧邮件", f"{today}T08:00:00"),
    )
    db.execute(
        """INSERT INTO dashboard_reviews
           (email_id, review_status, editor_note, reviewed_at, updated_at, created_at)
           VALUES (?,?,?,?,?,?)""",
        ("m1", "PRIORITY", "旧备注", f"{today}T08:10:00", f"{today}T08:10:00", f"{today}T08:10:00"),
    )
    db.close()

    # 模拟 V5.0（version 5）老库：重建无公开性列的 dashboard_reviews
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE dashboard_reviews RENAME TO dashboard_reviews_new")
    conn.execute(
        """CREATE TABLE dashboard_reviews (
            email_id TEXT PRIMARY KEY,
            review_status TEXT NOT NULL DEFAULT 'UNREVIEWED',
            editor_note TEXT NOT NULL DEFAULT '',
            reviewed_at TEXT,
            updated_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(email_id) REFERENCES emails(email_id)
        )"""
    )
    conn.execute(
        """INSERT INTO dashboard_reviews(email_id, review_status, editor_note, reviewed_at, updated_at, created_at)
           SELECT email_id, review_status, editor_note, reviewed_at, updated_at, created_at
           FROM dashboard_reviews_new"""
    )
    conn.execute("DROP TABLE dashboard_reviews_new")
    conn.execute("DELETE FROM schema_version WHERE version>=6")
    conn.execute("DELETE FROM schema_migrations WHERE version>=6")
    conn.commit()
    conn.close()

    create_app(db_path, import_staging_root=tmp_path / "staging")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    ver = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    row = conn.execute("SELECT * FROM dashboard_reviews WHERE email_id='m1'").fetchone()
    conn.close()
    assert ver == SCHEMA_VERSION and ver >= 6
    assert row["review_status"] == "PRIORITY"
    assert row["editor_note"] == "旧备注"
    assert row["public_status"] == "UNCHECKED"
    assert row["public_evidence_note"] == ""


def test_import_auto_start_redirects_to_job_and_completes(tmp_path):
    db_path = tmp_path / "auto.db"
    Database(db_path).close()
    app = create_app(db_path, import_staging_root=tmp_path / "staging")
    client = TestClient(app)

    zdata = _zip_with_emails([
        ("01/tip.eml", _eml("某标案疑似围标", "采购收贿 80万元 银行流水 检举")),
    ])
    resp = client.post(
        "/import",
        data={
            "csrf_token": app.state.csrf_token,
            "auto_start": "1",
            "profile_id": "template",
        },
        files=[("files", ("tips.zip", zdata, "application/zip"))],
        follow_redirects=False,
    )
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert loc.startswith("/jobs/JOB-")
    job_id = loc.split("/")[-1]
    for _ in range(80):
        st = client.get(f"/jobs/{job_id}/status").json()
        if st["status"] in ("COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED"):
            break
        time.sleep(0.1)
    assert st["status"] == "COMPLETED"
    assert st["success_count"] == 1
    assert client.get(loc).status_code == 200
    assert client.get("/jobs").status_code == 200


def _seed_workflow_db(tmp_path: Path):
    db_path = tmp_path / "wf.db"
    db = Database(db_path)
    today = date.today().isoformat()
    staging = tmp_path / "staging"
    staging.mkdir(parents=True, exist_ok=True)

    items = [
        ("wf_excl", "独家标案采购爆料", 92.0, "S", "POLITICAL", "王小明", "secret.tip@example.com", "独家正文", "PRIORITY", "已核实证据链", "UNPUBLIC", "主流媒体未见报道"),
        ("wf_part", "阳光市BOT案新汇款", 84.0, "A", "POLITICAL", "吴国雄", "src2@example.com", "新汇款正文", "VERIFIED", "有新汇款单", "PARTIAL_NEW", "2025年曾报道但新增流水"),
        ("wf_old", "大兴建设旧案转发", 78.0, "A", "POLITICAL", "陈大华", "src3@example.com", "旧案正文", "PRIORITY", "先通过待查", "PUBLIC_OLD", "已有多家报道"),
        ("wf_unrev", "尚未复核的高优邮件", 88.0, "A", "GOVERNANCE", "张三", "src4@example.com", "未复核正文", None, "", None, ""),
    ]
    for eid, subj, score, pri, track, person, sender, body, rstatus, note, pstatus, pnote in items:
        raw = _eml(subj, body, sender=sender)
        eml_path = tmp_path / f"{eid}.eml"
        eml_path.write_bytes(raw)
        db.execute(
            """INSERT INTO emails(email_id, subject, sender, body_text, source_path, raw_sha256, processed_at)
               VALUES (?,?,?,?,?,?,?)""",
            (eid, f"{subj} 0912345678", sender, body, str(eml_path), f"sha-{eid}", f"{today}T09:00:00"),
        )
        unified = {
            "political_categories": ["A06"] if track == "POLITICAL" else [],
            "governance_categories": ["G08"] if track == "GOVERNANCE" else [],
            "political_score": score if track == "POLITICAL" else 0,
            "governance_score": score if track == "GOVERNANCE" else 0,
            "primary_track": track,
            "evidence_stage": "EX" if eid == "wf_old" else "E1",
            "entities": [
                {"text": person, "type": "PERSON"},
                {"text": "大兴建设股份有限公司" if eid in ("wf_part", "wf_old") else "测试营造公司", "type": "COMPANY"},
            ],
            "risk_flags": ["N08"] if eid == "wf_old" else [],
        }
        db.execute(
            """INSERT INTO scores(email_id, final_score, priority, primary_track, governance_score, unified_json)
               VALUES (?,?,?,?,?,?)""",
            (eid, score, pri, track, score if track == "GOVERNANCE" else 0, json.dumps(unified, ensure_ascii=False)),
        )
        db.execute(
            "INSERT INTO review_queue(email_id, priority, final_score, subject, summary_zh, queued_at) VALUES (?,?,?,?,?,?)",
            (eid, pri, score, subj, f"摘要：{subj} secret.tip@example.com", f"{today}T09:00:00"),
        )
        if eid == "wf_old":
            db.execute(
                "INSERT INTO rule_matches(email_id, result_json, rule_score) VALUES (?,?,?)",
                (eid, json.dumps({"ex_present": True, "no_new_evidence": True, "entities": unified["entities"]}, ensure_ascii=False), 75.0),
            )
        if rstatus:
            db.execute(
                """INSERT INTO dashboard_reviews
                   (email_id, review_status, editor_note, reviewed_at, updated_at, created_at,
                    public_status, public_evidence_note, public_checked_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (eid, rstatus, note, f"{today}T10:00:00", f"{today}T10:00:00", f"{today}T10:00:00",
                 pstatus or "UNCHECKED", pnote or "", f"{today}T10:30:00" if pstatus else ""),
            )
    db.close()
    return create_app(db_path, import_staging_root=staging), db_path


def test_disclosure_page_filters_prechecks_privacy_and_no_network(tmp_path):
    app, _ = _seed_workflow_db(tmp_path)
    client = TestClient(app)

    with patch("requests.get", side_effect=AssertionError("network")) as rg, \
         patch("requests.post", side_effect=AssertionError("network")) as rp, \
         patch("httpx.get", side_effect=AssertionError("network")) as hg, \
         patch("httpx.post", side_effect=AssertionError("network")) as hp:
        r = client.get("/disclosure")
        assert r.status_code == 200
        html = r.text
        # 仅展示人工复核通过的 3 封，不含未复核
        assert "独家标案采购爆料" in html
        assert "阳光市BOT案新汇款" in html
        assert "大兴建设旧案转发" in html
        assert "尚未复核的高优邮件" not in html
        # 旧案库匹配与旧闻预警
        assert "系统公开性预警" in html
        assert "N08" in html
        assert "大兴建设股份有限公司" in html
        # 安全检索词不应残留 [REDACTED_PHONE] 占位符
        assert 'data-query="独家标案采购爆料 测试营造公司"' in html
        # 隐私保护：不得泄露发件人/电话
        assert "secret.tip@example.com" not in html
        assert "0912345678" not in html
        assert rg.call_count == 0 and rp.call_count == 0
        assert hg.call_count == 0 and hp.call_count == 0


def test_disclosure_post_validation_and_non_clobber(tmp_path):
    app, db_path = _seed_workflow_db(tmp_path)
    client = TestClient(app)
    token = app.state.csrf_token

    # CSRF & invalid status & missing email
    assert client.post("/emails/wf_excl/disclosure", data={"public_status": "UNPUBLIC"}).status_code == 403
    assert client.post(
        "/emails/wf_excl/disclosure",
        data={"public_status": "UNPUBLIC", "csrf_token": token},
        headers={"Origin": "http://evil.example.com"},
    ).status_code == 403
    assert client.post(
        "/emails/wf_excl/disclosure",
        data={"public_status": "INVALID", "csrf_token": token},
    ).status_code == 400
    assert client.post(
        "/emails/not-exist/disclosure",
        data={"public_status": "UNPUBLIC", "csrf_token": token},
    ).status_code == 404

    # 更新公开性状态不能覆盖原有 review_status 与 editor_note
    ok = client.post(
        "/emails/wf_excl/disclosure",
        data={
            "public_status": "PARTIAL_NEW",
            "public_evidence_note": "补充了新合同附件",
            "csrf_token": token,
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["public_status"] == "PARTIAL_NEW"
    assert body["public_evidence_note"] == "补充了新合同附件"

    # 再更新复核状态不能覆盖公开性状态
    ok2 = client.post(
        "/emails/wf_excl/review",
        data={"status": "VERIFIED", "editor_note": "终审通过", "csrf_token": token},
    )
    assert ok2.status_code == 200

    api = client.get("/api/reviews/wf_excl").json()
    assert api["review_status"] == "VERIFIED"
    assert api["editor_note"] == "终审通过"
    assert api["public_status"] == "PARTIAL_NEW"
    assert api["public_evidence_note"] == "补充了新合同附件"


def test_export_center_filters_recommended_and_selected_ids(tmp_path):
    app, _ = _seed_workflow_db(tmp_path)
    client = TestClient(app)

    r_rec = client.get("/export?scope=RECOMMENDED")
    assert r_rec.status_code == 200
    assert "独家标案采购爆料" in r_rec.text
    assert "阳光市BOT案新汇款" in r_rec.text
    assert "大兴建设旧案转发" not in r_rec.text

    r_all = client.get("/export?scope=ALL_APPROVED")
    assert r_all.status_code == 200
    assert "大兴建设旧案转发" in r_all.text

    # 导出推荐精选应自动排除 PUBLIC_OLD
    zresp = client.post(
        "/review/export",
        data={
            "csrf_token": app.state.csrf_token,
            "reviewed_status": "VERIFIED,PRIORITY",
            "public_filter": "RECOMMENDED",
        },
    )
    assert zresp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp.content)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        csv_text = zf.read("reviewed_emails.csv").decode("utf-8-sig")
        ids = {it["email_id"] for it in manifest["items"]}
        assert ids == {"wf_excl", "wf_part"}
        assert "public_status_label" in csv_text
        assert "未公开（独家）" in csv_text
        assert str(tmp_path) not in json.dumps(manifest)

    # 精确勾选单封导出
    zresp2 = client.post(
        "/review/export",
        data={
            "csrf_token": app.state.csrf_token,
            "reviewed_status": "VERIFIED,PRIORITY",
            "public_filter": "RECOMMENDED",
            "email_ids": ["wf_excl"],
        },
    )
    assert zresp2.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zresp2.content)) as zf:
        manifest2 = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert [it["email_id"] for it in manifest2["items"]] == ["wf_excl"]


def test_leads_page_and_reader_include_new_workflow_elements(tmp_path):
    app, _ = _seed_workflow_db(tmp_path)
    client = TestClient(app)

    leads = client.get("/leads")
    assert leads.status_code == 200
    assert "尚未复核的高优邮件" in leads.text
    assert "通过复核（进第 4 步）" in leads.text

    reader = client.get("/emails/wf_excl/reader")
    assert reader.status_code == 200
    assert "邮件正文" in reader.text
    assert "公开性审查" in reader.text
    assert "已核实证据链" in reader.text
    assert "secret.tip@example.com" not in reader.text
