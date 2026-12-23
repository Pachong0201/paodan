# -*- coding: utf-8 -*-
"""报社爆料邮箱筛选收紧与防漏报安全网回归测试。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.models import AttachmentDoc, EmailDocument
from app.pipeline.screening_pipeline import ScreeningPipeline
from app.rules.config_loader import RuleConfig


def _make_pipeline() -> ScreeningPipeline:
    cfg = RuleConfig(Path("config/news_signal")).load_all()
    return ScreeningPipeline(cfg, allow_llm=False, ocr_enabled=False)


def test_marketing_newsletter_blocked_across_both_tracks():
    pipe = _make_pipeline()
    doc = EmailDocument(
        email_id="test_mk_01",
        subject="Weekly Newsletter: 政策观察与早鸟优惠",
        sender="news@example-media.com",
        body_text=(
            "本期电子报整理：系统当机、补助申请延宕、多次陈情未回复，影响许多市民。"
            "点击 read more 阅读全文，早鸟折扣进行中。"
            "If you no longer wish to receive this newsletter, unsubscribe or manage preferences."
        ),
    )
    rec = pipe.process_document(doc)
    assert rec.score.priority == "D"
    assert rec.score.final_score <= 15.0
    assert rec.governance_score <= 15.0
    assert "NOISE_GATE" in rec.unified_signals.risk_flags


def test_transactional_bill_blocked_across_both_tracks():
    pipe = _make_pipeline()
    doc = EmailDocument(
        email_id="test_tx_01",
        subject="信用卡电子账单通知",
        sender="service@cmbchina.com",
        body_text=(
            "您的本期账单已产生，电子账单应还款总额 5000 元。"
            "如线上系统无法登入或申请延迟缴款未回复，请致电客服。"
        ),
    )
    rec = pipe.process_document(doc)
    assert rec.score.priority == "D"
    assert rec.score.final_score <= 15.0
    assert rec.governance_score <= 15.0


def test_pure_policy_criticism_without_evidence_capped_at_c():
    pipe = _make_pipeline()
    doc = EmailDocument(
        email_id="test_pol_01",
        subject="我认为政府这个政策错误",
        sender="reader@gmail.com",
        body_text=(
            "民进党最近的能源政策错误、执政不力，政策不合理，希望改善。"
            "我觉得应该检讨，非常失望，强烈抗议。"
        ),
    )
    rec = pipe.process_document(doc)
    assert rec.score.priority in ("C", "D")
    assert rec.score.final_score <= 55.0


def test_fast_track_safety_net_for_strong_raw_evidence():
    pipe = _make_pipeline()
    doc = EmailDocument(
        email_id="test_ft_01",
        subject="民进党某立委办公室相关资料",
        sender="tip@proton.me",
        body_text="附件为内部公文原件，请查核民进党某立委办公室相关采购事宜。",
        attachments=[
            AttachmentDoc(filename="internal_memo.pdf", file_type="pdf", text="内部公文扫描件"),
        ],
    )
    rec = pipe.process_document(doc)
    assert rec.score.final_score >= 60.0
    assert rec.score.priority in ("B", "A", "S")
    assert "FAST_TRACK" in rec.unified_signals.risk_flags


def test_invoice_attachment_does_not_trigger_fast_track():
    pipe = _make_pipeline()
    doc = EmailDocument(
        email_id="test_inv_01",
        subject="电子发票开具成功通知",
        sender="billing@51fapiao.cloud",
        body_text="您的电子发票已开具成功，价税合计 1200 元，附件为发票 PDF。",
        attachments=[
            AttachmentDoc(filename="invoice_202612.pdf", file_type="pdf", text="电子发票"),
        ],
    )
    rec = pipe.process_document(doc)
    assert rec.score.priority == "D"
    assert rec.score.final_score <= 15.0
    assert "FAST_TRACK" not in rec.unified_signals.risk_flags
