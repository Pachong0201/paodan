# -*- coding: utf-8 -*-
"""重点监督执政党，但证据标准不分党派：同样的事实换党籍，本地评分必须相同。"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app.config import NEWS_SIGNAL_DIR
from app.models import AttachmentDoc, EmailDocument
from app.pipeline.screening_pipeline import ScreeningPipeline
from app.rules.config_loader import RuleConfig
from test_redacted_body_screening import POST, _Resp, _doc, _pipe

PARTIES = ["民進黨", "國民黨", "民眾黨", "時代力量", "親民黨", "無黨籍"]
BODIES = [
    "{p}籍縣長的妹婿開的營造公司，三年拿下縣府十一件道路工程，共一億兩千萬元，每次都只有兩家投標。",
    "請查核{p}內部公文，附件為原件。",
    "{p}黨內有人貪污，全是弊案。",
    "{p}籍議員林文杰收受建商現金三百萬元，替建商關說建照，附銀行流水與LINE對話。",
    "{p}活動邀請，早鳥優惠，歡迎註冊。",
]


@pytest.fixture(scope="module")
def pipe():
    return ScreeningPipeline(RuleConfig(NEWS_SIGNAL_DIR).load_all(), allow_llm=False, ocr_enabled=False)


@pytest.mark.parametrize("body", BODIES)
def test_same_facts_score_the_same_for_every_party(pipe, body):
    results = {}
    for p in PARTIES:
        rec = pipe.process_document(EmailDocument(
            email_id="t", subject="爆料", sender="a@example.com", body_text=body.format(p=p),
            attachments=[AttachmentDoc(filename="a.pdf", file_type="pdf", text="內部公文")] if "公文" in body else []))
        results[p] = (rec.score.final_score, rec.score.priority, sorted(rec.unified_signals.risk_flags))
    assert len(set(map(repr, results.values()))) == 1, results


def test_prompt_focuses_on_ruling_party_without_excluding_others():
    text = (NEWS_SIGNAL_DIR / "llm_email_screening_prompt.md").read_text(encoding="utf-8")
    assert "重点监督执政党（目前为民进党）" in text
    assert "不得仅因不属于重点对象而判为不相关" in text


@pytest.mark.parametrize("target,marked", [("DPP_FIGURE", True), ("DPP_POLICY", True), ("POLITICAL_FIGURE", False)])
def test_focus_label_marks_but_does_not_change_score(tmp_path, target, marked):
    resp = _Resp("ACTIONABLE", target)
    with patch(POST, return_value=resp):
        rec = _pipe(tmp_path).process_document(_doc("縣長妹婿的公司三年拿下十一件工程。"))
    assert rec.summary_zh.startswith("【重点监督】") is marked
    assert (rec.score.final_score, rec.score.priority) == (60.0, "B")
