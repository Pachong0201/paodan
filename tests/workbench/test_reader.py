# -*- coding: utf-8 -*-
"""V5.0 Sensitive Reader gates."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from fastapi.testclient import TestClient

from app.dashboard.server import create_app
from app.storage.database import Database


def _seed(tmp_path):
    dbp = tmp_path / "r.db"
    db = Database(dbp)
    today = date.today().isoformat()
    db.execute(
        """INSERT INTO emails(email_id, subject, sender, body_text, message_id, source_path, processed_at)
           VALUES (?,?,?,?,?,?,?)""",
        ("reader1", "原始郵件標題 <script>alert(1)</script>", "secret.source@example.com",
         "RAW_MAIL_BODY_CANARY 完整郵件正文 <img src=x onerror=alert(1)> <img src=https://tracking.example.com/x>",
         "<secret-message@example.com>", "D:\\\\Secret\\\\raw.eml", f"{today}T08:00:00"))
    db.execute("INSERT INTO scores(email_id, final_score, priority, primary_track) VALUES (?,?,?,?)",
               ("reader1", 90.0, "S", "MIXED"))
    db.execute(
        """INSERT INTO attachments(email_id, filename, file_type, text, extraction_status)
           VALUES (?,?,?,?,?)""",
        ("reader1", "证据.pdf", "pdf", "ATTACHMENT_CANARY 提取文本", "success"))
    db.close()
    return create_app(dbp, import_staging_root=tmp_path / "staging")


def test_reader_shows_raw_body_and_escapes_xss(tmp_path):
    app = _seed(tmp_path)
    client = TestClient(app)
    r = client.get("/emails/reader1/reader")
    assert r.status_code == 200
    assert "RAW_MAIL_BODY_CANARY" in r.text
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text
    assert "secret.source@example.com" not in r.text
    assert "<secret-message@example.com>" not in r.text
    assert "D:\\\\Secret\\\\raw.eml" not in r.text


def test_source_reveal_on_demand(tmp_path):
    app = _seed(tmp_path)
    client = TestClient(app)
    # 初始 HTML 不包含来源
    assert "secret.source@example.com" not in client.get("/emails/reader1/reader").text
    r = client.get("/emails/reader1/reader/source")
    assert r.status_code == 200
    assert r.json()["sender"] == "secret.source@example.com"
    assert "no-store" in r.headers.get("cache-control", "")


def test_attachment_text_and_path_traversal(tmp_path):
    app = _seed(tmp_path)
    client = TestClient(app)
    r = client.get("/emails/reader1/reader/attachments/1")
    assert r.status_code == 200
    assert "ATTACHMENT_CANARY" in r.text
    assert client.get("/emails/reader1/reader/attachments/999").status_code == 404
    assert client.get("/emails/../../etc/passwd/reader").status_code in (404, 400)


def test_reader_no_external_network(tmp_path):
    app = _seed(tmp_path)
    client = TestClient(app)
    with patch("requests.get", side_effect=AssertionError("network")) as rg, \
         patch("requests.post", side_effect=AssertionError("network")) as rp, \
         patch("httpx.get", side_effect=AssertionError("network")) as hg, \
         patch("httpx.post", side_effect=AssertionError("network")) as hp:
        assert client.get("/emails/reader1/reader").status_code == 200
        assert client.get("/emails/reader1/reader/source").status_code == 200
        assert client.get("/emails/reader1/reader/attachments/1").status_code == 200
        assert rg.call_count == 0 and rp.call_count == 0
        assert hg.call_count == 0 and hp.call_count == 0


def test_raw_attachment_preview_download_eml_fallback_and_xss_defense(tmp_path):
    from email.message import EmailMessage

    dbp = tmp_path / "raw_att.db"
    cache_dir = tmp_path / "att_cache"
    cache_dir.mkdir()

    # 1. 图片缓存文件
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"FAKEPNGDATA"
    img_file = cache_dir / "chat_screenshot.png"
    img_file.write_bytes(png_bytes)

    # 2. PDF 仅存在于原始 .eml 中（模拟缓存缺失时自动回退提取）
    pdf_bytes = b"%PDF-1.4\n%fake-pdf-content\n"
    eml_path = tmp_path / "orig.eml"
    msg = EmailMessage()
    msg["Subject"] = "带附件爆料"
    msg["From"] = "tip@example.com"
    msg["To"] = "desk@example.com"
    msg.set_content("请看附件原图与PDF")
    msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename="公文扫描.pdf")
    eml_path.write_bytes(msg.as_bytes())

    # 3. 潜在 XSS 危险附件 (.html) 必须强制下载，绝不 inline 渲染
    html_file = cache_dir / "evil.html"
    html_file.write_text("<script>alert(1)</script>", encoding="utf-8")

    db = Database(dbp)
    db.execute(
        """INSERT INTO emails(email_id, subject, sender, body_text, source_path, processed_at)
           VALUES (?,?,?,?,?,?)""",
        ("raw1", "带附件爆料", "tip@example.com", "正文", str(eml_path), "2026-12-24T08:00:00"),
    )
    db.execute("INSERT INTO scores(email_id, final_score, priority, primary_track) VALUES (?,?,?,?)",
               ("raw1", 88.0, "A", "POLITICAL"))
    db.execute(
        """INSERT INTO attachments(email_id, filename, file_type, extraction_status, cached_path)
           VALUES (?,?,?,?,?)""",
        ("raw1", "chat_screenshot.png", "png", "skipped", str(img_file)),
    )
    db.execute(
        """INSERT INTO attachments(email_id, filename, file_type, extraction_status, cached_path)
           VALUES (?,?,?,?,?)""",
        ("raw1", "公文扫描.pdf", "pdf", "skipped", ""),
    )
    db.execute(
        """INSERT INTO attachments(email_id, filename, file_type, extraction_status, cached_path)
           VALUES (?,?,?,?,?)""",
        ("raw1", "evil.html", "html", "skipped", str(html_file)),
    )
    db.close()

    app = create_app(dbp, import_staging_root=tmp_path / "staging")
    client = TestClient(app)

    # 页面展示图片预览区与 PDF 预览按钮，绝不泄露本机 cached_path
    page = client.get("/emails/raw1/reader")
    assert page.status_code == 200
    assert 'src="/emails/raw1/reader/attachments/1/raw"' in page.text
    assert "预览原 PDF" in page.text
    assert str(cache_dir) not in page.text

    # 1. 图片 inline 返回
    r_img = client.get("/emails/raw1/reader/attachments/1/raw")
    assert r_img.status_code == 200
    assert r_img.content == png_bytes
    assert r_img.headers["content-type"].startswith("image/png")
    assert r_img.headers["content-disposition"].startswith("inline;")

    # 2. PDF 从原 .eml 回退提取并 inline 返回；?download=1 强制下载
    r_pdf = client.get("/emails/raw1/reader/attachments/2/raw")
    assert r_pdf.status_code == 200
    assert r_pdf.content == pdf_bytes
    assert r_pdf.headers["content-type"].startswith("application/pdf")
    assert r_pdf.headers["content-disposition"].startswith("inline;")

    r_pdf_dl = client.get("/emails/raw1/reader/attachments/2/raw?download=1")
    assert r_pdf_dl.status_code == 200
    assert r_pdf_dl.headers["content-disposition"].startswith("attachment;")

    # 3. HTML 附件必须强制 attachment + octet-stream，禁止 inline XSS
    r_html = client.get("/emails/raw1/reader/attachments/3/raw")
    assert r_html.status_code == 200
    assert r_html.headers["content-type"].startswith("application/octet-stream")
    assert r_html.headers["content-disposition"].startswith("attachment;")
    assert r_html.headers.get("x-content-type-options") == "nosniff"

