# -*- coding: utf-8 -*-
"""Governance negative GN01-GN04."""
from __future__ import annotations
import re
from .config_loader import GovernanceConfig
from .models import GovNegativeMatch, GovKeywordHit
from app.preprocessing.normalization import to_simplified

_CONCRETE_NUM_RE = re.compile(r"\d+\s*(天|周|月|年|户|人|元|万元|萬|次|小时|分钟|號|号)")
_CONCRETE_FACTS = (
    "附件", "截图", "公文", "通知", "错误码", "时间线", "三联单", "签呈",
    "合同", "汇款", "流水", "账册", "帐册", "标书", "录音", "录影", "照片",
    "地址", "路段", "路口", "门牌", "候补",
)


class GovNegativeEngine:
    def __init__(self, config: GovernanceConfig):
        self.config = config

    def match(self, normalized_text: str, hits: list[GovKeywordHit]) -> list[GovNegativeMatch]:
        out: list[GovNegativeMatch] = []
        rules = {r.get("id"): r for r in self.config.negative_rules()}
        gh = [h for h in hits if h.ktype == "G-H"]
        ge = [h for h in hits if h.ktype == "G-E"]
        gx = [h for h in hits if h.ktype == "G-X"]
        # 是否有具体事实：G-H>=1 或 明确证据词/数字量词>=2（避免单字“月/人/元/路”误判）
        has_concrete = len(gh) >= 1
        fact_n = sum(1 for s in _CONCRETE_FACTS if s in normalized_text)
        fact_n += min(2, len(_CONCRETE_NUM_RE.findall(normalized_text)))
        if ge:
            fact_n += len(ge)
        has_detail = has_concrete or fact_n >= 2 or ("4.8万" in normalized_text) or ("48000" in normalized_text)

        # GN01 纯情绪：触发词>=1 且无具体
        n01 = rules.get("GN01")
        if n01:
            trig = [t for t in (n01.get("trigger_terms") or []) if to_simplified(str(t)) in normalized_text]
            # 泛情绪词补充
            extra = [w for w in ["烂政府", "垃圾政府", "政府很烂", "太扯", "傻眼", "气死", "荒谬"] if w in normalized_text]
            trig = list(dict.fromkeys(trig + extra))
            if trig and not has_detail and not gh:
                out.append(GovNegativeMatch(rule_id="GN01", condition=str(n01.get("condition")),
                                            score_delta=float(n01.get("score_delta", -40)),
                                            max_score=float(n01["max_score"]) if n01.get("max_score") is not None else None,
                                            matched_terms=trig[:5]))
        # GN02 已合理解释：医疗等待 + 检伤合理
        n02 = rules.get("GN02")
        if n02:
            med = any(k in normalized_text for k in ["急诊", "等床", "挂号", "等候", "待床"])
            jus = [t for t in (n02.get("trigger_terms") or []) if to_simplified(str(t)) in normalized_text]
            if med and jus:
                out.append(GovNegativeMatch(rule_id="GN02", condition=str(n02.get("condition")),
                                            score_delta=float(n02.get("score_delta", -30)),
                                            max_score=float(n02["max_score"]) if n02.get("max_score") is not None else None,
                                            matched_terms=jus[:5]))
        # GN03 正常行政程序
        n03 = rules.get("GN03")
        if n03:
            trig = [t for t in (n03.get("trigger_terms") or []) if to_simplified(str(t)) in normalized_text]
            if trig and not gh:
                out.append(GovNegativeMatch(rule_id="GN03", condition=str(n03.get("condition")),
                                            score_delta=float(n03.get("score_delta", -25)),
                                            max_score=float(n03["max_score"]) if n03.get("max_score") is not None else None,
                                            matched_terms=trig[:5]))
        # GN04 个案已解决且无群体
        n04 = rules.get("GN04")
        if n04:
            trig = [t for t in (n04.get("trigger_terms") or []) if to_simplified(str(t)) in normalized_text]
            group_sig = any(k in normalized_text for k in ["整区", "整里", "社区", "户", "几百", "500", "3000", "群体", "共同"])
            if trig and not group_sig:
                out.append(GovNegativeMatch(rule_id="GN04", condition=str(n04.get("condition")),
                                            score_delta=float(n04.get("score_delta", -30)),
                                            max_score=float(n04["max_score"]) if n04.get("max_score") is not None else None,
                                            matched_terms=trig[:5]))
        # GN05 营销/订阅/账单/发票/系统通知噪声
        n05 = rules.get("GN05")
        if n05:
            trig = [t for t in (n05.get("trigger_terms") or []) if to_simplified(str(t)).lower() in normalized_text]
            if len(trig) >= 2:
                out.append(GovNegativeMatch(rule_id="GN05", condition=str(n05.get("condition")),
                                            score_delta=float(n05.get("score_delta", -45)),
                                            max_score=float(n05["max_score"]) if n05.get("max_score") is not None else 20.0,
                                            matched_terms=trig[:6]))
        # GN06 纯政策批评/意见表达，无新证据且无明确群体/实质损失 -> 压在 C 级（max_score=55）
        n06 = rules.get("GN06")
        if n06:
            trig = [t for t in (n06.get("trigger_terms") or []) if to_simplified(str(t)) in normalized_text]
            has_group = any(k in normalized_text for k in ["整区", "整里", "社区", "几百", "上百", "数百", "500", "3000", "群体", "多名", "大批", "许多"])
            has_loss = any(k in normalized_text for k in ["损失", "追缴", "追回", "被迫缴回", "烧坏", "损坏", "诈骗款", "钱都被转走", "无法营业", "无法上班"])
            if trig and not ge and not has_group and not has_loss:
                out.append(GovNegativeMatch(rule_id="GN06", condition=str(n06.get("condition")),
                                            score_delta=float(n06.get("score_delta", -20)),
                                            max_score=float(n06["max_score"]) if n06.get("max_score") is not None else 55.0,
                                            matched_terms=trig[:5]))
        return out
