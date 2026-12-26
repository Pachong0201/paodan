# -*- coding: utf-8 -*-
"""REDACTED_BODY：外部模型读脱敏正文。覆盖脱敏、出口、提分、失败可见与去噪误杀。"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app.config import NEWS_SIGNAL_DIR
from app.llm.client import LLMClient
from app.llm.screener import LLMScreener
from app.models import AttachmentDoc, EmailDocument
from app.pipeline.screening_pipeline import ScreeningPipeline
from app.rules.config_loader import RuleConfig
from app.security.body_redactor import redact_body
from app.security.models import SafeLLMPayload
from app.security.policy import SecurityPolicy

POST = "app.llm.client.requests.post"
SENDER = "林淑芬 <sufen.lin@example.com>"
LEAKY = """我是桃園市中壢區公所主計室的約聘人員林淑芬，年資十二年。3月15日晚上8:30，課長王大明在中山路二段123號
跟宏泰營造有限公司的陳志豪老闆見面，大明收了三十萬元。張議員也知道這件事。公文是府工字第1130012345號。
我的電話 ０９１２-３４５-６７８，賴 ID: sufen1980，車牌ABC-1234。同事李佩珊可以作證，佩珊住在龍潭區。
From: 林淑芬 <sufen.lin@example.com>
林淑芬 敬上
桃園市中壢區公所 主計室 分機 233"""
# 模型看到的是简体，故用简体比对
SECRETS = ["林淑芬", "淑芬", "sufen", "桃园", "中坜", "龙潭", "主计室", "约聘", "十二年", "15日", "8:30", "王大明", "大明",
           "中山路", "123号", "宏泰", "陈志豪", "张议员", "1130012345", "345", "1980", "ABC", "1234",
           "李佩珊", "佩珊", "233", "example.com"]


class _Resp:
    status_code = 200
    text = ""

    def __init__(self, verdict, target="PUBLIC_LIVELIHOOD"):
        self.verdict = verdict
        self.target = target

    def raise_for_status(self):
        return None

    def json(self):
        out = {
            "relevant": self.verdict not in ("NOISE", "TRIVIAL"), "priority_level": "B",
            "target_persons": ["人物01"], "target_organizations": ["[机构]公司"], "categories": [],
            "specific_behaviors": [], "evidence_stage": "E1", "allegation_status": "待核实爆料",
            "evidence_items": [], "negative_or_exculpatory_evidence": [], "new_information": [],
            "relationship_chain": [], "money_or_benefits": [], "verification_targets": [],
            "public_interest_reason": "", "one_sentence_summary": "长照申请等候近一年", "reason_for_attention": "",
            "verdict": self.verdict, "supervision_target_type": self.target}
        return {"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]}


def _pipe(tmp_path, level="REDACTED_BODY"):
    cfg = RuleConfig(NEWS_SIGNAL_DIR).load_all()
    screener = LLMScreener(cfg, mode="template")
    screener.mode = "api"
    screener.client = LLMClient("sk-test-token", "https://api.openai.com/v1", "gpt-test", policy=SecurityPolicy(
        privacy_level=level, max_payload_chars=60000, audit_log_path=str(tmp_path / "audit.jsonl")))
    return ScreeningPipeline(cfg, llm_screener=screener, allow_llm=True, ocr_enabled=False)


def _doc(body, subject="", sender="a@example.com", attachments=()):
    return EmailDocument(email_id="t", subject=subject, sender=sender, body_text=body,
                         attachments=list(attachments))


LONGCARE = "我爸中風臥床，申請居家照服員等了十一個月還沒排到，照專每次都說人力不夠，這一區好多家都這樣。"


def test_redaction_removes_identity_but_keeps_the_story():
    out = redact_body(LEAKY, SENDER)
    for s in SECRETS:
        assert s not in out, (s, out)
    for s in ("课长", "三十万元", "某议员", "见面", "公文"):
        assert s in out, (s, out)


@pytest.mark.parametrize("body", [
    LONGCARE,
    "金額加起來一億兩千萬元，每次都只有兩家投標，另一家是他員工掛名的。",
    "這條堤防的鋼筋間距跟設計圖差很多，水泥也摻很多水，監造的人收了紅包就簽名。",
    "自來水黃了快三個禮拜，水公司來看過一次說沒問題就走了。",
])
def test_ordinary_narrative_is_not_masked(body):
    out = redact_body(body)
    assert "人物" not in out and "[" not in out


def test_http_body_carries_only_redacted_text(tmp_path):
    att = AttachmentDoc(filename="林淑芬薪資單.pdf", file_type="pdf", text="附件機密內容")
    with patch(POST, return_value=_Resp("ACTIONABLE")) as post:
        _pipe(tmp_path).process_document(_doc(LEAKY, "舉報課長", SENDER, [att]))
    assert post.call_count == 1
    sent = json.dumps(post.call_args.kwargs["json"], ensure_ascii=False)
    user = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
    assert "三十万元" in user["redacted_email"]
    for s in ("林淑芬", "sufen", "王大明", "宏泰", "桃園", "桃园", "附件機密內容", "薪資單", "薪资单"):
        assert s not in sent, s


@pytest.mark.parametrize("body", ['他說"這件事不要講"\n\n然後"就走了"\n結束', "訂報地址變更一下好嗎拜託了", r"路徑 C:\a\b 看不到"])
def test_quotes_newlines_and_address_word_do_not_trip_outbound_guard(tmp_path, body):
    with patch(POST, return_value=_Resp("WATCH")) as post:
        _pipe(tmp_path).process_document(_doc(body))
    assert post.call_count == 1


def test_structured_only_never_sends_body(tmp_path):
    payload = SafeLLMPayload(redacted_email="不該出現")
    with patch(POST, return_value=_Resp("WATCH")) as post:
        _pipe(tmp_path, "STRUCTURED_ONLY").llm_screener.client.chat_safe("sys", payload)
    assert "不該出現" not in json.dumps(post.call_args.kwargs["json"], ensure_ascii=False)


@pytest.mark.parametrize("verdict,priority", [("ACTIONABLE", "B"), ("WATCH", "C"), ("TRIVIAL", "D"), ("NOISE", "D")])
def test_verdict_can_rescue_mail_the_rules_miss(tmp_path, verdict, priority):
    with patch(POST, return_value=_Resp(verdict)):
        rec = _pipe(tmp_path).process_document(_doc(LONGCARE))
    assert rec.score.priority == priority
    assert not any("人物" in p for p in rec.llm.target_persons)


def test_unread_mail_is_flagged_not_buried(tmp_path):
    import requests
    with patch(POST, side_effect=requests.ConnectionError("down")), patch("app.llm.client.time.sleep"):
        rec = _pipe(tmp_path).process_document(_doc(LONGCARE))
    assert rec.score.priority == "C"
    assert "LLM_UNREAD" in rec.unified_signals.risk_flags
    assert "请人工查看原文" in rec.summary_zh


def test_hard_noise_is_not_sent(tmp_path):
    with patch(POST, return_value=_Resp("NOISE")) as post:
        _pipe(tmp_path).process_document(_doc("電子帳單 本期帳單 應還款總額 500 元", sender="x@cmbchina.com"))
    assert post.call_count == 0


@pytest.mark.parametrize("body", [
    "課長每個月拿電子發票來核銷，發票號碼跟廠商對不起來，根本沒有買那些東西。",
    "新廠商的報價說有優惠，實際上是把折扣的差額退給總務主任和校長。",
])
def test_whistleblowing_about_invoices_or_discounts_is_not_noise(tmp_path, body):
    with patch(POST, return_value=_Resp("ACTIONABLE")):
        rec = _pipe(tmp_path).process_document(_doc(body))
    assert "NOISE_GATE" not in rec.unified_signals.risk_flags
    assert rec.score.priority == "B"


def test_plain_attachment_no_longer_forces_review():
    pipe = ScreeningPipeline(RuleConfig(NEWS_SIGNAL_DIR).load_all(), allow_llm=False, ocr_enabled=False)
    att = AttachmentDoc(filename="採訪通知.pdf", file_type="pdf", text="時間地點")
    rec = pipe.process_document(_doc("市長將蒞臨花燈節致詞，敬邀採訪。", "採訪邀請", attachments=[att]))
    assert rec.score.priority == "D"
    # 读不出文字的附件加上指控语气，仍交人工
    scan = AttachmentDoc(filename="IMG_01.jpg", file_type="jpg", text="")
    rec = pipe.process_document(_doc("我要檢舉議員，照片如附件。", attachments=[scan]))
    assert rec.score.priority == "B"


def test_fewshot_examples_are_redacted():
    import sqlite3
    from app.workbench.feedback_calibrator import build_feedback_fewshot_block
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE feedback_samples(subject_snapshot, summary_snapshot, reason_tag, editor_note,
                    system_priority, feedback_type, updated_at)""")
    conn.execute("INSERT INTO feedback_samples VALUES('課長王大明收錢','','','中壢區公所','D','FALSE_NEGATIVE','1')")
    block = build_feedback_fewshot_block(conn)
    assert "收钱" in block and "王大明" not in block and "中坜" not in block and "中壢" not in block
