#!/usr/bin/env python3
"""RackNerd VPS 极轻量只读 SQLite 新闻库 HTTP 桥接服务（纯 Python 3 标准库，零外部依赖）。

V2.0（深度适配 tw-news-monitor Schema v8 + 通用 SQLite 回退）：
- 严格只读打开（mode=ro + PRAGMA query_only=ON + busy_timeout=5000），与 WAL 模式运行的 tw-news-monitor.timer 零锁冲突；
- 原生识别 tw-news-monitor 的 data/news.db 表结构：
    1) articles LEFT JOIN article_texts（全文正文检索 + 摘要回退，自动用 COALESCE(published_at, fetched_at)）；
    2) article_search FTS5 索引（兼容其逐字分词 + 繁体归一化 + BM25 权重，并自动补充尚未进索引的新入库文章）；
    3) news_topics（民调 / 地下赌盘 / 九合一选举等结构化标注）；
    4) social_post JOIN political_person（政治人物与 20 位台湾 KOL 社群动态同步检索与热点汇总）；
    5) 热点汇总自动过滤 delivery_eligible=0 的娱乐/彩票/美食噪音，保证热点口径干净；
- 内置零依赖简繁双向映射（支持简体查询精准命中台湾繁体新闻，如「光电 补助」命中「光電 補助」）；
- 同时兼容任意通用单表 SQLite 新闻库及多库联合查询（NEWS_DB_PATHS / 多个 --db）。

提供 3 个只读接口（配置 NEWS_BRIDGE_TOKEN 时强制 Bearer Token 鉴权）：
    GET /health
    GET /api/news/search?q=关键词&days=90&limit=10
    GET /api/news/hotspots?hours=72&limit=20
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

BRIDGE_VERSION = "2.0.0"

_TABLE_NAME_HINTS = ("news", "article", "articles", "items", "posts", "stories", "feed", "entries")
_COL_CANDIDATES = {
    "title": ("title", "headline", "subject", "name", "news_title"),
    "content": ("content", "body", "text", "summary", "description", "snippet", "full_text", "article_text"),
    "source": ("source", "source_name", "media", "site", "publisher", "channel", "site_name", "feed_name"),
    "url": ("url", "link", "article_url", "source_url", "href"),
    "published_at": ("published_at", "pub_date", "publish_time", "published", "created_at", "fetched_at", "crawl_time", "time", "date"),
}

_STOPWORDS = {
    "我们", "你们", "他们", "自己", "因为", "所以", "但是", "如果", "虽然", "已经",
    "目前", "今天", "昨日", "今日", "今年", "记者", "报道", "表示", "指出", "认为",
    "强调", "回应", "说明", "发布", "最新", "消息", "新闻", "台湾", "中华", "民国",
    "进行", "相关", "可能", "持续", "进一步", "针对", "关于", "以及", "一个", "没有",
    "不是", "可以", "应该", "需要", "曝光", "引发", "关注", "网友", "大家", "什么",
    "我們", "你們", "他們", "因為", "雖然", "已經", "記者", "報導", "強調", "回應",
    "說明", "發布", "新聞", "台灣", "臺灣", "中華", "民國", "進行", "相關", "持續",
    "進一步", "針對", "關於", "一個", "沒有", "應該", "引發", "關注", "網友", "什麼",
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,8}|[A-Za-z0-9][A-Za-z0-9._-]{1,24}")
_HAN_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
_FTS_TOKEN_RE = re.compile(r"[^\W_]+")

# 零依赖简繁常用字对照（聚焦台湾政经、公共治理、民生、司法、能源、选情高频字）
_S2T_CHAR_PAIRS = (
    ("进", "進"), ("党", "黨"), ("赖", "賴"), ("湾", "灣"), ("电", "電"),
    ("标", "標"), ("补", "補"), ("采", "採"), ("购", "購"), ("预", "預"),
    ("贪", "貪"), ("污", "污"), ("图", "圖"), ("国", "國"), ("经", "經"),
    ("济", "濟"), ("卫", "衛"), ("医", "醫"), ("疗", "療"), ("环", "環"),
    ("评", "評"), ("选", "選"), ("举", "舉"), ("调", "調"), ("赌", "賭"),
    ("盘", "盤"), ("陈", "陳"), ("检", "檢"), ("绿", "綠"), ("云", "雲"),
    ("鸡", "雞"), ("价", "價"), ("劳", "勞"), ("农", "農"), ("违", "違"),
    ("规", "規"), ("监", "監"), ("听", "聽"), ("察", "察"), ("诉", "訴"),
    ("长", "長"), ("员", "員"), ("会", "會"), ("议", "議"), ("党", "黨"),
    ("团", "團"), ("体", "體"), ("报", "報"), ("导", "導"), ("闻", "聞"),
    ("时", "時"), ("间", "間"), ("现", "現"), ("场", "場"), ("区", "區"),
    ("县", "縣"), ("东", "東"), ("门", "門"), ("关", "關"), ("系", "係"),
    ("联", "聯"), ("合", "合"), ("总", "總"), ("统", "統"), ("发", "發"),
    ("展", "展"), ("计", "計"), ("划", "劃"), ("专", "專"), ("项", "項"),
    ("资", "資"), ("金", "金"), ("额", "額"), ("亿", "億"), ("万", "萬"),
    ("块", "塊"), ("厂", "廠"), ("商", "商"), ("业", "業"), ("企", "企"),
    ("产", "產"), ("权", "權"), ("责", "責"), ("质", "質"), ("疑", "疑"),
    ("问", "問"), ("题", "題"), ("处", "處"), ("理", "理"), ("办", "辦"),
    ("实", "實"), ("证", "證"), ("据", "據"), ("录", "錄"), ("档", "檔"),
    ("网", "網"), ("络", "絡"), ("数", "數"), ("据", "據"), ("机", "機"),
    ("构", "構"), ("组", "組"), ("织", "織"), ("财", "財"), ("务", "務"),
    ("税", "稅"), ("费", "費"), ("涨", "漲"), ("跌", "跌"), ("缺", "缺"),
    ("货", "貨"), ("药", "藥"), ("院", "院"), ("护", "護"), ("师", "師"),
    ("学", "學"), ("校", "校"), ("教", "教"), ("育", "育"), ("军", "軍"),
    ("舰", "艦"), ("飞", "飛"), ("弹", "彈"), ("战", "戰"), ("防", "防"),
    ("陆", "陸"), ("海", "海"), ("峡", "峽"), ("两", "兩"), ("岸", "岸"),
    ("华", "華"), ("侨", "僑"), ("亚", "亞"), ("欧", "歐"), ("驻", "駐"),
    ("马", "馬"), ("苏", "蘇"), ("郑", "鄭"), ("黄", "黃"), ("张", "張"),
    ("刘", "劉"), ("杨", "楊"), ("许", "許"), ("谢", "謝"), ("卢", "盧"),
    ("蒋", "蔣"), ("韩国", "韓國"), ("韩", "韓"), ("吴", "吳"), ("邓", "鄧"),
    ("叶", "葉"), ("罗", "羅"), ("萧", "蕭"), ("钟", "鐘"), ("庄", "莊"),
    ("严", "嚴"), ("重", "重"), ("灾", "災"), ("害", "害"), ("风", "風"),
    ("震", "震"), ("洪", "洪"), ("积", "積"), ("污", "污"), ("废", "廢"),
    ("弃", "棄"), ("炉", "爐"), ("渣", "渣"), ("毒", "毒"), ("食", "食"),
    ("猪", "豬"), ("莱", "萊"), ("牛", "牛"), ("鱼", "魚"), ("渔", "漁"),
    ("港", "港"), ("桥", "橋"), ("铁", "鐵"), ("轨", "軌"), ("车", "車"),
    ("祸", "禍"), ("伤", "傷"), ("亡", "亡"), ("诈", "詐"), ("骗", "騙"),
    ("黑", "黑"), ("道", "道"), ("枪", "槍"), ("击", "擊"), ("贪", "貪"),
    ("渎", "瀆"), ("职", "職"), ("贿", "賄"), ("赂", "賂"), ("围", "圍"),
    ("绑", "綁"), ("弊", "弊"), ("丑", "醜"), ("绯", "緋"), ("罢", "罷"),
    ("免", "免"), ("弹", "彈"), ("劾", "劾"), ("审", "審"), ("查", "查"),
    ("约", "約"), ("谈", "談"), ("押", "押"), ("羁", "羈"), ("缓", "緩"),
    ("罚", "罰"), ("赔", "賠"), ("偿", "償"), ("损", "損"), ("失", "失"),
    ("众", "眾"), ("民", "民"), ("社", "社"), ("区", "區"), ("里", "里"),
    ("户", "戶"), ("诉", "訴"), ("愿", "願"), ("抗", "抗"), ("议", "議"),
    ("游", "遊"), ("行", "行"), ("罢", "罷"), ("工", "工"), ("薪", "薪"),
    ("资", "資"), ("保", "保"), ("险", "險"), ("退", "退"), ("休", "休"),
    ("房", "房"), ("租", "租"), ("税", "稅"), ("贷", "貸"), ("款", "款"),
    ("银", "銀"), ("汇", "匯"), ("币", "幣"), ("股", "股"), ("债", "債"),
    ("账", "帳"), ("号", "號"), ("单", "單"), ("签", "簽"), ("约", "約"),
    ("开", "開"), ("关", "關"), ("闭", "閉"), ("停", "停"), ("断", "斷"),
    ("续", "續"), ("转", "轉"), ("移", "移"), ("换", "換"), ("变", "變"),
    ("动", "動"), ("态", "態"), ("势", "勢"), ("热", "熱"), ("点", "點"),
    ("舆", "輿"), ("论", "論"), ("风", "風"), ("向", "向"), ("声", "聲"),
    ("量", "量"), ("频", "頻"), ("视", "視"), ("讯", "訊"), ("贴", "貼"),
    ("评", "評"), ("赞", "讚"), ("转", "轉"), ("传", "傳"), ("播", "播"),
    ("称", "稱"), ("指", "指"), ("控", "控"), ("驳", "駁"), ("斥", "斥"),
    ("认", "認"), ("承", "承"), ("诺", "諾"), ("隐", "隱"), ("瞒", "瞞"),
    ("泄", "洩"), ("漏", "漏"), ("密", "密"), ("内", "內"), ("幕", "幕"),
    ("层", "層"), ("级", "級"), ("厅", "廳"), ("处", "處"), ("课", "課"),
    ("办", "辦"), ("署", "署"), ("局", "局"), ("部", "部"), ("院", "院"),
    ("府", "府"), ("党", "黨"), ("纪", "紀"), ("伦", "倫"), ("学", "學"),
    ("历", "歷"), ("论", "論"), ("抄", "抄"), ("袭", "襲"), ("伪", "偽"),
    ("造", "造"), ("假", "假"), ("错", "錯"), ("误", "誤"), ("漏", "漏"),
    ("补", "補"), ("救", "救"), ("压", "壓"), ("缩", "縮"), ("减", "減"),
    ("增", "增"), ("扩", "擴"), ("建", "建"), ("设", "設"), ("备", "備"),
    ("运", "運"), ("营", "營"), ("维", "維"), ("护", "護"), ("修", "修"),
    ("复", "復"), ("灾", "災"), ("难", "難"), ("险", "險"), ("警", "警"),
    ("消", "消"), ("防", "防"), ("救", "救"), ("援", "援"), ("急", "急"),
    ("诊", "診"), ("床", "床"), ("医", "醫"), ("药", "藥"), ("剂", "劑"),
    ("疫", "疫"), ("苗", "苗"), ("筛", "篩"), ("检", "檢"), ("测", "測"),
    ("阳", "陽"), ("阴", "陰"), ("毒", "毒"), ("菌", "菌"), ("污", "污"),
    ("染", "染"), ("排", "排"), ("放", "放"), ("气", "氣"), ("温", "溫"),
    ("碳", "碳"), ("煤", "煤"), ("核", "核"), ("风", "風"), ("储", "儲"),
    ("网", "網"), ("馈", "饋"), ("线", "線"), ("跳", "跳"), ("闸", "閘"),
    ("烧", "燒"), ("爆", "爆"), ("炸", "炸"), ("塌", "塌"), ("陷", "陷"),
    ("裂", "裂"), ("漏", "漏"), ("水", "水"), ("坝", "壩"), ("库", "庫"),
    ("溪", "溪"), ("河", "河"), ("沟", "溝"), ("渠", "渠"), ("田", "田"),
    ("地", "地"), ("土", "土"), ("砂", "砂"), ("石", "石"), ("盗", "盜"),
    ("挖", "挖"), ("填", "填"), ("埋", "埋"), ("倾", "傾"), ("倒", "倒"),
    ("胜", "勝"), ("败", "敗"), ("赢", "贏"), ("输", "輸"), ("蓝", "藍"),
    ("白", "白"), ("红", "紅"), ("黄", "黃"), ("独", "獨"), ("统", "統"),
    ("对", "對"), ("话", "話"), ("访", "訪"), ("谈", "談"), ("签", "簽"),
    ("协议", "協議"), ("条", "條"), ("例", "例"), ("法", "法"), ("案", "案"),
    ("审", "審"), ("读", "讀"), ("决", "決"), ("复", "覆"), ("覆", "覆"),
    ("释", "釋"), ("宪", "憲"), ("大", "大"), ("法", "法"), ("官", "官"),
    ("检", "檢"), ("调", "調"), ("廉", "廉"), ("政", "政"), ("监", "監"),
    ("察", "察"), ("审", "審"), ("计", "計"), ("公", "公"), ("惩", "懲"),
    ("处", "處"), ("分", "分"), ("撤", "撤"), ("职", "職"), ("辞", "辭"),
    ("请", "請"), ("假", "假"), ("出", "出"), ("访", "訪"), ("公", "公"),
    ("费", "費"), ("报", "報"), ("销", "銷"), ("核", "核"), ("销", "銷"),
    ("发", "發"), ("票", "票"), ("收", "收"), ("据", "據"), ("账", "帳"),
    ("目", "目"), ("流", "流"), ("向", "向"), ("洗", "洗"), ("钱", "錢"),
    ("汇", "匯"), ("兑", "兌"), ("地", "地"), ("下", "下"), ("组", "組"),
    ("头", "頭"), ("庄", "莊"), ("家", "家"), ("赔", "賠"), ("率", "率"),
)

_S2T_SINGLE = {ord(s): t for s, t in _S2T_CHAR_PAIRS if len(s) == 1 and len(t) == 1 and s != t}
_T2S_SINGLE = {ord(t): s for s, t in _S2T_CHAR_PAIRS if len(s) == 1 and len(t) == 1 and s != t}
_T2S_SINGLE[ord("臺")] = "台"
_S2T_MULTI = [(s, t) for s, t in _S2T_CHAR_PAIRS if len(s) > 1]
_T2S_MULTI = [(t, s) for s, t in _S2T_CHAR_PAIRS if len(t) > 1]

try:
    from opencc import OpenCC as _OpenCC  # type: ignore

    _CC_S2T = _OpenCC("s2tw")
    _CC_T2S = _OpenCC("t2s")
except Exception:
    _CC_S2T = None
    _CC_T2S = None


def _to_traditional(text: str) -> str:
    if not text:
        return ""
    if _CC_S2T is not None:
        try:
            return _CC_S2T.convert(text)
        except Exception:
            pass
    out = text
    for s, t in _S2T_MULTI:
        if s in out:
            out = out.replace(s, t)
    return out.translate(_S2T_SINGLE)


def _to_simplified(text: str) -> str:
    if not text:
        return ""
    if _CC_T2S is not None:
        try:
            return _CC_T2S.convert(text)
        except Exception:
            pass
    out = text
    for t, s in _T2S_MULTI:
        if t in out:
            out = out.replace(t, s)
    return out.translate(_T2S_SINGLE)


def _expand_token_variants(token: str) -> List[str]:
    """返回同一词的原文、繁体、简体及 臺/台 变体列表（去重保序）。"""
    variants: List[str] = []
    for cand in (
        token,
        _to_traditional(token),
        _to_simplified(token),
        token.replace("台", "臺"),
        token.replace("臺", "台"),
        _to_traditional(token).replace("台", "臺"),
        _to_traditional(token).replace("臺", "台"),
    ):
        c = cand.strip()
        if c and c not in variants:
            variants.append(c)
    return variants


def _fts5_tokens(text: str) -> List[str]:
    """与 tw-news-monitor/app/search.py 保持一致：繁体化 + 每汉字单 token。"""
    if not text:
        return []
    spaced = _HAN_RE.sub(r" \1 ", _to_traditional(text).lower())
    return _FTS_TOKEN_RE.findall(spaced)


def _safe_ident(name: str) -> str:
    clean = str(name or "").strip()
    if not clean or not _IDENT_RE.match(clean):
        raise ValueError(f"invalid SQLite identifier: {name!r}")
    return f'"{clean}"'


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    if re.fullmatch(r"\d{10}(\.\d+)?", txt):
        try:
            return datetime.fromtimestamp(float(txt), tz=timezone.utc)
        except (ValueError, OSError):
            return None
    if re.fullmatch(r"\d{13}", txt):
        try:
            return datetime.fromtimestamp(int(txt) / 1000.0, tz=timezone.utc)
        except (ValueError, OSError):
            return None
    norm = txt.replace("Z", "+00:00").replace("/", "-")
    for candidate in (norm, norm[:19], norm[:10]):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def _tokenize_query(q: str) -> List[str]:
    text = str(q or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in re.split(r"[\s,，、;；|/]+", text) if p.strip()]
    tokens: List[str] = []
    for p in parts:
        if len(p) >= 2 and p not in tokens:
            tokens.append(p)
        for m in _TOKEN_RE.findall(p):
            if m not in tokens and m not in _STOPWORDS:
                tokens.append(m)
    return tokens[:8]


def _extract_topic_terms(title: str) -> List[str]:
    raw = str(title or "")
    chunks = re.split(r"[，。！？：；、（）()【】\[\]《》「」『』\s\-_/|·\"'“”‘’]+", raw)
    terms: List[str] = []
    for ch in chunks:
        ch = ch.strip()
        if not ch:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{2,6}", ch):
            if ch not in _STOPWORDS:
                terms.append(ch)
        elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,12}", ch):
            terms.append(ch.upper())
        else:
            zh = re.findall(r"[\u4e00-\u9fff]{2,}", ch)
            for seg in zh:
                if 2 <= len(seg) <= 5 and seg not in _STOPWORDS:
                    terms.append(seg)
                elif len(seg) > 5:
                    for w in (seg[:4], seg[-4:]):
                        if w not in _STOPWORDS:
                            terms.append(w)
    return list(dict.fromkeys(terms))


def _make_snippet(texts: List[str], token_variants: List[List[str]], width: int = 220) -> str:
    """围绕命中词截取上下文片段，优先摘要/正文。"""
    for txt in texts:
        cleaned = re.sub(r"\s+", " ", str(txt or "")).strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        for variants in token_variants:
            for v in variants:
                pos = low.find(v.lower())
                if pos != -1:
                    start = max(0, pos - 45)
                    end = min(len(cleaned), pos + width - 45)
                    return ("…" if start else "") + cleaned[start:end] + ("…" if end < len(cleaned) else "")
    for txt in texts:
        cleaned = re.sub(r"\s+", " ", str(txt or "")).strip()
        if cleaned:
            return cleaned[:width] + ("…" if len(cleaned) > width else "")
    return ""


class NewsSQLiteStore:
    """只读 SQLite 新闻库访问器（原生适配 tw-news-monitor Schema v8 + 通用回退）。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        table: str = "",
        col_title: str = "",
        col_content: str = "",
        col_source: str = "",
        col_url: str = "",
        col_published_at: str = "",
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        if not self.db_path.exists():
            raise FileNotFoundError(f"SQLite news database not found: {self.db_path}")
        self._overrides = {
            "table": table.strip(),
            "title": col_title.strip(),
            "content": col_content.strip(),
            "source": col_source.strip(),
            "url": col_url.strip(),
            "published_at": col_published_at.strip(),
        }
        self.schema_mode = "generic"
        self.capabilities: Dict[str, bool] = {
            "article_texts": False,
            "fts5": False,
            "news_topics": False,
            "social_posts": False,
            "delivery_eligible": False,
        }
        self.extra_columns: Dict[str, str] = {}
        self.table, self.columns = self._discover_schema()

    def _connect(self) -> sqlite3.Connection:
        uri = f"file:{quote(self.db_path.as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
        except sqlite3.Error:
            pass
        return conn

    def _discover_schema(self) -> Tuple[str, Dict[str, str]]:
        with self._connect() as conn:
            tables = [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            if not tables:
                raise RuntimeError("No tables found in SQLite database")
            table_set = set(tables)

            chosen_table = self._overrides["table"]
            if chosen_table:
                if chosen_table not in tables:
                    raise RuntimeError(f"Configured table {chosen_table!r} not in {tables}")
            elif "articles" in table_set:
                chosen_table = "articles"
            else:
                best_score = -1
                best_table = tables[0]
                for tbl in tables:
                    if not _IDENT_RE.match(tbl) or tbl.startswith("article_search"):
                        continue
                    cols = [r[1].lower() for r in conn.execute(f"PRAGMA table_info({_safe_ident(tbl)})").fetchall()]
                    score = 0
                    if any(h in tbl.lower() for h in _TABLE_NAME_HINTS):
                        score += 5
                    for role, candidates in _COL_CANDIDATES.items():
                        if any(c in cols for c in candidates):
                            score += 3 if role == "title" else 2
                    if score > best_score:
                        best_score = score
                        best_table = tbl
                chosen_table = best_table

            raw_cols = [r[1] for r in conn.execute(f"PRAGMA table_info({_safe_ident(chosen_table)})").fetchall()]
            lower_map = {c.lower(): c for c in raw_cols}
            mapped: Dict[str, str] = {}
            for role, candidates in _COL_CANDIDATES.items():
                ov = self._overrides.get(role)
                if ov:
                    if ov not in raw_cols and ov.lower() in lower_map:
                        ov = lower_map[ov.lower()]
                    if ov not in raw_cols:
                        raise RuntimeError(f"Configured column {role}={ov!r} not in {chosen_table} ({raw_cols})")
                    mapped[role] = ov
                else:
                    found = ""
                    for cand in candidates:
                        if cand in lower_map:
                            found = lower_map[cand]
                            break
                    mapped[role] = found
            if not mapped.get("title"):
                raise RuntimeError(
                    f"Could not auto-detect title column in table {chosen_table!r} (columns: {raw_cols}). "
                    "Set NEWS_COL_TITLE explicitly."
                )

            # 探测 tw-news-monitor 专属扩展列与关联表
            for extra in ("fetched_at", "category", "delivery_eligible", "section"):
                if extra in lower_map:
                    self.extra_columns[extra] = lower_map[extra]

            has_article_texts = False
            if "article_texts" in table_set and mapped.get("url"):
                at_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"article_texts\")").fetchall()}
                has_article_texts = {"url", "text"}.issubset(at_cols)

            has_fts5 = False
            if "article_search" in table_set and chosen_table == "articles":
                try:
                    conn.execute("SELECT rowid FROM article_search LIMIT 1").fetchall()
                    has_fts5 = True
                except sqlite3.Error:
                    has_fts5 = False

            has_news_topics = False
            if "news_topics" in table_set and mapped.get("url"):
                nt_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"news_topics\")").fetchall()}
                has_news_topics = {"url", "topic"}.issubset(nt_cols)

            has_social_posts = False
            if {"social_post", "political_person"}.issubset(table_set):
                sp_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"social_post\")").fetchall()}
                pp_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"political_person\")").fetchall()}
                has_social_posts = (
                    {"post_id", "person_id", "text"}.issubset(sp_cols)
                    and {"person_id", "canonical_name"}.issubset(pp_cols)
                )

            has_event_reports = False
            if "event_reports" in table_set:
                er_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"event_reports\")").fetchall()}
                has_event_reports = {"event_id", "title", "level", "last_seen"}.issubset(er_cols)

            has_claims = False
            if "claims" in table_set:
                cl_cols = {r[1].lower() for r in conn.execute("PRAGMA table_info(\"claims\")").fetchall()}
                has_claims = {"article_url", "quote", "valid"}.issubset(cl_cols)

            self.capabilities = {
                "article_texts": has_article_texts,
                "fts5": has_fts5,
                "news_topics": has_news_topics,
                "social_posts": has_social_posts,
                "event_reports": has_event_reports,
                "claims": has_claims,
                "delivery_eligible": "delivery_eligible" in self.extra_columns,
            }
            if chosen_table == "articles" and (
                has_article_texts or has_news_topics or has_social_posts or has_event_reports or "source_name" in lower_map
            ):
                self.schema_mode = "tw_news_monitor"

            return chosen_table, mapped

    def _select_expr(self, role: str, alias: str = "a") -> str:
        col = self.columns.get(role, "")
        return f"{alias}.{_safe_ident(col)} AS {role}" if col else f"'' AS {role}"

    def _time_expr(self, alias: str = "a") -> str:
        pub = self.columns.get("published_at", "")
        fetched = self.extra_columns.get("fetched_at", "")
        if pub and fetched and pub != fetched:
            return f"COALESCE({alias}.{_safe_ident(pub)}, {alias}.{_safe_ident(fetched)})"
        if pub:
            return f"{alias}.{_safe_ident(pub)}"
        if fetched:
            return f"{alias}.{_safe_ident(fetched)}"
        return "''"

    def health(self) -> Dict[str, Any]:
        tbl_sql = _safe_ident(self.table)
        time_expr = self._time_expr("a")
        with self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM {tbl_sql}").fetchone()[0] or 0)
            latest = ""
            if time_expr != "''":
                row = conn.execute(f"SELECT MAX({time_expr}) FROM {tbl_sql} a").fetchone()
                latest = str(row[0] or "") if row else ""
            total_texts = 0
            if self.capabilities.get("article_texts"):
                total_texts = int(conn.execute("SELECT COUNT(*) FROM article_texts").fetchone()[0] or 0)
            total_social = 0
            if self.capabilities.get("social_posts"):
                total_social = int(
                    conn.execute("SELECT COUNT(*) FROM social_post WHERE COALESCE(deleted, 0)=0").fetchone()[0] or 0
                )
            total_events = 0
            if self.capabilities.get("event_reports"):
                total_events = int(conn.execute("SELECT COUNT(*) FROM event_reports").fetchone()[0] or 0)
            total_claims = 0
            if self.capabilities.get("claims"):
                total_claims = int(
                    conn.execute("SELECT COUNT(*) FROM claims WHERE valid = 1").fetchone()[0] or 0
                )
        return {
            "ok": True,
            "version": BRIDGE_VERSION,
            "schema_mode": self.schema_mode,
            "capabilities": dict(self.capabilities),
            "table": self.table,
            "columns": self.columns,
            "total_articles": total,
            "total_article_texts": total_texts,
            "total_social_posts": total_social,
            "total_event_reports": total_events,
            "total_claims": total_claims,
            "latest_published_at": latest,
        }

    # ------------------------------------------------------------------
    # Search helpers (FTS5 + Full-Body JOIN + Social Posts)
    # ------------------------------------------------------------------
    def _lookup_topics_by_url(self, conn: sqlite3.Connection, urls: List[str]) -> Dict[str, List[str]]:
        if not urls or not self.capabilities.get("news_topics"):
            return {}
        clean_urls = [u for u in urls if u]
        if not clean_urls:
            return {}
        placeholders = ",".join("?" for _ in clean_urls)
        rows = conn.execute(
            f"SELECT url, topic, region, event_type FROM news_topics WHERE url IN ({placeholders})",
            tuple(clean_urls),
        ).fetchall()
        out: Dict[str, List[str]] = {}
        for r in rows:
            u = str(r["url"] or "")
            parts = [str(r["topic"] or "").strip(), str(r["region"] or "").strip(), str(r["event_type"] or "").strip()]
            tag = "/".join(p for p in parts if p)
            if u and tag:
                lst = out.setdefault(u, [])
                if tag not in lst and len(lst) < 4:
                    lst.append(tag)
        return out

    def _search_fts5(
        self,
        conn: sqlite3.Connection,
        tokens: List[str],
        token_variants: List[List[str]],
        cutoff: Optional[datetime],
        limit: int,
    ) -> List[Tuple[float, Dict[str, Any]]]:
        if not self.capabilities.get("fts5"):
            return []
        phrases = []
        for tok in tokens[:5]:
            ftoks = _fts5_tokens(tok)
            if ftoks:
                phrases.append('"' + " ".join(ftoks) + '"')
        if not phrases:
            return []
        match_expr = " AND ".join(phrases)
        time_expr = self._time_expr("a")
        cat_expr = f"a.{_safe_ident(self.extra_columns['category'])} AS category" if self.extra_columns.get("category") else "'' AS category"
        join_text = "LEFT JOIN article_texts t ON t.url = a.url" if self.capabilities.get("article_texts") else ""
        body_expr = "COALESCE(t.text, '') AS full_body" if self.capabilities.get("article_texts") else "'' AS full_body"
        sql = f"""
            SELECT {self._select_expr('title', 'a')},
                   {self._select_expr('content', 'a')},
                   {body_expr},
                   {self._select_expr('source', 'a')},
                   {self._select_expr('url', 'a')},
                   {time_expr} AS published_at,
                   {cat_expr},
                   bm25(article_search, 0.0, 6.0, 2.0, 1.0) AS rank_score
            FROM article_search
            JOIN articles a ON a.id = article_search.rowid
            {join_text}
            WHERE article_search MATCH ?
            ORDER BY rank_score ASC, {time_expr} DESC
            LIMIT ?
        """
        try:
            rows = conn.execute(sql, (match_expr, max(limit * 4, 40))).fetchall()
        except sqlite3.Error:
            return []

        hits: List[Tuple[float, Dict[str, Any]]] = []
        for r in rows:
            pub_raw = str(r["published_at"] or "").strip()
            dt = _parse_iso_dt(pub_raw)
            if cutoff is not None and dt is not None and dt < cutoff:
                continue
            title = str(r["title"] or "").strip()
            summary = str(r["content"] or "").strip()
            full_body = str(r["full_body"] or "").strip()
            bm25_raw = float(r["rank_score"] or 0.0)
            score = round(max(1.0, 10.0 - bm25_raw), 2)
            snippet = _make_snippet([summary, full_body, title], token_variants)
            hits.append((
                score,
                {
                    "record_type": "article",
                    "title": title[:220],
                    "source": str(r["source"] or "").strip()[:80],
                    "category": str(r["category"] or "").strip()[:40],
                    "published_at": pub_raw[:32],
                    "url": str(r["url"] or "").strip()[:400],
                    "snippet": snippet[:240],
                    "score": score,
                    "matched_terms": tokens[:6],
                },
            ))
        return hits

    def _search_articles_like(
        self,
        conn: sqlite3.Connection,
        query: str,
        tokens: List[str],
        token_variants: List[List[str]],
        cutoff: Optional[datetime],
    ) -> List[Tuple[float, Dict[str, Any]]]:
        tbl_sql = _safe_ident(self.table)
        title_col = f"a.{_safe_ident(self.columns['title'])}"
        content_col = f"a.{_safe_ident(self.columns['content'])}" if self.columns.get("content") else ""
        has_texts = bool(self.capabilities.get("article_texts"))
        time_expr = self._time_expr("a")
        cat_expr = f"a.{_safe_ident(self.extra_columns['category'])} AS category" if self.extra_columns.get("category") else "'' AS category"

        or_clauses: List[str] = []
        params: List[Any] = []
        # 每个词取原文 + 繁体 + 简体变体做 OR 召回（上限 12 个 LIKE 变体，保持毫秒级响应）
        recall_literals: List[str] = []
        for variants in token_variants[:4]:
            for v in variants[:3]:
                if v not in recall_literals:
                    recall_literals.append(v)
        for lit in recall_literals[:12]:
            like = f"%{lit}%"
            clause_parts = [f"{title_col} LIKE ?"]
            params.append(like)
            if content_col:
                clause_parts.append(f"{content_col} LIKE ?")
                params.append(like)
            if has_texts:
                clause_parts.append("t.text LIKE ?")
                params.append(like)
            or_clauses.append("(" + " OR ".join(clause_parts) + ")")

        if not or_clauses:
            return []

        join_sql = "LEFT JOIN article_texts t ON t.url = a.url" if has_texts else ""
        body_expr = "COALESCE(t.text, '') AS full_body" if has_texts else "'' AS full_body"
        order_sql = f"ORDER BY {time_expr} DESC" if time_expr != "''" else "ORDER BY a.rowid DESC"
        sql = (
            f"SELECT {self._select_expr('title', 'a')}, {self._select_expr('content', 'a')}, "
            f"{body_expr}, {self._select_expr('source', 'a')}, {self._select_expr('url', 'a')}, "
            f"{time_expr} AS published_at, {cat_expr} "
            f"FROM {tbl_sql} a {join_sql} WHERE {' OR '.join(or_clauses)} {order_sql} LIMIT 300"
        )
        rows = conn.execute(sql, tuple(params)).fetchall()

        q_variants = [v.lower() for v in _expand_token_variants(query.strip())]
        scored: List[Tuple[float, Dict[str, Any]]] = []
        for r in rows:
            title = str(r["title"] or "").strip()
            summary = str(r["content"] or "").strip()
            full_body = str(r["full_body"] or "").strip()
            pub_raw = str(r["published_at"] or "").strip()
            dt = _parse_iso_dt(pub_raw)
            if cutoff is not None and dt is not None and dt < cutoff:
                continue
            title_low = title.lower()
            body_low = (summary + "\n" + full_body).lower()
            score = 0.0
            matched_terms: List[str] = []
            for tok, variants in zip(tokens, token_variants):
                v_lows = [v.lower() for v in variants]
                if any(vl in title_low for vl in v_lows):
                    score += 3.0
                    matched_terms.append(tok)
                elif any(vl in body_low for vl in v_lows):
                    score += 1.2
                    matched_terms.append(tok)
            if score <= 0:
                continue
            if any(qv in title_low for qv in q_variants if qv):
                score += 4.0
            snippet = _make_snippet([summary, full_body], token_variants)
            scored.append((
                score,
                {
                    "record_type": "article",
                    "title": title[:220],
                    "source": str(r["source"] or "").strip()[:80],
                    "category": str(r["category"] or "").strip()[:40],
                    "published_at": pub_raw[:32],
                    "url": str(r["url"] or "").strip()[:400],
                    "snippet": snippet[:240],
                    "score": round(score, 2),
                    "matched_terms": matched_terms[:6],
                },
            ))
        return scored

    def _search_social_posts(
        self,
        conn: sqlite3.Connection,
        tokens: List[str],
        token_variants: List[List[str]],
        cutoff: Optional[datetime],
    ) -> List[Tuple[float, Dict[str, Any]]]:
        if not self.capabilities.get("social_posts"):
            return []
        recall_literals: List[str] = []
        for variants in token_variants[:4]:
            for v in variants[:3]:
                if v not in recall_literals:
                    recall_literals.append(v)
        if not recall_literals:
            return []
        or_clauses: List[str] = []
        params: List[Any] = []
        for lit in recall_literals[:10]:
            like = f"%{lit}%"
            or_clauses.append("(COALESCE(sp.title,'') LIKE ? OR COALESCE(sp.text,'') LIKE ? OR COALESCE(pp.canonical_name,'') LIKE ?)")
            params.extend([like, like, like])
        sql = f"""
            SELECT sp.post_id, sp.platform, sp.title, sp.text, sp.canonical_url,
                   COALESCE(sp.published_at, sp.first_seen_at) AS pub_at,
                   pp.canonical_name, pp.party, pp.person_category
            FROM social_post sp
            JOIN political_person pp ON pp.person_id = sp.person_id
            WHERE COALESCE(sp.deleted, 0) = 0
              AND ({' OR '.join(or_clauses)})
            ORDER BY COALESCE(sp.published_at, sp.first_seen_at) DESC
            LIMIT 80
        """
        try:
            rows = conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error:
            return []

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for r in rows:
            pub_raw = str(r["pub_at"] or "").strip()
            dt = _parse_iso_dt(pub_raw)
            if cutoff is not None and dt is not None and dt < cutoff:
                continue
            post_title = str(r["title"] or "").strip()
            post_text = str(r["text"] or "").strip()
            person = str(r["canonical_name"] or "").strip()
            party = str(r["party"] or "").strip()
            platform = str(r["platform"] or "").strip()
            pcat = str(r["person_category"] or "political").strip()
            combined_low = (person + " " + post_title + " " + post_text).lower()
            score = 0.0
            matched_terms: List[str] = []
            for tok, variants in zip(tokens, token_variants):
                if any(v.lower() in combined_low for v in variants):
                    score += 2.2
                    matched_terms.append(tok)
            if score <= 0:
                continue
            role_tag = "KOL" if pcat == "kol" else "政界"
            source_label = f"社群({role_tag}·{platform})·{person}" + (f"({party})" if party else "")
            display_title = post_title or re.sub(r"\s+", " ", post_text)[:90] or f"{person} 社群发言"
            snippet = _make_snippet([post_text, post_title], token_variants)
            scored.append((
                score,
                {
                    "record_type": "social_post",
                    "title": f"【{person}】{display_title}"[:220],
                    "source": source_label[:80],
                    "category": f"social_{pcat}",
                    "published_at": pub_raw[:32],
                    "url": str(r["canonical_url"] or "").strip()[:400],
                    "snippet": snippet[:240],
                    "score": round(score, 2),
                    "matched_terms": matched_terms[:6],
                },
            ))
        return scored

    def search(self, query: str, *, days: int = 90, limit: int = 10) -> Dict[str, Any]:
        tokens = _tokenize_query(query)
        safe_limit = max(1, min(int(limit or 10), 50))
        safe_days = max(0, min(int(days or 90), 3650))
        if not tokens:
            return {"query": query, "days": safe_days, "total_hits": 0, "social_hits_count": 0, "articles": []}

        token_variants = [_expand_token_variants(t) for t in tokens]
        cutoff = datetime.now(timezone.utc) - timedelta(days=safe_days) if safe_days > 0 else None

        with self._connect() as conn:
            fts_hits = self._search_fts5(conn, tokens, token_variants, cutoff, safe_limit)
            like_hits = self._search_articles_like(conn, query, tokens, token_variants, cutoff)
            social_hits = self._search_social_posts(conn, tokens, token_variants, cutoff)

            # 合并去重（按 URL 或标题去重，保留高分）
            merged_by_key: Dict[str, Tuple[float, Dict[str, Any]]] = {}
            for sc, item in fts_hits + like_hits + social_hits:
                key = (item.get("url") or item.get("title") or "").strip().lower()
                if not key:
                    continue
                prev = merged_by_key.get(key)
                if prev is None or sc > prev[0]:
                    merged_by_key[key] = (sc, item)

            all_scored = list(merged_by_key.values())
            all_scored.sort(key=lambda pair: (-pair[0], pair[1].get("published_at") or ""), reverse=False)
            top_articles = [item for _, item in all_scored[:safe_limit]]

            topic_map = self._lookup_topics_by_url(conn, [a.get("url", "") for a in top_articles])
            for art in top_articles:
                tags = topic_map.get(art.get("url", ""), [])
                if tags:
                    art["topics"] = tags

        social_count = sum(1 for _, it in all_scored if it.get("record_type") == "social_post")
        return {
            "query": query,
            "days": safe_days,
            "schema_mode": self.schema_mode,
            "total_hits": len(all_scored),
            "social_hits_count": social_count,
            "articles": top_articles,
        }

    def hotspots(self, *, hours: int = 72, limit: int = 20) -> Dict[str, Any]:
        safe_hours = max(1, min(int(hours or 72), 24 * 30))
        safe_limit = max(5, min(int(limit or 20), 50))
        tbl_sql = _safe_ident(self.table)
        time_expr = self._time_expr("a")
        cat_expr = f"a.{_safe_ident(self.extra_columns['category'])} AS category" if self.extra_columns.get("category") else "'' AS category"
        where_eligible = (
            f"WHERE COALESCE(a.{_safe_ident(self.extra_columns['delivery_eligible'])}, 1) = 1"
            if self.capabilities.get("delivery_eligible")
            else ""
        )
        order_sql = f"ORDER BY {time_expr} DESC" if time_expr != "''" else "ORDER BY a.rowid DESC"
        sql = (
            f"SELECT {self._select_expr('title', 'a')}, {self._select_expr('source', 'a')}, "
            f"{self._select_expr('url', 'a')}, {time_expr} AS published_at, {cat_expr} "
            f"FROM {tbl_sql} a {where_eligible} {order_sql} LIMIT 600"
        )
        cutoff = datetime.now(timezone.utc) - timedelta(hours=safe_hours)
        social_highlights: List[Dict[str, str]] = []
        topic_highlights: List[str] = []
        event_highlights: List[Dict[str, Any]] = []

        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
            if self.capabilities.get("event_reports"):
                try:
                    erows = conn.execute(
                        """SELECT event_id, type, title, level, score, status, last_seen
                           FROM event_reports
                           ORDER BY last_seen DESC, score DESC
                           LIMIT 20"""
                    ).fetchall()
                    for er in erows:
                        dt = _parse_iso_dt(er["last_seen"])
                        if dt is not None and dt < cutoff:
                            continue
                        ttl = str(er["title"] or "").strip()[:80]
                        if ttl:
                            event_highlights.append({
                                "event_id": str(er["event_id"] or ""),
                                "type": str(er["type"] or ""),
                                "title": ttl,
                                "level": str(er["level"] or ""),
                                "score": int(er["score"] or 0),
                                "last_seen": str(er["last_seen"] or "")[:32],
                            })
                        if len(event_highlights) >= 6:
                            break
                except sqlite3.Error:
                    pass
            if self.capabilities.get("social_posts"):
                try:
                    srows = conn.execute(
                        """SELECT sp.platform, sp.title, sp.text,
                                  COALESCE(sp.published_at, sp.first_seen_at) AS pub_at,
                                  pp.canonical_name, pp.party, pp.person_category
                           FROM social_post sp
                           JOIN political_person pp ON pp.person_id = sp.person_id
                           WHERE COALESCE(sp.deleted, 0) = 0
                           ORDER BY COALESCE(sp.published_at, sp.first_seen_at) DESC
                           LIMIT 60"""
                    ).fetchall()
                    for sr in srows:
                        dt = _parse_iso_dt(sr["pub_at"])
                        if dt is not None and dt < cutoff:
                            continue
                        person = str(sr["canonical_name"] or "").strip()
                        txt = re.sub(r"\s+", " ", str(sr["title"] or sr["text"] or "")).strip()[:80]
                        if person and txt:
                            social_highlights.append({
                                "person": person,
                                "party": str(sr["party"] or "").strip(),
                                "platform": str(sr["platform"] or "").strip(),
                                "category": str(sr["person_category"] or "political").strip(),
                                "excerpt": txt,
                                "published_at": str(sr["pub_at"] or "")[:32],
                            })
                        if len(social_highlights) >= 8:
                            break
                except sqlite3.Error:
                    pass

            if self.capabilities.get("news_topics"):
                try:
                    trows = conn.execute(
                        """SELECT nt.topic, nt.region, nt.event_type, a.title,
                                  COALESCE(a.published_at, a.fetched_at) AS pub_at
                           FROM news_topics nt
                           JOIN articles a ON a.url = nt.url
                           WHERE nt.topic IN ('poll', 'betting', 'election_2026_local')
                           ORDER BY COALESCE(a.published_at, a.fetched_at) DESC
                           LIMIT 30"""
                    ).fetchall()
                    for tr in trows:
                        dt = _parse_iso_dt(tr["pub_at"])
                        if dt is not None and dt < cutoff:
                            continue
                        tlabel = {"poll": "民调", "betting": "赌盘", "election_2026_local": "选情"}.get(
                            str(tr["topic"] or ""), str(tr["topic"] or "")
                        )
                        reg = f"·{tr['region']}" if tr["region"] else ""
                        ttl = str(tr["title"] or "").strip()[:55]
                        if ttl:
                            topic_highlights.append(f"[{tlabel}{reg}]{ttl}")
                        if len(topic_highlights) >= 5:
                            break
                except sqlite3.Error:
                    pass

        recent: List[Dict[str, str]] = []
        for r in rows:
            title = str(r["title"] or "").strip()
            if not title:
                continue
            pub_raw = str(r["published_at"] or "").strip()
            dt = _parse_iso_dt(pub_raw)
            if dt is not None and dt < cutoff:
                continue
            recent.append({
                "title": title[:200],
                "source": str(r["source"] or "").strip()[:80],
                "category": str(r["category"] or "").strip()[:40],
                "published_at": pub_raw[:32],
                "url": str(r["url"] or "").strip()[:400],
            })

        fallback_used = False
        if not recent and rows:
            fallback_used = True
            for r in rows[:80]:
                title = str(r["title"] or "").strip()
                if title:
                    recent.append({
                        "title": title[:200],
                        "source": str(r["source"] or "").strip()[:80],
                        "category": str(r["category"] or "").strip()[:40],
                        "published_at": str(r["published_at"] or "").strip()[:32],
                        "url": str(r["url"] or "").strip()[:400],
                    })

        term_counts: Counter[str] = Counter()
        term_titles: Dict[str, List[str]] = {}
        source_counts: Counter[str] = Counter()
        category_counts: Counter[str] = Counter()
        for art in recent:
            if art["source"]:
                source_counts[art["source"]] += 1
            if art.get("category"):
                category_counts[art["category"]] += 1
            for term in _extract_topic_terms(art["title"]):
                term_counts[term] += 1
                lst = term_titles.setdefault(term, [])
                if len(lst) < 3 and art["title"] not in lst:
                    lst.append(art["title"])

        top_keywords = [{"term": t, "count": c} for t, c in term_counts.most_common(15)]
        hot_topics = [
            {"topic": t, "count": c, "sample_titles": term_titles.get(t, [])}
            for t, c in term_counts.most_common(8)
        ]

        kw_summary = "、".join(f"{x['term']}({x['count']}篇)" for x in top_keywords[:10])
        headline_preview = "；".join(a["title"] for a in recent[:5])
        window_note = f"近 {safe_hours} 小时" if not fallback_used else "最新入库"
        summary_parts = [f"【{window_note}新闻库共 {len(recent)} 篇】"]
        if event_highlights:
            ev_preview = "；".join(f"[{e['level'] or '突发'}]{e['title'][:40]}" for e in event_highlights[:3])
            summary_parts.append(f"重大突发事件：{ev_preview}。")
        if kw_summary:
            summary_parts.append(f"高频热词：{kw_summary}。")
        if topic_highlights:
            summary_parts.append("专题动向：" + "；".join(topic_highlights[:3]) + "。")
        if social_highlights:
            soc_preview = "；".join(f"{s['person']}：{s['excerpt'][:36]}" for s in social_highlights[:3])
            summary_parts.append(f"政界/KOL社群：{soc_preview}。")
        if headline_preview:
            summary_parts.append(f"代表头条：{headline_preview}。")
        summary_text = "".join(summary_parts)[:1000]

        return {
            "hours": safe_hours,
            "schema_mode": self.schema_mode,
            "fallback_recent": fallback_used,
            "article_count": len(recent),
            "category_counts": dict(category_counts),
            "top_sources": [{"source": s, "count": c} for s, c in source_counts.most_common(8)],
            "top_keywords": top_keywords,
            "hot_topics": hot_topics,
            "event_highlights": event_highlights,
            "topic_highlights": topic_highlights,
            "social_highlights": social_highlights,
            "recent_headlines": recent[:safe_limit],
            "summary_text": summary_text,
        }


class MultiNewsSQLiteStore:
    """Layer 3 定制：联合查询 RackNerd VPS 上的多个只读 SQLite 新闻/舆情数据库。"""

    def __init__(self, stores: List[NewsSQLiteStore]) -> None:
        if not stores:
            raise ValueError("at least one NewsSQLiteStore is required")
        self.stores = stores

    def health(self) -> Dict[str, Any]:
        dbs = []
        total = 0
        total_texts = 0
        total_social = 0
        latest_all = ""
        for st in self.stores:
            info = st.health()
            total += int(info.get("total_articles") or 0)
            total_texts += int(info.get("total_article_texts") or 0)
            total_social += int(info.get("total_social_posts") or 0)
            lat = str(info.get("latest_published_at") or "")
            if lat and lat > latest_all:
                latest_all = lat
            dbs.append({
                "name": st.db_path.name,
                "schema_mode": info.get("schema_mode", "generic"),
                "table": info.get("table", ""),
                "total_articles": int(info.get("total_articles") or 0),
                "latest_published_at": lat,
            })
        return {
            "ok": True,
            "version": BRIDGE_VERSION,
            "schema_mode": "multi",
            "table": ",".join(d["table"] for d in dbs),
            "database_count": len(dbs),
            "databases": dbs,
            "total_articles": total,
            "total_article_texts": total_texts,
            "total_social_posts": total_social,
            "latest_published_at": latest_all,
        }

    def search(self, query: str, *, days: int = 90, limit: int = 10) -> Dict[str, Any]:
        safe_limit = max(1, min(int(limit or 10), 50))
        merged: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()
        total_hits = 0
        social_hits = 0
        for st in self.stores:
            res = st.search(query, days=days, limit=safe_limit)
            total_hits += int(res.get("total_hits") or 0)
            social_hits += int(res.get("social_hits_count") or 0)
            for art in res.get("articles") or []:
                dedup_key = (art.get("url") or art.get("title") or "").strip().lower()
                if dedup_key and dedup_key in seen_keys:
                    continue
                if dedup_key:
                    seen_keys.add(dedup_key)
                item = dict(art)
                if not item.get("source"):
                    item["source"] = st.db_path.stem
                item["db_name"] = st.db_path.name
                merged.append(item)
        merged.sort(key=lambda a: (-float(a.get("score") or 0.0), a.get("published_at") or ""))
        return {
            "query": query,
            "days": days,
            "total_hits": total_hits,
            "social_hits_count": social_hits,
            "articles": merged[:safe_limit],
        }

    def hotspots(self, *, hours: int = 72, limit: int = 20) -> Dict[str, Any]:
        safe_limit = max(5, min(int(limit or 20), 50))
        term_counts: Counter[str] = Counter()
        source_counts: Counter[str] = Counter()
        term_titles: Dict[str, List[str]] = {}
        all_headlines: List[Dict[str, str]] = []
        social_highlights: List[Dict[str, str]] = []
        topic_highlights: List[str] = []
        total_articles = 0
        seen_titles: set[str] = set()

        for st in self.stores:
            hs = st.hotspots(hours=hours, limit=safe_limit)
            total_articles += int(hs.get("article_count") or 0)
            for kw in hs.get("top_keywords") or []:
                term_counts[str(kw["term"])] += int(kw["count"] or 0)
            for src in hs.get("top_sources") or []:
                source_counts[str(src["source"])] += int(src["count"] or 0)
            for ht in hs.get("hot_topics") or []:
                t = str(ht["topic"])
                lst = term_titles.setdefault(t, [])
                for title in ht.get("sample_titles") or []:
                    if len(lst) < 3 and title not in lst:
                        lst.append(title)
            for art in hs.get("recent_headlines") or []:
                tkey = (art.get("title") or "").strip().lower()
                if tkey and tkey not in seen_titles:
                    seen_titles.add(tkey)
                    all_headlines.append(art)
            for sh in hs.get("social_highlights") or []:
                if len(social_highlights) < 8:
                    social_highlights.append(sh)
            for th in hs.get("topic_highlights") or []:
                if th not in topic_highlights and len(topic_highlights) < 5:
                    topic_highlights.append(th)

        all_headlines.sort(key=lambda a: a.get("published_at") or "", reverse=True)
        top_keywords = [{"term": t, "count": c} for t, c in term_counts.most_common(15)]
        hot_topics = [
            {"topic": t, "count": c, "sample_titles": term_titles.get(t, [])}
            for t, c in term_counts.most_common(8)
        ]
        kw_summary = "、".join(f"{x['term']}({x['count']}篇)" for x in top_keywords[:10])
        headline_preview = "；".join(a["title"] for a in all_headlines[:5])
        summary_parts = [f"【近 {hours} 小时 RackNerd {len(self.stores)} 个库共 {total_articles} 篇】"]
        if kw_summary:
            summary_parts.append(f"高频热词：{kw_summary}。")
        if topic_highlights:
            summary_parts.append("专题动向：" + "；".join(topic_highlights[:3]) + "。")
        if social_highlights:
            soc_preview = "；".join(f"{s['person']}：{s['excerpt'][:36]}" for s in social_highlights[:3])
            summary_parts.append(f"政界/KOL社群：{soc_preview}。")
        if headline_preview:
            summary_parts.append(f"代表头条：{headline_preview}。")
        return {
            "hours": hours,
            "database_count": len(self.stores),
            "article_count": total_articles,
            "top_sources": [{"source": s, "count": c} for s, c in source_counts.most_common(8)],
            "top_keywords": top_keywords,
            "hot_topics": hot_topics,
            "topic_highlights": topic_highlights,
            "social_highlights": social_highlights,
            "recent_headlines": all_headlines[:safe_limit],
            "summary_text": "".join(summary_parts)[:1000],
        }


def make_handler(store: Any, token: str = ""):
    expected_token = (token or "").strip()

    class BridgeHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            if not expected_token:
                return True
            auth = (self.headers.get("Authorization") or "").strip()
            if not auth.lower().startswith("bearer "):
                return False
            provided = auth[7:].strip()
            return bool(provided) and hmac.compare_digest(provided, expected_token)

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "unauthorized"})
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/health":
                    self._send_json(HTTPStatus.OK, store.health())
                elif parsed.path == "/api/news/search":
                    q = (qs.get("q") or [""])[0]
                    days = int((qs.get("days") or ["90"])[0] or 90)
                    limit = int((qs.get("limit") or ["10"])[0] or 10)
                    self._send_json(HTTPStatus.OK, store.search(q, days=days, limit=limit))
                elif parsed.path == "/api/news/hotspots":
                    hours = int((qs.get("hours") or ["72"])[0] or 72)
                    limit = int((qs.get("limit") or ["20"])[0] or 20)
                    self._send_json(HTTPStatus.OK, store.hotspots(hours=hours, limit=limit))
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": f"query error: {type(exc).__name__}"})

    return BridgeHandler


def create_server(
    store: Any,
    host: str = "127.0.0.1",
    port: int = 8788,
    token: str = "",
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(store, token=token))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="RackNerd 只读 SQLite 新闻库 HTTP 桥接服务（原生适配 tw-news-monitor）")
    parser.add_argument("--db", action="append", default=[], help="SQLite 新闻库路径（可重复传入多个 --db）")
    parser.add_argument("--host", default=os.getenv("NEWS_BRIDGE_HOST", "127.0.0.1"), help="监听地址（配合 Nginx/Caddy 时建议 127.0.0.1）")
    parser.add_argument("--port", type=int, default=int(os.getenv("NEWS_BRIDGE_PORT", "8788")), help="监听端口")
    parser.add_argument("--token", default=os.getenv("NEWS_BRIDGE_TOKEN", ""), help="Bearer Token 密钥（生产强烈建议配置）")
    parser.add_argument("--table", default=os.getenv("NEWS_TABLE", ""), help="可选：显式指定新闻表名")
    parser.add_argument("--col-title", default=os.getenv("NEWS_COL_TITLE", ""), help="可选：标题列名")
    parser.add_argument("--col-content", default=os.getenv("NEWS_COL_CONTENT", ""), help="可选：正文/摘要列名")
    parser.add_argument("--col-source", default=os.getenv("NEWS_COL_SOURCE", ""), help="可选：媒体来源列名")
    parser.add_argument("--col-url", default=os.getenv("NEWS_COL_URL", ""), help="可选：链接列名")
    parser.add_argument("--col-published-at", default=os.getenv("NEWS_COL_PUBLISHED_AT", ""), help="可选：发布时间列名")
    args = parser.parse_args(argv)

    db_paths: List[str] = [p.strip() for p in (args.db or []) if p.strip()]
    if not db_paths:
        raw_multi = os.getenv("NEWS_DB_PATHS", "").strip()
        if raw_multi:
            db_paths = [p.strip() for p in re.split(r"[,;]", raw_multi) if p.strip()]
        elif os.getenv("NEWS_DB_PATH", "").strip():
            db_paths = [os.getenv("NEWS_DB_PATH", "").strip()]

    if not db_paths:
        parser.error("请通过 --db 或环境变量 NEWS_DB_PATH / NEWS_DB_PATHS 指定至少一个 SQLite 新闻数据库路径")

    stores = [
        NewsSQLiteStore(
            p,
            table=args.table,
            col_title=args.col_title,
            col_content=args.col_content,
            col_source=args.col_source,
            col_url=args.col_url,
            col_published_at=args.col_published_at,
        )
        for p in db_paths
    ]
    store: Any = stores[0] if len(stores) == 1 else MultiNewsSQLiteStore(stores)
    info = store.health()
    print(
        f"[news-bridge] v{BRIDGE_VERSION} mode={info.get('schema_mode')} dbs={len(stores)} "
        f"table={info['table']} articles={info['total_articles']} "
        f"texts={info.get('total_article_texts', 0)} social={info.get('total_social_posts', 0)}"
    )
    if not args.token:
        print("[news-bridge] WARNING: 未设置 NEWS_BRIDGE_TOKEN，建议生产环境务必配置强随机 Token！")
    srv = create_server(store, host=args.host, port=args.port, token=args.token)
    print(f"[news-bridge] listening on {args.host}:{args.port} (read-only SQLite)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
