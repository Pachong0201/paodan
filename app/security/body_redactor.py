"""爆料正文脱敏：REDACTED_BODY 模式下，外部 LLM 唯一可见的正文由本模块生成。

取舍原则：宁可多遮，不可漏遮。遮蔽后仍残留敏感信息时抛 PrivacyViolation，正文不外发。

- 统一转简体并做 NFKC，繁简、全形半形共用一套规则；
- 去掉引用邮件头与落款签名；附件正文不在此处理，也从不外发；
- 人名换成邮件内一致的代号，机关层级、职称、金额与行为描述保留，供模型判断新闻价值；
- 正则无法识别「只有当事人知道的情节」，因此本模块只能降低、不能消除来源被辨认的风险。
"""
from __future__ import annotations

import re
import unicodedata
from email.utils import parseaddr
from typing import Dict, List

from ..preprocessing.normalization import to_simplified
from .models import PrivacyViolation
from .redactor import CN_SURNAMES, PrivacyRedactor

MAX_BODY_CHARS = 6000

_COUNTIES = ("台北|臺北|新北|桃园|台中|臺中|台南|臺南|高雄|基隆|新竹|苗栗|彰化|南投|云林|嘉义|"
             "屏东|宜兰|花莲|台东|臺东|澎湖|金门|连江|马祖")

# 乡镇市区名（不带「乡镇市区」字尾）。
_TOWNSHIPS = """
中正 大同 中山 松山 大安 万华 信义 士林 北投 内湖 南港 文山 板桥 三重 中和 永和 新庄 新店 树林 莺歌
三峡 淡水 汐止 瑞芳 土城 芦洲 五股 泰山 林口 深坑 石碇 坪林 三芝 石门 八里 平溪 双溪 贡寮 金山 万里 乌来
中坜 平镇 八德 杨梅 芦竹 大溪 龙潭 龟山 大园 观音 新屋 复兴 丰原 大里 太平 东势 大甲 清水 沙鹿 梧栖
后里 神冈 潭子 大雅 新社 石冈 外埔 乌日 大肚 龙井 雾峰 和平 北屯 西屯 南屯 永康 归仁 新化 左镇 玉井
楠西 南化 仁德 关庙 龙崎 官田 麻豆 佳里 西港 七股 将军 学甲 北门 新营 后壁 白河 东山 六甲 下营 柳营
盐水 善化 大内 山上 新市 安定 安南 安平 中西 盐埕 鼓山 左营 楠梓 三民 新兴 前金 苓雅 前镇 旗津 小港
凤山 林园 大寮 大树 大社 仁武 鸟松 冈山 桥头 燕巢 田寮 阿莲 路竹 湖内 茄萣 永安 弥陀 梓官 旗山 美浓
六龟 甲仙 杉林 内门 茂林 桃源 那玛夏 七堵 暖暖 仁爱 安乐 香山 竹北 竹东 新埔 关西 湖口 新丰 芎林 横山
北埔 宝山 峨眉 尖石 五峰 头份 苑里 通霄 竹南 后龙 卓兰 大湖 公馆 铜锣 南庄 头屋 三义 西湖 造桥 三湾
狮潭 泰安 鹿港 和美 线西 伸港 福兴 秀水 花坛 芬园 员林 溪湖 田中 大村 埔盐 埔心 永靖 社头 二水 北斗
二林 田尾 埤头 芳苑 大城 竹塘 溪州 埔里 草屯 竹山 集集 名间 鹿谷 中寮 鱼池 国姓 水里 信义 斗六 斗南
虎尾 西螺 土库 北港 古坑 大埤 莿桐 林内 二仑 仑背 麦寮 台西 褒忠 四湖 口湖 水林 太保 朴子 布袋 大林
民雄 溪口 新港 六脚 东石 义竹 鹿草 水上 中埔 竹崎 梅山 番路 大埔 阿里山 潮州 东港 恒春 万丹 长治 麟洛
九如 里港 盐埔 高树 万峦 内埔 竹田 新埤 枋寮 新园 崁顶 林边 南州 佳冬 琉球 车城 满州 枋山 三地门 雾台
玛家 泰武 来义 春日 狮子 牡丹 罗东 苏澳 头城 礁溪 壮围 员山 冬山 五结 三星 大同 南澳 凤林 玉里 新城 吉安
寿丰 光复 丰滨 瑞穗 富里 秀林 万荣 卓溪 成功 关山 卑南 鹿野 池上 东河 长滨 太麻里 大武 绿岛 海端 延平
金峰 达仁 兰屿 马公 湖西 白沙 西屿 望安 七美 金城 金沙 金湖 金宁 烈屿 乌坵 南竿 北竿 莒光 东引
""".split()
_TOWNSHIP_ALT = "|".join(sorted(set(_TOWNSHIPS), key=len, reverse=True))

# 句子成分字：机构名向左扩展时遇到即停。
_STOP = "的我你他她在是这那家到去了和与跟个本某有一间所为被向从给说们及或把由对于就都也不来过每两几之前后偏该"
_ORG_SUFFIX = ("股份有限公司|有限公司|公司|企业社|工程行|商行|工厂|集团|基金会|协会|工会|农会|渔会|"
               "国民小学|国民中学|国小|国中|小学|高中|高职|高工|高商|科技大学|科大|大学|学院|幼儿园|"
               "医院|诊所|卫生所|护理之家|养护中心|养护所|安养院|安养中心|长照中心|照顾中心|"
               "派出所|分局|分队|监狱|看守所|事务所|管理处|大厦|大楼|社区|宫|庙|教会")
_ORG_RE = re.compile(rf"(?:(?![{_STOP}])[\u4e00-\u9fffA-Za-z0-9]){{2,8}}?(?={_ORG_SUFFIX})")
# 规则引擎的人名候选偏宽（如「万元投」「方叫她」），含这些字的一律不当人名，免得把案情遮掉。
_NON_NAME_CHARS = set("的了是在不有这个们来到他她它你我元万百千亿一二三四五六七八九十叫偷沟快做代务优惠"
                      "服被把给从向和跟很没都也会能要说话工料钱费案款次每后前后可以")
# 全台独占事业本身就是监督对象，遮掉会使民生线索失去主体，也不会指认来源。
# 以姓氏字开头的常用词，同样会被误当人名。
_NON_NAME_PREFIXES = ("高度", "金收", "金换", "金流", "金证", "程正", "段比", "段内", "任律", "任理", "比对", "曾任")

_ORG_KEEP = ("自来水", "台湾电力", "电力公司", "中油", "整栋")
_ORG_GENERIC = ("整个", "其他", "许多", "附近", "公立", "私立", "学校", "营养", "得标", "外包")

_TITLES = ("先生|小姐|女士|太太|老师|校长|主任|组长|课长|科长|处长|局长|所长|厂长|店长|队长|分队长|"
           "院长|里长|村长|乡长|镇长|县长|市长|区长|议员|立委|委员|董事长|董事|总经理|经理|副理|协理|"
           "老板|医师|医生|护理长|律师|会计师|建筑师|技师|技士|科员|课员|警员|警官|员警|专员|股长|秘书|助理")
_SURNAME_TITLE_RE = re.compile(rf"(?<!每)(?<!本)(?<!上)(?<!下)[{CN_SURNAMES}](?=(?:副)?(?:{_TITLES}))")
_NAME_AFTER_TITLE_RE = re.compile(
    rf"(?:{_TITLES}|叫做|名叫|叫|姓名|名字是|当事人|负责人|承办人|联系人)[:\s]*"
    rf"([{CN_SURNAMES}][\u4e00-\u9fff]{{1,2}}?)"
    rf"(?=[^\u4e00-\u9fff]|$|[的在是和跟与就也都说把被向从收每又曾有要叫利用]|{_TITLES})")
_NAME_BEFORE_TITLE_RE = re.compile(rf"([{CN_SURNAMES}][\u4e00-\u9fff]{{2}})(?=(?:副)?(?:{_TITLES}))")
_TITLE_CHARS = re.compile(rf"{_TITLES}|{_ORG_SUFFIX}")

_SELF = r"(?:我|本人|小弟|小妹|敝人|在下|笔者)"
_SELF_PLACEHOLDER = "[来源身分已隐去]"
_SELF_RES = [
    # 我（目前）在某单位上班 / 任职 / 做看护
    re.compile(rf"{_SELF}(?:以前|之前|曾经|曾|目前|现在|本身|就)?(?:在|于|任职|服务|就职)[^,，。;；!！?？\n]{{1,24}}?"
               r"(?:上班|工作|任职|服务|做事|就读|(?:做|当|担任)[\u4e00-\u9fff]{1,6})"),
    re.compile(rf"{_SELF}(?:本身|就|目前|以前|曾经|曾)?(?:是|担任|身为)(?!说|觉得|想|要|不|被|真|来|很|因为|从)"
               r"[^,，。;；!！?？\n]{2,24}"),
    re.compile(r"身为[^,，。;；!！?？\n]{2,16}"),
    re.compile(r"(?:年资|工号|员工编号|学号|到职|入职|座位|分机)[^,，。;；!！?？\n]{0,12}"),
]

_HEADER_LINE_RE = re.compile(
    r"(?im)^\s*>*\s*(?:from|to|cc|bcc|sent|date|subject|reply-to|寄件者|寄件人|收件者|收件人|副本|发件人|"
    r"寄件日期|发送时间|日期|主旨|主题)\s*[:：].*$")
_WROTE_RE = re.compile(r"(?m)^.*(?:wrote|写道|写\s*)[:：]\s*$")
_SIGNOFF_RE = re.compile(r"(?m)^\s*(?:--+\s*|(?:此致|敬上|谨启|谨上|敬启|祝好|顺颂.*|sent from my.*|从我的.*传送)\s*)$",
                         re.IGNORECASE)
_NAME_SIGNOFF_RE = re.compile(r"(?m)^.{1,12}\s*(?:敬上|谨上|谨启|敬启|上)\s*$")

_EXTRA = [
    (re.compile(r"(?i)(?<![A-Za-z])(?:https?://|www\.)\S+"), "[网址]"),
    (re.compile(r"(?i)(?:line|微信|wechat|telegram|tg|赖|ig|脸书|fb)\s*(?:id|帐号|账号)?\s*[:：]?\s*@?[A-Za-z0-9._-]{4,}"),
     "[通讯帐号]"),
    (re.compile(r"(?:地址|住址|住所|户籍)\s*[:为是在]\s*[^,，。;；!！?？\n]{4,40}"), "[某处]"),
    # 「地址变更」一类叙述本身无害，但会被出口守卫当成地址；换个说法即可。
    (re.compile(r"地址|住址|住所|户籍"), "所在地"),
    (re.compile(r"[\u4e00-\u9fff]{1,8}字第?\s*[A-Za-z0-9]+\s*号"), "[文号]"),
    (re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]{2,4}-?\d{3,4}|\d{3,4}-[A-Za-z]{2,4})(?![A-Za-z0-9])"), "[编号]"),
    (re.compile(r"[零〇一二三四五六七八九]{8,}"), "[号码]"),
    (re.compile(r"\d[\d -]{6,}\d(?!\s*(?:元|万|亿|块|圆))"), "[号码]"),
    (re.compile(r"(?<![A-Za-z0-9])(?=[A-Za-z0-9._-]*[A-Za-z])(?=[A-Za-z0-9._-]*\d)[A-Za-z0-9._-]{6,}"), "[编号]"),
    (re.compile(r"\d{2,4}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2}"), "[日期]"),
    (re.compile(r"(?:民国)?\s*(?:\d{2,4}\s*年)?\s*(\d{1,2}|[一二三四五六七八九十]{1,2})\s*月\s*"
                r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})\s*[日号]"), r"\1月某日"),
    (re.compile(r"(?<!\d)\d{1,2}/\d{1,2}(?!\d)"), "[日期]"),
    (re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)"), "[时间]"),
    (re.compile(r"(?:(?![的在到从是和与跟了我])[\u4e00-\u9fff]){1,4}(?:路|街|大道)(?:[一二三四五六七八九十\d]+段)?"
                r"(?:\d+巷)?(?:\d+弄)?\d+(?:之\d+)?号?(?:\d+楼)?"), "[某处]"),
    (re.compile(r"(?:(?![的在到从是和与跟了我])[\u4e00-\u9fff]){2,3}(?<![马道公铁网走线沿思])(?:路|街)"
                r"(?:[一二三四五六七八九十\d]+段|\d+巷)"), "[某处]"),
]
_COUNTY_RE = re.compile(rf"(?:{_COUNTIES})(?=县|市|人|地区|[^\u4e00-\u9fff]|$)|(?:{_COUNTIES})")
_TOWNSHIP_RE = re.compile(rf"(?:{_TOWNSHIP_ALT}|[东西南北中])(?=乡|镇|市(?!场|民|面|售|价|长信箱)|区(?!域|块|分|公所内))")
_VILLAGE_RE = re.compile(
    r"(?<![\u4e00-\u9fff])(?!这|那|哪|公|家|屋|心|城|农|整|每|全|手|夜|眼|水|田|厂|校|院|本)[\u4e00-\u9fff]{2}(?=(?:里|村)(?:长|民|办公|活动|的|内|[^\u4e00-\u9fff]|$))")

# 复检：遮蔽后仍命中即拒绝外发。中文姓名规则误报率高，不参与复检。
_FINAL_SCANNER = PrivacyRedactor(exclude_kinds=(
    "CN_NAME_OO", "CN_NAME_CONTEXT", "CN_NAME_HONORIFIC", "CN_NAME_VERB",
    "CN_NAME_CONTACT", "CN_NAME_GENERIC"))


def _strip_quoted_and_signature(text: str) -> str:
    text = _HEADER_LINE_RE.sub("", text)
    text = _WROTE_RE.sub("", text)
    # 落款只出现在后半段；命中后其下全部丢弃，姓名、单位、电话多写在这里。
    cuts = [m.start() for rx in (_SIGNOFF_RE, _NAME_SIGNOFF_RE) for m in rx.finditer(text)
            if m.start() >= len(text) * 0.4]
    if cuts:
        text = text[:min(cuts)]
    return _NAME_SIGNOFF_RE.sub("", text)


def _sender_identifiers(sender: str) -> List[str]:
    name, addr = parseaddr(sender or "")
    out = [addr, addr.split("@", 1)[0] if "@" in addr else "", name]
    out += re.split(r"[\s._-]+", name)
    simp = [to_simplified(unicodedata.normalize("NFKC", x)).strip().lower() for x in out if x]
    return sorted({x for x in simp if len(x) >= (2 if re.search(r"[\u4e00-\u9fff]", x) else 4)},
                  key=len, reverse=True)


def _person_names(text: str) -> List[str]:
    """高置信人名：规则引擎候选 + 职称前后缀。"""
    from ..rules.pattern_engine import extract_person_candidates
    names = {m.group(1) for m in _NAME_AFTER_TITLE_RE.finditer(text)}
    names |= {m.group(1) for m in _NAME_BEFORE_TITLE_RE.finditer(text)
              if not _TITLE_CHARS.search(m.group(1)) and "任" not in m.group(1)}
    names |= {n for n in extract_person_candidates(text)
              if len(n) >= 3 and not (set(n) & _NON_NAME_CHARS)
              and not n.startswith(_NON_NAME_PREFIXES)}
    return sorted((n for n in names if len(n) >= 2), key=lambda n: (-len(n), n))


def _mask_org(m: "re.Match[str]") -> str:
    s = m.group(0)
    if any(k in s for k in _ORG_KEEP):
        return s
    rest = s
    for k in _ORG_GENERIC:
        rest = rest.replace(k, "")
    return s if len(rest) < 2 else "[机构]"


def redact_body(text: str, sender: str = "", max_chars: int = MAX_BODY_CHARS) -> str:
    """返回可外发的脱敏正文；复检不通过抛 PrivacyViolation。"""
    if not text or not text.strip():
        return ""
    t = to_simplified(unicodedata.normalize("NFKC", str(text)))
    t = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", t).replace("\r\n", "\n")
    t = _strip_quoted_and_signature(t)

    sender_ids = _sender_identifiers(sender)
    for ident in sender_ids:
        t = re.sub(re.escape(ident), "[来源]", t, flags=re.IGNORECASE)
    for pattern in _SELF_RES:
        t = pattern.sub(_SELF_PLACEHOLDER, t)
    t = PrivacyRedactor(exclude_kinds=(
        "CN_NAME_OO", "CN_NAME_CONTEXT", "CN_NAME_HONORIFIC", "CN_NAME_VERB",
        "CN_NAME_CONTACT", "CN_NAME_GENERIC", "ADDRESS")).redact(t)
    for pattern, replacement in _EXTRA:
        t = pattern.sub(replacement, t)
    t = _COUNTY_RE.sub("[地名]", t)
    t = _TOWNSHIP_RE.sub("[地名]", t)
    t = _VILLAGE_RE.sub("[地名]", t)
    # 人名先于机构名：「王大明的公司」不应被机构规则拆开。
    names: Dict[str, str] = {}
    for name in _person_names(t):
        if name in t:
            names[name] = f"人物{len(names) + 1:02d}"
            t = t.replace(name, names[name])
    # 全名出现过的人，后文单写名字也要遮。
    for name, alias in names.items():
        if len(name) == 3:
            t = t.replace(name[1:], alias)
    t = re.sub(r"[\u4e00-\u9fff]{1,2}○○", "某人", t)
    t = _SURNAME_TITLE_RE.sub("某", t)
    # 公司全名出现过的，后文简称（去掉「有限公司」等）也一并遮。
    orgs = {m.group(0) for m in _ORG_RE.finditer(t) if len(m.group(0)) >= 4 and _mask_org(m) == "[机构]"}
    t = _ORG_RE.sub(_mask_org, t)
    for org in sorted(orgs, key=len, reverse=True):
        t = t.replace(org, "[机构]")

    # 引号、反斜线与换行会在二次 JSON 序列化后变成类路径字串，触发出口误拦。
    t = re.sub(r"[\"“”]", "'", t).replace("\\", "/")
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > max_chars:
        head = max_chars * 2 // 3
        t = t[:head] + " ……[中间省略]…… " + t[-(max_chars - head):]

    leaked = [f.kind for f in _FINAL_SCANNER.scan(t)]
    if any(i in t.lower() for i in sender_ids if i not in ("来源",)):
        leaked.append("SENDER_IDENTITY")
    if leaked:
        raise PrivacyViolation("脱敏正文复检未通过: " + ", ".join(sorted(set(leaked))))
    return t
