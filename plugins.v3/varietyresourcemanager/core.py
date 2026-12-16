"""综艺资源管理器纯逻辑：副标题解析、TMDB Season 0 匹配、命名、硬链接。

不依赖 MoviePilot 宿主，可独立单测。宿主相关调用都在 __init__.py。
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

# 衍生内容类型：长词优先（还有加更 必须先于 加更 匹配）
EXTRA_TYPES: list[tuple[str, list[str]]] = [
    ("还有加更", ["还有加更"]),
    ("加更", ["加更", "Plus", "PLUS"]),
    ("花絮特辑", ["花絮特辑"]),
    ("花絮", ["花絮"]),
    ("预告", ["预告", "Preview"]),
    ("先导片", ["先导片", "Prologue"]),
    ("纯享", ["纯享", "Pure"]),
    ("抢鲜", ["抢鲜"]),
    ("特辑", ["特辑", "Special"]),
]

_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
           "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}


def _num(text: str) -> Optional[int]:
    text = text.strip()
    if text.isdigit():
        return int(text)
    return _CN_NUM.get(text)


@dataclass
class ExtraInfo:
    """从种子标题+副标题解析出的衍生内容信息。"""
    season: Optional[int] = None        # 第X季
    period: Optional[int] = None        # 第NN期
    extra_type: Optional[str] = None    # 加更/还有加更/花絮/...
    types_found: list[str] = field(default_factory=list)


_SEASON_RE = re.compile(r"第\s*([0-9一二三四五六七八九十]+)\s*季")
_PERIOD_RE = re.compile(r"第\s*0*([0-9]+)\s*期")
_SXX_RE = re.compile(r"[Ss](\d{1,2})[Ee]\d{1,3}")


def parse_extra(title: str, description: str = "") -> ExtraInfo:
    """副标题优先（衍生词与期号通常在副标题），标题兜底。"""
    info = ExtraInfo()
    for text in (description or "", title or ""):
        if info.season is None:
            m = _SEASON_RE.search(text)
            if m:
                info.season = _num(m.group(1))
        if info.period is None:
            m = _PERIOD_RE.search(text)
            if m:
                info.period = int(m.group(1))
    if info.season is None:
        m = _SXX_RE.search(title or "")
        if m:
            info.season = int(m.group(1))
    haystack = f"{description or ''} {title or ''}"
    for canonical, words in EXTRA_TYPES:
        if any(w in haystack for w in words):
            info.types_found.append(canonical)
    # 还有加更 与 加更 同时出现时，types_found 保留两者；主类型取最长匹配
    info.extra_type = info.types_found[0] if info.types_found else None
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


def _episode_matches(ep: TmdbEpisode, info: ExtraInfo) -> bool:
    """TMDB S0 集名形如「第4季 第7期加更」：季+期+类型三者对齐。"""
    name = ep.name or ""
    if info.period is not None:
        m = _PERIOD_RE.search(name)
        if not m or int(m.group(1)) != info.period:
            return False
    if info.season is not None:
        m = _SEASON_RE.search(name)
        if m and _num(m.group(1)) != info.season:
            return False
    if info.extra_type:
        # 还有加更 不能匹配到普通加更集，反之亦然
        if info.extra_type == "还有加更":
            return "还有加更" in name
        if info.extra_type == "加更":
            return "加更" in name and "还有加更" not in name
        return info.extra_type in name
    return True


def match_tmdb_special(episodes: Iterable[TmdbEpisode],
                       info: ExtraInfo) -> Optional[TmdbEpisode]:
    """在 TMDB Season 0 列表中找唯一匹配；多义返回 None（进待确认）。"""
    hits = [ep for ep in episodes if _episode_matches(ep, info)]
    return hits[0] if len(hits) == 1 else None


_ILLEGAL = re.compile(r'[\\/:*?"<>|]')


def safe_name(name: str) -> str:
    return _ILLEGAL.sub(" ", name).strip()


def build_target_path(library_root: str, show: str, year: str,
                      season: int, episode: int, ep_title: str, ext: str,
                      season_dir_fmt: str = "Season {season}") -> Path:
    """<库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - <TMDB标题>.mkv"""
    show_dir = f"{safe_name(show)} ({year})" if year else safe_name(show)
    season_dir = season_dir_fmt.format(season=season)
    fname = (f"{safe_name(show)} - S{season:02d}E{episode:02d} - "
             f"{safe_name(ep_title)}{ext}")
    return Path(library_root) / show_dir / season_dir / fname


def hardlink(src: Path, dst: Path) -> str:
    """硬链接；跨文件系统/子卷（EXDEV）回退复制。返回 link/copy/exists。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return "exists"
    try:
        os.link(src, dst)
        return "link"
    except OSError:
        shutil.copy2(src, dst)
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
