# -*- coding: utf-8 -*-
"""只收执政党线索，由模型判定的对象类型决定；本地规则评分不看党籍，党籍不明与民生线索不得误滤。"""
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


@pytest.mark.parametrize("target,priority,prefix", [
    ("DPP_FIGURE", "B", "【重点监督】"),
    ("DPP_POLICY", "B", "【重点监督】"),
    ("OTHER_PARTY", "D", "【非监督范围：其他政党】"),
    ("POLITICAL_FIGURE", "B", ""),      # 党籍不明，交人工
    ("GOV_POLICY", "B", ""),
    ("PUBLIC_LIVELIHOOD", "B", ""),
])
def test_only_explicit_other_party_is_filtered(tmp_path, target, priority, prefix):
    # 含「内部公文 + 县长」会触发 fast_track；其他政党仍须移出待审
    with patch(POST, return_value=_Resp("ACTIONABLE", target)):
        rec = _pipe(tmp_path).process_document(_doc("縣長妹婿的公司三年拿下十一件工程，附內部公文。"))
    assert rec.score.priority == priority
    assert rec.summary_zh.startswith(prefix or "长照")
    assert ("OUT_OF_SCOPE" in rec.unified_signals.risk_flags) is (target == "OTHER_PARTY")


def test_party_names_reach_the_model(tmp_path):
    # 模型靠邮件里的党名判定范围，脱敏不得把它遮掉
    with patch(POST, return_value=_Resp("WATCH")) as post:
        _pipe(tmp_path).process_document(_doc("國民黨籍縣長收錢，民進黨議員出面檢舉。"))
    content = post.call_args.kwargs["json"]["messages"][1]["content"]
    assert "国民党籍县长" in content and "民进党" in content
