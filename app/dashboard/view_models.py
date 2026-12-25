"""安全 ViewModel：绝不放 raw body、sender、message_id、source_path、cached_path。"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

import yaml

from .config import ROOT, REVIEW_STATUSES

REVIEW_STATUS_LABELS = {
    "UNREVIEWED": "未审核",
    "VERIFY": "待核查",
    "PRIORITY": "重点跟进",
    "VERIFIED": "已核实",
    "LOW_VALUE": "价值有限",
    "FALSE_POSITIVE": "误报",
    "ARCHIVED": "已归档",
}
PUBLIC_STATUS_LABELS = {
    "UNCHECKED": "待查公开性",
    "UNPUBLIC": "未公开（独家）",
    "PARTIAL_NEW": "部分公开（含新证）",
    "PUBLIC_OLD": "已公开（旧闻淘汰）",
}
FEEDBACK_TYPE_LABELS = {
    "FALSE_POSITIVE": "高分误报（FP）",
    "FALSE_NEGATIVE": "低分漏报（FN）",
    "CONFIRMED_HIT": "命中确认",
}
FEEDBACK_REASON_LABELS = {
    "NOISE_MISSED": "广告/垃圾/推广未拦截",
    "OLD_NEWS": "旧闻或已公开事件未识别",
    "NO_EVIDENCE": "缺乏实锤证据却给高分",
    "TRIVIAL_CASE": "鸡毛蒜皮/个人私事",
    "OFF_TARGET": "非公共利益或监督对象",
    "MISSED_EVIDENCE": "关键证据漏识别（被压分）",
    "POLICY_CRITICISM_OK": "重要政策批评被误压低",
    "OTHER": "其他原因",
}
FEEDBACK_RULE_HINTS = {
    "NOISE_MISSED": "建议检查 app/pipeline/screening_pipeline.py 全局噪音门控与 GN05 规则。",
    "OLD_NEWS": "建议补充 known_cases 旧案库，或在 LLM 提示词中强化旧闻识别。",
    "NO_EVIDENCE": "建议收紧 app/scoring/scorer.py 与 governance_negative_rules.yaml 的证据门槛。",
    "TRIVIAL_CASE": "建议收紧 config/news_signal/governance_negative_rules.yaml 的个案封顶规则。",
    "OFF_TARGET": "建议调整 LLM 提示词中 supervision_target_type（NON_PUBLIC）判定标准。",
    "MISSED_EVIDENCE": "建议检查附件提取、正则证据库及 FAST_TRACK 保护条件。",
    "POLICY_CRITICISM_OK": "建议微调 GN06/G12 纯政策批评封顶阈值或补充政策监督关键词。",
    "OTHER": "建议抽样阅读原文并记录备注，集中归类后调整规则或 Prompt。",
}
TRACK_LABELS = {
    "POLITICAL": "政治爆料",
    "GOVERNANCE": "治理民生",
    "MIXED": "双轨",
    "NONE": "未归类",
}
PRIORITY_RANK = {"S": 5, "A": 4, "B": 3, "C": 2, "D": 1}

_CATEGORY_LABELS: Optional[Dict[str, str]] = None


def _load_category_labels() -> Dict[str, str]:
    global _CATEGORY_LABELS
    if _CATEGORY_LABELS is not None:
        return _CATEGORY_LABELS
    labels: Dict[str, str] = {}
    try:
        tax = yaml.safe_load((ROOT / "config/news_signal/taxonomy.yaml").read_text(encoding="utf-8"))
        for c in (tax or {}).get("categories", []):
            labels[str(c.get("id"))] = str(c.get("name") or c.get("id"))
    except Exception:
        pass
    try:
        gov = yaml.safe_load((ROOT / "config/news_signal/governance_complaints.yaml").read_text(encoding="utf-8"))
        for c in (gov or {}).get("categories", []):
            labels[str(c.get("id"))] = str(c.get("name") or c.get("id"))
    except Exception:
        pass
    _CATEGORY_LABELS = labels
    return labels


def category_label(cid: str) -> str:
    cid = str(cid or "").strip().upper()
    labels = _load_category_labels()
    name = labels.get(cid)
    return f"{cid} {name}" if name else cid


def route_name(route: str) -> str:
    names = {
        "R1": "社交平台首发型",
        "R2": "媒体独家型",
        "R3": "深度调查报道型",
        "R4": "记者会/公开展示型",
        "R5": "正式检举优先型",
        "R6": "高敏感核验型",
    }
    return f"{route} {names.get(route, '')}".strip()


@dataclass
class ReviewState:
    email_id: str = ""
    review_status: str = "UNREVIEWED"
    editor_note: str = ""
    reviewed_at: str = ""
    updated_at: str = ""
    created_at: str = ""
    public_status: str = "UNCHECKED"
    public_evidence_note: str = ""
    public_checked_at: str = ""
    ai_disclosure_status: str = ""
    ai_disclosure_note: str = ""
    ai_disclosure_model: str = ""
    ai_disclosure_at: str = ""
    claimed_by: str = ""
    claimed_at: str = ""

    @property
    def status_label(self) -> str:
        return REVIEW_STATUS_LABELS.get(self.review_status, self.review_status)

    @property
    def public_status_label(self) -> str:
        return PUBLIC_STATUS_LABELS.get(self.public_status, self.public_status)

    @property
    def ai_disclosure_status_label(self) -> str:
        return PUBLIC_STATUS_LABELS.get(self.ai_disclosure_status, self.ai_disclosure_status)


@dataclass
class EmailListItem:
    email_id: str
    subject: str
    priority: str
    final_score: float
    primary_track: str
    political_categories: List[str] = field(default_factory=list)
    governance_categories: List[str] = field(default_factory=list)
    summary: str = ""
    review_status: str = "UNREVIEWED"
    review_status_label: str = "未审核"
    processed_at: str = ""
    in_system_review_queue: bool = False
    public_status: str = "UNCHECKED"
    public_status_label: str = "待查公开性"
    public_evidence_note: str = ""
    editor_note: str = ""
    claimed_by: str = ""
    claimed_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DisclosureReviewItem:
    email_id: str
    subject: str
    priority: str
    final_score: float
    primary_track: str
    political_categories: List[str] = field(default_factory=list)
    governance_categories: List[str] = field(default_factory=list)
    summary: str = ""
    review_status: str = "UNREVIEWED"
    review_status_label: str = "未审核"
    editor_note: str = ""
    public_status: str = "UNCHECKED"
    public_status_label: str = "待查公开性"
    public_evidence_note: str = ""
    public_checked_at: str = ""
    ai_disclosure_status: str = ""
    ai_disclosure_status_label: str = ""
    ai_disclosure_note: str = ""
    ai_disclosure_model: str = ""
    ai_disclosure_at: str = ""
    processed_at: str = ""
    evidence_stage: str = ""
    old_news_signals: List[str] = field(default_factory=list)
    new_info_signals: List[str] = field(default_factory=list)
    known_case_hits: List[Dict[str, str]] = field(default_factory=list)
    search_query: str = ""
    has_public_warning: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FeedbackSampleItem:
    id: int
    email_id: str
    feedback_type: str
    feedback_type_label: str
    reason_tag: str = ""
    reason_tag_label: str = ""
    system_priority: str = ""
    system_score: float = 0.0
    review_status: str = ""
    review_status_label: str = ""
    editor_note: str = ""
    subject_snapshot: str = ""
    summary_snapshot: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DashboardStats:
    today_total: int = 0
    today_sa: int = 0
    today_governance: int = 0
    pending_review: int = 0
    recent7_total: int = 0
    recent7_sab: int = 0
    track_counts: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AttachmentInfo:
    filename: str = ""
    file_type: str = ""
    extraction_status: str = ""
    warnings_count: int = 0


@dataclass
class NamedChannelInfo:
    group: str = ""
    entity_name: str = ""
    entity_type: str = ""
    fit_score: float = 0.0
    reason: str = ""
    roles: List[str] = field(default_factory=list)


@dataclass
class EmailDetail:
    email_id: str
    subject: str
    processed_at: str = ""
    priority: str = ""
    final_score: float = 0.0
    primary_track: str = ""
    political_score: float = 0.0
    governance_score: float = 0.0
    political_categories: List[str] = field(default_factory=list)
    governance_categories: List[str] = field(default_factory=list)
    political_patterns: List[str] = field(default_factory=list)
    governance_patterns: List[str] = field(default_factory=list)
    summary: str = ""
    reason: str = ""
    evidence_stage: str = ""
    evidence_shapes: List[str] = field(default_factory=list)
    money_facts: List[Dict[str, Any]] = field(default_factory=list)
    entities: List[str] = field(default_factory=list)
    pattern_ids: List[str] = field(default_factory=list)
    verification_targets: List[str] = field(default_factory=list)
    release: Optional[Dict[str, Any]] = None
    named_channels: List[NamedChannelInfo] = field(default_factory=list)
    attachments: List[AttachmentInfo] = field(default_factory=list)
    review: ReviewState = field(default_factory=ReviewState)
    in_system_review_queue: bool = False
    analysis_pipeline_version: str = ""
    analysis_finished_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["named_channels"] = [asdict(x) for x in self.named_channels]
        d["attachments"] = [asdict(x) for x in self.attachments]
        return d
