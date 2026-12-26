# -*- coding: utf-8 -*-
"""监督不分党派：同样的事实换党籍，结果必须相同；配置不得再单列某一党。"""
from __future__ import annotations

import pytest

from app.config import NEWS_SIGNAL_DIR
from app.llm.schemas import VALID_SUPERVISION_TARGETS, validate_result
from app.models import AttachmentDoc, EmailDocument
from app.pipeline.screening_pipeline import ScreeningPipeline
from app.rules.config_loader import RuleConfig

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


def test_prompt_and_config_name_no_party():
    for name in ("llm_email_screening_prompt.md", "taxonomy.yaml", "scoring_rules.yaml"):
        text = (NEWS_SIGNAL_DIR / name).read_text(encoding="utf-8")
        for word in ("民进党", "国民党", "民众党", "DPP", "台当局"):
            assert word not in text, (name, word)


def test_legacy_target_values_still_load():
    assert "DPP_FIGURE" not in VALID_SUPERVISION_TARGETS
    _, cleaned, _ = validate_result({"supervision_target_type": "DPP_FIGURE"})
    assert cleaned["supervision_target_type"] == "POLITICAL_FIGURE"
