"""v1.11.0 纯逻辑：TMDB 集号校对/安全改名/跨季硬链接/跨季去重。

不依赖 MoviePilot 宿主，可独立单测。所有函数只做计算或只读文件系统，
真正改名/硬链接由 apply_rename_plan / rollback_actions / hardlink 完成，
且一律「只创建/改名，不覆盖、不移动、不删除」。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Iterable, Optional

try:  # 作为包内模块导入（宿主）
    from .core import (EXTRA_TYPES, VIDEO_EXTS, TmdbEpisode, _PERIOD_RE,
                       _SEASON_RE, _SXX_RE, _num, find_video_files,
                       parse_extra, safe_name, safe_season_dir)
except ImportError:  # 单测：插件目录直接进 sys.path
    from core import (EXTRA_TYPES, VIDEO_EXTS, TmdbEpisode, _PERIOD_RE,  # type: ignore
                      _SEASON_RE, _SXX_RE, _num, find_video_files,
                      parse_extra, safe_name, safe_season_dir)

KIND_MAIN = "正片"
DEFAULT_FILENAME_FMT = "{show} - S{season:02d}E{episode:02d} - {title}"

# 同一 base 的捆绑改名范围：视频 + 刮削附属文件（.strm 也一起改）
BUNDLE_EXTS = set(VIDEO_EXTS) | {
    ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".strm",
    ".srt", ".ass", ".ssa", ".sup", ".vtt", ".idx", ".sub",
}

_JI_RE = re.compile(r"第\s*0*([0-9]+|[一二三四五六七八九十]+)\s*集\s*(上|下)?")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
           "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12}


# ---------- 1. 类型分类 ----------
def classify_kind(title: str) -> str:
    """按 TMDB 集名/文件名标题分类：正片/加更/还有加更/特别加更/花絮特辑/
    花絮/先导片/纯享/预告/特辑 等；无衍生词视为正片。

    长词优先由 core.parse_extra 的 EXTRA_TYPES 顺序保证（还有加更 先于 加更，
    花絮特辑 先于 花絮）。
    """
    info = parse_extra(str(title or ""))
    return info.extra_type or KIND_MAIN


# ---------- 2. 本地文件名解析 ----------
def parse_local_filename(path_or_name) -> dict:
    """解析媒体库文件名：季/集号/期号/上下/类型/集标题。

    支持 `现在就出发 - S04E06 - 第2期上：xxx.mkv` 与旧式
    `现在就出发 - S04E01 - 第 1 集.mkv`；中文数字期号（第十期）亦可。
    期号缺失时正片默认用集号当默认期号（与 core.parse_extra v1.9.2 一致）。
    """
    p = Path(str(path_or_name))
    name = p.name
    stem = p.stem
    suffix = p.suffix.lower()
    m = _SXX_RE.search(stem)
    season = int(m.group(1)) if m else None
    episode = int(m.group(2)) if m else None
    rest = stem[m.end():] if m else stem
    ep_title = rest.strip(" -–—._")
    period = None
    part = None
    pm = _PERIOD_RE.search(ep_title)
    if pm:
        period = _num(pm.group(1))
        part = pm.group(2)
    else:
        jm = _JI_RE.search(ep_title)
        if jm:
            period = _num(jm.group(1))
            part = jm.group(2)
    if period is None and episode is not None and season is not None \
            and season > 0:
        period = episode
    if ep_title:
        kind = classify_kind(ep_title)
    else:
        kind = KIND_MAIN if (season is not None and season > 0) else None
    return {"name": name, "stem": stem, "suffix": suffix,
            "season": season, "episode": episode,
            "period": period, "part": part, "kind": kind,
            "title": ep_title}


def _show_prefix(stem: str) -> str:
    """文件名里 SxxEyy 之前的剧名部分。"""
    m = _SXX_RE.search(stem)
    if not m:
        return ""
    return stem[:m.start()].rstrip(" -–—._")


def _episode_name(ep) -> tuple[Optional[int], str, int]:
    """兼容 TmdbEpisode / dict，返回 (集号, 集名, TMDB 季号)。"""
    if isinstance(ep, dict):
        num = ep.get("episode_number")
        name = str(ep.get("name") or "")
        season = ep.get("season_number")
    else:
        num = getattr(ep, "episode_number", None)
        name = str(getattr(ep, "name", "") or "")
        season = getattr(ep, "season_number", None)
    try:
        num = int(num)
    except (TypeError, ValueError):
        return None, name, 0
    try:
        season = int(season) if season is not None else 0
    except (TypeError, ValueError):
        season = 0
    return num, name, season


# ---------- 3. TMDB 集号映射 ----------
def build_tmdb_episode_map(episodes: Iterable,
                          season: Optional[int] = None) -> list[dict]:
    """TMDB 的某季集列表 → 以 (期号, 上下, 类型) 为键的映射条目。

    返回 list[dict]，每项:
      episode_number / name / period / part / kind /
      tmdb_season（条目所在季）/ season（内容季：集名有「第N季」用它，
      正片季用 TMDB 季号）。
    无法解析期号的集（如纯特辑无期号）跳过，绝不顺序猜号。
    """
    out: list[dict] = []
    for ep in episodes or []:
        num, name, tmdb_season = _episode_name(ep)
        if num is None:
            continue
        info = parse_extra(name)
        if info.period is None:
            continue
        season_m = _SEASON_RE.search(name)
        if season_m and _num(season_m.group(1)) is not None:
            content_season = _num(season_m.group(1))
        elif tmdb_season:
            content_season = tmdb_season
        else:
            content_season = season
        out.append({
            "episode_number": num, "name": name,
            "period": int(info.period), "part": info.part,
            "kind": info.extra_type or KIND_MAIN,
            "tmdb_season": tmdb_season, "season": content_season,
        })
    return out


def lookup_episode(ep_map: Iterable[dict], period: Optional[int],
                   part: Optional[str], kind: Optional[str],
                   season: Optional[int] = None) -> Optional[dict]:
    """按期号+上下+类型查目标集号；多义/无命中返回 None（不猜）。"""
    if period is None:
        return None
    hits = [e for e in ep_map or []
            if e.get("period") == period
            and (e.get("part") or None) == (part or None)
            and e.get("kind") == (kind or KIND_MAIN)
            and (season is None or e.get("tmdb_season") == season)]
    return hits[0] if len(hits) == 1 else None


def _format_base(fmt: str, show: str, season: int, episode: int,
                 title: str) -> str:
    """按命名模板渲染 base（不含扩展名）；模板非法回退默认。"""
    values = {"show": safe_name(show) if show else "",
              "year": "", "season": int(season), "episode": int(episode),
              "title": safe_name(title)}
    template = fmt or DEFAULT_FILENAME_FMT
    try:
        base = template.format(**values)
    except Exception:  # noqa: BLE001 - 模板写错不崩
        template = DEFAULT_FILENAME_FMT
        base = template.format(**values)
    base = base.replace("/", " ").replace("\\", " ").strip(" .-_")
    return re.sub(r"\s+", " ", base)


# ---------- 4. 捆绑改名（同一 base 的 mkv + nfo + jpg + strm） ----------
def bundle_members(src) -> list[str]:
    """同 base 的媒体文件与附属文件（.mkv/.nfo/.jpg/.strm…），只读不改。

    文件不存在时只返回 src 自身（便于纯逻辑测试/预演）。
    """
    p = Path(str(src))
    if not p.parent.exists():
        return [str(p)]
    stem = p.stem
    members = []
    for x in p.parent.iterdir():
        if x.is_file() and x.stem == stem and x.suffix.lower() in BUNDLE_EXTS:
            members.append(str(x))
    if str(p) not in members and p.exists():
        members.append(str(p))
    return sorted(members)


def plan_rename_actions(src, new_base: str) -> list[dict]:
    """把 src 同 base 的捆绑文件一起改名到 new_base（不动目录/不覆盖）。"""
    parent = Path(str(src)).parent
    return [{"src": m, "dst": str(parent / (new_base + Path(m).suffix))}
            for m in bundle_members(src)]


# ---------- 5. 集号校对计划 ----------
def reconcile_plan(files: Iterable, tmdb_map: Iterable[dict],
                   filename_fmt: str = DEFAULT_FILENAME_FMT,
                   season: Optional[int] = None) -> list[dict]:
    """逐个文件比对 TMDB 集号映射，生成 diff 列表。

    每项: {src, current_episode, suggested_episode, suggested_base, title,
           reason, status, actions}
    status:
      ok       —— 集号已对齐（reason 记录标题差异与否；不会产生 actions）
      rename   —— 需改名（actions 为捆绑文件 src→dst 列表）
      conflict —— 目标已存在 / 多文件映射同一目标，不覆盖、不执行
      unknown  —— 文件名不可解析或 TMDB 无对应集
    已对齐时所有项 status=ok、actions 为空（diff 过滤后为空，幂等）。
    """
    entries: list[dict] = []
    for f in files or []:
        src = str(f)
        lf = parse_local_filename(src)
        entry = {"src": src, "current_episode": lf["episode"],
                 "suggested_episode": None, "suggested_base": None,
                 "title": "", "reason": "", "status": "unknown",
                 "actions": []}
        entries.append(entry)
        if lf["episode"] is None or lf["season"] is None:
            entry["reason"] = "文件名缺 SxxEyy，无法定位"
            continue
        if lf["period"] is None or not lf["kind"]:
            entry["reason"] = "文件名无法解析期号/类型"
            continue
        target = lookup_episode(
            tmdb_map, lf["period"], lf["part"], lf["kind"],
            season=lf["season"] if season is None else season)
        if target is None:
            entry["reason"] = (f"TMDB 无对应: 第{lf['period']}期"
                               f"{lf['part'] or ''}{lf['kind']}")
            continue
        entry["title"] = target["name"]
        entry["suggested_episode"] = target["episode_number"]
        show = _show_prefix(lf["stem"])
        base = _format_base(filename_fmt, show, lf["season"],
                            target["episode_number"], target["name"])
        entry["suggested_base"] = base
        if target["episode_number"] == lf["episode"]:
            entry["status"] = "ok"
            entry["reason"] = ("已对齐" if lf["title"] == target["name"]
                               else "集号已对齐，标题不同（不改名）")
            continue
        entry["status"] = "rename"
        entry["reason"] = (f"S{lf['season']:02d}E{lf['episode']:02d} → "
                           f"S{lf['season']:02d}E{target['episode_number']:02d}"
                           f"（{lf['title']}）")
        entry["actions"] = plan_rename_actions(src, base)
    _mark_conflicts(entries)
    return entries


def _mark_conflicts(entries: list[dict]) -> None:
    """目标已存在（且不在本次被改名的源集合里）或多文件撞同一目标 → conflict。"""
    src_set = {a["src"] for e in entries if e["status"] == "rename"
               for a in e["actions"]}
    owners: dict[str, list[dict]] = {}
    for e in entries:
        if e["status"] != "rename":
            continue
        for a in e["actions"]:
            owners.setdefault(a["dst"], []).append(e)
    for e in entries:
        if e["status"] != "rename":
            continue
        for a in e["actions"]:
            dst = a["dst"]
            if len(owners.get(dst, [])) > 1:
                e["status"] = "conflict"
                e["reason"] = f"多个文件映射到同一目标：{Path(dst).name}"
                break
            if Path(dst).exists() and dst not in src_set:
                e["status"] = "conflict"
                e["reason"] = f"目标已存在：{Path(dst).name}"
                break
        if e["status"] == "conflict":
            e["actions"] = []


def reconcile_diff(plan: Iterable[dict]) -> list[dict]:
    """只保留需要处理的项（非 ok）。全对齐时为空列表。"""
    return [e for e in plan or [] if e.get("status") != "ok"]


def reconcile_summary(plan: Iterable[dict]) -> dict:
    summary = {"total": 0, "ok": 0, "rename": 0, "conflict": 0, "unknown": 0}
    for e in plan or []:
        summary["total"] += 1
        status = e.get("status") or "unknown"
        if status in summary:
            summary[status] += 1
    return summary


# ---------- 6. 执行改名（两阶段，不覆盖）+ 回滚清单 ----------
def apply_rename_plan(plan: Iterable[dict], now: Optional[int] = None) -> dict:
    """执行 status=rename 项的捆绑改名。两阶段（先临时名再落位）支持互换链，
    目标已存在一律失败跳过，绝不覆盖；返回 {done, failed, actions}。"""
    actions = [a for e in plan or [] if e.get("status") == "rename"
               for a in (e.get("actions") or [])]
    result = {"done": [], "failed": [], "actions": actions,
              "rollback": build_rollback_manifest(actions, now)}
    if not actions:
        return result
    src_set = {a["src"] for a in actions}
    blocked = [a for a in actions
               if Path(a["dst"]).exists() and a["dst"] not in src_set]
    if blocked:
        result["failed"] = [{"action": a, "error": "目标已存在"}
                            for a in blocked]
        result["actions"] = []
        result["rollback"] = build_rollback_manifest([], now)
        return result
    moved: list[tuple[dict, Path]] = []
    pending_actions = list(actions)
    try:
        for a in actions:
            pending_actions.remove(a)
            src = Path(a["src"])
            tmp = src.with_name(f".vrmtmp{os.getpid()}_{src.name}")
            os.rename(src, tmp)
            moved.append((a, tmp))
    except OSError as err:
        for a, tmp in reversed(moved):
            try:
                os.rename(tmp, a["src"])
            except OSError:
                pass
        result["failed"] = [{"action": a, "error": str(err)}
                           for a, _ in moved]
        result["failed"].extend({"action": a, "error": str(err)}
                                for a in pending_actions)
        result["actions"] = []
        result["rollback"] = build_rollback_manifest([], now)
        return result
    done = []
    for a, tmp in moved:
        try:
            os.rename(tmp, a["dst"])
            done.append(a)
        except OSError as err:
            result["failed"].append({"action": a, "error": str(err)})
            try:
                os.rename(tmp, a["src"])
            except OSError:
                pass
    result["done"] = done
    result["actions"] = done
    result["rollback"] = build_rollback_manifest(done, now)
    return result


def build_rollback_manifest(actions: Iterable[dict],
                            now: Optional[int] = None) -> dict:
    """改名回滚清单：记下原→新，回滚方向为新→原。"""
    pairs = [{"src": a["src"], "dst": a["dst"]} for a in actions or []]
    return {"version": 1, "ts": int(now if now is not None else time.time()),
            "actions": pairs,
            "rollback": [{"src": p["dst"], "dst": p["src"]} for p in pairs]}


def rollback_manifest(manifest: dict) -> dict:
    """按清单反向改回；原路径已被占用则跳过（不覆盖）。"""
    restored, skipped = [], []
    for item in manifest.get("rollback") or []:
        src, dst = Path(item["src"]), Path(item["dst"])
        if not src.exists() or dst.exists():
            skipped.append({"src": str(src), "dst": str(dst)})
            continue
        try:
            os.rename(src, dst)
            restored.append({"src": str(src), "dst": str(dst)})
        except OSError as err:  # noqa: PERF203
            skipped.append({"src": str(src), "dst": str(dst),
                            "error": str(err)})
    return {"restored": restored, "skipped": skipped}


# ---------- 7. S0 → Season N 跨季硬链接计划 ----------
def plan_s0_to_sn_links(s0_files: Iterable, tmdb_map: Iterable[dict],
                        season: int,
                        show: str = "",
                        season_dir_fmt: str = "Season {season}") -> list[dict]:
    """Season 0 文件按 (期号,上下,类型) 映射到 Season N 官方集号。

    例：Season 0/<剧> - S00E138 - 第4季 第1期加更.mkv
        → Season 4/<剧> - S04E03 - 第1期加更.mkv（只创建，不覆盖）。
    tmdb_map 是目标季（Season N）的 build_tmdb_episode_map 结果。
    返回项: {src, dst, season, episode, period, part, kind, status, reason}
    status: ok（待创建）/ skip（目标已存在/本次已占位）/ unknown。
    """
    out: list[dict] = []
    taken: set[str] = set()
    for f in s0_files or []:
        src = Path(str(f))
        lf = parse_local_filename(src.name)
        item = {"src": str(src), "dst": "", "season": int(season),
                "episode": None, "period": lf["period"], "part": lf["part"],
                "kind": lf["kind"], "status": "unknown", "reason": ""}
        out.append(item)
        if lf["period"] is None:
            item["reason"] = "文件名无法解析期号"
            continue
        if not lf["kind"] or lf["kind"] == KIND_MAIN:
            item["reason"] = f"非衍生类型({lf['kind'] or '未知'})，不跨季链接"
            continue
        target = lookup_episode(tmdb_map, lf["period"], lf["part"],
                                lf["kind"], season=int(season))
        if target is None:
            item["reason"] = (f"Season {season} TMDB 无对应: 第{lf['period']}期"
                              f"{lf['part'] or ''}{lf['kind']}")
            continue
        episode = target["episode_number"]
        item["episode"] = episode
        name_prefix = safe_name(show or _show_prefix(src.stem))
        ep_title = safe_name(target["name"])
        base = (f"{name_prefix} - S{int(season):02d}E{episode:02d} - {ep_title}"
                if name_prefix else f"S{int(season):02d}E{episode:02d} - {ep_title}")
        dst = (src.parent.parent / safe_season_dir(season_dir_fmt, int(season))
               / (base + src.suffix))
        item["dst"] = str(dst)
        if dst.exists() or str(dst) in taken:
            item["status"] = "skip"
            item["reason"] = "目标已存在"
        else:
            item["status"] = "ok"
            item["reason"] = f"S00 → S{int(season):02d}E{episode:02d}"
            taken.add(str(dst))
    return out


# ---------- 8. 跨季去重清单 ----------
def cross_season_inventory(files: Iterable) -> dict:
    """扫描已有媒体文件名，汇总「已有 期号/上下/类型」供下载前跨季去重。

    返回 {"items": [{period, part, kind, season, episode}], "keys": [[p,part,kind]]}
    keys 为去重后的纯值列表（可直接 JSON 化/落盘缓存）。
    """
    items: list[dict] = []
    seen: set[tuple] = set()
    for f in files or []:
        lf = parse_local_filename(f)
        if lf["period"] is None:
            continue
        key = (int(lf["period"]), lf["part"] or "", lf["kind"] or "")
        if key in seen:
            continue
        seen.add(key)
        items.append({"period": lf["period"], "part": lf["part"],
                      "kind": lf["kind"], "season": lf["season"],
                      "episode": lf["episode"]})
    return {"items": items,
            "keys": [list(k) for k in sorted(seen)]}


def inventory_has(inv: Optional[dict], period: Optional[int],
                  part: Optional[str] = None,
                  kind: Optional[str] = None) -> bool:
    """跨季去重：已有同 期号+上下+类型 的内容即视为已存在。"""
    if not inv or period is None:
        return False
    for item in inv.get("items") or []:
        if int(item.get("period") or 0) != int(period):
            continue
        if (item.get("part") or None) != (part or None):
            continue
        if kind is not None and item.get("kind") != kind:
            continue
        return True
    return False
