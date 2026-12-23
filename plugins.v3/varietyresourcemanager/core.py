"""综艺资源管理器纯逻辑：副标题解析、TMDB Season 0 匹配、命名、硬链接。

不依赖 MoviePilot 宿主，可独立单测。宿主相关调用都在 __init__.py。
"""
from __future__ import annotations

import base64
import errno
import hashlib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

# 衍生内容类型：长词优先（还有加更 必须先于 加更 匹配）
EXTRA_TYPES: list[tuple[str, list[str]]] = [
    ("特别加更", ["特别加更"]),
    ("还有加更", ["还有加更"]),
    ("加更", ["加更", "Plus", "PLUS"]),
    ("花絮特辑", ["花絮特辑"]),
    ("花絮", ["花絮"]),
    ("预告", ["预告", "Preview"]),
    ("先导片", ["先导片", "先导", "Prologue"]),
    ("纯享", ["纯享", "Pure"]),
    ("抢鲜", ["抢鲜"]),
    ("特辑", ["特辑", "Special"]),
]

_CN_DIGITS = "零一二三四五六七八九"
_CN_DIGIT_VALUES = {c: i for i, c in enumerate(_CN_DIGITS)}
_CN_DIGIT_VALUES.update({"〇": 0, "两": 2})
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}


def _cn_to_int(text: str) -> Optional[int]:
    """解析中文数字（零/〇/两、十/百/千，0-9999）。无法解析返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    total = 0
    current = 0
    seen = False
    for ch in text:
        if ch in _CN_DIGIT_VALUES:
            current = _CN_DIGIT_VALUES[ch]
            seen = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if current == 0:
                current = 1
            total += current * unit
            current = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return total + current


def _num(text: str) -> Optional[int]:
    text = str(text).strip()
    if text.isdigit():
        return int(text)
    return _cn_to_int(text)


def cn_number(n: int) -> str:
    """阿拉伯数字 → 中文数字（1-9999），范围外原样返回。"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    if n <= 0 or n >= 10000:
        return str(n)
    units = ("", "十", "百", "千")
    digits = str(n)
    out: list[str] = []
    zero_pending = False
    for i, ch in enumerate(digits):
        d = int(ch)
        pos = len(digits) - i - 1
        if d == 0:
            zero_pending = True
            continue
        if zero_pending and out:
            out.append("零")
        zero_pending = False
        if d == 1 and pos == 1 and not out:
            out.append("十")
        else:
            out.append(_CN_DIGITS[d] + units[pos])
    return "".join(out)


def season_label(season) -> str:
    """「第N季」的中文数字写法（v1.9.2）。

    站点对「第4季」这种阿拉伯数字搜索常返回 0 条，对「第四季」才有结果，
    搜索词统一用中文数字；解析侧仍两种都认。
    """
    if not season:
        return ""
    try:
        return f"第{cn_number(int(season))}季"
    except (TypeError, ValueError):
        return ""


@dataclass
class ExtraInfo:
    """从种子标题+副标题解析出的衍生内容信息。"""
    season: Optional[int] = None        # 第X季
    period: Optional[int] = None        # 第NN期
    part: Optional[str] = None          # 上/下（第X期上/下）
    extra_type: Optional[str] = None    # 加更/还有加更/花絮/...
    types_found: list[str] = field(default_factory=list)
    collection: bool = False            # 合集/多类型打包，须逐文件拆分
    period_unknown: bool = False        # 出现「第N期」但数字不可解析
    season_unknown: bool = False        # 出现「第N季」但数字不可解析
    ambiguous: bool = False             # 混合标注无法可靠映射


_CN_NUM_CHARS = "0-9零〇一二三四五六七八九十百千两"
_SEASON_RE = re.compile(r"第\s*([" + _CN_NUM_CHARS + r"]+)\s*季")
_PERIOD_RE = re.compile(
    r"第\s*0*([0-9]+|[" + _CN_NUM_CHARS.replace("0-9", "") + r"]+)"
    r"\s*期\s*(上|下)?")
_SEASON_TOKEN_RE = re.compile(r"第\s*([^\s第季]{1,12})\s*季")
_PERIOD_TOKEN_RE = re.compile(r"第\s*([^\s第期]{1,12})\s*期")
_SXX_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,3})")
# 集号区间：E01-E10 / E01~E10 / E01至E10（整季打包的另一种写法）
_EXX_RANGE_RE = re.compile(r"[Ee](\d{1,3})\s*[-~—至]\s*[Ee]?(\d{1,3})")
# 「含还有加更+加更+花絮特辑」式打包标注：单种子含多类型内容
_BUNDLE_RE = re.compile(r"含[^】\]]*(?:\+|＋|、|/)")
# v1.12.3：整期多视频包标注（「（4个视频）」/多视频包/上/下/加更/还有加更 枚举）
_MULTI_VIDEO_RE = re.compile(
    r"[（(]\s*[0-9一二三四五六七八九十]+\s*个视频\s*[）)]"
    r"|多(?:个)?视频|多视频包|整期多视频")
_VIDEO_COUNT_RE = re.compile(
    r"[（(]\s*([0-9一二三四五六七八九十]+)\s*个视频\s*[）)]")
_TYPE_WORD_TO_CANON: dict[str, str] = {}
for _canon, _words in EXTRA_TYPES:
    for _w in _words:
        _TYPE_WORD_TO_CANON.setdefault(_w.lower(), _canon)


def _type_occurrences(text: str) -> list[tuple[int, int, str]]:
    """文本中各衍生类型词的出现位置 (start, end, canonical)。

    长词优先占用区间，避免「还有加更」里的「加更」重复计数。
    """
    occupied: list[tuple[int, int]] = []
    found: list[tuple[int, int, str]] = []
    for canonical, words in EXTRA_TYPES:
        for word in words:
            start = 0
            while True:
                idx = text.find(word, start)
                if idx < 0:
                    break
                end = idx + len(word)
                if not any(idx < e and s < end for s, e in occupied):
                    occupied.append((idx, end))
                    found.append((idx, end, canonical))
                start = idx + 1
    return sorted(found)


def _component_token(token: str) -> Optional[tuple[Optional[str], Optional[str]]]:
    """单个词 → (part, extra_type)；无法识别返回 None。

    「上/下」映射 part；衍生类型词映射 extra_type（长词优先，
    「还有加更」不会误成「加更」）。「加更篇」等带后缀也识别类型。
    """
    text = (token or "").strip(" \t\r\n【】[]()（）|/、,，+＋:：·-—_*#.")
    if not text:
        return None
    if text in ("上", "下"):
        return (text, None)
    low = text.lower()
    if low in _TYPE_WORD_TO_CANON:
        return (None, _TYPE_WORD_TO_CANON[low])
    occ = _type_occurrences(text)
    if occ and len({c for _, _, c in occ}) == 1:
        return (None, occ[0][2])
    return None


def _parse_component_chunk(chunk: str) -> Optional[tuple[Optional[str], Optional[str]]]:
    """解析一个以 /、+ 等分隔的组件片段（如「上 加更」= 上+加更）。"""
    text = (chunk or "").strip(" \t\r\n【】[]()（）|")
    if not text:
        return None
    tokens = [t for t in re.split(r"\s+", text) if t]
    parts: list[str] = []
    types: list[str] = []
    for tok in tokens:
        tok = re.sub(r"^(?:含|包含|配有|附|整期|打包)+", "", tok).strip()
        if not tok:
            continue
        if tok in ("上", "下"):
            parts.append(tok)
            continue
        parsed = _component_token(tok)
        if parsed and parsed[1] and parsed[1] not in types:
            types.append(parsed[1])
    if parts and types:
        return (parts[0], types[0])
    if parts:
        return (parts[0], None)
    if types:
        return (None, types[0])
    return None


_SEASON_HEAD_RE = re.compile(
    r"^第\s*[" + _CN_NUM_CHARS + r"]+\s*季")
_PERIOD_HEAD_RE = re.compile(
    r"^第\s*[" + _CN_NUM_CHARS + r"]+\s*期\s*(上|下)?")


def _extract_annotation_components(text: str) -> list[tuple]:
    """从斜杠/加号/顿号分隔的打包标注里提取组件 (part, extra_type)。

    仅在显式分隔列表（上/下/加更/还有加更）时拆成多个组件；同一段里
    的「第1期上 加更」是单个组件（上 + 加更），不会被拆成两个。
    """
    out: list[tuple] = []
    for seg in re.split(r"[/+＋、]+|\n", text or ""):
        seg = _MULTI_VIDEO_RE.sub("", seg)
        seg = re.sub(r"[（(]\s*[^（()）]*\s*[）)]", " ", seg)
        seg = seg.strip(" \t\r\n【】[]()（）|:：,，.·-—_*#")
        while True:
            stripped = _SEASON_HEAD_RE.sub("", seg)
            stripped = _PERIOD_HEAD_RE.sub("", stripped)
            stripped = stripped.strip(" \t\r\n【】[]()（）|:：,，.·-—_*#")
            if stripped == seg:
                break
            seg = stripped
        if not seg:
            continue
        parsed = _parse_component_chunk(seg)
        if parsed is not None:
            out.append(parsed)
    return out


def _token_values(pattern: re.Pattern, text: str) -> list[Optional[int]]:
    """返回文本里所有指定 token 解析后的数字；无 token 返回空列表。"""
    return [_num(m.group(1)) for m in pattern.finditer(text or "")]


def parse_description_components(description: str) -> dict:
    """从副标题解析整期包组件列表（v1.12.3）。

    例：「第四季/Natural High | 第9期 上/下/加更/还有加更（4个视频）| ...」
    → {period: 9, season: 4, count: 4, components: [
         {part: "上", extra_type: None}, {part: "下", extra_type: None},
         {part: None, extra_type: "加更"}, {part: None, extra_type: "还有加更"}]}。
    无「第N期」或描述不成列表时 components 为空，不猜期号。
    """
    text = description or ""
    season = None
    sm = _SEASON_RE.search(text)
    if sm:
        season = _num(sm.group(1))
    click_m = _PERIOD_RE.search(text)
    token_values = _token_values(_PERIOD_TOKEN_RE, text)
    period_unknown = any(v is None for v in token_values)
    count_m = _VIDEO_COUNT_RE.search(text)
    expected = _num(count_m.group(1)) if count_m else None
    if not click_m:
        return {"period": None, "season": season, "count": expected,
                "components": [], "period_unknown": period_unknown}
    period = _num(click_m.group(1))
    if period is None:
        return {"period": None, "season": season, "count": expected,
                "components": [], "period_unknown": True}
    first_part = click_m.group(2)
    tail = text[click_m.end():]
    # 「第9期 上/下/...」正则会把紧跟的「上」吃进 part；后面跟分隔符时
    # 它是独立组件，否则与后续类型合成同一组件（如「第1期上 加更」）
    standalone_part = first_part if re.match(
        r"^\s*[/、,，+＋|]", tail) else None
    combine_part = first_part if (first_part and not standalone_part) else None
    # 列表只取期号后第一段（遇到竖线/换行/「（N个视频）」括号即止）
    stops = [tail.find(sep) for sep in ("|", "\n", "（", "(")]
    stops = [i for i in stops if i >= 0]
    if stops:
        tail = tail[:min(stops)]
    chunks = re.split(r"[/、,，+＋|]+", tail)
    comps: list[dict] = []
    seen: set[tuple] = set()
    if standalone_part:
        comps.append({"part": standalone_part, "extra_type": None})
        seen.add((standalone_part, None))
    for chunk in chunks:
        parsed = _parse_component_chunk(chunk)
        if parsed is None:
            continue
        part, extra_type = parsed
        if combine_part:
            part = part or combine_part
            combine_part = None
        key = (part, extra_type)
        if key in seen:
            continue
        seen.add(key)
        comps.append({"part": part, "extra_type": extra_type})
    if combine_part:
        key = (combine_part, None)
        if key not in seen:
            seen.add(key)
            comps.append({"part": combine_part, "extra_type": None})
    return {"period": period, "season": season, "count": expected,
            "components": comps, "period_unknown": period_unknown}


def component_label(period: Optional[int], part: Optional[str] = None,
                    extra_type: Optional[str] = None) -> str:
    """组件语义标签（用于 include/exclude 匹配与去重展示）。"""
    label = f"第{period}期" if period is not None else ""
    label += part or ""
    if extra_type:
        label += extra_type
    elif part:
        label += "正片"
    return label


def component_kind(extra_type: Optional[str]) -> str:
    """组件入库 kind：衍生类型原名，正片/上下集记「正片」。"""
    return extra_type or "正片"


# v1.14.0：内容意图去重。文件名/描述对「特别加更」与「加更」可能解析出
# 不同类型名（如文件名 .加更.…Plus 只给出「加更」），判重时视为同一意图；
# 其余类型（还有加更/花絮/花絮特辑等）保持严格区分。
_EXTRA_TYPE_INTENT_ALIASES = {"特别加更": "加更"}


def intent_extra_type(extra_type: Optional[str]) -> str:
    value = (extra_type or "").strip()
    return _EXTRA_TYPE_INTENT_ALIASES.get(value, value)


def content_intent_key(season, period, part=None, extra_type=None,
                       collection: bool = False) -> tuple:
    """同一内容意图键（内容季 + 期号 + 上下 + 归一类型 + 是否整包）。"""
    try:
        season = int(season) if season is not None else None
    except (TypeError, ValueError):
        season = None
    try:
        period = int(period) if period is not None else None
    except (TypeError, ValueError):
        period = None
    return (season, period, part or "", intent_extra_type(extra_type),
            bool(collection))


def parse_extra(title: str, description: str = "") -> ExtraInfo:
    """副标题优先（衍生词与期号通常在副标题），标题兜底。

    主类型按与期号的邻近度判定（H7）：「第7期加更【含花絮】」主类型是
    加更而非花絮；无期号时取最长类型词。合集标注（多期号或
    「含A+B」打包）置 collection，整理时逐文件拆分、拆不开进待确认。
    """
    info = ExtraInfo()
    period_span: Optional[tuple[int, int]] = None
    period_text = ""
    periods: set[tuple[int, Optional[str]]] = set()
    texts = [t for t in (description or "", title or "") if t]
    found_period_token = False
    found_season_token = False
    for text in texts:
        for tm in _SEASON_TOKEN_RE.finditer(text):
            found_season_token = True
            snum = _num(tm.group(1))
            if snum is None:
                info.season_unknown = True
            elif info.season is None:
                info.season = snum
        for tm in _PERIOD_TOKEN_RE.finditer(text):
            found_period_token = True
            if _num(tm.group(1)) is None:
                info.period_unknown = True
        for m in _PERIOD_RE.finditer(text):
            pnum = _num(m.group(1))
            if pnum is None:
                info.period_unknown = True
                continue
            periods.add((pnum, m.group(2)))
            if info.period is None:
                info.period = pnum
                info.part = m.group(2)
                period_span = m.span()
                period_text = text
    if info.season is None and not found_season_token \
            and not info.season_unknown:
        m = _SXX_RE.search(title or "")
        if m:
            info.season = int(m.group(1))
    if info.period is None and not found_period_token \
            and not info.period_unknown:
        # v1.9.2：文件名只有 SxxEyy、没有「第N期」时（如整包里的
        # 「[现在就出发 第四季 花絮特辑]…S04E09…mp4」），用集号当默认季期号
        m = _SXX_RE.search(title or "")
        if m:
            info.period = int(m.group(2))
    haystack = f"{description or ''} {title or ''}"
    for canonical, words in EXTRA_TYPES:
        if any(w in haystack for w in words):
            info.types_found.append(canonical)
    # 主类型：优先与期号同文本内距离最近的类型词
    if period_span is not None:
        occurrences = _type_occurrences(period_text)
        if occurrences:
            def _distance(occ: tuple[int, int, str]) -> int:
                if occ[1] <= period_span[0]:
                    return period_span[0] - occ[1]
                if occ[0] >= period_span[1]:
                    return occ[0] - period_span[1]
                return 0
            info.extra_type = min(occurrences, key=_distance)[2]
    if info.extra_type is None:
        info.extra_type = info.types_found[0] if info.types_found else None
    # 合集判定：所有判据都用 title+description 组合文本（title-only 也覆盖）：
    # 多期号、打包标注含多个类型、多集 SxxEyy、整期多视频包/混合组件标注。
    distinct_types = {c for _, _, c in _type_occurrences(haystack)}
    sxx_eps = {int(m.group(2)) for m in _SXX_RE.finditer(haystack)}
    desc_pack = parse_description_components(description or "")
    pack_components = desc_pack.get("components") or []
    title_pack: dict = {}
    if not pack_components and (title or ""):
        title_pack = parse_description_components(title or "")
        pack_components = title_pack.get("components") or []
    structured_components = bool(desc_pack.get("components")
                                 or title_pack.get("components"))
    annotations = [_extract_annotation_components(t) for t in texts]
    mixed_annotation = any(len(ann) > 1 for ann in annotations)
    if not pack_components:
        for ann in annotations:
            if len(ann) > 1:
                pack_components = [{"part": p, "extra_type": t}
                                   for p, t in ann]
                break
    if len(periods) > 1 or (_BUNDLE_RE.search(haystack)
                            and len(distinct_types) > 1) \
            or len(sxx_eps) > 1 or _EXX_RANGE_RE.search(haystack) \
            or _MULTI_VIDEO_RE.search(haystack) \
            or len(pack_components) > 1 or mixed_annotation:
        info.collection = True
    # 含混合标注但无法可靠拆出组件，或期/季号 token 不可解析 → ambiguous，
    # 绝不退化成单一 part/type 候选去下载整包。
    count_m = _VIDEO_COUNT_RE.search(haystack)
    expected_count = _num(count_m.group(1)) if count_m else None
    count_conflict = (expected_count is not None and bool(pack_components)
                      and expected_count != len(pack_components))
    if (mixed_annotation and (len(pack_components) <= 1
                              or info.period is None
                              or not structured_components)) \
            or count_conflict or info.period_unknown or info.season_unknown:
        info.ambiguous = True
        info.collection = True
    if info.collection and (len(pack_components) > 1 or mixed_annotation
                            or info.ambiguous):
        info.part = None
        info.extra_type = None
    return info


def match_include_exclude(text: str, include: Iterable[str],
                          exclude: Iterable[str]) -> bool:
    """include 为空=全收；命中任一 include 且不命中 exclude 才收。"""
    if any(w and w in text for w in exclude):
        return False
    inc = [w for w in include if w]
    return not inc or any(w in text for w in inc)


@dataclass
class TmdbEpisode:
    episode_number: int
    name: str
    season_number: int = 0
    air_date: str = ""
    # v1.13.0：契约/漂移检测按 TMDB episode_id 精确比较
    tmdb_episode_id: Optional[int] = None
    overview: str = ""
    still_path: str = ""


def _type_exact_in_name(extra_type: str, name: str) -> bool:
    """类型词在集名中精确出现（M1）：「花絮」不命中「花絮特辑」集，
    「加更」不命中「还有加更」集——被更长类型词覆盖的出现不算。"""
    for start, end, canonical in _type_occurrences(name):
        if canonical == extra_type:
            return True
    return False


def _episode_matches(ep: TmdbEpisode, info: ExtraInfo) -> bool:
    """TMDB S0 集名形如「第4季 第7期加更」：季+期+上/下+类型四者对齐。

    M1 收紧：带期号集名须期号一致；集名无季标记时仅当资源季为
    未知/第1季才认（否则可能是往季同名集，进待确认）；类型须精确。
    v1.14.0：TMDB 集名无期号时（如「第4季 特别加更」），仅在资源带
    期号、类型明确且无上下分段时，用季号+类型精确匹配，多候选由
    match_tmdb_special 唯一性收敛。
    """
    if info.period is None or (not info.extra_type
                               and info.part not in ("上", "下")):
        return False
    name = ep.name or ""
    m = _PERIOD_RE.search(name)
    if not m:
        # 集名无期号：仅季号 + 精确类型（如 S0「第4季 特别加更」）
        if _PERIOD_TOKEN_RE.search(name) or info.part or not info.extra_type:
            return False
        season_m = _SEASON_RE.search(name)
        if not season_m:
            return False
        if info.season is None or _num(season_m.group(1)) != info.season:
            return False
        return _type_exact_in_name(info.extra_type, name)
    if _num(m.group(1)) != info.period:
        return False
    if (m.group(2) or None) != (info.part or None):
        return False
    season_m = _SEASON_RE.search(name)
    if season_m:
        if info.season is not None and _num(season_m.group(1)) != info.season:
            return False
    elif info.season not in (None, 1):
        return False
    if not info.extra_type:
        # 正片上/下集：集名不能再带衍生类型词（如「第1期上加更」不算正片）
        return not _type_occurrences(name)
    return _type_exact_in_name(info.extra_type, name)


def match_tmdb_special(episodes: Iterable[TmdbEpisode],
                       info: ExtraInfo) -> Optional[TmdbEpisode]:
    """在 TMDB Season 0 列表中找唯一匹配；多义/不确定返回 None（进待确认）。"""
    hits = [ep for ep in episodes if _episode_matches(ep, info)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        logger.warning(
            "综艺资源管理器：TMDB S0 匹配存在 %d 个候选，拒绝猜测（季=%s 期=%s "
            "上下=%s 类型=%s 候选集=%s）",
            len(hits), info.season, info.period, info.part, info.extra_type,
            [getattr(ep, "episode_number", None) for ep in hits])
    return None


_MAIN_PART_RE = re.compile(r"(?:^|[.\s_\-\[（(])part\s*\d+(?:$|[.\s_\]）)])",
                           re.I)


def _pack_video_entries(files: Iterable[tuple[int, str]]) -> list[dict]:
    entries = []
    for file_id, name in files or []:
        if Path(name).suffix.lower() not in VIDEO_EXTS:
            continue
        base = parse_extra(Path(name).name, "")
        # 正片分段副本（Part1/Part2）不属于衍生组件，不参与整包组件映射
        if _MAIN_PART_RE.search(Path(name).name) and not base.extra_type \
                and base.part not in ("上", "下") and not base.collection:
            continue
        entry = {"id": file_id, "name": name, "info": base,
                 "explicit": bool(base.extra_type or base.part)}
        entries.append(entry)
    return entries


def resolve_pack_components(files: Iterable[tuple[int, str]],
                            title: str = "", description: str = "",
                            season: Optional[int] = None) -> dict:
    """把整包视频文件映射为 (period, part, extra_type) 组件（v1.12.3）。

    机器可读的文件名（含类型词/第N期上下）逐个精确解析；文件名无语义时
    （如 彩虹岛 `Natural.High.S04E09a..d`）才按描述枚举的组件列表顺序映射，
    并要求描述组件数、文件数（若标注 N个视频）与之相符。映射不确定时
    ambiguous=True，调用方应跳过整包而不是下载整包或重复已有组件。

    返回 {components: {file_id: {period, part, extra_type, season,
                                 source, name}},
          ambiguous: bool, description_period, description_season,
          count, unmapped: [file_id...]}。
    """
    entries = _pack_video_entries(files)
    desc = parse_description_components(description or "")
    if not desc.get("components") and (title or ""):
        title_desc = parse_description_components(title or "")
        if title_desc.get("components"):
            desc = title_desc
    comps = desc.get("components") or []
    expected = desc.get("count")
    describe_period = desc.get("period")
    desc_season = desc.get("season")
    parsed_extra = parse_extra(title or "", description or "")
    if not comps and (title or ""):
        for text in (description or "", title or ""):
            ann = _extract_annotation_components(text)
            if len(ann) > 1:
                comps = [{"part": p, "extra_type": t} for p, t in ann]
                if describe_period is None:
                    describe_period = parsed_extra.period
                if desc_season is None:
                    desc_season = parsed_extra.season
                count_m = _VIDEO_COUNT_RE.search(text)
                if count_m and expected is None:
                    expected = _num(count_m.group(1))
                break
    if season is None:
        season = parsed_extra.season
    mapped: dict = {}
    ambiguous = bool(desc.get("period_unknown") or parsed_extra.ambiguous
                     or parsed_extra.period_unknown
                     or parsed_extra.season_unknown)
    explicit = [e for e in entries if e["explicit"]]
    plain = [e for e in entries if not e["explicit"]]
    explicit_keys: list[tuple] = []
    for e in explicit:
        info = e["info"]
        period = info.period if info.period is not None else describe_period
        key = (period, info.part or None, info.extra_type or None)
        explicit_keys.append(key)
        mapped[e["id"]] = {
            "period": period, "part": info.part,
            "extra_type": info.extra_type,
            "season": info.season if info.season is not None else season,
            "source": "filename", "name": e["name"],
        }
    if len(set(explicit_keys)) != len(explicit_keys):
        ambiguous = True  # 显式文件映射到重复组件
    desc_keys = set()
    if describe_period is not None:
        for c in comps:
            desc_keys.add((describe_period, c.get("part") or None,
                           c.get("extra_type") or None))
    ordered_ok = False
    if plain and comps and len(comps) == len(plain):
        if expected is None or expected == len(entries):
            consistent = True
            for e in plain:
                info = e["info"]
                p = info.period if info.period is not None else describe_period
                if describe_period is not None and p is not None \
                        and p != describe_period:
                    consistent = False
                    break
            if consistent:
                plain_keys = []
                for e, comp in zip(plain, comps):
                    info = e["info"]
                    plain_keys.append((
                        info.period if info.period is not None
                        else describe_period,
                        comp.get("part") or None,
                        comp.get("extra_type") or None))
                if len(set(plain_keys)) != len(plain_keys) \
                        or set(plain_keys) & set(explicit_keys):
                    ambiguous = True  # 与显式组件撞车
                else:
                    for e, comp in zip(plain, comps):
                        info = e["info"]
                        mapped[e["id"]] = {
                            "period": (info.period if info.period is not None
                                       else describe_period),
                            "part": comp.get("part"),
                            "extra_type": comp.get("extra_type"),
                            "season": (info.season if info.season is not None
                                       else (desc_season
                                             if desc_season is not None
                                             else season)),
                            "source": "description", "name": e["name"],
                        }
                    ordered_ok = True
    if plain and not ordered_ok:
        # 存在未能可靠映射的 plain：无论是否有显式文件都 ambiguous，
        # 绝不因 explicit 非空而静默漏下描述里缺失的组件。
        ambiguous = True
    # 数量冲突无论是否混合显式文件都不能绕过
    if expected is not None and expected != len(entries):
        ambiguous = True
    if expected is not None and comps and len(comps) != expected:
        ambiguous = True
    # 描述枚举组件必须都被已映射文件覆盖
    if comps and describe_period is not None:
        mapped_keys = {(c.get("period"), c.get("part") or None,
                        c.get("extra_type") or None)
                       for c in mapped.values()}
        if not desc_keys.issubset(mapped_keys):
            ambiguous = True
    unmapped = [e["id"] for e in entries if e["id"] not in mapped]
    return {"components": mapped, "ambiguous": ambiguous,
            "description_period": describe_period,
            "description_season": desc_season,
            "count": expected, "unmapped": unmapped}


def _inventory_has(inv: Optional[dict], period: Optional[int],
                   part: Optional[str], kind: Optional[str],
                   season: Optional[int] = None) -> bool:
    """与 reconcile.inventory_has 同口径（core 不反向依赖 reconcile）。"""
    if not inv or period is None:
        return False
    for item in inv.get("items") or []:
        try:
            if int(item.get("period") or 0) != int(period):
                continue
        except (TypeError, ValueError):
            continue
        if (item.get("part") or None) != (part or None):
            continue
        if kind is not None and item.get("kind") != kind:
            continue
        if season is not None:
            item_season = item.get("content_season")
            if item_season is None and item.get("season") not in (None, 0):
                item_season = item.get("season")
            if item_season != season:
                continue
        return True
    return False


def pack_components_all_present(description: str, include: Iterable[str],
                                exclude: Iterable[str],
                                inventory: Optional[dict],
                                season: Optional[int] = None) -> bool:
    """整包描述枚举的（符合资源规则的）组件是否在库存中全部已存在。

    描述组件数须完整（若有「N个视频」计数须与枚举数一致）；库存为空/
    无相关组件都返回 False（不凭猜测跳过）。season 为内容季语义。
    """
    parsed = parse_description_components(description or "")
    comps = parsed.get("components") or []
    period = parsed.get("period")
    expected = parsed.get("count")
    if not comps or period is None:
        return False
    if expected is not None and expected != len(comps):
        return False
    relevant = [c for c in comps
                if match_include_exclude(component_label(
                    period, c.get("part"), c.get("extra_type")),
                    include, exclude)]
    if not relevant:
        return False
    return all(_inventory_has(
        inventory, period, c.get("part"), component_kind(c.get("extra_type")),
        season=season) for c in relevant)


def _match_component_to_special(specials: Iterable[TmdbEpisode],
                                comp: dict, season: Optional[int]
                                ) -> Optional[TmdbEpisode]:
    if not specials:
        return None
    info = ExtraInfo(season=comp.get("season") if comp.get("season")
                     is not None else season,
                     period=comp.get("period"), part=comp.get("part"),
                     extra_type=comp.get("extra_type"))
    return match_tmdb_special(specials, info)


def select_pack_files(files: Iterable[tuple[int, str]],
                      include: Iterable[str], exclude: Iterable[str],
                      specials: Iterable[TmdbEpisode],
                      season: Optional[int] = None,
                      inventory: Optional[dict] = None,
                      title: str = "", description: str = ""
                      ) -> tuple[list[int], list[dict]]:
    """整包里只挑要下载的文件（v1.9.2，配合 qB「暂停加种→设文件优先级」）。

    参考 MP 下载链的选集机制：不整包下载，只选视频文件里同时满足
    ① 文件名/组件语义命中 include/exclude 规则、② 能唯一匹配 TMDB Season 0
    某集、③ 跨季库存里还没有同 期号+上下+类型 的文件（v1.12.3）。
    整期多视频包按文件名语义或描述枚举逐组件映射；映射不可靠时不猜、
    返回 ([], []) 让调用方移除任务，绝不整包/重复已有组件下载。
    返回 (选中的文件索引列表, 选中明细)；都没命中返回 ([], [])。
    """
    pairs = list(files or [])
    resolution = resolve_pack_components(pairs, title, description, season)
    if resolution.get("ambiguous"):
        return [], []
    mapped = resolution.get("components") or {}
    wanted: list[int] = []
    items: list[dict] = []
    for file_id, name in pairs:
        if Path(name).suffix.lower() not in VIDEO_EXTS:
            continue
        comp = mapped.get(file_id)
        if comp is not None:
            semantic = component_label(comp.get("period"), comp.get("part"),
                                       comp.get("extra_type"))
            filter_text = f"{name} {semantic}"
        else:
            semantic = ""
            filter_text = name
        if not match_include_exclude(filter_text, include, exclude):
            continue
        if comp is None:
            info = parse_extra(Path(name).name, "")
            if info.season is None:
                info.season = season
            ep = match_tmdb_special(specials, info) if specials else None
            if ep is None:
                continue
        else:
            period = comp.get("period")
            part = comp.get("part")
            extra_type = comp.get("extra_type")
            item_season = (comp.get("season") if comp.get("season")
                           is not None else season)
            if inventory and period is not None and _inventory_has(
                    inventory, period, part, component_kind(extra_type),
                    season=item_season):
                continue
            ep = _match_component_to_special(specials, comp, season)
            if ep is None:
                continue
        wanted.append(file_id)
        items.append({"id": file_id, "name": name,
                      "s0_episode": ep.episode_number, "ep_title": ep.name,
                      "period": comp.get("period") if comp else None,
                      "part": comp.get("part") if comp else None,
                      "extra_type": (comp.get("extra_type")
                                     if comp else None)})
    return wanted, items


_ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def _truncate_utf8(text: str, limit: int) -> str:
    """按 UTF-8 字节预算截断，绝不切半个多字节字符。"""
    data = str(text or "").encode("utf-8")
    if len(data) <= limit:
        return str(text or "")
    return data[:max(0, limit)].decode("utf-8", errors="ignore")


def fit_filename(base: str, ext: str = "", max_bytes: int = 255) -> str:
    """把 basename（不含扩展名）按 UTF-8 字节预算裁到 NAME_MAX 内并保留扩展名。"""
    ext = ext if re.fullmatch(r"\.[A-Za-z0-9]{1,12}", ext or "") else ""
    budget = max(1, int(max_bytes) - len(ext.encode("utf-8")))
    stem = _truncate_utf8(str(base or ""), budget).strip(" .")
    return (stem or "unknown") + ext


def safe_name(name: str, max_bytes: int = 180) -> str:
    """清洗路径片段（M8）：非法字符、..、首尾点/空格、按 UTF-8 字节超长。"""
    cleaned = _ILLEGAL.sub(" ", str(name or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", " ")
    cleaned = _truncate_utf8(cleaned, max_bytes).strip(" .")
    return cleaned or "unknown"


def clean_year(year) -> str:
    """年份只留 4 位数字（M8，防手动添加 year=../../x 穿越）。"""
    m = re.search(r"(19|20)\d{2}", str(year or ""))
    return m.group(0) if m else ""


_SEASON_FMT_OK = re.compile(r"^[^/\\{}]*(\{season\}[^/\\{}]*)?$")


def safe_season_dir(season_dir_fmt: str, season: int) -> str:
    """季目录格式白名单（M8）：只允许 {season} 占位、无路径分隔/穿越。"""
    fmt = (season_dir_fmt or "").strip()
    if not fmt or ".." in fmt or not _SEASON_FMT_OK.match(fmt):
        fmt = "Season {season}"
    return safe_name(fmt.format(season=season))


def build_target_path(library_root: str, show: str, year: str,
                      season: int, episode: int, ep_title: str, ext: str,
                      season_dir_fmt: str = "Season {season}") -> Path:
    """<库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - <TMDB标题>.mkv"""
    year = clean_year(year)
    show_dir = f"{safe_name(show)} ({year})" if year else safe_name(show)
    season_dir = safe_season_dir(season_dir_fmt, season)
    ext = ext if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", ext or "") else ""
    stem = (f"{safe_name(show)} - S{season:02d}E{episode:02d} - "
            f"{safe_name(ep_title)}")
    fname = fit_filename(stem, ext)
    return Path(library_root) / show_dir / season_dir / fname


def is_within(path: Path, root: Path) -> bool:
    """path 解析后是否在 root 之内（M8，防 qB 文件名 ../ 穿越）。"""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (ValueError, OSError):
        return False


def _same_content(a: Path, b: Path, chunk: int = 1024 * 1024) -> bool:
    """同大小不同 inode 文件逐块内容比对。"""
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        with a.open("rb") as fa, b.open("rb") as fb:
            while True:
                ba = fa.read(chunk)
                bb = fb.read(chunk)
                if ba != bb:
                    return False
                if not ba:
                    return True
    except OSError:
        return False


def hardlink(src: Path, dst: Path) -> str:
    """硬链接；仅 EXDEV 回退原子复制（H2/M7）。返回 link/copy/exists。

    目标已存在时：同 inode（samefile）→ exists；同大小不同 inode 逐块
    比对内容，相同 → exists（不覆盖），不同 → FileExistsError；悬空
    symlink 视作占用拒绝覆盖。复制用唯一临时名 + 硬链接非覆盖发布，
    并发下绝不覆盖已出现的目标，失败清理临时文件。
    """
    src, dst = Path(src), Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        try:
            if dst.is_file() and src.is_file():
                if os.path.samefile(src, dst):
                    return "exists"
                if dst.stat().st_size == src.stat().st_size \
                        and _same_content(src, dst):
                    return "exists"
        except OSError:
            pass
        raise FileExistsError(f"目标已存在且内容不一致：{dst}")
    try:
        os.link(src, dst)
        return "link"
    except OSError as err:
        if err.errno != errno.EXDEV:
            raise
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.",
                                    suffix=".tmp", dir=str(dst.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copy2(src, tmp)
        # 非覆盖发布：同目录同一文件系统，硬链接原子且 EEXIST 不覆盖
        try:
            os.link(tmp, dst)
        except FileExistsError:
            raise
        except OSError as link_err:
            # 极少数文件系统不支持同目录硬链接：退到 O_CREAT|O_EXCL 独占创建
            if link_err.errno not in (errno.EXDEV, errno.EPERM,
                                      errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                         0o666)
            try:
                with os.fdopen(fd, "wb") as out, tmp.open("rb") as inp:
                    shutil.copyfileobj(inp, out)
                shutil.copystat(tmp, dst)
            except BaseException:
                try:
                    os.unlink(dst)
                except OSError:
                    pass
                raise
    finally:
        tmp.unlink(missing_ok=True)
    return "copy"


VIDEO_EXTS = {".mkv", ".mp4", ".ts", ".avi", ".mov", ".wmv", ".flv",
              ".m2ts", ".iso", ".rmvb", ".webm"}


def find_video_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root] if root.suffix.lower() in VIDEO_EXTS else []
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*")
                  if p.is_file() and p.suffix.lower() in VIDEO_EXTS)


# ---------- 纳入管理的资源（结构化配置，替代旧 rules JSON） ----------
DEFAULT_INCLUDE = ["加更", "还有加更", "特别加更", "花絮特辑", "花絮",
                   "先导", "预告"]
DEFAULT_EXCLUDE = ["纯享", "Pure"]
KEYWORD_PRESETS = ["加更", "还有加更", "特别加更", "花絮特辑", "花絮",
                   "预告", "先导片", "先导", "纯享", "抢鲜", "特辑",
                   "Plus", "Pure"]

# ---------- 订阅规则 / 清晰度筛选（v1.18.0） ----------
RESOLUTION_OPTIONS = ("2160p", "1080p", "720p", "auto")
RESOLUTION_LABELS = {"2160p": "2160p", "1080p": "1080p",
                     "720p": "720p", "auto": "自动"}
_RESOLUTION_FILTER_PATTERNS = {
    "2160p": r"4K|2160p|x2160",
    "1080p": r"1080[pi]|x1080",
    "720p": r"720[pi]|x720",
}
SUB_RULE_KEYS = ("include", "exclude", "quality", "resolution", "effect",
                 "audio_quality", "audio_format", "min_bitrate",
                 "min_bit_depth", "min_sample_rate")


def normalize_resolution(value) -> str:
    """资源清晰度归一：默认 2160p；auto 表示不覆盖订阅规则。"""
    if value is None:
        return "2160p"
    text = str(value).strip().lower()
    if not text:
        return "2160p"
    if text in ("auto", "自动", "any", "任意"):
        return "auto"
    if text in ("2160p", "2160", "4k", "uhd", "x2160"):
        return "2160p"
    if text in ("1080p", "1080", "1080i", "x1080"):
        return "1080p"
    if text in ("720p", "720", "720i", "x720"):
        return "720p"
    return "2160p"


def extract_subscription_rules(source) -> dict:
    """从 MP 订阅对象/字典提取可用于种子筛选的规则快照。

    只保留筛选相关字段；filter_groups 单独保留用于搜索阶段的优先级规则。
    """
    if not source:
        return {}
    get = source.get if isinstance(source, dict) else \
        (lambda key: getattr(source, key, None))
    rules = {}
    for key in SUB_RULE_KEYS:
        value = get(key)
        if value not in (None, "", []):
            rules[key] = value
    groups = get("filter_groups")
    if isinstance(groups, str):
        text = groups.strip()
        if text:
            try:
                parsed = json.loads(text)
                groups = parsed if isinstance(parsed, list) else [text]
            except (ValueError, TypeError):
                groups = [text]
    if isinstance(groups, (list, tuple)):
        cleaned = [str(item) for item in groups if str(item).strip()]
        if cleaned:
            rules["filter_groups"] = cleaned
    return rules


def build_subscription_filter_params(resource: dict) -> dict:
    """由资源继承的订阅规则 + 本资源清晰度构造种子过滤参数。"""
    rules = resource.get("sub_rules") or {}
    params = {}
    for key in SUB_RULE_KEYS:
        value = rules.get(key) if isinstance(rules, dict) else None
        if value not in (None, "", []):
            params[key] = value
    preferred = normalize_resolution(resource.get("resolution"))
    if preferred != "auto":
        params["resolution"] = _RESOLUTION_FILTER_PATTERNS[preferred]
    return params


def _fallback_subscription_rules_pass(torrent, params: dict) -> bool:
    """无 MP 依赖时的规则判定（字段语义对齐 TorrentHelper）。"""
    title = str(getattr(torrent, "title", "") or "")
    description = str(getattr(torrent, "description", "") or "")
    labels = getattr(torrent, "labels", None) or []
    volume = str(getattr(torrent, "volume_factor", "") or "")
    content = f"{title} {description} {' '.join(str(x) for x in labels)} {volume}"
    for key, expected, subject in (
        ("include", True, content), ("exclude", False, content),
        ("quality", True, title), ("resolution", True, title),
        ("effect", True, title),
    ):
        pattern = params.get(key)
        if not isinstance(pattern, str) or not pattern:
            continue
        if key == "resolution":
            pattern = _RESOLUTION_FILTER_PATTERNS.get(
                pattern.strip().lower(), pattern)
        try:
            hit = re.search(pattern, subject, re.I) is not None
        except re.error:
            return False
        if hit != expected:
            return False
    return True


def subscription_rules_pass(torrent, params: dict) -> bool:
    """按订阅规则判定候选；优先复用 MP 的 TorrentHelper 完整语义。"""
    if not params:
        return True
    try:
        # 只复用已加载的 MP 实现：插件进程内该模块通常已由搜索/订阅链加载；
        # 不在 sys.modules 时用本地等效规则，避免运行时触发宿主导入初始化。
        module = sys.modules.get("app.application.torrent.download")
        helper = getattr(module, "TorrentHelper", None) if module else None
        if helper is not None:
            if hasattr(helper, "filter_torrent_reason"):
                return helper.filter_torrent_reason(
                    torrent, params, log_failure=False) is None
            return bool(helper.filter_torrent(torrent, params))
    except Exception:
        pass
    return _fallback_subscription_rules_pass(torrent, params)


# v1.10.0：通知里的画质标记（MP 通知模板的 resource_term）
_QUALITY_RE = re.compile(r"(?i)\b(2160p|1080p|720p|576p|480p|8k|4k)\b")


def resource_term_from_title(title: str) -> str:
    """从种子标题里取画质标记（2160p/1080p/720p…），取不到返回空串。"""
    match = _QUALITY_RE.search(str(title or ""))
    return match.group(1).lower() if match else ""


def format_size_text(size) -> str:
    """字节数 → 人类可读容量（2.42 GB）；已是带单位文本时原样返回。"""
    if size is None or size == "":
        return ""
    if isinstance(size, str):
        text = size.strip()
        if not text:
            return ""
        try:
            size = float(text.replace(",", ""))
        except ValueError:
            return text
    try:
        numeric = float(size)
    except (TypeError, ValueError):
        return ""
    if numeric <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if numeric < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(numeric)} B"
            return f"{numeric:.2f} {unit}"
        numeric /= 1024
    return ""


_KW_SAFE_RE = re.compile(r"^[0-9A-Za-z_]+$")


def _kw_safe(key: str) -> str:
    """配置表单/快照字段里的 key 片段：安全旧名不变，危险/空 key 加摘要。

    旧实现只保留 ASCII 会把「中文」「符号」「空」全部折叠成 x 导致
    多资源同名互相改写；现在仅纯 [0-9A-Za-z_]+ 保留旧名（sub35/tmdb9），
    其余追加 key 的 sha1 短摘要，确定性且不碰撞。
    """
    raw = str(key or "")
    if raw and _KW_SAFE_RE.fullmatch(raw):
        return raw
    base = re.sub(r"[^0-9A-Za-z_]+", "_", raw).strip("_") or "x"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{base}_{digest}"


def kw_form_field(key: str, field: str) -> str:
    """每剧关键字在配置表单里的字段名（配置页手动输入通道）。

    PageRender 数据页没有 model 双向绑定，无法在规则卡片里放文本框；
    因此在配置表单里为每个资源生成两个文本框，保存时经
    apply_keyword_form() 同步回 managed_resources。
    """
    prefix = "kw_inc_" if field == "include" else "kw_exc_"
    return prefix + _kw_safe(key)


def kw_pick_field(key: str) -> str:
    """v1.12.0：S0 候选关键字勾选控件在配置表单里的字段名。"""
    return "kw_pick_" + _kw_safe(key)


_KW_SEASON_PREFIX_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十百零]+\s*季")
_KW_PERIOD_PREFIX_RE = re.compile(
    r"第\s*[0-9一二三四五六七八九十百零]+\s*期")
_KW_PART_BRACKET_RE = re.compile(
    r"[（(【\[]\s*[上下]\s*[）)】\]]")


def extract_s0_keyword_candidates(titles: Iterable[str]) -> list[str]:
    """从 TMDB Season 0 单集标题提取衍生类型关键字候选（v1.12.0）。

    去掉「第X季」「第N期」前缀（阿拉伯/中文数字、可带空格），保留尾部
    衍生类型词；规范化去掉括号/首尾的「上」「下」及标点，去重保序。
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in titles or []:
        text = str(raw or "").strip()
        if not text:
            continue
        text = _KW_SEASON_PREFIX_RE.sub(" ", text)
        text = _KW_PERIOD_PREFIX_RE.sub(" ", text)
        text = _KW_PART_BRACKET_RE.sub(" ", text)
        text = re.sub(r"\s+", "", text)
        text = text.strip("-_·:：,，、/|")
        if len(text) >= 3 and text[0] in ("上", "下"):
            text = text[1:]
        if len(text) >= 3 and text[-1] in ("上", "下"):
            text = text[:-1]
        text = text.strip("-_·:：,，、/|()（）【】[]")
        if not text or text in ("上", "下") or len(text) > 20:
            continue
        if text not in seen:
            seen.add(text)
            out.append(text)
    return out


def s0_keyword_candidates(titles: Iterable[str],
                          presets: Optional[Iterable[str]] = None
                          ) -> list[str]:
    """S0 标题提取候选；提取不到（无 S0/拉取失败）时回退预置词。"""
    cands = extract_s0_keyword_candidates(titles)
    if cands:
        return cands
    return list(KEYWORD_PRESETS if presets is None else presets)


def apply_keyword_picks(resources: list[dict], config: dict,
                        snapshot: Optional[dict]) -> tuple[list[dict], dict, bool]:
    """v1.12.0：把配置页勾选的 S0 候选关键字合并回 include。

    仅当勾选控件相对上次展示值变化时生效，合并「勾选项 + 手动输入框」
    去重保序；手动输入框单独改动仍走 apply_keyword_form（旧语义）。
    """
    snap = dict(snapshot or {})
    new_snap = dict(snap)
    changed = False
    for res in resources:
        name = kw_pick_field(res.get("key") or "")
        if name not in config:
            continue
        picked = _str_list(config.get(name) or [])
        text = ",".join(picked)
        shown_before = snap.get(name)
        new_snap[name] = text
        if shown_before is None or str(shown_before) == text:
            continue
        man_name = kw_form_field(res.get("key") or "", "include")
        if man_name in config:
            manual = _str_list(config.get(man_name) or "")
        else:
            manual = list(res.get("include") or [])
        merged = list(picked)
        for word in manual:
            if word not in merged:
                merged.append(word)
        if merged != list(res.get("include") or []):
            res["include"] = merged
            changed = True
    return resources, new_snap, changed


def apply_keyword_form(resources: list[dict], config: dict,
                       snapshot: Optional[dict]) -> tuple[list[dict], dict, bool]:
    """把配置表单里手动输入的关键字同步回资源。

    只处理「本次表单值相对上次展示值有变化」的字段：snapshot 记录上次
    表单展示的内容，避免用户在数据页改过关键字后，旧配置快照在插件
    重载时把改动覆盖回去。

    返回 (resources, new_snapshot, changed)。
    """
    snap = dict(snapshot or {})
    new_snap = dict(snap)
    changed = False
    for res in resources:
        for field in ("include", "exclude"):
            name = kw_form_field(res.get("key") or "", field)
            if name not in config:
                continue
            current_text = str(config.get(name) or "")
            shown_before = snap.get(name)
            new_snap[name] = current_text
            if shown_before is None or str(shown_before) == current_text:
                continue
            words = _str_list(current_text)
            if words != list(res.get(field) or []):
                res[field] = words
                changed = True
    return resources, new_snap, changed



def resource_key(sub_id=None, tmdb_id=None, title: str = "") -> str:
    if sub_id:
        return f"sub{sub_id}"
    if tmdb_id:
        return f"tmdb{tmdb_id}"
    return "custom_" + re.sub(r"\W+", "_", title or "unknown")


def _str_list(value) -> list[str]:
    if isinstance(value, str):
        parts = re.split(r"[,，、\s]+", value)
    elif isinstance(value, (list, tuple)):
        parts = [str(v) for v in value]
    else:
        parts = []
    seen, out = set(), []
    for p in parts:
        p = p.strip()
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def normalize_resource(raw: dict) -> dict:
    """统一资源结构；缺省 include/exclude 用默认关键字。"""
    sub_id = raw.get("sub_id") or None
    tmdb_id = raw.get("tmdb_id") or None
    try:
        sub_id = int(sub_id) if sub_id else None
    except (TypeError, ValueError):
        sub_id = None
    try:
        tmdb_id = int(tmdb_id) if tmdb_id else None
    except (TypeError, ValueError):
        tmdb_id = None
    try:
        season = int(raw.get("season") if raw.get("season") is not None else 1)
    except (TypeError, ValueError):
        season = 1
    include = _str_list(raw.get("include"))
    exclude = _str_list(raw.get("exclude"))
    sub_rules = raw.get("sub_rules")
    if isinstance(sub_rules, dict):
        sub_rules = extract_subscription_rules(sub_rules)
    else:
        sub_rules = {}
    enabled_raw = raw.get("enabled", True)
    enabled = enabled_raw not in (False, 0, "false", "False", "0", "no", "")
    return {
        "key": raw.get("key") or resource_key(sub_id, tmdb_id,
                                              raw.get("title") or ""),
        "source": "sub" if sub_id else "custom",
        "sub_id": sub_id,
        "tmdb_id": tmdb_id,
        "title": str(raw.get("title") or ""),
        "year": clean_year(raw.get("year")),
        "season": max(0, season),
        "keyword": str(raw.get("keyword") or ""),
        # M2：include 显式清空（空=全收）须保留，仅缺省时用默认
        "include": include if "include" in raw else list(DEFAULT_INCLUDE),
        "exclude": exclude if "exclude" in raw else list(DEFAULT_EXCLUDE),
        "resolution": normalize_resolution(raw.get("resolution")),
        "sub_rules": sub_rules,
        "enabled": enabled,
        "sites": raw.get("sites") or None,
        "downloader": str(raw.get("downloader") or ""),
        "download_dir": str(raw.get("download_dir") or ""),
        "library_dir": str(raw.get("library_dir") or ""),
    }


def migrate_legacy(managed_subs, rules_text, subs_by_id: dict) -> list[dict]:
    """旧配置（managed_subs + rules JSON）→ 结构化资源列表。

    managed_subs 为空时旧语义是「全部订阅」，迁移时展开为全部，
    之后以显式勾选为准。
    """
    import json as _json
    try:
        rules = _json.loads(rules_text or "{}")
    except (ValueError, TypeError):
        rules = {}
    ids = []
    for x in managed_subs or []:  # M3：非数字防御，不拖垮 init
        try:
            ids.append(int(x))
        except (TypeError, ValueError):
            continue
    ids = ids or list(subs_by_id)
    resources = []
    for sub_id in ids:
        sub = subs_by_id.get(sub_id) or {}
        r = rules.get(str(sub_id)) or {}
        resources.append(normalize_resource({
            "sub_id": sub_id,
            "tmdb_id": sub.get("tmdb_id"),
            "title": sub.get("title") or f"订阅{sub_id}",
            "year": sub.get("year") or "",
            "season": sub.get("season") or 1,
            "keyword": r.get("keyword") or sub.get("keyword") or "",
            "include": r.get("include") if "include" in r else DEFAULT_INCLUDE,
            "exclude": r.get("exclude") if "exclude" in r else DEFAULT_EXCLUDE,
            "sites": sub.get("sites"),
            "sub_rules": sub.get("sub_rules") or extract_subscription_rules(sub),
            "downloader": sub.get("downloader") or "",
        }))
    return resources


def apply_form_values(resources: list[dict], config: dict) -> list[dict]:
    """把配置表单的 res_<key>_* 字段回写到资源列表（删除开关生效）。"""
    out = []
    for res in resources:
        key = res["key"]
        prefix = f"res_{key}_"
        if not any(k.startswith(prefix) for k in config):
            out.append(res)
            continue
        if config.get(prefix + "delete") or config.get(prefix + "remove"):
            continue
        updated = dict(res)
        for field in ("enabled", "season", "keyword", "resolution",
                      "download_dir", "library_dir"):
            if prefix + field in config:
                updated[field] = config[prefix + field]
        for field in ("include", "exclude"):
            if prefix + field in config:
                updated[field] = _str_list(config[prefix + field])
        out.append(normalize_resource(updated))
    return out


# ---------- 文件统计 / 订阅活动（v1.3.0 可视化） ----------
STATUS_LABELS = {
    "organized": "已入库",
    "downloading": "下载中",
    "pending": "待确认",
    "pending_downloaded": "待确认（已下载）",
    "matched": "已匹配",
    "matched_manual": "已映射待入库",
    "download_failed": "下载失败",
    "torrent_missing": "种子已删除",
    "exists": "已存在跳过",
    "no_target": "包内无目标文件",
}

EVENT_LABELS = {
    "search": "搜索匹配",
    "download_added": "提交下载",
    "download_completed": "下载完成",
    "linked": "硬链接入库",
    "pending": "待确认",
    "exists": "已存在跳过",
    "error": "错误",
    "run": "运行一轮",
}

EVENT_CAP = 500


def status_label(record: dict) -> str:
    """记录状态中文标签；下载中带进度百分比。"""
    status = record.get("status") or ""
    label = STATUS_LABELS.get(status, status or "未知")
    if status == "downloading" and record.get("progress") is not None:
        try:
            label = f"下载中 {float(record['progress']) * 100:.0f}%"
        except (TypeError, ValueError):
            pass
    return label


def filter_s0_episodes(episodes: Iterable[TmdbEpisode],
                       include: Iterable[str], exclude: Iterable[str],
                       season: Optional[int]) -> list[TmdbEpisode]:
    """TMDB S0 中符合资源关键字规则（且属默认季）的集列表。

    集名形如「第4季 第7期加更」；无季标记的集名不按季过滤。
    文件统计页的集列表与应入库总数共用此口径，避免两处不一致。
    """
    out = []
    for ep in episodes:
        name = ep.name or ""
        if season:
            m = _SEASON_RE.search(name)
            if m and _num(m.group(1)) != season:
                continue
        if match_include_exclude(name, include, exclude):
            out.append(ep)
    return sorted(out, key=lambda e: e.episode_number)


def s0_target_total(episodes: Iterable[TmdbEpisode], include: Iterable[str],
                    exclude: Iterable[str], season: Optional[int]) -> int:
    """应入库总数 = 符合关键字规则的 S0 集数（与集列表同口径）。"""
    return len(filter_s0_episodes(episodes, include, exclude, season))


# 集状态优先级：同集多条记录时取最靠前的状态展示
_EP_STATUS_RANK = {"organized": 0, "downloading": 1, "matched_manual": 2,
                   "pending_downloaded": 3, "pending": 4, "matched": 5,
                   "download_failed": 6, "torrent_missing": 7,
                   "exists": 8}


def s0_episode_rows(episodes: Iterable[TmdbEpisode],
                    include: Iterable[str], exclude: Iterable[str],
                    season: Optional[int],
                    records: Iterable[dict]) -> list[dict]:
    """文件统计集列表：规则过滤后的每集一行，挂上对应记录。

    无记录的集 status="missing"（未获取）；同集多记录全部保留在
    records 里，status 取优先级最高的一条。
    """
    by_ep: dict[int, list[dict]] = {}
    for r in records or []:
        if r.get("s0_episode"):
            by_ep.setdefault(int(r["s0_episode"]), []).append(r)
    rows = []
    for ep in filter_s0_episodes(episodes, include, exclude, season):
        mine = by_ep.get(ep.episode_number, [])
        status = "missing"
        if mine:
            status = min(mine, key=lambda r: _EP_STATUS_RANK.get(
                r.get("status") or "", 9)).get("status") or "missing"
        rows.append({"episode_number": ep.episode_number,
                     "name": ep.name, "air_date": ep.air_date,
                     "status": status, "records": mine})
    return rows


def resource_stats(resource: dict, records: Iterable[dict],
                   s0_total: Optional[int] = None) -> dict:
    """单资源文件统计：发现/已下载/已入库/下载中/待确认/失败 + 进度分母。"""
    mine = [r for r in records if r.get("sub_id") == resource.get("key")]
    # v1.9.2：整包记录（collection=True）只是容器，已入库按拆出的子记录计，
    # 避免「1 个包 = 父记录 + N 个子记录」把已入库数算多。
    organized = sum(1 for r in mine if r.get("status") == "organized"
                    and not r.get("collection"))
    downloading = sum(1 for r in mine if r.get("status") == "downloading")
    # collection 父记录只作容器：不把父 pending_downloaded 与已入库子记录重复计入
    pending = sum(1 for r in mine if not r.get("collection")
                  and str(r.get("status") or "").startswith("pending"))
    failed = sum(1 for r in mine if r.get("status") in
                 ("download_failed", "torrent_missing"))
    # 已下载 = 已入库 + 已下完待确认/待入库（progress>=1 或 pending_downloaded）
    downloaded = organized + sum(
        1 for r in mine if not r.get("collection")
        and (r.get("status") == "pending_downloaded"
             or (r.get("status") == "matched_manual" and r.get("hash"))))
    discovered_eps = {r["s0_episode"] for r in mine if r.get("s0_episode")}
    # M10：s0_total=0 是已知为零，与未知（None）区分；进度钳制 100
    total = s0_total if s0_total is not None else max(len(discovered_eps),
                                                      organized)
    return {
        "key": resource.get("key"), "title": resource.get("title"),
        "discovered": len(mine), "downloaded": downloaded,
        "organized": organized, "downloading": downloading,
        "pending": pending, "failed": failed, "total": total,
        "s0_total_known": s0_total is not None,
        "download_pct": min(100, round(downloaded * 100 / total)) if total else 0,
        "organized_pct": min(100, round(organized * 100 / total)) if total else 0,
    }


def make_event(event_type: str, resource: Optional[dict] = None,
               title: str = "", detail: str = "",
               stats: Optional[dict] = None, ts: Optional[int] = None) -> dict:
    import time as _time
    return {
        "ts": int(ts if ts is not None else _time.time()),
        "type": event_type,
        "type_label": EVENT_LABELS.get(event_type, event_type),
        "resource_key": (resource or {}).get("key") or "",
        "resource_title": (resource or {}).get("title") or "",
        "title": title, "detail": detail, "stats": stats or {},
    }


def append_events(events: list, new_events: Iterable[dict],
                  cap: int = EVENT_CAP) -> list:
    """追加事件并截断到最近 cap 条（按时间升序存储）。"""
    merged = list(events or []) + list(new_events or [])
    merged.sort(key=lambda e: e.get("ts", 0))
    return merged[-cap:]


def group_events_by_date(events: Iterable[dict]) -> list[dict]:
    """活动时间线：按本地日期分组（新→旧），组内新→旧。"""
    import datetime as _dt
    groups: dict[str, list] = {}
    for ev in sorted(events or [], key=lambda e: e.get("ts", 0), reverse=True):
        day = _dt.datetime.fromtimestamp(ev.get("ts", 0)).strftime("%Y-%m-%d")
        groups.setdefault(day, []).append(ev)
    today = _dt.date.today().isoformat()
    yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    out = []
    for day in sorted(groups, reverse=True):
        label = day + (" · 今天" if day == today else
                       " · 昨天" if day == yesterday else "")
        out.append({"date": day, "label": label, "events": groups[day]})
    return out


def why_none(stats: dict) -> str:
    """搜索一轮无下载时的原因说明（对齐 MP 订阅活动的「为什么没有下载」）。"""
    if stats.get("downloaded_new"):
        return ""
    if not stats.get("candidates"):
        return "本轮搜索没有返回任何候选资源，站点可能暂无该关键字资源；下轮继续。"
    if not stats.get("related"):
        return (f"候选 {stats['candidates']} 项，但没有与本资源相关的"
                "（标题/副标题不含剧名或搜索词）。")
    if not stats.get("matched"):
        if stats.get("rules_skipped"):
            return (f"相关 {stats['related']} 项，但不符合订阅筛选规则"
                    f"（清晰度/质量/包含排除等，跳过 {stats['rules_skipped']} 项）。")
        return (f"相关 {stats['related']} 项，但不符合关键字规则"
                "（包含/排除关键字过滤后为 0）。")
    if stats.get("exists") and not stats.get("pending_new"):
        return f"符合条件 {stats['matched']} 项均已入库或已记录，无需重复下载。"
    if stats.get("failed"):
        return f"符合条件 {stats['matched']} 项，提交下载失败 {stats['failed']} 项，见错误事件。"
    return "本轮没有新的可下载资源；已记录的资源不会重复提交。"


# ---------- 审计修复辅助（v1.4.0） ----------
RETRYABLE_STATUSES = {"download_failed", "torrent_missing", "exists"}
MAX_RETRIES = 5


def retry_backoff_seconds(retry_count: int) -> int:
    """失败重试退避：1h 起翻倍，上限 24h（H1）。"""
    return min(3600 * (2 ** max(0, retry_count - 1)), 86400)


def should_retry(record: dict, now: Optional[int] = None) -> bool:
    """失败类状态可重试（H1）：计数未超上限且退避已过。

    exists 仅当未入库同集时才有意义，由调用方结合入库状态判断；
    pending/matched_manual 无 hash 的记录也允许重新搜索下载（H8）。
    """
    status = record.get("status") or ""
    if status in ("pending", "matched_manual") and not record.get("hash"):
        return True
    if status not in RETRYABLE_STATUSES:
        return False
    count = int(record.get("retry_count") or 0)
    if count >= MAX_RETRIES:
        return False
    last = int(record.get("last_attempt") or 0)
    return (now or int(time.time())) - last >= retry_backoff_seconds(count)


def dedupe_key(site_name: str, title: str, size, enclosure: str = "",
               info_hash: str = "") -> str:
    """去重键（H1）：优先 infohash，其次 enclosure 的不可逆摘要
    （enclosure 可能含 passkey，只存 sha256 摘要不落原文），
    最后才退回 site|title|size。"""
    if info_hash:
        return f"hash:{info_hash.lower()}"
    if enclosure:
        digest = hashlib.sha256(enclosure.encode()).hexdigest()[:32]
        return f"{site_name or ''}|enc:{digest}"
    return f"{site_name or ''}|{title or ''}|{size or ''}"


_RESOLUTION_SCORE = [(r"2160p|4k|x2160", 4), (r"1080p|x1080", 3),
                     (r"720p", 2), (r"480p", 1)]


def candidate_score(seeders, size, title: str) -> tuple:
    """同集多候选择优（M9）：做种数 > 分辨率 > 体积。"""
    text = (title or "").lower()
    resolution = 0
    for pattern, score in _RESOLUTION_SCORE:
        if re.search(pattern, text):
            resolution = score
            break
    try:
        seeders = int(seeders or 0)
    except (TypeError, ValueError):
        seeders = 0
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        size = 0
    return (seeders, resolution, size)


_NUMERIC_HOST_RE = re.compile(
    r"^(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+)){0,3}$", re.I)


def _ip_is_unsafe(ip) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _ip_is_unsafe(mapped):
        return True
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified
                or not ip.is_global)


def _host_ip_literal(host: str):
    """解析规范/非规范数字 IP；域名返回 None；非法数字形式返回 False。"""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if _NUMERIC_HOST_RE.fullmatch(host or ""):
        try:
            normalized = socket.inet_ntoa(socket.inet_aton(host))
        except OSError:
            return False
        ip = ipaddress.ip_address(normalized)
        # 拒绝 0x/八进制/短写/单整数等非规范数字绕过
        return ip if str(ip) == host else False
    return None


def check_torrent_url(url: str, site_domain: str = "") -> bool:
    """种子文件拉取 URL 校验（H6 SSRF/cookie 外泄面）。

    仅 http/https；剥离尾点并小写；拒绝 localhost/内网/回环/链路本地/
    reserved/unspecified 及非规范数字 IPv4（127.1/2130706433/0x7f.../
    0177...）；域名解析结果也逐个检查拒绝内网地址；已知站点域名时
    host 须同后缀。
    """
    try:
        parsed = urllib.parse.urlparse(url or "")
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") \
            or host.endswith(".local"):
        return False
    ip = _host_ip_literal(host)
    if ip is False:
        return False
    if ip is not None:
        if _ip_is_unsafe(ip):
            return False
    else:
        # 域名解析结果全部须为公网地址；解析失败不阻断正常域名
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            infos = []
        for info in infos:
            try:
                addr = str(info[4][0]).split("%")[0]
                rip = ipaddress.ip_address(addr)
            except (ValueError, IndexError, TypeError):
                continue
            if _ip_is_unsafe(rip):
                return False
    domain = (site_domain or "").strip().lower()
    if domain:
        domain = urllib.parse.urlparse(
            domain if "://" in domain else f"//{domain}").hostname or domain
        domain = domain.rstrip(".")
        if host != domain and not host.endswith("." + domain):
            return False
    return True


_RECIPE_ENCLOSURE_RE = re.compile(r"^\[([A-Za-z0-9+/=\s]*)\](https?://\S+)$")


def parse_torrent_recipe(enclosure: str) -> Optional[dict]:
    """解析 MP 下载配方「[base64 JSON]URL」（如馒头 genDlToken 换票）。

    返回 {"url": 换票地址, "params": 配方参数}；不是配方返回 None。
    配方内含站点 API Key，只在当次请求内存中使用，绝不回显/落盘/写日志。
    """
    text = (enclosure or "").strip()
    match = _RECIPE_ENCLOSURE_RE.match(text)
    if not match:
        return None
    encoded, url = match.group(1).strip(), match.group(2)
    if not encoded:
        return {"url": url, "params": {}}
    try:
        raw = base64.b64decode(encoded.encode("utf-8"))
        params = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError) as err:
        raise ValueError("种子下载配方无法解析") from err
    if not isinstance(params, dict):
        raise ValueError("种子下载配方格式无效")
    return {"url": url, "params": params}


def recipe_result(payload, result_path: str = "") -> Optional[str]:
    """按配方 result 字段取换票结果（支持点号路径，如 data.url）。"""
    data = payload
    if result_path:
        for part in str(result_path).split("."):
            if not isinstance(data, dict):
                return None
            data = data.get(part)
    return data if isinstance(data, str) and data else None


def sync_managed_form(resources: list[dict], subs_by_id: dict,
                      config: dict) -> list[dict] | None:
    """v1.5.0 左右分栏表单回写：以每订阅的 res_sub<id>_managed 开关为准。

    返回 None 表示 config 里没有新表单字段（旧表单/普通 init），
    调用方走旧 managed_subs 同步路径。勾选新订阅时用其面板字段
    （关键字/季等）建资源；取消勾选移除；手动资源走 delete 开关。
    """
    managed_keys = {k for k in config
                    if k.startswith("res_sub") and k.endswith("_managed")}
    if not managed_keys:
        return None
    by_key = {r["key"]: r for r in resources}
    out: list[dict] = []
    for sub_id, info in (subs_by_id or {}).items():
        key = resource_key(sub_id=sub_id)
        if not config.get(f"res_{key}_managed"):
            continue
        base = by_key.get(key) or migrate_legacy(
            [sub_id], None, {sub_id: info})[0]
        out.extend(apply_form_values([base], config))
    # 已不在订阅列表但仍纳入的订阅资源：保留（订阅被删不丢配置）
    for res in resources:
        if res["source"] == "sub" and res["sub_id"] not in (subs_by_id or {}) \
                and config.get(f"res_{res['key']}_managed"):
            out.extend(apply_form_values([res], config))
    custom = [r for r in resources if r["source"] != "sub"]
    out.extend(apply_form_values(custom, config))
    return out


def apply_manage_form(resources: list[dict], config: dict) -> list[dict]:
    """v1.5.2 资源管理表单回写：左列表即管理中资源。

    每项旁「移除管理」开关（res_<key>_remove）打开即移出；
    其余面板字段（启用/季/关键字/目录）照常回写。添加走
    add_sub_id / add_tmdb_query，由插件层处理，不在此处。
    """
    return apply_form_values(resources, config)


def check_path(path: str) -> dict:
    """路径可达/可写检测（v1.5.3 下载目录检测按钮）。

    不创建目录：不存在时看最近的已存在父目录是否可写，
    提示运行时将自动创建。返回 {ok, exists, writable, message}。
    """
    text = str(path or "").strip()
    if not text:
        return {"ok": False, "exists": False, "writable": False,
                "message": "路径为空，请先填写目录"}
    p = Path(text)
    if p.exists():
        if not p.is_dir():
            return {"ok": False, "exists": True, "writable": False,
                    "message": f"{text} 已存在但不是目录"}
        writable = os.access(p, os.W_OK | os.X_OK)
        return {"ok": writable, "exists": True, "writable": writable,
                "message": (f"{text} 可达且可写" if writable
                            else f"{text} 可达但不可写（权限不足）")}
    parent = p
    while not parent.exists() and parent.parent != parent:
        parent = parent.parent
    if parent.exists() and parent.is_dir() \
            and os.access(parent, os.W_OK | os.X_OK):
        return {"ok": True, "exists": False, "writable": True,
                "message": f"{text} 尚不存在，父目录 {parent} 可写，"
                           "运行时将自动创建"}
    return {"ok": False, "exists": False, "writable": False,
            "message": f"{text} 不可达：父目录 {parent} 不存在或不可写"}


def parse_interval_minutes(expr: str):
    """解析固定分钟间隔写法（interval:99 / every 99m），不是该写法返回 None。

    5 段 Cron 无法表达 99 分钟这类非整点周期；插件定时字段保留 Cron，
    额外允许 interval:<分钟> 走 APScheduler IntervalTrigger。
    """
    import re as _re
    text = str(expr or "").strip()
    m = _re.match(r"^(?:interval|every)\s*[: ]?\s*(\d+)\s*(?:m|min|mins|minutes)?$",
                  text, _re.I)
    if not m:
        return None
    try:
        value = int(m.group(1))
    except ValueError:
        return None
    return value if value > 0 else None
