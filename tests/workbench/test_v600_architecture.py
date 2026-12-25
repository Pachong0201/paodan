"""V6.0 四层漏斗架构升级端到端验证测试。

覆盖范围：
- Schema 迁移 009（event_cases / case_emails / review_audit_logs / claimed_by）
- Layer 1 保持不变（ZIP 主入口、OCR 默认关闭）
- Layer 2 事件聚类、近重复折叠、>=3 独立发件人群体投诉自动升格、Tier 2 深度模型路由、失败项断点续跑
- Layer 3 RackNerd 多库联合只读检索与热点聚合（MultiNewsSQLiteStore）
- Layer 4 误判样本动态 Few-shot 注入、规则回测沙盒、局域网协同编辑署名/认领锁/冲突接管/流转审计
"""
from __future__ import annotations

import importlib.util
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database
from app.storage.migrations import SCHEMA_VERSION
from app.workbench.disclosure_ai import resolve_ai_disclosure_endpoint
from app.workbench.event_clustering import list_event_cases, rebuild_event_cases
from app.workbench.feedback_calibrator import build_feedback_fewshot_block, run_feedback_backtest
from app.workbench.job_runner import JobRunner
from app.workbench.models import JobRuntimeConfig
from app.workbench.runtime_settings import (
    get_funnel_settings,
    set_custom_llm_settings,
    set_funnel_settings,
    set_selected_profile_id,
)


def _load_news_bridge_module():
    path = Path(__file__).resolve().parents[2] / "services" / "news_bridge" / "news_bridge.py"
    spec = importlib.util.spec_from_file_location("paodan_news_bridge_v6", str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _insert_email(
    conn: sqlite3.Connection,
    *,
    email_id: str,
    subject: str,
    sender: str,
    body_text: str,
    priority: str = "C",
    final_score: float = 42.0,
    primary_track: str = "GOVERNANCE",
    categories: list[str] | None = None,
    entities: list[str] | None = None,
) -> None:
    import json
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """INSERT INTO emails (email_id, subject, sender, date, body_text, processed_at)
           VALUES (?,?,?,?,?,?)""",
        (email_id, subject, sender, now, body_text, now),
    )
    unified = {
        "political_categories": [],
        "governance_categories": list(categories or ["G03"]),
        "summary": subject,
    }
    conn.execute(
        """INSERT INTO scores (email_id, final_score, priority, primary_track, unified_json)
           VALUES (?,?,?,?,?)""",
        (
            email_id,
            final_score,
            priority,
            primary_track,
            json.dumps(unified, ensure_ascii=False),
        ),
    )
    for ent in (entities or []):
        conn.execute(
            "INSERT INTO entities (email_id, entity_type, text) VALUES (?,?,?)",
            (email_id, "ORG", ent),
        )
    conn.commit()


def test_migration_009_and_layer1_no_ocr(tmp_path):
    db_path = tmp_path / "v6_schema.db"
    with Database(db_path) as db:
        ver = db.conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert ver == SCHEMA_VERSION and ver >= 9
        tables = {
            r[0]
            for r in db.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"event_cases", "case_emails", "review_audit_logs"}.issubset(tables)
        cols = {
            r[1] for r in db.conn.execute("PRAGMA table_info(dashboard_reviews)").fetchall()
        }
        assert {"claimed_by", "claimed_at"}.issubset(cols)

    cfg = JobRuntimeConfig()
    assert cfg.ocr_enabled is False
    assert cfg.llm_concurrency == 3


def test_layer2_event_clustering_near_dup_and_group_escalation(tmp_path):
    db_path = tmp_path / "v6_cases.db"
    with Database(db_path) as db:
        # 3 位独立发件人投诉同一标案/工程问题，单封均被压在 C 级（>=25分）
        _insert_email(
            db.conn,
            email_id="e_grp_1",
            subject="南部光电工程环评程序疑点与农地排水受阻",
            sender="citizen1@example.org",
            body_text="光辉绿能公司在台南七股光电案场施工导致农田积水，多户农民受损，请调查。",
            priority="C",
            final_score=48.0,
            entities=["光辉绿能公司", "七股光电案"],
        )
        _insert_email(
            db.conn,
            email_id="e_grp_2",
            subject="反映光辉绿能公司七股光电案农地排水积水问题",
            sender="citizen2@example.org",
            body_text="我们也是台南七股受灾农户，光辉绿能公司光电案场排水不良，向公所陈情未果。",
            priority="C",
            final_score=46.0,
            entities=["光辉绿能公司", "七股光电案"],
        )
        _insert_email(
            db.conn,
            email_id="e_grp_3",
            subject="七股光电案场光辉绿能公司施工造成排水受阻投诉",
            sender="citizen3@example.org",
            body_text="第三位里民证实光辉绿能公司在七股光电案施工违规填平水沟，已有里民联署。",
            priority="C",
            final_score=49.0,
            entities=["光辉绿能公司", "七股光电案"],
        )
        # 一封与 e_grp_1 高度近重复的改字重复投递
        _insert_email(
            db.conn,
            email_id="e_grp_dup",
            subject="南部光电工程环评程序疑点与农地排水受阻",
            sender="citizen1@example.org",
            body_text="光辉绿能公司在台南七股光电案场施工导致农田积水，多户农民受损，请调查！",
            priority="C",
            final_score=48.0,
            entities=["光辉绿能公司", "七股光电案"],
        )

        summary = rebuild_event_cases(db.conn)
        assert summary["total_emails"] == 4
        assert summary["total_cases"] == 1
        assert summary["escalated_cases"] == 1
        assert summary["near_duplicates"] >= 1

        cases, counts = list_event_cases(db.conn, view="ESCALATED")
        assert counts["ESCALATED"] == 1
        assert len(cases) == 1
        c = cases[0]
        assert c.escalated is True
        assert c.distinct_sender_count == 3
        assert c.case_priority in ("B", "A")
        assert c.near_duplicate_count >= 1

    app = create_app(db_path=str(db_path))
    client = TestClient(app)
    resp = client.get("/cases?view=ESCALATED")
    assert resp.status_code == 200
    assert "群体自动升格" in resp.text
    assert "光辉绿能公司" in resp.text

    rb = client.post("/cases/rebuild", data={"csrf_token": app.state.csrf_token})
    assert rb.status_code == 200
    assert rb.json()["escalated_cases"] == 1


def test_layer2_funnel_deep_model_routing_and_llm_test(tmp_path):
    db_path = tmp_path / "v6_funnel.db"
    with Database(db_path) as db:
        set_custom_llm_settings(
            db.conn,
            base_url="http://127.0.0.1:11434/v1",
            model="qwen2.5-7b-fast",
            api_key="dummy-local",
        )
        set_selected_profile_id(db.conn, "custom")
        set_funnel_settings(
            db.conn,
            deep_model="gpt-4o-flagship",
            llm_concurrency=4,
            feedback_fewshot_enabled=True,
        )
        funnel = get_funnel_settings(db.conn)
        assert funnel["deep_model"] == "gpt-4o-flagship"
        assert funnel["llm_concurrency"] == 4
        assert funnel["feedback_fewshot_enabled"] is True

    std = resolve_ai_disclosure_endpoint(db_path=db_path, tier="standard")
    deep = resolve_ai_disclosure_endpoint(db_path=db_path, tier="deep")
    assert std["available"] is True and std["model"] == "qwen2.5-7b-fast"
    assert deep["available"] is True and deep["model"] == "gpt-4o-flagship"
    assert deep["tier"] == "deep"

    app = create_app(db_path=str(db_path))
    client = TestClient(app)
    r_set = client.post(
        "/settings/funnel",
        data={
            "csrf_token": app.state.csrf_token,
            "deep_model": "claude-sonnet-4",
            "llm_concurrency": "5",
            "feedback_fewshot_enabled": "1",
        },
        follow_redirects=False,
    )
    assert r_set.status_code == 303
    assert "saved=funnel" in r_set.headers["location"]

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {"choices": [{"message": {"content": "OK"}}]}
    with patch("app.workbench.disclosure_ai.requests.post", return_value=fake_resp):
        r_test = client.post("/settings/llm/test", data={"csrf_token": app.state.csrf_token})
    assert r_test.status_code == 200
    payload = r_test.json()
    assert payload["ok"] is True
    assert payload["model"] == "qwen2.5-7b-fast"


def test_layer2_retry_failed_job_only_retries_failed_items(tmp_path):
    db_path = tmp_path / "v6_retry.db"
    staging_root = tmp_path / "staging"
    import_id = "imp_retry_01"

    eml1 = staging_root / import_id / "files" / "sha111" / "ok.eml"
    eml2 = staging_root / import_id / "files" / "sha222" / "bad.eml"
    eml1.parent.mkdir(parents=True, exist_ok=True)
    eml2.parent.mkdir(parents=True, exist_ok=True)
    eml1.write_text(
        "From: tip1@example.org\nSubject: 市政工程采购异常\nDate: Fri, 25 Dec 2026 01:00:00 +0000\n\n测试正文一\n",
        encoding="utf-8",
    )
    eml2.write_text(
        "From: tip2@example.org\nSubject: 农业补贴发放延迟\nDate: Fri, 25 Dec 2026 02:00:00 +0000\n\n测试正文二\n",
        encoding="utf-8",
    )

    with Database(db_path) as db:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.conn.execute(
            """INSERT INTO import_batches (import_id, source_type, total_files, accepted_files,
               duplicate_files, rejected_files, status, created_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (import_id, "eml", 2, 2, 0, 0, "COMPLETED", now),
        )
        cur1 = db.conn.execute(
            """INSERT INTO import_files (import_id, original_filename, stored_filename,
               source_sha256, size_bytes, status, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (import_id, "ok.eml", "ok.eml", "sha111", 100, "completed", now),
        )
        cur2 = db.conn.execute(
            """INSERT INTO import_files (import_id, original_filename, stored_filename,
               source_sha256, size_bytes, status, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (import_id, "bad.eml", "bad.eml", "sha222", 100, "failed", now),
        )
        fid1, fid2 = cur1.lastrowid, cur2.lastrowid
        db.conn.execute(
            """INSERT INTO analysis_jobs (job_id, import_id, status, llm_profile_id,
               runtime_config_json, total_count, processed_count, success_count, failed_count, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            ("job_old_01", import_id, "COMPLETED", "off", '{"llm_enabled": false, "ocr_enabled": false}', 2, 2, 1, 1, now),
        )
        db.conn.execute(
            """INSERT INTO job_items (job_id, import_file_id, filename, status)
               VALUES (?,?,?,?)""",
            ("job_old_01", fid1, "ok.eml", "COMPLETED"),
        )
        db.conn.execute(
            """INSERT INTO job_items (job_id, import_file_id, filename, status, error_code)
               VALUES (?,?,?,?,?)""",
            ("job_old_01", fid2, "bad.eml", "FAILED", "TimeoutError"),
        )
        db.conn.commit()

    runner = JobRunner(db_path=db_path, staging_root=staging_root)
    new_job_id = runner.retry_failed_job("job_old_01")
    for _ in range(80):
        j = runner.get_job(new_job_id)
        if j and j["status"] in ("COMPLETED", "FAILED"):
            break
        time.sleep(0.05)

    final_job = runner.get_job(new_job_id)
    assert final_job is not None
    assert final_job["status"] == "COMPLETED"
    assert final_job["total_count"] == 1
    assert final_job["success_count"] == 1


def test_layer3_racknerd_multi_db_store(tmp_path):
    nb = _load_news_bridge_module()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    db1 = tmp_path / "news_politics.db"
    with sqlite3.connect(str(db1)) as c1:
        c1.execute(
            "CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, source TEXT, url TEXT, published_at TEXT)"
        )
        c1.execute(
            "INSERT INTO articles (title, content, source, url, published_at) VALUES (?,?,?,?,?)",
            (
                "台电能源补助预算争议引发立院攻防",
                "立法院就台电光电补助与电价调整案激烈辩论。",
                "中央社",
                "https://news.example.org/a1",
                now_iso,
            ),
        )
        c1.commit()

    db2 = tmp_path / "news_local.db"
    with sqlite3.connect(str(db2)) as c2:
        c2.execute(
            "CREATE TABLE news_items (id INTEGER PRIMARY KEY, headline TEXT, summary TEXT, media TEXT, link TEXT, pub_time TEXT)"
        )
        c2.execute(
            "INSERT INTO news_items (headline, summary, media, link, pub_time) VALUES (?,?,?,?,?)",
            (
                "南部光电案场环评遭质疑 民团要求公开标案资料",
                "环团指出光电标案补助金额庞大，呼吁台电公开审标纪录。",
                "联合报",
                "https://news.example.org/b1",
                now_iso,
            ),
        )
        # 重复 URL 应被 MultiNewsSQLiteStore 自动去重
        c2.execute(
            "INSERT INTO news_items (headline, summary, media, link, pub_time) VALUES (?,?,?,?,?)",
            (
                "台电能源补助预算争议引发立院攻防",
                "重复转载内容",
                "转载站",
                "https://news.example.org/a1",
                now_iso,
            ),
        )
        c2.commit()

    store = nb.MultiNewsSQLiteStore([nb.NewsSQLiteStore(str(db1)), nb.NewsSQLiteStore(str(db2))])
    health = store.health()
    assert health["ok"] is True
    assert health["database_count"] == 2
    assert health["total_articles"] == 3

    res = store.search(query="光电 补助", days=30, limit=10)
    assert len(res["articles"]) == 2

    hs = store.hotspots(hours=72, limit=10)
    assert hs["database_count"] == 2
    assert hs["article_count"] >= 2
    assert "RackNerd" in hs["summary_text"]


def test_layer4_feedback_fewshot_backtest_and_team_collab(tmp_path, monkeypatch):
    db_path = tmp_path / "v6_layer4.db"
    with Database(db_path) as db:
        _insert_email(
            db.conn,
            email_id="e_fp_1",
            subject="我只是觉得物价太高好生气没有证据",
            sender="rant@example.org",
            body_text="随便发泄一下情绪，没有任何具体官员、公文或证据。",
            priority="B",
            final_score=65.0,
        )
        _insert_email(
            db.conn,
            email_id="e_collab_1",
            subject="卫生局医疗采购招投标疑涉图利",
            sender="whistle@example.org",
            body_text="附上标案编号与采购金额清单，请记者核查。",
            priority="A",
            final_score=80.0,
        )

    monkeypatch.setenv("PAODAN_TEAM_MODE", "1")
    app = create_app(db_path=str(db_path))
    client = TestClient(app)
    csrf = app.state.csrf_token

    # 1. 设置编辑署名
    r_ed = client.post("/collab/editor", data={"csrf_token": csrf, "editor_name": "林记者"})
    assert r_ed.status_code == 200
    assert r_ed.json()["editor_name"] == "林记者"

    # 2. 标为误报以沉淀 feedback_samples
    r_rev = client.post(
        "/emails/e_fp_1/review",
        data={
            "csrf_token": csrf,
            "status": "FALSE_POSITIVE",
            "editor_note": "纯情绪宣泄无事实线索",
            "reason_tag": "NO_EVIDENCE",
        },
    )
    assert r_rev.status_code == 200

    # 3. 检查动态 Few-shot 注入块 & 回测沙盒
    with Database(db_path) as db:
        fs_block = build_feedback_fewshot_block(db.conn)
        assert "本报社近期人工校准范例" in fs_block
        assert "纯情绪宣泄无事实线索" in fs_block

    r_bt = client.post("/feedback/backtest", data={"csrf_token": csrf})
    assert r_bt.status_code == 200
    bt = r_bt.json()
    assert bt["total"] == 1
    assert bt["fp_total"] == 1

    # 4. 协同认领锁：林记者认领 -> 王编辑尝试认领触发冲突 -> 王编辑强行接管 -> 释放 -> 审计日志可见
    c1 = client.post(
        "/emails/e_collab_1/claim",
        data={"csrf_token": csrf, "editor_name": "林记者"},
    )
    assert c1.status_code == 200
    assert c1.json()["ok"] is True and c1.json()["claimed_by"] == "林记者"

    c2 = client.post(
        "/emails/e_collab_1/claim",
        data={"csrf_token": csrf, "editor_name": "王编辑"},
    )
    assert c2.status_code == 200
    assert c2.json()["conflict"] is True and c2.json()["claimed_by"] == "林记者"

    c3 = client.post(
        "/emails/e_collab_1/claim",
        data={"csrf_token": csrf, "editor_name": "王编辑", "force": "1"},
    )
    assert c3.status_code == 200
    assert c3.json()["ok"] is True and c3.json()["claimed_by"] == "王编辑"

    c4 = client.post(
        "/emails/e_collab_1/claim/release",
        data={"csrf_token": csrf, "editor_name": "王编辑"},
    )
    assert c4.status_code == 200
    assert c4.json()["claimed_by"] == ""

    # 原文页应展示审稿流转记录
    reader_resp = client.get("/emails/e_collab_1/reader")
    assert reader_resp.status_code == 200
    assert "审稿流转记录" in reader_resp.text
    assert "林记者" in reader_resp.text
    assert "王编辑" in reader_resp.text

    # 5. 局域网模式同源 Origin 允许通过，但缺少 CSRF 仍被拒绝
    lan_ok = client.post(
        "/collab/editor",
        data={"csrf_token": csrf, "editor_name": "陈主编"},
        headers={"Host": "192.168.1.50:8765", "Origin": "http://192.168.1.50:8765"},
    )
    assert lan_ok.status_code == 200

    lan_no_csrf = client.post(
        "/collab/editor",
        data={"editor_name": "陈主编"},
        headers={"Host": "192.168.1.50:8765", "Origin": "http://192.168.1.50:8765"},
    )
    assert lan_no_csrf.status_code == 403


def test_layer3_tw_news_monitor_schema_v8_native(tmp_path):
    nb = _load_news_bridge_module()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db_path = tmp_path / "tw_news_v8.db"

    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id TEXT NOT NULL,
                source_name TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                published_at TEXT,
                fetched_at TEXT NOT NULL,
                position INTEGER NOT NULL,
                summary TEXT,
                delivery_eligible INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE article_texts (
                url TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                extractor TEXT NOT NULL,
                char_count INTEGER NOT NULL,
                content_sha256 TEXT NOT NULL,
                fetched_at TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE article_search USING fts5(
                url UNINDEXED, title, summary, body, tokenize='unicode61'
            );
            CREATE TABLE news_topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                topic TEXT NOT NULL,
                region TEXT,
                event_type TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE political_person (
                person_id TEXT PRIMARY KEY,
                canonical_name TEXT NOT NULL,
                party TEXT,
                person_category TEXT NOT NULL DEFAULT 'political'
            );
            CREATE TABLE social_post (
                post_id TEXT PRIMARY KEY,
                platform TEXT NOT NULL,
                person_id TEXT NOT NULL,
                published_at TEXT,
                first_seen_at TEXT NOT NULL,
                title TEXT,
                text TEXT,
                canonical_url TEXT,
                deleted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE event_reports (
                event_id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                title TEXT NOT NULL,
                level TEXT NOT NULL,
                score INTEGER NOT NULL,
                status TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                article_url TEXT NOT NULL,
                claim_type TEXT NOT NULL,
                quote TEXT NOT NULL,
                source_field TEXT NOT NULL,
                valid INTEGER NOT NULL,
                model TEXT NOT NULL,
                prompt_version TEXT NOT NULL
            );
            """
        )
        # 1. 繁体新闻，关键词「光電」「補助」仅出现在 article_texts 正文，且已入 FTS5
        conn.execute(
            """INSERT INTO articles (id, source_id, source_name, category, title, url, published_at, fetched_at, position, summary, delivery_eligible)
               VALUES (1, 'cna', '中央社', 'politics', '能源政策立院攻防 經濟部回應爭議', 'https://news.example.org/tw1', ?, ?, 1, '經濟部說明能源政策。', 1)""",
            (now_iso, now_iso),
        )
        body1 = "立法院針對南部光電標案與台電補助預算展開激烈質詢，在野黨質疑圖利特定廠商。"
        conn.execute(
            """INSERT INTO article_texts (url, text, extractor, char_count, content_sha256, fetched_at)
               VALUES ('https://news.example.org/tw1', ?, 'trafilatura', 40, 'sha1', ?)""",
            (body1, now_iso),
        )
        conn.execute(
            """INSERT INTO article_search(rowid, url, title, summary, body)
               VALUES (1, 'https://news.example.org/tw1', ?, ?, ?)""",
            (
                " ".join(nb._fts5_tokens("能源政策立院攻防 經濟部回應爭議")),
                " ".join(nb._fts5_tokens("經濟部說明能源政策。")),
                " ".join(nb._fts5_tokens(body1)),
            ),
        )
        # 2. 民调专题新闻
        conn.execute(
            """INSERT INTO articles (id, source_id, source_name, category, title, url, published_at, fetched_at, position, summary, delivery_eligible)
               VALUES (2, 'poll_tpo', '台灣民意基金會', 'poll', '最新國政民調出爐 賴清德聲望變動引關注', 'https://news.example.org/tw2', ?, ?, 2, '民調摘要。', 1)""",
            (now_iso, now_iso),
        )
        conn.execute(
            """INSERT INTO news_topics (url, topic, region, event_type, created_at)
               VALUES ('https://news.example.org/tw2', 'poll', '全台', 'approval', ?)""",
            (now_iso,),
        )
        # 3. delivery_eligible=0 的娱乐/彩票噪音不应进入热点
        conn.execute(
            """INSERT INTO articles (id, source_id, source_name, category, title, url, published_at, fetched_at, position, summary, delivery_eligible)
               VALUES (3, 'udn', '聯合報', 'economy', '大樂透頭獎開出 幸運兒獨得一億', 'https://news.example.org/noise1', ?, ?, 3, '彩券開獎。', 0)""",
            (now_iso, now_iso),
        )
        # 4. 台湾政界/KOL 社群贴文（繁体）
        conn.execute(
            """INSERT INTO political_person (person_id, canonical_name, party, person_category)
               VALUES ('kol_1', '測試名嘴', '', 'kol')"""
        )
        conn.execute(
            """INSERT INTO social_post (post_id, platform, person_id, published_at, first_seen_at, title, text, canonical_url, deleted)
               VALUES ('sp_1', 'youtube', 'kol_1', ?, ?, '直播踢爆光電補助黑幕', '今晚獨家拆解南部光電標案與補助流向。', 'https://social.example.org/sp1', 0)""",
            (now_iso, now_iso),
        )
        # 5. 重大突发事件 & 结构化 claims
        conn.execute(
            """INSERT INTO event_reports (event_id, type, title, level, score, status, first_seen, last_seen, created_at)
               VALUES ('ev_1', 'policy', '立院光電補助預算案爆發激烈衝突', 'S', 92, 'draft', ?, ?, ?)""",
            (now_iso, now_iso, now_iso),
        )
        conn.execute(
            """INSERT INTO claims (article_url, claim_type, quote, source_field, valid, model, prompt_version)
               VALUES ('https://news.example.org/tw1', 'budget', '在野黨質疑光電補助圖利', 'body', 1, 'deepseek', 'v1')"""
        )
        conn.commit()

    store = nb.NewsSQLiteStore(str(db_path))
    health = store.health()
    assert health["schema_mode"] == "tw_news_monitor"
    assert health["capabilities"]["article_texts"] is True
    assert health["capabilities"]["fts5"] is True
    assert health["capabilities"]["news_topics"] is True
    assert health["capabilities"]["social_posts"] is True
    assert health["capabilities"]["event_reports"] is True
    assert health["capabilities"]["claims"] is True
    assert health["capabilities"]["delivery_eligible"] is True
    assert health["total_article_texts"] == 1
    assert health["total_social_posts"] == 1
    assert health["total_event_reports"] == 1
    assert health["total_claims"] == 1

    # 简体输入「光电 补助」应同时命中繁体 article_texts(FTS5) 与 KOL social_post！
    res = store.search(query="光电 补助", days=30, limit=10)
    assert res["schema_mode"] == "tw_news_monitor"
    assert res["social_hits_count"] == 1
    urls = [a["url"] for a in res["articles"]]
    assert "https://news.example.org/tw1" in urls
    assert "https://social.example.org/sp1" in urls

    # 热点汇总应排除 delivery_eligible=0 噪音，并包含突发事件 + 民调专题 + 社群热点
    hs = store.hotspots(hours=72, limit=10)
    assert hs["schema_mode"] == "tw_news_monitor"
    assert hs["article_count"] == 2
    assert "大樂透" not in hs["summary_text"]
    assert "重大突发事件" in hs["summary_text"]
    assert "专题动向" in hs["summary_text"]
    assert "政界/KOL社群" in hs["summary_text"]

