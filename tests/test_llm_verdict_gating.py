# -*- coding: utf-8 -*-
"""Phase 3: LLM 语义裁决字段（verdict / supervision_target_type）与硬压分联动测试。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm.schemas import validate_result
from app.models import AttachmentDoc, EmailDocument, LLMResult
from app.pipeline.screening_pipeline import ScreeningPipeline
from app.rules.config_loader import RuleConfig


def _base_payload():
    return {
        "relevant": True, "priority_level": "A", "importance_score": 80,
        "target_persons": ["某人"], "target_organizations": ["某机关"],
        "categories": ["A03"], "subcategories": [],
        "specific_behaviors": ["收贿"], "evidence_stage": "E1",
        "allegation_status": "待核实爆料", "related_entities": {},
        "projects_or_cases": [], "money_or_benefits": [],
        "power_actions": [], "evidence_items": [], "suspicious_phrases": [],
        "relationship_chain": [], "negative_or_exculpatory_evidence": [],
        "new_information": [], "known_old_information": [],
        "verification_targets": ["核验汇款"], "public_interest_reason": "公共利益",
        "one_sentence_summary": "x", "reason_for_attention": "y",
        "needs_human_review": True, "confidence": 0.8,
    }


def _make_stub_pipeline(llm_result: LLMResult) -> ScreeningPipeline:
    cfg = RuleConfig(Path("config/news_signal")).load_all()
    pipe = ScreeningPipeline(cfg, allow_llm=True, ocr_enabled=False)
    pipe._maybe_llm = lambda *args, **kwargs: llm_result  # type: ignore[method-assign]
    return pipe


def test_schema_accepts_verdict_and_target_type():
    payload = _base_payload()
    payload["verdict"] = "RUMOR"
    payload["supervision_target_type"] = "POLITICAL_FIGURE"
    ok, cleaned, errs = validate_result(payload)
    assert ok, errs
    assert cleaned["verdict"] == "RUMOR"
    assert cleaned["supervision_target_type"] == "POLITICAL_FIGURE"


def test_schema_rejects_invalid_verdict_enum():
    payload = _base_payload()
    payload["verdict"] = "BOGUS"
    payload["supervision_target_type"] = "UNKNOWN"
    ok, cleaned, errs = validate_result(payload)
    assert not ok
    assert cleaned["verdict"] == ""
    assert cleaned["supervision_target_type"] == ""
    assert any("verdict=" in e for e in errs)


def test_schema_backwards_compatible_without_verdict():
    ok, cleaned, errs = validate_result(_base_payload())
    assert ok, errs
    assert cleaned["verdict"] == ""
    assert cleaned["supervision_target_type"] == ""


def test_llm_rumor_verdict_caps_non_fast_track_at_c():
    llm = LLMResult(llm_status="ok", relevant=True, verdict="RUMOR",
                    supervision_target_type="POLITICAL_FIGURE", categories=["A03"])
    pipe = _make_stub_pipeline(llm)
    doc = EmailDocument(
        email_id="test_llm_rumor_01",
        subject="某官员涉嫌贪污",
        sender="tip@example.com",
        body_text=(
            "听说民进党某议员与建商有利益关系，涉及收贿、图利、关说、施压，金额疑似500万元。"
            "大家都这么传，具体时间地点不知道。"
        ),
    )
    rec = pipe.process_document(doc)
    assert rec.score.final_score <= 55.0
    assert rec.score.priority in ("C", "D")
    assert "LLM_CAP_RUMOR" in rec.unified_signals.risk_flags


def test_llm_noise_verdict_caps_non_fast_track_at_d():
    llm = LLMResult(llm_status="ok", relevant=False, verdict="NOISE",
                    supervision_target_type="NON_PUBLIC")
    pipe = _make_stub_pipeline(llm)
    doc = EmailDocument(
        email_id="test_llm_noise_01",
        subject="系统停机升级通知与活动",
        sender="ops@example.com",
        body_text="本周五系统当机维护，申请窗口延宕未回复，请提前保存资料，多次通知仍未处理。",
    )
    rec = pipe.process_document(doc)
    assert rec.score.final_score <= 20.0
    assert rec.score.priority == "D"
    assert "LLM_NOISE" in rec.unified_signals.risk_flags


def test_llm_trivial_verdict_does_not_drop_fast_track_below_b():
    llm = LLMResult(llm_status="ok", relevant=False, verdict="TRIVIAL",
                    supervision_target_type="NON_PUBLIC")
    pipe = _make_stub_pipeline(llm)
    doc = EmailDocument(
        email_id="test_llm_ft_01",
        subject="民进党某立委办公室内部公文",
        sender="tip@proton.me",
        body_text="附上民进党某立委办公室内部公文扫描件。",
        attachments=[AttachmentDoc(filename="memo_2026.pdf", file_type="pdf", text="公文")],
    )
    rec = pipe.process_document(doc)
    assert rec.score.final_score >= 60.0
    assert rec.score.priority in ("B", "A", "S")
    assert "FAST_TRACK" in rec.unified_signals.risk_flags
    assert "LLM_WARN_TRIVIAL" in rec.unified_signals.risk_flags


def test_template_mode_does_not_trigger_llm_verdict_cap():
    llm = LLMResult(llm_status="template", relevant=False, verdict="NOISE")
    pipe = _make_stub_pipeline(llm)
    doc = EmailDocument(
        email_id="test_llm_tpl_01",
        subject="某局处多次陈情未回复",
        sender="citizen@example.com",
        body_text="整区3000户连续停水8天，多次陈情1999仍未改善，损失严重，附时间线。",
    )
    rec = pipe.process_document(doc)
    assert "LLM_NOISE" not in rec.unified_signals.risk_flags
    assert rec.score.final_score > 20.0
