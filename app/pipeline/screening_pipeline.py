"""端到端筛选流水线：EML -> Secure Parsing -> 附件哈希/Parse Cache -> V1+V4 -> UnifiedSignalSet
-> Local Features -> Privacy Gateway -> LLM(optional) -> Unified Final Score -> Summary/Verification
-> V2/V3 -> SQLite/JSONL/CSV/Excel/Review Queue。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Dict, List, Optional

from ..config import (DATA_DIR, LLM_BASE_URL, LLM_ENABLED, LLM_MODEL, PROCESSED_DIR,
                      resolve_llm_trigger_score, resolve_rule_trigger_extra)
from ..governance.verification import verification_targets_for
from ..llm.screener import LLMScreener
from ..models import (AttachmentDoc, EmailDocument, FinalScore, LLMResult,
                      RuleResult, ScreeningRecord)
from ..parsers import parse_attachment, parse_eml
from ..parsers.attachment_parser import (PARSER_VERSION, ocr_cache_version, sha256_file)
from ..preprocessing.normalization import Normalizer, to_simplified
from ..rules.config_loader import RuleConfig
from ..llm.schemas import EXCLUDED_SUPERVISION_TARGETS, FOCUS_SUPERVISION_TARGETS
from ..rules.negative_engine import PARTY_TERMS
from ..rules.rule_engine import RuleEngine
from ..scoring.scorer import FinalScorer
try:
    from ..governance.config_loader import GovernanceConfig
    from ..governance.engine import GovernanceEngine
    _GOV_AVAILABLE = True
except Exception:  # pragma: no cover
    GovernanceConfig = None
    GovernanceEngine = None
    _GOV_AVAILABLE = False
from ..scoring.known_news_matcher import KnownNewsMatcher
from ..security.body_redactor import redact_body
from ..security.models import PrivacyLevel, PrivacyViolation
from ..security.payload_builder import SafePayloadBuilder
from ..signals.merger import SignalMerger, UnifiedFinalScorer
from ..storage.database import Database
from ..storage.migrations import PIPELINE_VERSION
from ..storage.repository import Repository

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r"人物\d{2}|某|\[|(?:TARGET|ORG|PERSON)_\d")

TEXT_FILE_TYPES = {"pdf", "docx", "xlsx", "csv", "txt", "md", "jpg", "png"}


def _sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", errors="ignore")).hexdigest()


def _sha256_file(path: Path) -> str:
    return sha256_file(path)


def _hash_files(paths: List[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths):
        try:
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
        except OSError:
            continue
    return h.hexdigest()


def _rule_pack_hash(config_dir: Optional[Path]) -> str:
    if not config_dir:
        return ""
    names = ["taxonomy.yaml", "keywords.yaml", "pattern_rules.yaml",
             "negative_rules.yaml", "scoring_rules.yaml", "unified_signals.yaml"]
    return _hash_files([config_dir / n for n in names if (config_dir / n).exists()])


def _governance_rule_pack_hash(config_dir: Optional[Path]) -> str:
    if not config_dir:
        return ""
    names = ["governance_complaints.yaml", "governance_pattern_rules.yaml",
             "governance_negative_rules.yaml"]
    return _hash_files([config_dir / n for n in names if (config_dir / n).exists()])


def _scoring_rule_hash(config_dir: Optional[Path]) -> str:
    if not config_dir:
        return ""
    p = config_dir / "scoring_rules.yaml"
    return _sha256_text(p.read_text(encoding="utf-8")) if p.exists() else ""


def _mask_sender(sender: str) -> str:
    s = str(sender or "")
    if "@" in s:
        local, _, domain = s.partition("@")
        return (local[:2] + "***@" + domain) if local else "***@" + domain
    return "***" if s else "?"


def _prompt_hash(config_dir: Optional[Path]) -> str:
    if not config_dir:
        return ""
    p = config_dir / "llm_email_screening_prompt.md"
    return _sha256_text(p.read_text(encoding="utf-8")) if p.exists() else ""


def _config_root(config_dir: Optional[Path]) -> Optional[Path]:
    if not config_dir:
        return None
    return config_dir.parent if config_dir.name == "news_signal" else config_dir


def _release_rule_hash(config_dir: Optional[Path]) -> str:
    root = _config_root(config_dir)
    if not root:
        return ""
    return _hash_files([root / n for n in ("release_route_rules.yaml", "release_routes.yaml")
                        if (root / n).exists()])


def _named_rule_hash(config_dir: Optional[Path]) -> str:
    root = _config_root(config_dir)
    if not root:
        return ""
    return _hash_files([root / n for n in ("named_channel_rules.yaml", "channel_historical_cases.yaml")
                        if (root / n).exists()])


def _channel_entity_hash(config_dir: Optional[Path]) -> str:
    root = _config_root(config_dir)
    if not root:
        return ""
    p = root / "channel_entities.yaml"
    return _sha256_text(p.read_text(encoding="utf-8")) if p.exists() else ""


def _summary_for(rec: ScreeningRecord, rule: RuleResult, llm: LLMResult,
                 fs: FinalScore, unified=None, governance=None) -> str:
    """生成 80-180 字摘要；Governance/Mixed 必须体现治理语义。"""
    from ..governance.numeric_features import extract_numeric_features
    gov = governance
    track = str(getattr(unified, "primary_track", "") or "")
    gov_cats = list(getattr(gov, "categories", []) or [])
    if track in ("GOVERNANCE", "MIXED") or (gov_cats and track == "GOVERNANCE"):
        nf = extract_numeric_features(rule.normalized or rule.normalized)
        cats = "、".join(gov_cats[:4]) or "治理民生"
        parts = [f"治理民生线索（{cats}）"]
        if nf.duration_days:
            parts.append(f"持续时间约{nf.duration_days:.0f}天")
        elif nf.approximate_duration_days:
            parts.append("持续时间较长")
        if nf.affected_population:
            parts.append(f"影响约{nf.affected_population:.0f}户/人")
        if nf.complaint_count or nf.frequency:
            parts.append(f"陈情/投诉约{max(nf.complaint_count or 0, nf.frequency or 0):.0f}次")
        if nf.money_loss:
            parts.append(f"涉及损失约{nf.money_loss:.0f}元")
        if nf.waiting_time_days:
            parts.append(f"等待约{nf.waiting_time_days:.0f}天")
        ev = "、".join((nf.evidence_terms or [])[:3]) or "待补证据"
        parts.append(f"现有证据形态：{ev}")
        if track == "MIXED":
            pol_cats = "、".join((getattr(unified, "political_categories", []) or [])[:3])
            if pol_cats:
                parts.append(f"同时涉及政治类线索：{pol_cats}")
        parts.append(f"综合评分{fs.final_score:.0f}/{fs.priority}级，尚待核实。")
        base = "，".join(parts)
    else:
        persons = "、".join((llm.target_persons or rule.target_persons_found)[:3]) or "相關人士"
        cats = "、".join((llm.categories or rule.matched_categories)[:3])
        pats = "/".join(p.pattern_id for p in rule.matched_patterns[:3])
        money_desc = "、".join(f"{m.get('raw')}({m.get('amount')} {m.get('currency')})" for m in rule.money[:2])
        evid = "、".join(h.term for h in rule.matched_keywords.get("E", [])[:3])
        if llm.evidence_items:
            evid = evid or "、".join(llm.evidence_items[:3])
        neg = ""
        if rule.ex_present:
            neg = "；注意該事項已有反向結果記錄，需查證本次是否提供新證據"
        base = (f"郵件指稱{persons}涉{cats}相關事項，規則層命中Pattern {pats or '無'}，"
                f"含原始證據線索（{evid or '未見'}）。")
        if money_desc:
            base += f"郵件提及資金（{money_desc}）。"
        if llm.relationship_chain:
            base += "構成潛在關係鏈：" + "、".join(llm.relationship_chain[:3]) + "。"
        base += f"郵件分數{fs.final_score:.0f}/{fs.priority}級，尚待核實。{neg}"
    base = re.sub(r"\s+", "", base)
    if len(base) > 220:
        base = base[:217] + "…"
    return base


class ScreeningPipeline:
    """处理一个 EML 文件（或直接文本）的完整链路."""

    def __init__(self, config: RuleConfig, db: Optional[Database] = None,
                 llm_screener: Optional[LLMScreener] = None,
                 scorer: Optional[FinalScorer] = None,
                 known_matcher: Optional[KnownNewsMatcher] = None,
                 ocr_enabled: bool = True,
                 llm_trigger_score: Optional[float] = None,
                 allow_llm: bool = True,
                 release_advisor: Optional["ReleaseAdvisor"] = None,
                 named_advisor: Optional["NamedChannelAdvisor"] = None,
                 reprocess: bool = False, rescore: bool = False,
                 reanalyze: bool = False):
        self.config = config
        self.rule_engine = RuleEngine(config)
        self.llm_screener = llm_screener or LLMScreener(config)
        self.known_matcher = known_matcher or KnownNewsMatcher()
        self.scorer = scorer or FinalScorer(config, self.known_matcher)
        self.repo = Repository(db) if db is not None else None
        self.ocr_enabled = ocr_enabled
        self.ocr_cache_version = ocr_cache_version(ocr_enabled)
        self.llm_trigger_score = resolve_llm_trigger_score(llm_trigger_score)
        self.rule_trigger_extra = resolve_rule_trigger_extra()
        self.llm_model = os.getenv("LLM_MODEL", LLM_MODEL)
        self.llm_base_url = os.getenv("LLM_BASE_URL", LLM_BASE_URL)
        self.allow_llm = allow_llm and LLM_ENABLED
        self.release_advisor = release_advisor
        self.named_advisor = named_advisor
        self.reprocess = bool(reprocess)
        self.rescore = bool(rescore)
        self.reanalyze = bool(reanalyze)
        # Rule / prompt hashes for analysis_runs / stale detection
        cfg_dir = getattr(config, "directory", None)
        self.cfg_dir = Path(cfg_dir) if cfg_dir else None
        self.pipeline_version = PIPELINE_VERSION
        # Track 判断与 Final Fusion 必须共用同一套阈值源。
        unified_config = (self.cfg_dir / "unified_signals.yaml") if self.cfg_dir else None
        self.merger = SignalMerger(config_path=unified_config)
        self.unified_scorer = UnifiedFinalScorer(thresholds=self.merger.thresholds)
        # 明确共享同一阈值对象，避免后续任何一处被单独修改。
        self.unified_scorer.thresholds = self.merger.thresholds
        self.political_rule_pack_hash = _rule_pack_hash(self.cfg_dir)
        self.governance_rule_pack_hash = _governance_rule_pack_hash(self.cfg_dir)
        self.scoring_rule_hash = _scoring_rule_hash(self.cfg_dir)
        self.prompt_hash = _prompt_hash(self.cfg_dir)
        self.release_rule_hash = _release_rule_hash(self.cfg_dir)
        self.named_rule_hash = _named_rule_hash(self.cfg_dir)
        self.channel_entity_hash = _channel_entity_hash(self.cfg_dir)
        # Governance 配置存在但非法：生产启动 FAIL；只有 GOVERNANCE_ENABLED=0 才显式跳过。
        self.gov_engine = None
        gov_enabled = os.getenv("GOVERNANCE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
        if gov_enabled and _GOV_AVAILABLE:
            base = self.cfg_dir or Path(os.getenv("NEWS_SIGNAL_DIR", "config/news_signal"))
            try:
                self.gov_engine = GovernanceEngine(GovernanceConfig(base).load_all())
            except Exception as exc:
                logger.error("Governance 配置非法，启动 FAIL: %s", exc)
                raise RuntimeError("Governance 配置非法；如确需临时停用请显式设置 GOVERNANCE_ENABLED=0") from exc
        elif not gov_enabled:
            logger.warning("Governance 已通过 GOVERNANCE_ENABLED=0 显式禁用")
        self.release_advisor_min_score = 60.0
        if self.release_advisor is not None and getattr(self.release_advisor, "min_score", None):
            self.release_advisor_min_score = float(self.release_advisor.min_score)

    # ------------------------------------------------------------------
    def process_file(self, eml_path: str | Path, reprocess: bool = False) -> Optional[ScreeningRecord]:
        eml_path = Path(eml_path)
        try:
            doc = parse_eml(eml_path)
        except Exception as e:  # noqa: BLE001
            logger.error("EML 解析失败 %s: %s", eml_path, e)
            return ScreeningRecord(email_id=str(eml_path), error=f"EML解析失败: {e}")
        return self._process_or_skip(doc, reprocess=reprocess or self.reprocess)

    def process_document(self, doc: EmailDocument, reprocess: bool = False) -> Optional[ScreeningRecord]:
        return self._process_or_skip(doc, reprocess=reprocess or self.reprocess)

    def _process_or_skip(self, doc: EmailDocument, reprocess: bool = False) -> Optional[ScreeningRecord]:
        # --reprocess/--rescore/--reanalyze 都允许重新生成 analysis_run；
        # parse cache 仍会被复用，避免重复 OCR。
        force = bool(reprocess or self.reprocess or self.rescore or self.reanalyze)
        reload_components = False
        if self.repo is not None:
            duplicate = self.repo.is_duplicate(doc)
            if duplicate and not force:
                hashes = self._compute_hashes()
                stale = self.repo.analysis_is_stale(
                    doc.email_id, hashes["political_rule_pack_hash"],
                    hashes["governance_rule_pack_hash"], hashes["scoring_rule_hash"],
                    hashes["prompt_hash"],
                    pipeline_version=self.pipeline_version,
                    llm_mode=self.llm_screener.mode,
                    llm_provider=self._llm_provider(),
                    llm_model=self.llm_model,
                    release_rule_hash=hashes["release_rule_hash"],
                    named_rule_hash=hashes["named_rule_hash"],
                    channel_entity_hash=hashes["channel_entity_hash"])
                if not stale:
                    logger.info("跳过重复且 analysis up-to-date: %s (%s)", doc.subject, doc.email_id)
                    return None
                logger.info("邮件已导入但 analysis stale，自动重新分析: %s", doc.email_id)
                reload_components = True
            if duplicate and force:
                logger.info("强制重新分析 (reprocess/rescore/reanalyze): %s", doc.email_id)
                reload_components = True
        if reload_components or force:
            self._reload_analysis_components()
        return self._process_document(doc)

    # ------------------------------------------------------------------
    def _process_document(self, doc: EmailDocument) -> ScreeningRecord:
        attachments_text: List[str] = []
        for att in doc.attachments:
            cached = (att.metadata or {}).get("cached_path", "")
            if not cached:
                continue
            if att.file_type not in TEXT_FILE_TYPES:
                att.extraction_status = "skipped"
                att.warnings.append("该类型附件不进文本抽取")
                continue
            source_sha = att.source_sha256 or att.sha256 or _sha256_file(Path(cached))
            att.source_sha256 = source_sha
            # Parse Cache key 必须稳定：parser/ocr 版本由当前配置决定，而不是由本次是否触发 OCR 决定。
            att.parser_version = PARSER_VERSION
            att.ocr_version = self.ocr_cache_version
            cache_hit = None
            if self.repo is not None:
                cache_hit = self.repo.lookup_attachment_parse_cache(
                    source_sha, att.parser_version, att.ocr_version)
            try:
                if cache_hit:
                    # 重复附件复用 parse cache：不重复 OCR、不重复解析。
                    att.text = cache_hit.get("text") or ""
                    att.text_sha256 = cache_hit.get("text_sha256") or ""
                    att.content_hash = att.text_sha256
                    att.metadata = {**(att.metadata or {}), **(cache_hit.get("metadata") or {})}
                    att.tables = cache_hit.get("tables") or []
                    att.extraction_status = cache_hit.get("extraction_status") or att.extraction_status
                    logger.info("附件 parse cache 命中: %s", source_sha[:12])
                else:
                    parsed = parse_attachment(cached, att.filename, ocr_enabled=self.ocr_enabled)
                    att.text = parsed.text
                    att.metadata = {**(att.metadata or {}), **(parsed.metadata or {})}
                    att.tables = parsed.tables
                    att.extraction_status = parsed.extraction_status
                    att.warnings = parsed.warnings
                    att.source_sha256 = parsed.source_sha256 or source_sha
                    att.text_sha256 = parsed.text_sha256
                    att.content_hash = parsed.content_hash
                    att.parser_version = PARSER_VERSION
                    att.ocr_version = self.ocr_cache_version
                    att.ocr_used = parsed.ocr_used
                    if self.repo is not None:
                        self.repo.save_attachment_parse_cache(att)
            except Exception as e:  # noqa: BLE001
                logger.warning("附件解析异常 %s: %s", att.filename, e)
                att.extraction_status = "failed"
                att.warnings.append(f"解析异常: {e}")
            if att.text and att.text.strip():
                attachments_text.append(f"\n===== 附件：{att.filename} =====\n{att.text}")
            if att.tables:
                tbl_lines = []
                for t in att.tables[:300]:
                    tbl_lines.append(f"[{t.get('sheet')} r{t.get('row')}c{t.get('col')}] {t.get('value')}")
                if tbl_lines:
                    attachments_text.append(f"\n===== 附件表格：{att.filename} =====\n" + "\n".join(tbl_lines))

        combined = doc.body_text
        if attachments_text:
            combined += "\n\n" + "\n\n".join(attachments_text)
        doc.combined_text = combined
        doc.original_text = combined
        doc.normalized_text = Normalizer.normalize(combined)

        rr = self.rule_engine.evaluate(combined)
        is_hard_noise, noise_reason, noise_hits = self._detect_noise_gate(doc)
        if is_hard_noise:
            self._apply_noise_cap_v1(doc, rr, noise_reason, noise_hits)
        else:
            self._apply_transactional_cap(doc, rr)
            is_hard_noise = any(
                (n.get("rule_id") if isinstance(n, dict) else getattr(n, "rule_id", "")) == "N01"
                and "事务性" in str(n.get("condition", "") if isinstance(n, dict) else getattr(n, "condition", ""))
                for n in (rr.negative_matches or [])
            )
        no_new = self._judge_no_new_evidence(doc, rr)
        if no_new != rr.no_new_evidence:
            rr = self.rule_engine.evaluate(combined, no_new_evidence=no_new)
            if is_hard_noise:
                self._apply_noise_cap_v1(doc, rr, noise_reason, noise_hits)
            else:
                self._apply_transactional_cap(doc, rr)

        known = self.known_matcher.match(
            persons=rr.target_persons_found, companies=rr.target_orgs_found)

        # V4 Governance 在 LLM 之前运行，和 V1 一起进入 UnifiedSignalSet。
        gov = None
        if self.gov_engine is not None:
            try:
                gov = self.gov_engine.evaluate(combined, has_attachment=bool(doc.attachments))
            except Exception as exc:
                logger.error("Governance evaluate failed: %s", exc)
                raise
            if is_hard_noise and gov is not None:
                self._apply_noise_cap_v4(doc, gov, noise_reason, noise_hits)
        gov_cats = list(getattr(gov, "categories", []) or [])
        gov_score = float(getattr(gov, "score", 0.0) or 0.0)
        provisional = self.merger.merge(
            rule=rr, llm=None, score=None, governance=gov, known_news=known,
            political_score=rr.rule_score, governance_score=gov_score,
            attachments=doc.attachments, email_id=doc.email_id)

        body_mode = self._external_body_mode()
        llm = None
        if not (body_mode and is_hard_noise):   # 硬噪声不外发，省费用也少暴露
            llm = self._maybe_llm(doc, rr, provisional, gov, known)
        if llm is None:
            llm = self._fallback_llm(doc, rr)

        # Unified final scoring：V1 final + V4 final，不把 Governance 压回 V1。
        fs = self.scorer.score(rr, llm, known_news=known)
        if is_hard_noise:
            fs.final_score = min(float(fs.final_score or 0.0), 15.0)
            fs.priority = "D"
        political_final = float(fs.final_score or 0.0)
        final_score, final_priority, fusion_reason = self.unified_scorer.fuse(
            political_final, gov_score, rr.matched_categories, gov_cats,
            fs.priority, str(getattr(gov, "priority", "") or ""))
        if is_hard_noise:
            final_score = min(final_score, 15.0)
            final_priority = "D"
            fusion_reason = "global_noise_gate"
        fast_track = (not is_hard_noise) and self._check_fast_track(doc, rr, gov)
        if fast_track and final_score < 60.0:
            final_score = 60.0
            final_priority = "B"
            fusion_reason = f"{fusion_reason}+fast_track"
        # Phase 3: 真实 LLM API 裁决联动（仅 llm_status == "ok" 时生效；FAST_TRACK 只告警不压破 B 级）
        llm_flags: List[str] = []
        if not is_hard_noise and getattr(llm, "llm_status", "") == "ok":
            verdict = str(getattr(llm, "verdict", "") or "").strip().upper()
            is_irrelevant = getattr(llm, "relevant", True) is False
            if verdict == "NOISE":
                if fast_track:
                    llm_flags.append("LLM_WARN_NOISE")
                else:
                    if final_score > 20.0:
                        final_score = 20.0
                        final_priority = "D"
                        fusion_reason = f"{fusion_reason}+llm_cap_noise"
                    llm_flags.append("LLM_NOISE")
            elif verdict in ("TRIVIAL", "RUMOR", "NEWS_REPOST") or is_irrelevant:
                tag = verdict if verdict in ("TRIVIAL", "RUMOR", "NEWS_REPOST") else "IRRELEVANT"
                if fast_track:
                    llm_flags.append(f"LLM_WARN_{tag}")
                else:
                    if final_score > 55.0:
                        final_score = 55.0
                        final_priority = "C"
                        fusion_reason = f"{fusion_reason}+llm_cap_{tag.lower()}"
                    llm_flags.append(f"LLM_CAP_{tag}")
            elif body_mode and verdict == "ACTIONABLE":
                # 模型读过正文后可以提分；只提到待审门槛，更高级别仍须规则与证据支撑。
                llm_flags.append("LLM_PROMOTE")
                if final_score < 60.0:
                    final_score, final_priority = 60.0, "B"
                    fusion_reason = f"{fusion_reason}+llm_promote"
            elif body_mode and verdict == "WATCH":
                if final_score < 40.0:
                    final_score, final_priority = 40.0, "C"
                    fusion_reason = f"{fusion_reason}+llm_watch"
            if getattr(llm, "supervision_target_type", "") in EXCLUDED_SUPERVISION_TARGETS:
                # 编辑范围之外：不论证据强弱都移出待审（含 fast_track），但保留标记供复查。
                llm_flags.append("OUT_OF_SCOPE")
                final_score, final_priority = min(final_score, 35.0), "D"
                fusion_reason = f"{fusion_reason}+out_of_scope"
        elif not is_hard_noise and body_mode:
            # 应由模型读正文却没读成（断线、限流、脱敏复检不过）：规则低分不可信，
            # 至少留在 C 级并打标记，避免线索静默沉到 D。
            llm_flags.append("LLM_UNREAD")
            if final_score < 40.0:
                final_score, final_priority = 40.0, "C"
                fusion_reason = f"{fusion_reason}+llm_unread"
        fs.final_score = final_score
        fs.priority = final_priority
        fs.governance_score = gov_score
        fs.primary_track = provisional.primary_track
        fs.unified_reason = fusion_reason
        unified = self.merger.merge(
            rule=rr, llm=llm, score=fs, governance=gov, known_news=known,
            political_score=political_final, governance_score=gov_score,
            attachments=doc.attachments, email_id=doc.email_id)
        unified.final_score = fs.final_score
        unified.priority = fs.priority
        if fast_track and "FAST_TRACK" not in unified.risk_flags:
            unified.risk_flags.append("FAST_TRACK")
        if is_hard_noise and "NOISE_GATE" not in unified.risk_flags:
            unified.risk_flags.append("NOISE_GATE")
        for lf in llm_flags:
            if lf not in unified.risk_flags:
                unified.risk_flags.append(lf)

        rec = ScreeningRecord(email_id=doc.email_id, email=doc, rule=rr, llm=llm,
                              score=fs, known_news=known, unified_signals=unified)
        if gov is not None:
            rec.governance_categories = gov_cats
            rec.governance_keywords = dict(gov.keywords)
            rec.governance_patterns = list(gov.patterns)
            rec.governance_score = gov_score
            rec.governance_priority = str(getattr(gov, "priority", "") or "")
            rec.governance_dims = dict(gov.dims)
            rec.governance_negatives = list(getattr(gov, "negatives", []) or [])
            rec.governance_enhance = dict(getattr(gov, "enhance", {}) or {})
            rec.governance_details = list(getattr(gov, "details", []) or [])

        rec.summary_zh = _summary_for(rec, rr, llm, fs, unified, gov)
        if body_mode and llm.llm_status == "ok" and llm.one_sentence_summary:
            # 规则摘要对口语来信多为空话；改用模型读正文后的概述。
            rec.summary_zh = (f"{llm.one_sentence_summary[:160]}"
                              f"（AI 依脱敏正文概述，综合评分{fs.final_score:.0f}/{fs.priority}级，尚待核实）")
            if (llm.supervision_target_type in FOCUS_SUPERVISION_TARGETS
                    and fs.priority in ("S", "A", "B")):
                rec.summary_zh = "【重点监督】" + rec.summary_zh
            elif "OUT_OF_SCOPE" in llm_flags:
                rec.summary_zh = "【非监督范围：其他政党】" + rec.summary_zh
        elif "LLM_UNREAD" in llm_flags:
            rec.summary_zh = "【AI 未读到本信，评分不可靠，请人工查看原文】" + rec.summary_zh
        vt = list(llm.verification_targets or [])
        if gov_cats:
            for t in verification_targets_for(gov_cats):
                if t not in vt:
                    vt.append(t)
        if fs.priority in ("S", "A", "B") and not vt:
            vt = llm.verification_targets or self.llm_screener._make_verification_targets(rr, [], [])
        rec.verification_targets = vt
        # Governance 语义同步到 LLM 结果字段（不把 Gxx 混入 political llm.categories，保持双轨独立）。
        if gov_cats:
            if not llm.reason_for_attention:
                llm.reason_for_attention = rec.summary_zh
            if not llm.one_sentence_summary:
                llm.one_sentence_summary = rec.summary_zh
            if not llm.verification_targets:
                llm.verification_targets = list(vt)

        # V2/V3 只在 Governance 成为主轨/Mixed 时携带 governance 语义，避免污染纯政治线索既有路由。
        include_gov = bool(gov_cats) and unified.primary_track in ("GOVERNANCE", "MIXED")
        if self.release_advisor is not None and fs.priority in ("S", "A", "B") \
                and fs.final_score >= self.release_advisor_min_score:
            try:
                rel = self.release_advisor.advise(
                    email_id=doc.email_id, rule=rr, llm=llm, score=fs, doc=doc,
                    governance_categories=gov_cats if include_gov else [],
                    unified=unified)
                rec.release_recommendation = rel.to_dict()
            except Exception as e:  # noqa: BLE001
                logger.error("首发渠道推荐失败 %s: %s", doc.email_id, e)
                rec.release_recommendation = None
        if self.named_advisor is not None and rec.release_recommendation is not None \
                and fs.priority in ("S", "A", "B") \
                and fs.final_score >= self.release_advisor_min_score:
            try:
                named = self.named_advisor.advise(
                    email_id=doc.email_id, rule=rr, llm=llm, score=fs,
                    release_recommendation=rec.release_recommendation, doc=doc,
                    governance_categories=gov_cats if include_gov else [],
                    unified=unified)
                rec.named_channel_recommendation = named.to_dict()
            except Exception as e:  # noqa: BLE001
                logger.error("具名渠道推荐失败 %s: %s", doc.email_id, e)
                rec.named_channel_recommendation = None

        # 持久化：整封邮件一个业务事务，任一 save 抛异常则 rollback。
        if self.repo is not None:
            try:
                hashes = self._compute_hashes()
                with self.repo.db.transaction():
                    run_id = self.repo.start_analysis_run(
                        doc.email_id,
                        pipeline_version=self.pipeline_version,
                        political_rule_pack_hash=hashes["political_rule_pack_hash"],
                        governance_rule_pack_hash=hashes["governance_rule_pack_hash"],
                        scoring_rule_hash=hashes["scoring_rule_hash"],
                        prompt_hash=hashes["prompt_hash"],
                        llm_mode=self.llm_screener.mode,
                        llm_provider=self._llm_provider(),
                        llm_model=self.llm_model,
                        release_rule_hash=hashes["release_rule_hash"],
                        named_rule_hash=hashes["named_rule_hash"],
                        channel_entity_hash=hashes["channel_entity_hash"])
                    self.repo.save_email(doc, force=True)
                    if gov is not None:
                        self.repo.save_governance(doc.email_id, gov)
                    self.repo.save_record(rec, store_full=False)
                    if rec.release_recommendation is not None:
                        from ..release_advisor.models import ReleaseRecommendation
                        rel_dict = dict(rec.release_recommendation)
                        rel_dict.pop("email_id", None)
                        self.repo.save_release_recommendation(
                            ReleaseRecommendation(email_id=doc.email_id, **{
                                k: v for k, v in rel_dict.items()
                                if k in ReleaseRecommendation.__dataclass_fields__}))
                    if rec.named_channel_recommendation is not None:
                        self.repo.save_named_channel_recommendations(
                            doc.email_id, rec.named_channel_recommendation)
                    self.repo.finish_analysis_run(run_id, "ok")
            except Exception as e:  # noqa: BLE001
                logger.error("落库失败并已 rollback %s: %s", doc.email_id, e)
                raise
        return rec

    # ------------------------------------------------------------------
    def _compute_hashes(self) -> Dict[str, str]:
        """每次 stale 判断/analysis_run 都重新读取配置，避免同一进程内规则更新被旧 hash 挡住。"""
        return {
            "political_rule_pack_hash": _rule_pack_hash(self.cfg_dir),
            "governance_rule_pack_hash": _governance_rule_pack_hash(self.cfg_dir),
            "scoring_rule_hash": _scoring_rule_hash(self.cfg_dir),
            "prompt_hash": _prompt_hash(self.cfg_dir),
            "release_rule_hash": _release_rule_hash(self.cfg_dir),
            "named_rule_hash": _named_rule_hash(self.cfg_dir),
            "channel_entity_hash": _channel_entity_hash(self.cfg_dir),
        }

    def _reload_analysis_components(self) -> None:
        """reprocess/stale 时重新加载规则、Prompt、V2/V3 规则，避免用旧内存对象重新分析。"""
        cfg_dir = self.cfg_dir
        if not cfg_dir:
            return
        try:
            self.config = RuleConfig(cfg_dir).load_all()
            self.rule_engine = RuleEngine(self.config)
            self.scorer = FinalScorer(self.config, self.known_matcher)
            self.llm_screener.rule_config = self.config
            self.llm_screener._prompt = self.config.llm_prompt
            # Governance
            gov_enabled = os.getenv("GOVERNANCE_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
            if gov_enabled and _GOV_AVAILABLE:
                self.gov_engine = GovernanceEngine(GovernanceConfig(cfg_dir).load_all())
            # V2
            if self.release_advisor is not None:
                from ..release_advisor.llm_advisor import ReleaseAdvisor
                mode = getattr(self.release_advisor, "mode", getattr(self.llm_screener, "mode", "template"))
                allow = bool(getattr(self.release_advisor, "allow_llm", True))
                min_score = getattr(self.release_advisor, "min_score", None)
                self.release_advisor = ReleaseAdvisor(self.config, mode=mode,
                                                      allow_llm=allow, min_score=min_score)
                self.release_advisor_min_score = float(getattr(self.release_advisor, "min_score", 60.0) or 60.0)
            # V3
            if self.named_advisor is not None:
                from ..named_channel.advisor import NamedChannelAdvisor
                mode = getattr(self.named_advisor, "mode", getattr(self.llm_screener, "mode", "template"))
                allow = bool(getattr(self.named_advisor, "allow_llm", True))
                self.named_advisor = NamedChannelAdvisor(mode=mode, allow_llm=allow)
            logger.info("已重新加载规则/Prompt/V2/V3 配置用于 stale/reprocess")
        except Exception as exc:  # noqa: BLE001
            logger.warning("重新加载分析配置失败，继续使用当前内存配置: %s", exc)

    def _llm_provider(self) -> str:
        if self.llm_screener.mode != "api":
            return "template"
        try:
            return urlparse(self.llm_base_url or "").hostname or ""
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------
    _PERSONAL_SENDERS = ("citiccard.com", "cmbchina.com", "ccb.com", "icbc.com.cn", "abchina.com",
                         "boc.cn", "bankcomm.com", "cib.com.cn", "spdb.com.cn", "cmbc.com.cn",
                         "cebbank.com", "pingan.com", "cgbchina.com.cn", "hxb.com.cn", "paypal.com",
                         "alipay.com", "tenpay.com", "apple.com", "microsoft.com", "github.com",
                         "51fapiao.cloud", "fapiao", "ceair.com", "csair.com", "mu.com", "chinaair.com",
                         "damai.cn", "maoyan.com", "meituan.com", "dianping.com", "ele.me",
                         "didiglobal.com", "xiaojuche.com", "helloinc.com", "qingtengzhuche.com",
                         "amap.com", "taobao.com", "tmall.com", "jd.com", "reddit.com", "feedspot.com")
    _PERSONAL_SIGNALS = ("电子账单", "電子帳單", "信用卡账单", "信用卡帳單", "账单已产生", "帳單已產生",
                         "应还款总额", "應還款總額", "月结单", "月結單", "本期账单", "本期帳單",
                         "个人消费卡", "個人消費卡", "对账单", "對帳單", "电子发票", "電子發票",
                         "数电发票", "數電發票", "电子行程单", "電子行程單", "行程单", "行程單",
                         "报销凭证", "報銷憑證", "发票开具成功", "發票開具成功", "价税合计", "價稅合計",
                         "发票号码", "發票號碼", "购方名称", "購方名稱", "积分变动", "積分變動",
                         "里程到期", "里程變動", "验证码", "驗證碼", "确认邮箱", "確認郵箱",
                         "体检报告", "體檢報告", "会员积分", "會員積分", "升级提醒")

    # 出现指控语气时，只凭正文用词不得判为账单/广告（假发票核销、折扣回扣正是爆料内容）。
    _ACCUSATION_CUES = (
        "检举", "举报", "爆料", "投诉", "陈情", "贪", "贿", "回扣", "红包", "收钱", "好处",
        "假发票", "核销", "造假", "虚报", "浮报", "不实", "弊", "违法", "违规", "黑箱",
        "暴增", "乱算", "被骗", "不受理", "没人管", "偷工减料", "对不起来", "差额",
        "受害", "调走", "护航", "图利", "掩盖", "隐瞒",
    )
    # 群发邮件才有的版式文字；「优惠/折扣」等普通词不能单独证明是广告。
    _BULK_MAIL_SIGNALS = (
        "unsubscribe", "manage preferences", "view in browser", "view this email",
        "email to a friend", "no longer wish to receive", "stop receiving", "newsletter",
        "退订", "不再收到", "停止接收", "电子报", "广告邮件",
    )

    _MARKETING_SIGNALS = (
        "unsubscribe", "manage preferences", "view in browser", "view this email",
        "email to a friend", "no longer wish to receive", "stop receiving",
        "newsletter", "early bird", "rss feeds", "latest posts", "read more",
        "退订", "退訂", "不再收到", "停止接收", "电子报", "電子報",
        "促销", "促銷", "早鸟", "早鳥", "优惠", "優惠", "折扣", "广告邮件", "廣告郵件",
    )
    _NOISE_ATTACHMENT_TERMS = (
        "invoice", "receipt", "statement", "bill", "fapiao",
        "发票", "發票", "账单", "帳單", "对账单", "對帳單", "行程单", "行程單", "收据", "收據",
    )
    _RAW_EVIDENCE_TERMS = (
        "银行流水", "汇款单", "存折", "合同", "契约", "内部公文", "签呈",
        "标书", "底价表", "账册", "帐册", "录音", "录影", "录像", "内部邮件",
        "未公开", "错误码", "三联单", "对价", "汇款纪录",
    )
    _SUPERVISION_TARGETS = (
        *PARTY_TERMS, "立委", "议员", "市长", "县长", "局长", "处长",
        "主委", "政务官", "党部", "行政院", "立法院", "监察院", "部会",
        "市府", "县府", "公股", "标案", "采购", "政府补助", "预算",
    )

    def _has_strong_non_noise_attachment(self, doc: EmailDocument) -> bool:
        for att in doc.attachments or []:
            ft = (getattr(att, "file_type", "") or "").lower()
            if ft not in ("pdf", "docx", "xlsx", "csv", "jpg", "png"):
                continue
            fname = (getattr(att, "filename", "") or "").lower()
            if any(t in fname for t in self._NOISE_ATTACHMENT_TERMS):
                continue
            return True
        return False

    def _looks_like_bill(self, hits: List[str], doc: EmailDocument) -> bool:
        """非已知账单寄件域时，仅凭内容判断是否为账单/发票通知。"""
        full = to_simplified(f"{doc.subject or ''} {doc.normalized_text or ''}").lower()
        # 繁简两写是同一个词，去重后再计数
        distinct = {to_simplified(h) for h in hits}
        return (len(distinct) >= 2
                and any(k in full for k in ("开具", "电子", "发票", "账单", "帐单"))
                and not any(c in full for c in self._ACCUSATION_CUES))

    def _detect_noise_gate(self, doc: EmailDocument) -> tuple[bool, str, List[str]]:
        sender = (doc.sender or "").lower()
        subject = doc.subject or ""
        text = (doc.normalized_text or "").lower()
        is_personal_sender = any(d in sender for d in self._PERSONAL_SENDERS)
        tx_hits = [s for s in self._PERSONAL_SIGNALS if s.lower() in subject.lower() or s.lower() in text]
        if (is_personal_sender and tx_hits) or self._looks_like_bill(tx_hits, doc):
            return True, "个人消费凭证/官方通知类事务性邮件", tx_hits[:4]
        mk_hits = [s for s in self._MARKETING_SIGNALS if s.lower() in subject.lower() or s.lower() in text]
        # 须有群发版式特征；在此前提下 >= 3 拦截，>= 2 且无非账单强证据附件时拦截
        if not any(to_simplified(h) in self._BULK_MAIL_SIGNALS for h in mk_hits):
            return False, "", []
        if len(mk_hits) >= 3 or (len(mk_hits) >= 2 and not self._has_strong_non_noise_attachment(doc)):
            return True, "营销/订阅/电子报噪声邮件", mk_hits[:5]
        return False, "", []

    def _apply_noise_cap_v1(self, doc: EmailDocument, rr: RuleResult, reason: str, hits: List[str]):
        rr.rule_score = min(rr.rule_score, 15.0)
        rr.matched_patterns = []
        rr.matched_categories = []
        rr.money = []
        for k in list(rr.matched_keywords.keys()):
            rr.matched_keywords[k] = []
        rr.negative_matches.append({
            "rule_id": "N01", "condition": reason,
            "score_delta": -45.0, "max_score": 15.0, "matched_terms": hits[:5], "snippets": []})
        logger.info("全局硬去噪降权 V1 (%s): %s (%s)", reason, doc.subject, _mask_sender(doc.sender))

    def _apply_noise_cap_v4(self, doc: EmailDocument, gov: Any, reason: str, hits: List[str]):
        gov.score = min(float(getattr(gov, "score", 0.0) or 0.0), 15.0)
        gov.priority = "D"
        gov.categories = []
        gov.patterns = []
        negs = list(getattr(gov, "negatives", []) or [])
        negs.append({
            "rule_id": "GN05", "condition": reason,
            "score_delta": -45.0, "max_score": 15.0, "matched_terms": hits[:5]})
        gov.negatives = negs
        logger.info("全局硬去噪降权 V4 (%s): %s (%s)", reason, doc.subject, _mask_sender(doc.sender))

    def _check_fast_track(self, doc: EmailDocument, rr: RuleResult, gov: Any) -> bool:
        """防漏报安全网：强原始证据 + 明确监督对象 -> 保底 B 级(60)。

        附件本身不算证据：采访邀请、履历、报价单都带附件。只有读不出文字的附件
        （照片、扫描件）配上指控语气时，才因程序无从判断而交人工。
        """
        text = to_simplified(f"{doc.subject or ''} {doc.normalized_text or ''}").lower()
        has_raw_ev = any(t.lower() in text for t in self._RAW_EVIDENCE_TERMS)
        if not has_raw_ev:
            unreadable = any(not (a.text or "").strip() for a in doc.attachments or [])
            has_raw_ev = (unreadable and self._has_strong_non_noise_attachment(doc)
                          and any(c in text for c in self._ACCUSATION_CUES))
        if not has_raw_ev:
            return False
        has_target = bool(rr.target_persons_found or rr.target_orgs_found) or any(
            t in text for t in self._SUPERVISION_TARGETS
        )
        return has_target

    def _apply_transactional_cap(self, doc: EmailDocument, rr: RuleResult):
        sender = (doc.sender or "").lower()
        subject = doc.subject or ""
        text = doc.normalized_text
        is_personal_sender = any(d in sender for d in self._PERSONAL_SENDERS)
        hits = [s for s in self._PERSONAL_SIGNALS if s in subject or s in text]
        if (is_personal_sender and hits) or self._looks_like_bill(hits, doc):
            rr.rule_score = min(rr.rule_score, 15.0)
            rr.matched_patterns = []
            rr.matched_categories = []
            rr.money = []
            for k in list(rr.matched_keywords.keys()):
                rr.matched_keywords[k] = []
            rr.negative_matches.append({
                "rule_id": "N01", "condition": "个人消费凭证/官方通知类事务性邮件",
                "score_delta": -30.0, "max_score": 30.0, "matched_terms": hits[:4], "snippets": []})
            logger.info("个人事务性邮件降权: %s (%s)", doc.subject, _mask_sender(sender))

    def _judge_no_new_evidence(self, doc: EmailDocument, rr: RuleResult) -> bool:
        text = doc.normalized_text
        old_signals = ["去年", "先前", "当年", "当时", "旧闻", "过去", "转发", "转贴", "转载",
                       "曾报道", "曾報導", "旧案", "当年新闻", "旧新闻"]
        news_signals = ["报道", "報導", "新闻", "新聞", "记者", "記者", "媒体", "媒體"]
        has_old = any(s in text for s in old_signals)
        has_news = any(s in text for s in news_signals)
        has_new = bool(rr.money)
        has_new = has_new or bool(rr.matched_keywords.get("E"))
        if rr.no_new_evidence:
            return True
        if has_old and has_news and not has_new:
            return True
        return False

    # ------------------------------------------------------------------
    def _external_body_mode(self) -> bool:
        """外部模型且隐私等级为 REDACTED_BODY：模型可读脱敏正文。"""
        client = self.llm_screener.client
        return bool(self.allow_llm and self.llm_screener.mode == "api"
                    and client is not None and getattr(client, "is_external", False)
                    and getattr(getattr(client, "policy", None), "privacy", None)
                    == PrivacyLevel.REDACTED_BODY)

    @staticmethod
    def _redacted_email(doc: EmailDocument) -> str:
        """标题+正文脱敏；附件只说明类型与数量，内容和文件名都不外发。"""
        body = redact_body(f"{doc.subject or ''}\n{doc.body_text or ''}", sender=doc.sender or "")
        types = [str(a.file_type or "unknown") for a in doc.attachments or []]
        if types:
            body += f" [附件{len(types)}个：{'、'.join(types[:10])}；内容未提供]"
        return body

    def _maybe_llm(self, doc: EmailDocument, rr: RuleResult, unified=None,
                   governance=None, known_news=None) -> Optional[LLMResult]:
        """LLM 触发语义：

        A. rule_score >= LLM_TRIGGER_SCORE
        OR
        B. RULE_TRIGGER_EXTRA=true 且命中高价值 Pattern
        OR
        C. RULE_TRIGGER_EXTRA=true 且 E 类证据 + 明确目标人物/机构 + 具体金额

        External 仍只发送 SafePayload，因此 Extra 触发不会引入 raw data 泄露。
        """
        trigger = False
        reason = ""
        if self._external_body_mode():
            # 规则只认固定措辞，不能由它决定哪些信值得模型读。
            trigger = True
            reason = "redacted_body:全部非噪声邮件"
        elif rr.rule_score >= self.llm_trigger_score:
            trigger = True
            reason = f"rule_score={rr.rule_score}>={self.llm_trigger_score}"
        elif self.rule_trigger_extra:
            hp = [p for p in rr.matched_patterns
                  if p.pattern_id not in ("P20",) and p.pattern_score >= 70]
            if hp:
                trigger = True
                reason = f"extra:高价值Pattern {hp[0].pattern_id}"
            else:
                has_target = bool(rr.target_persons_found or rr.target_orgs_found)
                if rr.matched_keywords.get("E") and has_target and rr.money:
                    trigger = True
                    reason = "extra:E类证据+目标+具体金额"
        if not trigger:
            return None
        logger.info("触发 LLM (%s): %s", reason, doc.subject)
        if not self.allow_llm:
            return None
        if self.llm_screener.mode == "api" and self.llm_screener.client is not None \
                and getattr(self.llm_screener.client, "is_external", False):
            from ..security.payload_builder import SafePayloadBuilder
            policy = getattr(self.llm_screener.client, "policy", None)
            redacted_email = ""
            if self._external_body_mode():
                try:
                    redacted_email = self._redacted_email(doc)
                except PrivacyViolation as exc:
                    logger.warning("脱敏复检未通过，正文不外发: %s (%s)", doc.email_id, exc)
                    return LLMResult(llm_status="blocked", relevant=False)
            safe = SafePayloadBuilder(policy=policy).build_v1(
                rule=rr, llm=None, score=None, governance=governance,
                unified=unified, known_news=known_news, email_id=doc.email_id,
                redacted_email=redacted_email)
            out = self.llm_screener.screen_safe(safe, rr)
            if redacted_email:
                # 模型只见过代号；剔除后，摘要与评分改用本地识别的真实人名、机构。
                for field_name in ("target_persons", "target_organizations"):
                    setattr(out, field_name, [x for x in getattr(out, field_name) or []
                                              if not _PLACEHOLDER_RE.search(str(x))])
            return out
        return self.llm_screener.screen(doc.combined_text, doc.subject, doc.sender, rr)

    def _fallback_llm(self, doc: EmailDocument, rr: RuleResult) -> LLMResult:
        if rr.rule_score < self.llm_trigger_score:
            return LLMResult(llm_status="degraded", relevant=False)
        raw = self.llm_screener._screen_template(doc.combined_text, doc.subject, doc.sender, rr)
        ok, cleaned, errors = __import__("app.llm.schemas", fromlist=["validate_result"]).validate_result(raw)
        llm = LLMResult(llm_status="degraded", relevant=False)
        if ok:
            llm = LLMResult(llm_status="degraded", **cleaned)
        return llm

    # ------------------------------------------------------------------
    def process_directory(self, inbox: str | Path, reprocess: bool = False) -> List[ScreeningRecord]:
        inbox = Path(inbox)
        records = []
        for eml in sorted(inbox.glob("*.eml")):
            rec = self.process_file(eml, reprocess=reprocess)
            if rec is not None:
                records.append(rec)
        return records
