"""v1.13.0 本地编排契约 / 单写者闸门 / TMDB 漂移熔断（纯逻辑）。

设计见 `nh-tmdb-stability/DESIGN.md`：
- 契约是唯一事实源：按订阅/剧集保存版本化条目，TMDB 只提供候选元数据；
- 任何 TMDB 变化都只影响预览/差异摘要，不自动改写契约、不自动移动文件；
- 只有 `confirm=True` 的人工确认才会生成新的 `contract_version`；
- 未匹配/未知文件进 staging（不猜号、不移动、不覆盖、不删除旧文件）。

本模块不依赖 MoviePilot 宿主，可独立单测。真正落盘/API 由插件 `__init__.py`
防御式调用；文件写入一律只创建/备份后写，不删除旧文件。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterable, Optional
from xml.sax.saxutils import escape as _xml_escape

try:  # 作为包内模块导入（宿主）
    from .core import (TmdbEpisode, clean_year, fit_filename, parse_extra,
                       safe_name, safe_season_dir)
except ImportError:  # 单测：插件目录直接进 sys.path
    from core import (TmdbEpisode, clean_year, fit_filename, parse_extra,  # type: ignore
                      safe_name, safe_season_dir)

KIND_MAIN = "正片"
STAGING_STATUS_PENDING = "pending"

# v1.15.0：大面积标题变更人工确认闸门。
# 一份契约内 title_changed 数量同时达到绝对下限与比例下限才视为大面积：
# required = max(TITLE_MASS_CHANGE_MIN, ceil(TITLE_MASS_CHANGE_RATIO * total))
TITLE_MASS_CHANGE_MIN = 3
TITLE_MASS_CHANGE_RATIO = 0.20


# ---------- 基础归一化 ----------
def _as_int(value) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm_text(value) -> str:
    return str(value or "").strip()


def content_key(season, period, part=None, kind=None) -> list:
    """内容键 `[内容季, 期号, 上/下, 类型]`（与跨季库存一致，可 JSON 化）。"""
    return [int(season) if season is not None else None,
            int(period) if period is not None else None,
            part or "", kind or KIND_MAIN]


def _entry_content_tuple(entry: dict) -> tuple:
    ck = entry.get("content_key")
    if isinstance(ck, dict):
        ck = [ck.get("season"), ck.get("period"), ck.get("part"),
              ck.get("kind")]
    if not isinstance(ck, (list, tuple)) or len(ck) < 4:
        return (None, None, "", KIND_MAIN)
    season = _as_int(ck[0])
    period = _as_int(ck[1])
    return (season, period, str(ck[2] or ""), str(ck[3] or KIND_MAIN))


def normalize_entry(raw: dict, contract_version: int = 1) -> dict:
    """把一条契约条目归一化为固定字段。

    必含：content_key（季/期/上下/类型）、season（目标库季）、episode（目标集）、
    title、tmdb_episode_id、rel_path、title_locked、contract_version。
    """
    raw = raw or {}
    ck = raw.get("content_key")
    if isinstance(ck, dict):
        ck_list = content_key(ck.get("season"), ck.get("period"),
                              ck.get("part"), ck.get("kind"))
    elif isinstance(ck, (list, tuple)) and len(ck) >= 4:
        ck_list = content_key(ck[0], ck[1], ck[2], ck[3])
    else:
        ck_list = content_key(raw.get("content_season", raw.get("season")),
                              raw.get("period"), raw.get("part"),
                              raw.get("kind") or raw.get("extra_type"))
    version = _as_int(raw.get("contract_version")) or int(contract_version)
    return {
        "content_key": ck_list,
        "season": _as_int(raw.get("season")) if _as_int(raw.get("season")) is not None else 0,
        "episode": _as_int(raw.get("episode")),
        "title": _norm_text(raw.get("title")),
        "tmdb_episode_id": raw.get("tmdb_episode_id"),
        "rel_path": _norm_text(raw.get("rel_path")),
        "title_locked": raw.get("title_locked", True) is not False,
        "contract_version": version,
        # 可选低风险字段种子（用于差异预览分类）
        "overview": _norm_text(raw.get("overview")),
        "still_path": _norm_text(raw.get("still_path")),
    }


def new_contract(key: str, entries: Iterable[dict] = (),
                 sub_id=None, tmdb_id=None, season: int = 1,
                 show: str = "", year: str = "", version: int = 1,
                 confirmed: bool = True, now: Optional[int] = None) -> dict:
    """构造一份新契约（版本化条目）。默认初始版本视为已人工确认。"""
    version = max(1, _as_int(version) or 1)
    normalized = [normalize_entry(e, version) for e in (entries or [])]
    ts = int(now if now is not None else time.time())
    return {
        "key": str(key or ""),
        "sub_id": sub_id,
        "tmdb_id": tmdb_id,
        "show": _norm_text(show),
        "title": _norm_text(show),
        "year": clean_year(year),
        "season": _as_int(season) or 1,
        "contract_version": version,
        "confirmed_version": version if confirmed else 0,
        "created_at": ts,
        "updated_at": ts,
        "entries": normalized,
        "history": [],
    }


def normalize_contract(raw: dict) -> Optional[dict]:
    """读入已存契约（只做形状归一，绝不因 TMDB 改写条目）。"""
    if not isinstance(raw, dict) or not raw.get("entries"):
        return None
    version = max(1, _as_int(raw.get("contract_version")) or 1)
    contract = dict(raw)
    contract["key"] = str(raw.get("key") or "")
    contract["contract_version"] = version
    contract["confirmed_version"] = _as_int(raw.get("confirmed_version"))
    contract["season"] = _as_int(raw.get("season")) or 1
    contract["show"] = _norm_text(raw.get("show") or raw.get("title"))
    contract["title"] = _norm_text(raw.get("title") or raw.get("show"))
    contract["entries"] = [normalize_entry(e, version)
                           for e in raw.get("entries") or []]
    contract["history"] = list(raw.get("history") or [])
    return contract


def is_contract_confirmed(contract: Optional[dict]) -> bool:
    if not isinstance(contract, dict):
        return False
    version = _as_int(contract.get("contract_version"))
    confirmed = _as_int(contract.get("confirmed_version"))
    return bool(version and confirmed and version == confirmed)


def confirm_contract_version(contract: Optional[dict],
                             new_entries: Optional[Iterable[dict]] = None,
                             *, confirm: bool = False,
                             now: Optional[int] = None,
                             reason: str = "",
                             show: str = "", year: str = "",
                             key: str = "", sub_id=None,
                             tmdb_id=None, season=None) -> tuple[Optional[dict], str]:
    """人工确认后生成新的契约版本（唯一允许改契约的入口）。

    必须显式 `confirm=True`；版本号只增不减。旧版本条目留存到 history
    （最多 20 版）供审计/回退参考。未确认时返回 (None, 原因)。
    """
    if confirm is not True:
        return None, "需传 confirm=true 人工确认才能保存/变更契约版本"
    old = normalize_contract(contract) if contract else None
    old_version = int((old or {}).get("contract_version") or 0)
    new_version = old_version + 1
    ts = int(now if now is not None else time.time())
    if new_entries is None:
        entries = list((old or {}).get("entries") or [])
    else:
        entries = list(new_entries)
    normalized = [normalize_entry(e, new_version) for e in entries]
    for item in normalized:
        item["contract_version"] = new_version
    history = list((old or {}).get("history") or [])
    if old:
        history.append({
            "contract_version": old_version,
            "confirmed_version": old.get("confirmed_version"),
            "updated_at": old.get("updated_at"),
            "entries": old.get("entries") or [],
            "reason": reason or "superseded",
        })
        history = history[-20:]
    contract = dict(old or {})
    contract.update({
        "key": str(key or contract.get("key") or ""),
        "sub_id": sub_id if sub_id is not None else contract.get("sub_id"),
        "tmdb_id": tmdb_id if tmdb_id is not None else contract.get("tmdb_id"),
        "show": _norm_text(show or contract.get("show") or contract.get("title")),
        "title": _norm_text(show or contract.get("title") or contract.get("show")),
        "year": clean_year(year or contract.get("year")),
        "season": _as_int(season) if season is not None else contract.get("season", 1),
        "contract_version": new_version,
        "confirmed_version": new_version,
        "created_at": contract.get("created_at") or ts,
        "updated_at": ts,
        "confirmed_at": ts,
        "confirm_reason": reason,
        "entries": normalized,
        "history": history,
    })
    if contract["season"] in (None, 0):
        contract["season"] = 1
    return contract, ""


# ---------- TMDB 快照 / 签名 / 漂移检测 ----------
def _episode_record(ep: Any) -> dict:
    get = (lambda k, d=None: ep.get(k, d)) if isinstance(ep, dict) \
        else (lambda k, d=None: getattr(ep, k, d))
    eid = get("tmdb_episode_id")
    if eid is None:
        eid = get("episode_id")
    if eid is None:
        eid = get("id")
    return {
        "tmdb_episode_id": eid,
        "season_number": _as_int(get("season_number", get("season"))),
        "episode_number": _as_int(get("episode_number", get("episode"))),
        "name": _norm_text(get("name", get("title"))),
        "overview": _norm_text(get("overview")),
        "still_path": _norm_text(get("still_path")),
    }


def snapshot_signature(episodes: Iterable) -> str:
    """TMDB 季集快照内容签名（忽略 fetched_at；同内容签名一致=幂等）。"""
    records = [_episode_record(e) for e in (episodes or [])]
    records.sort(key=lambda r: (
        r.get("episode_number") if r.get("episode_number") is not None else -1,
        str(r.get("tmdb_episode_id") or ""), r.get("name") or ""))
    canonical = json.dumps(records, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_tmdb_snapshot(tmdb_id, season: int, episodes: Iterable,
                        now: Optional[int] = None) -> dict:
    records = [_episode_record(e) for e in (episodes or [])]
    records.sort(key=lambda r: (
        r.get("episode_number") if r.get("episode_number") is not None else -1,
        str(r.get("tmdb_episode_id") or ""), r.get("name") or ""))
    return {
        "tmdb_id": tmdb_id,
        "season": _as_int(season) or 0,
        "fetched_at": int(now if now is not None else time.time()),
        "content_hash": snapshot_signature(records),
        "episodes": records,
    }


def snapshot_key(tmdb_id, season: int) -> str:
    return f"{tmdb_id}:{int(season)}"


def store_snapshot(store: Optional[dict], snapshot: dict) -> tuple[dict, bool]:
    """写入快照缓存；同内容签名不写（返回 changed=False，幂等）。"""
    store = dict(store or {})
    key = snapshot_key(snapshot.get("tmdb_id"), snapshot.get("season") or 0)
    old = store.get(key)
    if isinstance(old, dict) and old.get("content_hash") == snapshot.get("content_hash"):
        return store, False
    store[key] = snapshot
    return store, True


def _snapshots_list(snapshots) -> list[dict]:
    if snapshots is None:
        return []
    if isinstance(snapshots, dict):
        values = snapshots.values()
    else:
        values = snapshots
    return [s for s in values if isinstance(s, dict)]


def title_changes_signature(changes: Iterable[dict]) -> str:
    """标题变更集合稳定签名（仅由 episode_id + 旧/新标题决定，顺序无关）。"""
    rows = []
    for item in changes or []:
        if not isinstance(item, dict):
            continue
        rows.append({
            "tmdb_episode_id": str(item.get("tmdb_episode_id") or ""),
            "season": _as_int(item.get("season")),
            "episode": _as_int(item.get("episode")),
            "contract_title": _norm_text(item.get("contract_title")),
            "tmdb_title": _norm_text(item.get("tmdb_title")),
        })
    rows.sort(key=lambda r: (r["tmdb_episode_id"], r["season"] or -1,
                             r["episode"] or -1, r["contract_title"],
                             r["tmdb_title"]))
    blob = json.dumps(rows, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _build_title_gate(entries: list, low_risk: list, contract_version,
                      title_ack: Optional[dict] = None) -> dict:
    """构造大面积标题变更判定信息与 keep ack 匹配状态。"""
    changes = []
    for item in low_risk or []:
        if not isinstance(item, dict) \
                or item.get("kind") != "title_changed":
            continue
        changes.append({
            "tmdb_episode_id": item.get("tmdb_episode_id"),
            "season": _as_int(item.get("season")),
            "episode": _as_int(item.get("episode")),
            "contract_title": _norm_text(item.get("contract_title")),
            "tmdb_title": _norm_text(item.get("tmdb_title")),
        })
    changes.sort(key=lambda r: (str(r.get("tmdb_episode_id") or ""),
                                 r.get("season") if r.get("season") is not None
                                 else -1,
                                 r.get("episode") if r.get("episode") is not None
                                 else -1))
    total = len(entries)
    required = max(TITLE_MASS_CHANGE_MIN,
                   int(math.ceil(TITLE_MASS_CHANGE_RATIO * total))) \
        if total > 0 else TITLE_MASS_CHANGE_MIN
    count = len(changes)
    ratio = round(count / total, 4) if total > 0 else 0.0
    ratio_pct = round(count * 100.0 / total, 1) if total > 0 else 0.0
    signature = title_changes_signature(changes)
    mass = bool(count > 0 and count >= required)
    valid_ack = {}
    if isinstance(title_ack, dict) and title_ack:
        try:
            ack_version = _as_int(title_ack.get("contract_version"))
            cur_version = _as_int(contract_version)
        except Exception:  # noqa: BLE001
            ack_version, cur_version = None, None
        if (str(title_ack.get("action") or "keep") == "keep"
                and ack_version is not None and cur_version is not None
                and ack_version == cur_version
                and str(title_ack.get("signature") or "") == signature
                and count > 0):
            valid_ack = dict(title_ack)
    acknowledged = bool(mass and valid_ack)
    threshold_text = (f"≥{TITLE_MASS_CHANGE_MIN} 条且 "
                      f"≥{int(round(TITLE_MASS_CHANGE_RATIO * 100))}%")
    return {
        "count": count,
        "total": total,
        "required": required,
        "min_count": TITLE_MASS_CHANGE_MIN,
        "ratio_threshold": TITLE_MASS_CHANGE_RATIO,
        "ratio": ratio,
        "ratio_pct": ratio_pct,
        "mass": mass,
        "signature": signature,
        "threshold_text": threshold_text,
        "acknowledged": acknowledged,
        "ack": valid_ack,
        "ack_stale": bool(title_ack and not valid_ack),
        "changes": changes,
    }


def detect_drift(contract: Optional[dict], snapshots, *,
                 title_ack: Optional[dict] = None) -> dict:
    """按 tmdb_episode_id 比较契约与 TMDB 快照。

    结构性漂移（熔断）：已登记 episode_id 被移季/移集号/删除、集数突变；
    以及大面积标题变更（数量 ≥ max(3, ceil(20% * total))，且未被人工
    「保留现状」ack 覆盖）。低风险变化（只预览）：小面积标题/简介/剧照差异，
    不触发文件移动或编号变化。
    返回 {detected, structural, low_risk, summary, contract_entries,
          title_gate}。
    """
    contract = normalize_contract(contract) if contract else None
    entries = list((contract or {}).get("entries") or [])
    snaps = _snapshots_list(snapshots)
    structural: list[dict] = []
    low_risk: list[dict] = []
    contract_version = (contract or {}).get("contract_version")
    if not entries or not snaps:
        gate = _build_title_gate(entries, low_risk, contract_version,
                                 title_ack)
        return {"detected": False, "structural": structural,
                "low_risk": low_risk, "summary": [],
                "contract_entries": len(entries),
                "title_gate": gate,
                "note": "无契约或无 TMDB 快照，未判定漂移"}

    snap_by_season = {}
    for snap in snaps:
        try:
            snap_by_season[int(snap.get("season"))] = snap
        except (TypeError, ValueError):
            continue
    # 所有快照里的 episode_id 索引（跨季出现也视为移季）
    by_id: dict[str, tuple[dict, dict]] = {}
    for snap in snaps:
        for ep in snap.get("episodes") or []:
            eid = ep.get("tmdb_episode_id")
            if eid is not None:
                by_id.setdefault(str(eid), (ep, snap))

    for entry in entries:
        eid = entry.get("tmdb_episode_id")
        target_s = _as_int(entry.get("season"))
        target_e = _as_int(entry.get("episode"))
        ck = entry.get("content_key")
        label = entry.get("title") or ""
        if eid is None:
            continue
        hit = by_id.get(str(eid))
        if hit is None:
            if target_s in snap_by_season:
                structural.append({
                    "kind": "episode_deleted",
                    "tmdb_episode_id": eid,
                    "season": target_s,
                    "episode": target_e,
                    "title": label,
                    "reason": "契约已登记 episode_id 在当前 TMDB 快照中不存在",
                })
            continue
        ep, snap = hit
        ep_season = _as_int(ep.get("season_number"))
        ep_num = _as_int(ep.get("episode_number"))
        if ep_season != target_s or ep_num != target_e:
            structural.append({
                "kind": "episode_moved",
                "tmdb_episode_id": eid,
                "season": target_s,
                "episode": target_e,
                "tmdb_season": ep_season,
                "tmdb_episode": ep_num,
                "title": label,
                "reason": (f"契约 S{int(target_s or 0):02d}E{int(target_e or 0):02d}"
                           f" → TMDB S{int(ep_season or 0):02d}E{int(ep_num or 0):02d}"),
            })
        # 低风险字段：只进预览，不改契约/不触发移动
        ep_name = _norm_text(ep.get("name"))
        if ep_name and label and ep_name != label:
            low_risk.append({
                "kind": "title_changed",
                "tmdb_episode_id": eid,
                "season": target_s,
                "episode": target_e,
                "contract_title": label,
                "tmdb_title": ep_name,
                "reason": "标题低风险变化（仅预览，不移动/不改编号）",
            })
        if entry.get("overview") and ep.get("overview") \
                and entry["overview"] != ep["overview"]:
            low_risk.append({
                "kind": "overview_changed",
                "tmdb_episode_id": eid,
                "season": target_s,
                "episode": target_e,
                "reason": "简介低风险变化（仅预览）",
            })
        if entry.get("still_path") and ep.get("still_path") \
                and entry["still_path"] != ep["still_path"]:
            low_risk.append({
                "kind": "still_changed",
                "tmdb_episode_id": eid,
                "season": target_s,
                "episode": target_e,
                "reason": "剧照低风险变化（仅预览，按 episode_id 精确补）",
            })

    # 集数突变（如 S4 正片 20 → 51）按目标季统计；S0 是稀疏子集，
    # 只按已登记 episode_id 检查移季/移集/删除，绝不比较整季总集数。
    for season_num, snap in snap_by_season.items():
        if int(season_num) <= 0:
            continue
        contract_count = sum(1 for e in entries
                             if _as_int(e.get("season")) == season_num)
        tmdb_count = len(snap.get("episodes") or [])
        if contract_count > 0 and tmdb_count != contract_count:
            structural.append({
                "kind": "episode_count_changed",
                "season": season_num,
                "contract_count": contract_count,
                "tmdb_count": tmdb_count,
                "reason": (f"TMDB 第 {season_num} 季集数 "
                           f"{contract_count} → {tmdb_count}（突变熔断）"),
            })

    # v1.15.0：大面积标题变更人工确认闸门。title_changed 仍保留在
    # low_risk 供预览；达到阈值且未被「保留现状」ack 覆盖时追加结构性漂移。
    title_gate = _build_title_gate(entries, low_risk, contract_version,
                                   title_ack)
    if title_gate["mass"] and not title_gate["acknowledged"]:
        structural.insert(0, {
            "kind": "mass_title_change",
            "count": title_gate["count"],
            "total": title_gate["total"],
            "required": title_gate["required"],
            "ratio_pct": title_gate["ratio_pct"],
            "threshold_text": title_gate["threshold_text"],
            "signature": title_gate["signature"],
            "reason": (
                f"大面积标题变更：{title_gate['count']}/"
                f"{title_gate['total']} 条标题变化"
                f"（阈值：{title_gate['threshold_text']}，"
                f"本契约需 ≥{title_gate['required']} 条；"
                f"占比 {title_gate['ratio_pct']}%），"
                f"需人工确认「保留现状」或「采用新标题」"),
        })

    return {
        "detected": bool(structural),
        "structural": structural,
        "low_risk": low_risk,
        "summary": structural + low_risk,
        "contract_entries": len(entries),
        "seasons_checked": sorted(snap_by_season),
        "title_gate": title_gate,
    }


def build_adopted_title_entries(contract: Optional[dict],
                                drift: Optional[dict]
                                ) -> tuple[Optional[list], list[dict], str]:
    """构造「采用新标题」条目：只改 title_changed 条目的 title。

    保留 content_key/season/episode/tmdb_episode_id/rel_path/顺序等全部
    其它字段不变；存在其它结构性漂移或非大面积标题变更时拒绝。
    """
    contract = normalize_contract(contract) if contract else None
    if not contract:
        return None, [], "契约不存在"
    gate = (drift or {}).get("title_gate") or {}
    if not gate.get("mass"):
        return None, [], "当前不属于大面积标题变更（未达数量/比例阈值）"
    others = [x for x in (drift or {}).get("structural") or []
              if isinstance(x, dict)
              and x.get("kind") != "mass_title_change"]
    if others:
        return None, [], (
            "存在其它结构性漂移，不能采用新标题："
            + "；".join(str(x.get("reason") or x.get("kind") or "")
                       for x in others[:3]))
    tmdb_titles = {}
    for item in (drift or {}).get("low_risk") or []:
        if isinstance(item, dict) and item.get("kind") == "title_changed":
            tmdb_titles[str(item.get("tmdb_episode_id"))] = item
    if not tmdb_titles:
        return None, [], "未找到标题变更条目"
    entries = []
    changed = []
    seen = set()
    for raw in contract.get("entries") or []:
        entry = dict(raw)
        eid = str(entry.get("tmdb_episode_id"))
        if eid and eid in tmdb_titles:
            item = tmdb_titles[eid]
            old_title = entry.get("title") or ""
            new_title = _norm_text(item.get("tmdb_title"))
            if new_title:
                entry["title"] = new_title
                changed.append({
                    "tmdb_episode_id": entry.get("tmdb_episode_id"),
                    "content_key": list(entry.get("content_key") or []),
                    "season": entry.get("season"),
                    "episode": entry.get("episode"),
                    "rel_path": entry.get("rel_path") or "",
                    "old_title": old_title,
                    "new_title": new_title,
                })
                seen.add(eid)
        entries.append(entry)
    if len(seen) != len(tmdb_titles):
        return None, [], "部分标题变更条目无法在契约中定位"
    return entries, changed, ""


def drift_block_reason(drift: dict) -> str:
    """把漂移摘要压成一句明确的 blocked 原因。"""
    if not drift or not drift.get("detected"):
        return ""
    parts = []
    for item in (drift.get("structural") or [])[:5]:
        parts.append(str(item.get("reason") or item.get("kind") or "drift"))
    if len(drift.get("structural") or []) > 5:
        parts.append(f"等 {len(drift['structural'])} 项")
    return "TMDB 漂移熔断：" + "；".join(parts) + "（需人工确认新契约版本）"


# ---------- 契约查找 / 映射 ----------
def _kind_matches(ck_kind: str, kind: str, *, fuzzy: bool) -> bool:
    """内容类型匹配：先精确；兼容时只要一方包含另一方即可。"""
    if not fuzzy:
        return ck_kind == kind
    return bool(ck_kind and kind and (ck_kind in kind or kind in ck_kind))


def _contract_lookup_pass(contract: Optional[dict], content_season=None,
                          period=None, part=None, kind=None, *,
                          fuzzy: bool = False) -> Optional[dict]:
    if not contract or period is None:
        return None
    hits = []
    for entry in contract.get("entries") or []:
        ck_s, ck_p, ck_part, ck_kind = _entry_content_tuple(entry)
        if ck_p != int(period):
            continue
        if (ck_part or "") != (part or ""):
            continue
        if not _kind_matches(ck_kind, kind or KIND_MAIN, fuzzy=fuzzy):
            continue
        if content_season is not None and ck_s is not None \
                and int(ck_s) != int(content_season):
            continue
        hits.append(entry)
    return hits[0] if len(hits) == 1 else None


def contract_lookup(contract: Optional[dict], content_season=None,
                    period=None, part=None, kind=None) -> Optional[dict]:
    """按内容键查契约条目；多义/无命中返回 None（不猜号）。

    先精确匹配类型；无精确命中时按「包含」兼容（如文件解析出「特辑」，
    契约类型为「花絮特辑」），仍要求完整内容键唯一命中才返回。
    """
    contract = normalize_contract(contract) if contract else None
    if not contract or period is None:
        return None
    exact = _contract_lookup_pass(
        contract, content_season, period, part, kind, fuzzy=False)
    if exact is not None:
        return exact
    return _contract_lookup_pass(
        contract, content_season, period, part, kind, fuzzy=True)


def fetch_contract_content_candidates(contract: Optional[dict],
                                      content_season=None, period=None,
                                      part=None, kind=None) -> list[dict]:
    # 同内容键但不同内容季（用于文件名无季标记时判断是否歧义）
    contract = normalize_contract(contract) if contract else None
    if not contract or period is None:
        return []
    def _fetch(*, fuzzy: bool) -> list[dict]:
        return [entry for entry in contract.get("entries") or []
                if _entry_content_tuple(entry)[1] == int(period)
                and (_entry_content_tuple(entry)[2] or "") == (part or "")
                and _kind_matches(_entry_content_tuple(entry)[3],
                                  kind or KIND_MAIN, fuzzy=fuzzy)]
    exact = _fetch(fuzzy=False)
    return exact if exact else _fetch(fuzzy=True)


def contract_episode_map(contract: Optional[dict],
                         target_season: Optional[int] = None) -> list[dict]:
    """契约条目 → reconcile_plan 可用映射（仅某目标季，默认用条目 season）。"""
    contract = normalize_contract(contract) if contract else None
    if not contract:
        return []
    out = []
    for entry in contract.get("entries") or []:
        entry_season = _as_int(entry.get("season"))
        if target_season is not None and entry_season != int(target_season):
            continue
        ck_s, ck_p, ck_part, ck_kind = _entry_content_tuple(entry)
        out.append({
            "episode_number": _as_int(entry.get("episode")),
            "name": entry.get("title") or "",
            "period": ck_p, "part": ck_part or None, "kind": ck_kind,
            "tmdb_season": entry_season,
            "season": ck_s if ck_s is not None else entry_season,
            "tmdb_episode_id": entry.get("tmdb_episode_id"),
        })
    return out


def resolve_by_episode_id(contract: Optional[dict], tmdb_episode_id) -> Optional[dict]:
    contract = normalize_contract(contract) if contract else None
    if not contract or tmdb_episode_id is None:
        return None
    hits = [e for e in contract.get("entries") or []
            if e.get("tmdb_episode_id") is not None
            and str(e["tmdb_episode_id"]) == str(tmdb_episode_id)]
    return hits[0] if len(hits) == 1 else None


def resolve_by_rel_path(contract: Optional[dict], path: str) -> Optional[dict]:
    contract = normalize_contract(contract) if contract else None
    if not contract or not path:
        return None
    want = Path(str(path))
    hits = []
    for entry in contract.get("entries") or []:
        rel = entry.get("rel_path")
        if not rel:
            continue
        if str(want).replace("\\", "/").endswith(rel.replace("\\", "/")) \
                or Path(rel).name == want.name:
            hits.append(entry)
    return hits[0] if len(hits) == 1 else None


# ---------- 文件名解析 / 事件目标解析 ----------
def filename_content_key(path_or_name: str,
                         default_season=None) -> Optional[list]:
    """从文件名解析契约内容键 `[内容季, 期号, 上下, 类型]`。

    绝不对无法解析的文件猜号；缺季标记时用 `default_season`（受管资源默认季）。
    """
    name = Path(str(path_or_name or "")).name
    if not name:
        return None
    try:
        try:
            from .reconcile import parse_local_filename
        except ImportError:
            from reconcile import parse_local_filename  # type: ignore
        lf = parse_local_filename(name)
    except Exception:  # noqa: BLE001
        lf = {}
    period = lf.get("period")
    part = lf.get("part")
    kind = lf.get("kind")
    season = lf.get("content_season")
    if season is None:
        season = lf.get("season") if lf.get("season") not in (None, 0) else None
    if period is None or not kind or season is None:
        try:
            info = parse_extra(Path(name).stem, "")
        except Exception:  # noqa: BLE001
            info = None
        if info is not None:
            if period is None:
                period = info.period
            if part is None:
                part = info.part
            if not kind:
                kind = info.extra_type or KIND_MAIN
            if season is None:
                season = info.season
    if period is None:
        return None
    if season is None:
        season = default_season
    if season is None:
        return None
    return content_key(season, period, part, kind or KIND_MAIN)


def resolve_contract_target(contract: Optional[dict], path_or_name: str,
                            default_season=None) -> Optional[dict]:
    """受管文件 → 唯一契约条目；未命中/歧义/不可解析返回 None。"""
    ck = filename_content_key(path_or_name, default_season=default_season)
    if not ck:
        return None
    entry = contract_lookup(contract, ck[0], ck[1], ck[2], ck[3])
    if entry is not None:
        return entry
    # 文件名没有季标记（被填了 default）但契约里跨季唯一时仍可命中
    candidates = fetch_contract_content_candidates(
        contract, None, ck[1], ck[2], ck[3])
    return candidates[0] if len(candidates) == 1 else None


def rel_path_for(show: str, year: str, season: int, episode: int,
                 title: str, ext: str = ".mkv",
                 season_dir_fmt: str = "Season {season}") -> str:
    show_safe = safe_name(show)
    year_clean = clean_year(year)
    show_dir = f"{show_safe} ({year_clean})" if year_clean else show_safe
    base = (f"{show_safe} - S{int(season):02d}E{int(episode):02d}"
            f" - {safe_name(title)}")
    filename = fit_filename(base, ext or "")
    return f"{show_dir}/{safe_season_dir(season_dir_fmt, int(season))}/{filename}"


def entries_from_tmdb_episodes(episodes: Iterable[dict], *,
                               content_season: int, target_season: int,
                               contract_version: int = 1,
                               show: str = "", year: str = "",
                               season_dir_fmt: str = "Season {season}",
                               ext: str = ".mkv") -> list[dict]:
    """从 TMDB 集快照构造候选条目（只在人工确认新契约版本时使用）。"""
    out = []
    for raw in episodes or []:
        rec = _episode_record(raw)
        eid = rec.get("tmdb_episode_id")
        num = rec.get("episode_number")
        name = rec.get("name") or ""
        if num is None:
            continue
        info = parse_extra(name, "")
        if info.period is None:
            continue
        ck_season = info.season or content_season
        kind = info.extra_type or KIND_MAIN
        rel = rel_path_for(show, year, target_season, num, name, ext,
                           season_dir_fmt) if show else ""
        out.append({
            "content_key": content_key(ck_season, info.period, info.part, kind),
            "season": int(target_season),
            "episode": int(num),
            "title": name,
            "tmdb_episode_id": eid,
            "rel_path": rel,
            "title_locked": True,
            "contract_version": contract_version,
            "overview": rec.get("overview") or "",
            "still_path": rec.get("still_path") or "",
        })
    return out


# ---------- 精确图片 / NFO ----------
def precise_image_lookup(snapshots, entry_or_episode_id) -> Optional[dict]:
    """按契约 `tmdb_episode_id` 精确查快照剧照（绝不全季重抓）。

    返回 {tmdb_episode_id, season, episode_number, still_path} 或 None。
    """
    eid = (entry_or_episode_id.get("tmdb_episode_id")
           if isinstance(entry_or_episode_id, dict)
           else entry_or_episode_id)
    if eid is None:
        return None
    for snap in _snapshots_list(snapshots):
        for ep in snap.get("episodes") or []:
            if ep.get("tmdb_episode_id") is not None \
                    and str(ep["tmdb_episode_id"]) == str(eid):
                return {
                    "tmdb_episode_id": ep.get("tmdb_episode_id"),
                    "season": snap.get("season"),
                    "episode_number": ep.get("episode_number"),
                    "still_path": ep.get("still_path") or "",
                }
    return None


_XML_DECL_RE = re.compile(r"^\s*(<\?xml[^>]*\?>)")


def build_nfo_xml(entry: dict, meta: Optional[dict] = None) -> str:
    """受管条目 NFO：标题取自契约且 `lockdata=true`。"""
    entry = normalize_entry(entry or {})
    meta = meta or {}
    title = _xml_escape(entry.get("title") or "")
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>',
             "<episodedetails>",
             f"  <title>{title}</title>",
             f"  <season>{int(entry.get('season') or 0)}</season>",
             f"  <episode>{int(entry.get('episode') or 0)}</episode>"]
    if meta.get("plot"):
        lines.append(f"  <plot>{_xml_escape(str(meta['plot']))}</plot>")
    if meta.get("aired"):
        lines.append(f"  <aired>{_xml_escape(str(meta['aired']))}</aired>")
    if entry.get("tmdb_episode_id") is not None:
        lines.append(
            f'  <uniqueid type="tmdb" default="true">'
            f'{_xml_escape(str(entry["tmdb_episode_id"]))}</uniqueid>')
    lockdata = "true" if entry.get("title_locked", True) else "false"
    lines.append(f"  <lockdata>{lockdata}</lockdata>")
    lines.append("</episodedetails>")
    return "\n".join(lines) + "\n"


def _ensure_child(root: ET.Element, tag: str) -> ET.Element:
    child = root.find(tag)
    if child is None:
        child = ET.SubElement(root, tag)
    return child


def update_nfo_xml(existing_text: str, entry: dict) -> tuple[str, str]:
    """在已有 NFO 原文上安全更新契约锁定字段，保留其他元素/顺序/文本。

    只改 title / season / episode / lockdata / type=tmdb 的 uniqueid；
    解析失败返回 (原文, 错误原因)，绝不生成残缺 XML。
    """
    entry = normalize_entry(entry or {})
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        root = ET.fromstring(existing_text, parser=parser)
    except Exception as err:  # noqa: BLE001
        return existing_text, f"XML 解析失败：{err}"
    if str(root.tag).lower() != "episodedetails":
        return existing_text, f"根元素不是 episodedetails：{root.tag}"

    title = entry.get("title") or ""
    if entry.get("title") is not None:
        _ensure_child(root, "title").text = title
    season_el = _ensure_child(root, "season")
    season_el.text = str(int(entry.get("season") or 0))
    episode_el = _ensure_child(root, "episode")
    episode_el.text = str(int(entry.get("episode") or 0))

    eid = entry.get("tmdb_episode_id")
    if eid is not None:
        tmdb_uid = None
        for child in root.findall("uniqueid"):
            if str(child.get("type") or "").lower() == "tmdb":
                tmdb_uid = child
                break
        if tmdb_uid is None:
            tmdb_uid = ET.SubElement(
                root, "uniqueid", {"type": "tmdb", "default": "true"})
        tmdb_uid.set("default", "true")
        tmdb_uid.text = str(eid)

    lock_el = _ensure_child(root, "lockdata")
    lock_el.text = "true" if entry.get("title_locked", True) else "false"

    body = ET.tostring(root, encoding="unicode")
    match = _XML_DECL_RE.match(existing_text)
    if match:
        body = match.group(1) + "\n" + body
    if existing_text.endswith("\n") and not body.endswith("\n"):
        body += "\n"
    return body, ""


def _backup_nfo(p: Path, now: Optional[int] = None) -> Optional[Path]:
    ts = time.strftime("%Y%m%d_%H%M%S",
                       time.localtime(int(now if now is not None
                                          else time.time())))
    backup = p.with_name(p.name + ".bak_contract_" + ts)
    try:
        backup.write_bytes(p.read_bytes())
        return backup
    except OSError:
        backup = p.with_name(p.name + f".bak_contract_{int(time.time())}")
        try:
            backup.write_bytes(p.read_bytes())
            return backup
        except OSError:
            return None


def write_locked_nfo(nfo_path, entry: dict, meta: Optional[dict] = None,
                     now: Optional[int] = None) -> dict:
    """写入/更新受管 NFO；内容相同幂等不写，覆盖前备份 `.bak_contract_*`。

    已有 NFO：只安全更新契约锁定字段并保留其余原字段；无法解析时跳过并
    备份原文，绝不破坏。仅新建 NFO 时用 meta 生成额外字段。
    """
    p = Path(str(nfo_path))
    if p.exists():
        try:
            old = p.read_text(encoding="utf-8", errors="replace")
        except OSError as err:
            return {"status": "skipped", "path": str(p), "backup": "",
                    "error": f"读取原 NFO 失败：{err}"}
        content, parse_err = update_nfo_xml(old, entry)
        if parse_err:
            backup = _backup_nfo(p, now)
            return {"status": "skipped", "path": str(p),
                    "backup": str(backup) if backup else "",
                    "error": parse_err}
        if old == content:
            return {"status": "unchanged", "path": str(p), "backup": ""}
        backup = _backup_nfo(p, now)
    else:
        content = build_nfo_xml(entry, meta)
        backup = None
    p.parent.mkdir(parents=True, exist_ok=True)
    # 非覆盖落盘：先写同目录临时文件再 os.replace（不删除旧备份）
    tmp = p.with_name(f".{p.name}.tmp_{int(time.time() * 1e6)}")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(p)
    return {"status": "written", "path": str(p),
            "backup": str(backup) if backup else ""}


# ---------- staging（未知/未匹配隔离） ----------
def stage_unmatched(staging: Optional[list], res_key: str, path: str,
                    reason: str = "", info=None,
                    now: Optional[int] = None) -> tuple[list, bool]:
    """未匹配/未知文件登记到 staging；幂等、不猜号、不移动、不删除。"""
    items = list(staging or [])
    p = str(path or "")
    if not p:
        return items, False
    for item in items:
        if isinstance(item, dict) and item.get("path") == p \
                and str(item.get("res_key") or "") == str(res_key or ""):
            return items, False
    entry = {
        "id": hashlib.sha1(f"{res_key}|{p}".encode("utf-8")).hexdigest()[:12],
        "res_key": str(res_key or ""),
        "path": p,
        "name": Path(p).name,
        "reason": str(reason or "unmatched"),
        "status": STAGING_STATUS_PENDING,
        "created_at": int(now if now is not None else time.time()),
    }
    if info is not None:
        for key in ("season", "period", "part", "extra_type"):
            val = getattr(info, key, None) if not isinstance(info, dict) \
                else info.get(key)
            if val not in (None, ""):
                entry[key] = val
    items.append(entry)
    return items, True
