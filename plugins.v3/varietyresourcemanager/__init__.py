"""综艺资源管理器

MP 订阅只认 SxxExx 正片；本插件接管综艺衍生内容（加更/还有加更/花絮/预告等）：
按订阅剧名+关键字搜站（衍生词在种子副标题 description 里匹配），下载到插件
自有目录（须在 MP 监控整理目录之外，避免被整理管线误刮削），完成后按 TMDB
Season 0（Specials）稀疏集号硬链接进媒体库：
  <库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - 第4季 第7期加更.mkv
v1.5.4 起：入库后自动调 MP 内核写精确 TMDB nfo；v1.5.5 起可在配置页选 MP 已配置的 Emby 服务器刷新。
v1.12.3 起：整期多视频包（如第9期 上/下/加更/还有加更 4 个视频）按文件/描述逐组件解析映射并走跨季库存去重，已有全部组件时跳过整包、只缺部分时只下缺失组件；无法可靠映射时跳过不下载整包。
v1.12.2 起：定时字段支持 interval:N / every Nm 固定分钟间隔。
v1.12.0 起：界面不再展示未匹配/待确认记录（数据与 API 保留兼容）。
"""
from __future__ import annotations

import functools
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

try:
    from fastapi import Body
except Exception:  # 测试/无 FastAPI 环境
    def Body(default: Any = None, **_: Any) -> Any:
        return default

from apscheduler.triggers.cron import CronTrigger

from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaType
try:  # v1.13.0：链式整理事件（TransferIntercept / TransferRenameBuild / TransferRename）
    from app.schemas.types import ChainEventType
except Exception:  # pragma: no cover - 老版本/测试 stub 环境兜底
    class ChainEventType:  # type: ignore[no-redef]
        TransferIntercept = "transfer.intercept"
        TransferRenameBuild = "transfer.rename.build"
        TransferRename = "transfer.rename"
try:  # v1.10.0：MP 通知类型（不同版本叫 MessageType / NotificationType）
    from app.schemas.types import MessageType
except ImportError:  # pragma: no cover - 老版本/裁剪环境
    try:
        from app.schemas.types import NotificationType as MessageType
    except ImportError:  # 纯测试环境：用等值字符串兜底，不影响通知发送
        class MessageType:  # type: ignore[no-redef]
            Download = "资源下载"
            Organize = "整理入库"
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger

from .core import (DEFAULT_EXCLUDE, DEFAULT_INCLUDE, KEYWORD_PRESETS,
                   VIDEO_EXTS, ExtraInfo, TmdbEpisode, append_events,
                   apply_form_values, build_target_path, candidate_score,
                   check_path, check_torrent_url, clean_year, dedupe_key,
                   hardlink, is_within, make_event,
                   match_include_exclude, match_tmdb_special, migrate_legacy,
                   normalize_resource, parse_extra, parse_torrent_recipe,
                   recipe_result, resource_key,
                   apply_keyword_form, apply_keyword_picks, format_size_text,
                   kw_form_field, kw_pick_field, s0_keyword_candidates,
                   parse_interval_minutes,
                   resource_term_from_title,
                   apply_manage_form, sync_managed_form,
                   resource_stats, s0_episode_rows, s0_target_total, safe_name,
                   safe_season_dir, season_label, select_pack_files,
                   should_retry, status_label, why_none,
                   parse_description_components, component_label,
                   component_kind, resolve_pack_components,
                   pack_components_all_present, content_intent_key,
                   filter_s0_episodes, RESOLUTION_OPTIONS, RESOLUTION_LABELS,
                   normalize_resolution, extract_subscription_rules,
                   build_subscription_filter_params,
                   subscription_rules_pass)
from .qb import (QbClient, magnet_hash, torrent_hash,
                 validate_torrent_bytes)
from .reconcile import (DEFAULT_FILENAME_FMT, apply_rename_plan,
                        build_rollback_manifest, build_tmdb_episode_map,
                        cross_season_inventory, find_video_files,
                        inventory_has, plan_s0_to_sn_links, reconcile_diff,
                        reconcile_plan, reconcile_summary, rollback_manifest)
from . import canonical
from . import placeholder_guard


# v1.13.0：当前持有链式事件注册的插件实例（热重载去重/防旧实例误摘新 handler）
_CHAIN_EVENT_OWNER = None


def _data_locked(fn):
    """INV-08：API 读改写 records/pending/resources 与 run_once 共享锁。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._data_lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _strict_confirm(value: Any) -> bool:
    """API 安全门：严格布尔，拒绝 "false"/"0" 等 truthy 字符串。"""
    if value is True:
        return True
    if isinstance(value, int) and not isinstance(value, bool):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return False


def _tmdb_image_url(still_path: str) -> str:
    """把 TMDB still_path 转成可下载地址（优先走 MP 运行时 TMDB_IMAGE_URL）。"""
    still = (still_path or "").strip()
    if not still:
        return ""
    if still.startswith(("http://", "https://")):
        return still
    try:
        from app.runtime.settings import get_runtime_setting
        builder = get_runtime_setting("TMDB_IMAGE_URL")
        url = builder(still) if callable(builder) else ""
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    except Exception:  # noqa: BLE001
        pass
    return "https://image.tmdb.org/t/p/original" + (
        still if still.startswith("/") else "/" + still)


def _is_new_manage_form(config: dict) -> bool:
    """v1.5.2 资源管理表单标记：双搜索框字段存在即新表单。

    v1.8.0 起配置页不再有添加字段，资源全部由数据页 API 管理；
    保留此函数仅为识别/清理历史配置里遗留的一次性字段。
    """
    return "add_sub_id" in config or "add_tmdb_query" in config


def _fmt_local_ts(ts) -> str:
    """时间戳 → 本地可读时间（只读展示用，非法值显示 —）。"""
    try:
        value = int(ts)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(value))
    except (OverflowError, OSError, ValueError):
        return "—"


def _entries_by_season(contract: dict) -> dict[str, int]:
    """按条目目标季统计条数（S4/S0 等）。"""
    counts: dict[int, int] = {}
    for entry in (contract or {}).get("entries") or []:
        try:
            season = int(entry.get("season"))
        except (TypeError, ValueError):
            season = 0
        counts[season] = counts.get(season, 0) + 1
    return {str(k): v for k, v in sorted(counts.items(), reverse=True)}


def _read_nfo_lockdata(path: Path) -> Optional[bool]:
    """只读判断 NFO 是否 lockdata=true；不可读返回 None（未知）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return None
    match = re.search(r"<lockdata>\s*([^<]*?)\s*</lockdata>", text,
                      re.IGNORECASE)
    if not match:
        return False
    return match.group(1).strip().lower() == "true"


def _contract_entry_file_state(entry: dict, root: Optional[Path]) -> dict:
    """只读检查契约条目对应视频与 .nfo 是否存在/lockdata 状态。

    路径不可达（无入库根目录、根目录不存在、rel_path 越界/为空）时返回
    「未知」，绝不抛异常。
    """
    unknown = {"file": "未知", "nfo": "未知"}
    rel = str((entry or {}).get("rel_path") or "").strip()
    if root is None or not rel:
        return unknown
    try:
        if not root.exists() or not root.is_dir():
            return unknown
        path = root / rel
        if not is_within(path, root):
            return unknown
        exists = path.is_file()
        file_state = "存在" if exists else "缺失"
        nfo_path = path.with_suffix(".nfo")
        if nfo_path.is_file():
            locked = _read_nfo_lockdata(nfo_path)
            if locked is True:
                nfo_state = "存在（lockdata=true）"
            elif locked is False:
                nfo_state = "存在（lockdata=false）"
            else:
                nfo_state = "存在（lockdata 未知）"
        else:
            nfo_state = "缺失"
        return {"file": file_state, "nfo": nfo_state}
    except Exception:  # noqa: BLE001
        return unknown


def _cleaned_config(config: dict, resources: list) -> dict:
    """清掉一次性/旧表单字段，防移除的资源被旧开关复活。

    v1.8.0：配置页只剩基础设置，资源管理全在数据页 API 完成。
    所有 res_* 资源字段、add_* 添加字段、managed_subs 一律从配置里
    剔除（数据存于 managed_resources），避免历史上勾选过的订阅在
    用户仅修改基础设置保存后被旧快照复活。
    """
    cleaned = {k: v for k, v in config.items()
               if not k.startswith("res_") and not k.startswith("kw_inc_")
               and not k.startswith("kw_exc_")
               and not k.startswith("kw_pick_")}
    for key in ("_dl_check_pending", "_add_sub_pending",
                "_add_tmdb_pending", "managed_subs", "rules_text",
                "add_keyword", "add_title", "add_tmdb_id", "add_year",
                "add_sub_id", "add_tmdb_query", "add_season"):
        cleaned.pop(key, None)
    return cleaned


class VarietyResourceManager(_PluginBase):
    plugin_name = "综艺资源管理器"
    plugin_desc = "接管综艺加更/花絮/预告等衍生内容：搜索、下载、按 TMDB Season 0 硬链接入库。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.18.0"
    plugin_author = "liuziyi16"
    author_url = "https://github.com/liuziyi16"
    plugin_config_prefix = "varietyresourcemanager_"
    plugin_order = 50
    auth_level = 1

    _enabled = False
    _cron = "0 */6 * * *"
    _download_dir = ""       # 插件自有下载目录（MP 监控目录之外）
    _library_dir = ""        # 整理入库根目录
    _second_link_dir = ""    # 可选第二硬链接目录（如上传源）
    _downloader = ""         # MP 下载器名（qB）；__manual__=手动填写
    _use_tag = True
    _tag_name = "VarietyResourceManager"
    _use_category = False
    _category_name = "综艺衍生"
    _qb_host = ""
    _qb_port = ""
    _qb_username = ""
    _qb_password = ""
    _qb_ssl = False
    _season_dir_fmt = "Season {season}"
    _download_when_s0_unavailable = False  # M9：S0 不可用时是否仍先下载
    _search_budget_seconds = 180           # M12：单资源搜索预算
    _managed_subs: list = []  # 旧配置兼容（迁移后以 _resources 为准）
    _onlyonce = False
    # H5：运行锁类级共享（跨实例防并发）；其余状态 init 时实例化
    # （类级空值仅作 init 前 get_form/get_page 的只读兜底）
    _run_lock = threading.Lock()
    # INV-08：records/pending/resources 读改写共享锁（跨实例串行，
    # API 与长跑 run_once 互斥；RLock 允许 API 内部嵌套调用）
    _data_lock = threading.RLock()
    _resources: list = []
    _event_buffer: list = []
    _specials_cache: dict = {}
    _qb_clients: dict = {}
    # v1.5.4：入库后精准刮削 + Emby 刷新
    _scrape_after_organize = True
    _emby_server = ""        # v1.5.5：选中的 MP 已配置媒体服务器 name
    _emby_url = ""           # v1.5.4 兼容：手动覆盖地址（新配置不用填）
    _emby_api_key = ""       # v1.5.4 兼容：手动覆盖 Key

    # ---------- 生命周期 ----------
    def init_plugin(self, config: Optional[dict] = None) -> None:
        # H5：实例级可变状态，不与类/其他实例共享
        if "_resources" not in self.__dict__:
            self._resources: list = []
        if "_event_buffer" not in self.__dict__:
            self._event_buffer: list = []
        if "_specials_cache" not in self.__dict__:
            self._specials_cache: dict = {}
        if "_qb_clients" not in self.__dict__:
            self._qb_clients: dict = {}
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._cron = config.get("cron") or "0 */6 * * *"
        self._download_dir = (config.get("download_dir") or "").strip()
        self._library_dir = (config.get("library_dir") or "").strip()
        self._second_link_dir = (config.get("second_link_dir") or "").strip()
        self._downloader = (config.get("downloader") or "").strip()
        self._use_tag = config.get("use_tag", True) is not False
        self._tag_name = (config.get("tag_name") or "VarietyResourceManager").strip()
        self._use_category = bool(config.get("use_category"))
        self._category_name = (config.get("category_name") or "综艺衍生").strip()
        self._qb_host = (config.get("qb_host") or "").strip()
        self._qb_port = str(config.get("qb_port") or "").strip()
        self._qb_username = (config.get("qb_username") or "").strip()
        self._qb_password = config.get("qb_password") or ""
        # v1.5.4：刮削/Emby 配置（默认开刮削；Emby 需显式配置才刷新）
        self._scrape_after_organize = config.get("scrape_after_organize", True) is not False
        self._emby_server = (config.get("emby_server") or "").strip()
        self._emby_url = (config.get("emby_url") or "").strip().rstrip("/")
        self._emby_api_key = (config.get("emby_api_key") or "").strip()
        self._qb_ssl = bool(config.get("qb_ssl"))
        self._season_dir_fmt = config.get("season_dir_fmt") or "Season {season}"
        # M8：非法季目录格式回退默认，不在整理时抛错/穿越。
        # safe_season_dir 对非法格式（含 ../、路径分隔、多个/无占位符的
        # 危险写法）会回退为 "Season 0"；用它与期望的干净格式比较即可，
        # 不再依赖易误读的三元表达式运算符优先级。
        if "{season}" not in self._season_dir_fmt or \
                safe_season_dir(self._season_dir_fmt, 0) != \
                self._season_dir_fmt.format(season=0).strip(" ."):
            logger.warning("综艺资源管理器：季目录格式非法，已回退 Season {season}")
            self._season_dir_fmt = "Season {season}"
        self._download_when_s0_unavailable = bool(
            config.get("download_when_s0_unavailable"))
        try:
            self._search_budget_seconds = max(
                10, int(config.get("search_budget_seconds") or 180))
        except (TypeError, ValueError):
            self._search_budget_seconds = 180
        self._managed_subs = []
        for x in config.get("managed_subs") or []:  # M3 防御
            try:
                self._managed_subs.append(int(x))
            except (TypeError, ValueError):
                continue
        self._load_resources(config)
        self._apply_keyword_form(config)
        self._onlyonce = bool(config.get("onlyonce"))
        if self._onlyonce:
            self._onlyonce = False
            self.update_config({**config, "onlyonce": False})
            if self.get_state():
                self.run_once()
        self._register_chain_events()
        try:
            placeholder_guard.install()
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：安装占位刮削保护失败 {err}")

    def get_state(self) -> bool:
        # v1.5.3 入库根目录下沉到每资源：任一启用资源有入库目录
        # （或旧全局目录兼容）即可运行
        has_library = bool(self._library_dir) or any(
            r.get("library_dir") for r in self._resources
            if r.get("enabled", True))
        return bool(self._enabled and self._download_dir and has_library)

    def stop_service(self) -> None:
        # v1.13.0：热重载/停用前摘除链式事件 handler，避免重复 reload 累积。
        try:
            self._unregister_chain_events()
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：注销整理链式事件失败 {err}")
        try:
            placeholder_guard.uninstall()
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：卸载占位刮削保护失败 {err}")

    # ---------- v1.13.0：本地编排契约 / 快照 / 单写者事件 ----------
    def _contracts_store(self) -> dict:
        store = self.get_data("canonical_contracts") or {}
        return dict(store) if isinstance(store, dict) else {}

    def _contract_for_resource(self, res: Optional[dict]) -> Optional[dict]:
        """找受管订阅的本地契约；无契约=未受管（保持旧行为）。"""
        if not isinstance(res, dict):
            return None
        store = self._contracts_store()
        for key in (str(res.get("key") or ""), str(res.get("sub_id") or "")):
            if key and key in store:
                contract = canonical.normalize_contract(store.get(key))
                if contract:
                    return contract
        for raw in store.values():
            contract = canonical.normalize_contract(raw)
            if not contract:
                continue
            if res.get("sub_id") is not None \
                    and str(contract.get("sub_id")) == str(res.get("sub_id")):
                return contract
            if res.get("key") and contract.get("key") == str(res.get("key")):
                return contract
        return None

    def _is_contract_managed(self, res: Optional[dict]) -> bool:
        return self._contract_for_resource(res) is not None

    def _save_contract(self, contract: dict) -> dict:
        key = str(contract.get("key") or contract.get("sub_id") or "")
        store = self._contracts_store()
        store[key] = contract
        self.save_data("canonical_contracts", store)
        return contract

    # v1.15.0：大面积标题变更「保留现状」确认（ack）存取
    def _contract_title_acks(self) -> dict:
        acks = self.get_data("contract_title_acks") or {}
        return dict(acks) if isinstance(acks, dict) else {}

    @staticmethod
    def _contract_identity(contract: Optional[dict],
                           fallback: str = "") -> str:
        contract = contract or {}
        return str(contract.get("key") or contract.get("sub_id")
                   or fallback or "")

    def _title_ack_for(self, contract: Optional[dict],
                       res: Optional[dict] = None) -> dict:
        acks = self._contract_title_acks()
        wants = []
        for value in (self._contract_identity(contract),
                      (res or {}).get("key"),
                      (contract or {}).get("sub_id"),
                      (res or {}).get("sub_id")):
            if value is not None and str(value).strip():
                wants.append(str(value).strip())
        for want in wants:
            ack = acks.get(want)
            if isinstance(ack, dict):
                return dict(ack)
        for ack in acks.values():
            if isinstance(ack, dict) and str(
                    ack.get("contract_key") or "") in wants:
                return dict(ack)
        return {}

    def _save_title_ack(self, contract_key: str, ack: dict) -> dict:
        key = str(contract_key or "")
        acks = self._contract_title_acks()
        acks[key] = ack
        self.save_data("contract_title_acks", acks)
        return ack

    def _clear_title_ack(self, contract_key: str,
                         contract: Optional[dict] = None) -> None:
        keys = {str(contract_key or "")}
        if contract:
            keys.add(self._contract_identity(contract))
        acks = self._contract_title_acks()
        changed = False
        for key in list(acks):
            ack = acks.get(key)
            if str(key) in keys or (isinstance(ack, dict)
                                    and (str(ack.get("contract_key") or "")
                                         in keys
                                         or str(ack.get("contract_key") or "")
                                         == self._contract_identity(contract))):
                acks.pop(key, None)
                changed = True
        if changed:
            self.save_data("contract_title_acks", acks)

    def _resolve_contract_target(self, sub_id: str = "", key: str = ""
                                 ) -> tuple[Optional[dict], Optional[dict]]:
        res = self._find_resource(sub_id=sub_id, key=key)
        contract = self._contract_for_resource(res) if res else None
        if contract is None:
            store = self._contracts_store()
            for want in (key, sub_id):
                if want and str(want) in store:
                    contract = canonical.normalize_contract(store[str(want)])
                    if contract:
                        break
            if contract is None:
                wants = {str(x) for x in (key, sub_id) if x not in (None, "")}
                for raw in store.values():
                    candidate = canonical.normalize_contract(raw)
                    if not candidate:
                        continue
                    ids = {str(candidate.get("key") or ""),
                           str(candidate.get("sub_id") or "")}
                    if wants & ids:
                        contract = candidate
                        break
        return res, contract

    def _snapshot_season(self, tmdb_id, season: int, episodes: list,
                         now: Optional[int] = None) -> tuple[dict, bool]:
        """读取 TMDB 季数据时记录 (fetched_at, content_hash, snapshot)。

        同内容签名不落盘（幂等）；返回 (有效快照, 是否发生写入)。
        """
        snap = canonical.build_tmdb_snapshot(tmdb_id, season, episodes, now=now)
        store = self.get_data("tmdb_snapshots") or {}
        new_store, changed = canonical.store_snapshot(store, snap)
        if changed:
            self.save_data("tmdb_snapshots", new_store)
        key = canonical.snapshot_key(tmdb_id, season)
        return (new_store or {}).get(key) or snap, changed

    def _contract_drift_status(self, res: dict, contract: dict,
                               refresh: bool = True):
        """当前 TMDB（main 季 + 契约含 S0 时 S0）vs 契约的漂移判定。"""
        tmdb_id = res.get("tmdb_id") or contract.get("tmdb_id")
        if not tmdb_id:
            return None, [], "资源未绑定 TMDB ID"
        main_season = int(res.get("season") or contract.get("season") or 1)
        seasons = [main_season]
        if any(int(e.get("season") or 0) == 0
               for e in contract.get("entries") or []):
            seasons.append(0)
        snaps = []
        for sn in seasons:
            episodes = self._tmdb_season_episodes(
                int(tmdb_id), int(sn), bool(refresh))
            if not episodes:
                if sn == main_season:
                    return None, snaps, (
                        f"TMDB 第 {sn} 季无集列表（未收录或网络不可用）")
                continue
            snap, _changed = self._snapshot_season(
                int(tmdb_id), int(sn), episodes)
            snaps.append(snap)
        return canonical.detect_drift(
            contract, snaps,
            title_ack=self._title_ack_for(contract, res)), snaps, ""

    def _contract_entries_from_tmdb(self, res: dict,
                                    contract: Optional[dict] = None,
                                    refresh: bool = True) -> list[dict]:
        """人工确认新契约版本时的候选条目（来自当前 TMDB 快照）。"""
        tmdb_id = res.get("tmdb_id") or (contract or {}).get("tmdb_id")
        if not tmdb_id:
            return []
        season = int(res.get("season") or (contract or {}).get("season") or 1)
        show = res.get("title") or (contract or {}).get("show") or ""
        year = res.get("year") or (contract or {}).get("year") or ""
        fmt = self._season_dir_fmt
        entries = []
        main_eps = self._tmdb_season_episodes(int(tmdb_id), season, refresh)
        entries += canonical.entries_from_tmdb_episodes(
            main_eps, content_season=season, target_season=season,
            show=show, year=year, season_dir_fmt=fmt)
        s0_eps = self._tmdb_season_episodes(int(tmdb_id), 0, refresh)
        entries += canonical.entries_from_tmdb_episodes(
            s0_eps, content_season=season, target_season=0,
            show=show, year=year, season_dir_fmt=fmt)
        # 同内容键去重（保留先出现的一条）
        seen = set()
        unique = []
        for entry in entries:
            key = tuple(entry.get("content_key") or [])
            if key in seen:
                continue
            seen.add(key)
            unique.append(entry)
        return unique

    def _stage_unmatched_file(self, res: Optional[dict], path: str,
                              reason: str = "", info=None) -> bool:
        staging = self.get_data("staging") or []
        res_key = str((res or {}).get("key") or (res or {}).get("sub_id") or "")
        new_staging, changed = canonical.stage_unmatched(
            staging, res_key, str(path or ""), reason, info)
        if changed:
            self.save_data("staging", new_staging)
        return changed

    @staticmethod
    def _ev_get(obj, name: str, default=None):
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    @staticmethod
    def _ev_set(obj, name: str, value) -> None:
        if isinstance(obj, dict):
            obj[name] = value
        else:
            setattr(obj, name, value)

    def _chain_event_handlers(self):
        return (
            (ChainEventType.TransferIntercept, self._on_transfer_intercept),
            (ChainEventType.TransferRenameBuild, self._on_transfer_rename_build),
            (ChainEventType.TransferRename, self._on_transfer_rename),
        )

    def _unregister_chain_events(self) -> None:
        global _CHAIN_EVENT_OWNER
        # 若已有更新实例接管事件，旧实例 stop 不得误摘新实例的 handler。
        if _CHAIN_EVENT_OWNER is not None and _CHAIN_EVENT_OWNER is not self:
            self._events_registered = False
            return
        remover = getattr(eventmanager, "remove_event_listener", None)
        disabler = getattr(eventmanager, "disable_event_handler", None)
        if callable(remover):
            for ev_type, handler in self._chain_event_handlers():
                try:
                    remover(ev_type, handler)
                except Exception:  # noqa: BLE001
                    pass
        elif callable(disabler):
            for _ev_type, handler in self._chain_event_handlers():
                try:
                    disabler(handler)
                except Exception:  # noqa: BLE001
                    pass
        self._events_registered = False
        if _CHAIN_EVENT_OWNER is self:
            _CHAIN_EVENT_OWNER = None

    def _register_chain_events(self) -> None:
        global _CHAIN_EVENT_OWNER
        if getattr(self, "_events_registered", False) and \
                _CHAIN_EVENT_OWNER is self:
            return
        try:
            remover = getattr(eventmanager, "remove_event_listener", None)
            for ev_type, handler in self._chain_event_handlers():
                # 重复 reload 时先移除同标识旧 handler（eventmanager 按
                # module+class+method 标识），即使宿主实现是追加也不累积。
                if callable(remover):
                    try:
                        remover(ev_type, handler)
                    except Exception:  # noqa: BLE001
                        pass
                eventmanager.register(ev_type)(handler)
            self._events_registered = True
            _CHAIN_EVENT_OWNER = self
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：注册整理链式事件失败 {err}")

    def _resolve_transfer_event(self, data, filename: str = "",
                                show_hint: str = ""):
        """仅当目标是受管剧集且文件名能解析唯一 content_key 时返回契约条目。

        未命中/歧义/非受管媒体一律返回 None（调用方必须原样放行）。
        """
        contracts = [canonical.normalize_contract(c)
                     for c in self._contracts_store().values()]
        contracts = [c for c in contracts if c]
        if not contracts or data is None:
            return None
        title = str(show_hint or "").strip()
        if not title:
            media = self._ev_get(data, "mediainfo")
            if media is not None:
                title = str(self._ev_get(media, "title")
                            or self._ev_get(media, "name") or "").strip()
        if not title:
            rename_dict = self._ev_get(data, "rename_dict")
            if isinstance(rename_dict, dict):
                title = str(rename_dict.get("title") or "").strip()
        target_path = str(self._ev_get(data, "target_path")
                          or self._ev_get(data, "path") or "")
        if not filename:
            src = str(self._ev_get(data, "source_path") or "")
            if not src:
                item = (self._ev_get(data, "source_item")
                        or self._ev_get(data, "fileitem"))
                if item is not None:
                    src = str(self._ev_get(item, "path")
                              or self._ev_get(item, "name") or "")
            filename = src or target_path
        if not filename:
            return None
        matched = []
        for contract in contracts:
            show = str(contract.get("show") or contract.get("title") or "")
            if not show:
                continue
            if (title and show == title) \
                    or (target_path and show in target_path) \
                    or (show in filename):
                matched.append(contract)
        if len(matched) != 1:
            return None
        contract = matched[0]
        default_season = contract.get("season") or 1
        entry = canonical.resolve_contract_target(
            contract, filename, default_season=default_season)
        if entry is None and target_path:
            entry = canonical.resolve_contract_target(
                contract, target_path, default_season=default_season)
        if entry is None:
            return None
        return contract, entry

    def _on_transfer_intercept(self, event) -> None:
        """TransferIntercept：受管目标与契约不符时熔断；其余原样放行。"""
        try:
            if not getattr(self, "_enabled", False):
                return
            data = getattr(event, "event_data", None)
            if data is None or self._ev_get(data, "cancel"):
                return
            resolved = self._resolve_transfer_event(data)
            if not resolved:
                return  # 非受管/未命中/歧义：绝不影响其他媒体
            _contract, entry = resolved
            target_path = str(self._ev_get(data, "target_path") or "")
            expected = Path(entry.get("rel_path") or "").name
            actual = Path(target_path).name if target_path else ""
            # 忽略扩展名，仅按文件名主体（集号/标题）判定；转码 .mkv→.mp4
            # 不应熔断合法入库，真正的集号/标题不符仍取消。
            expected_stem = Path(expected).stem if expected else ""
            actual_stem = Path(actual).stem if actual else ""
            if expected_stem and actual_stem \
                    and expected_stem != actual_stem:
                self._ev_set(data, "cancel", True)
                self._ev_set(data, "source", "VarietyResourceManager")
                self._ev_set(
                    data, "reason",
                    f"受管契约目标 S{int(entry.get('season') or 0):02d}"
                    f"E{int(entry.get('episode') or 0):02d} 应为 {expected}，"
                    f"实际 {actual}（单写者熔断）")
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TransferIntercept 处理失败 {err}")

    def _on_transfer_rename_build(self, event) -> None:
        """TransferRenameBuild：命中受管契约时把契约目标写进 rename_dict。"""
        try:
            if not getattr(self, "_enabled", False):
                return
            data = getattr(event, "event_data", None)
            if data is None:
                return
            rename_dict = self._ev_get(data, "rename_dict")
            if not isinstance(rename_dict, dict):
                return
            resolved = self._resolve_transfer_event(data)
            if not resolved:
                return
            _contract, entry = resolved
            season = int(entry.get("season") or 0)
            rename_dict["season"] = season
            rename_dict["season_fmt"] = f"S{season:02d}"
            rename_dict["episode"] = int(entry.get("episode") or 0)
            rename_dict["episode_title"] = entry.get("title") or ""
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TransferRenameBuild 处理失败 {err}")

    def _on_transfer_rename(self, event) -> None:
        """TransferRename：命中受管契约时按契约 rel_path 修正渲染结果。"""
        try:
            if not getattr(self, "_enabled", False):
                return
            data = getattr(event, "event_data", None)
            if data is None:
                return
            resolved = self._resolve_transfer_event(data)
            if not resolved:
                return
            _contract, entry = resolved
            rel = str(entry.get("rel_path") or "").strip()
            if not rel:
                return
            expected = Path(rel).name
            current = str(self._ev_get(data, "render_str") or "")
            if not current:
                return
            current_parent = Path(current).parent
            expected_str = str(current_parent / expected) \
                if str(current_parent) not in ("", ".") else expected
            if current != expected_str:
                self._ev_set(data, "updated", True)
                self._ev_set(data, "updated_str", expected_str)
                self._ev_set(data, "source", "VarietyResourceManager")
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TransferRename 处理失败 {err}")

    # ---------- 纳入管理资源 ----------
    def _subs_by_id(self) -> tuple[dict, bool]:
        """返回 (订阅字典, 读取是否成功)；失败时调用方不得固化迁移（M3）。"""
        result = {}
        try:
            for sub in self._tv_subscribes():
                tmdb_id = None
                if str(getattr(sub, "media_source", "")) in (
                        "themoviedb", "MediaSource.TMDB"):
                    try:
                        tmdb_id = int(sub.media_id)
                    except (TypeError, ValueError):
                        tmdb_id = None
                result[sub.id] = {
                    "title": sub.name, "year": str(getattr(sub, "year", "") or ""),
                    "season": getattr(sub, "season", None) or 1,
                    "keyword": getattr(sub, "keyword", "") or "",
                    "tmdb_id": tmdb_id,
                    "sites": getattr(sub, "sites", None) or None,
                    "sub_rules": extract_subscription_rules(sub),
                    "downloader": getattr(sub, "downloader", "") or ""}
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：读取订阅失败 {err}")
            return result, False
        return result, True

    def _load_resources(self, config: dict) -> None:
        """加载纳入管理资源，持久化到插件数据（v1.8.0 单一数据源）。

        资源只由数据页 API（/resources/add|update|delete）维护，权威数据
        存于 get_data("managed_resources")。配置页仅基础设置，不含任何
        资源字段。老版本遗留的 managed_subs / res_* / add_* 字段只在
        升级首次加载时迁移一次，随后由 _cleaned_config 从配置里永久清除，
        避免用户修改基础设置保存时被旧快照复活/误删。
        """
        stored = self.get_data("managed_resources")
        subs, subs_ok = self._subs_by_id()
        # 是否携带老表单字段（一次性迁移信号）
        legacy_form = ("managed_subs" in config or _is_new_manage_form(config)
                       or any(k.startswith("res_") for k in config))
        if stored is None:
            if not subs_ok:
                # M3：订阅读取失败时不迁移不落盘，下次 init 重试
                logger.warning("综艺资源管理器：订阅读取失败，迁移暂缓")
                self._resources = []
                return
            # 首次：旧 managed_subs + rules JSON 迁移（空=全部展开）
            resources = migrate_legacy(self._managed_subs,
                                       config.get("rules_text"), subs)
        else:
            resources = [normalize_resource(r) for r in stored]
            # v1.8.0：管理资源由数据页 API 维护；老字段仅一次性回写
            if legacy_form:
                if _is_new_manage_form(config):
                    resources = apply_manage_form(resources, config)
                else:
                    synced = sync_managed_form(resources, subs, config) \
                        if subs_ok else None
                    resources = synced if synced is not None else \
                        apply_form_values(resources, config)
                self._maybe_add_resource(config, resources, subs)
        # 刷新订阅源资源的标题/季/tmdb 与订阅规则快照（保留用户规则/清晰度）
        for r in resources:
            if r["source"] == "sub" and r["sub_id"] in subs:
                info = subs[r["sub_id"]]
                r["title"] = info["title"] or r["title"]
                r["year"] = info["year"] or r["year"]
                r["tmdb_id"] = info["tmdb_id"] or r["tmdb_id"]
                r["sites"] = info["sites"]
                r["sub_rules"] = info.get("sub_rules") or r.get("sub_rules") or {}
                if not r["downloader"]:
                    r["downloader"] = info["downloader"]
        # v1.8.0：入库根目录以配置页全局项为准，不再把全局值复制进每个资源。
        # 旧版本复制过的 library_dir 仅作为全局值为空时的兼容回退，
        # 否则用户改了全局目录后会被资源里的旧副本盖掉。
        self._resources = resources
        self.save_data("managed_resources", resources)
        cleaned = _cleaned_config(config, resources)
        if cleaned != config or stored is None:
            self.update_config(cleaned)

    def _apply_keyword_form(self, config: dict) -> None:
        """v1.10.0：把配置页面「每剧关键字」文本框同步到资源。

        PageRender 数据页不能放输入框（无 model 绑定），所以手动关键字
        输入走配置表单：get_form 为每个资源生成 include/exclude 两个
        文本框并把展示值写进 kw_form_snapshot；保存后本方法只应用
        「与上次展示值不同」的字段，避免旧快照覆盖数据页上的改动。
        """
        try:
            snapshot = self.get_data("kw_form_snapshot") or {}
            resources, new_snapshot, changed = apply_keyword_form(
                self._resources, config or {}, snapshot)
            # v1.12.0：S0 候选项勾选（与手动输入合并）
            pick_snap = self.get_data("kw_pick_snapshot") or {}
            resources, new_pick_snap, pick_changed = apply_keyword_picks(
                resources, config or {}, pick_snap)
            changed = changed or pick_changed
            if changed:
                self._resources = resources
                self.save_data("managed_resources", resources)
                logger.info("综艺资源管理器：已应用配置页的关键字设置")
            if new_snapshot != snapshot:
                self.save_data("kw_form_snapshot", new_snapshot)
            if new_pick_snap != pick_snap:
                self.save_data("kw_pick_snapshot", new_pick_snap)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：应用手动关键字失败 {err}")

    def _maybe_add_resource(self, config: dict, resources: list,
                            subs: Optional[dict] = None) -> bool:
        """保存时添加：订阅下拉 / TMDB 搜索（名字或 ID）/ 旧字段兼容。

        返回 True 表示有添加字段被消费（调用方清空，防重复添加）。
        """
        add_sub = config.get("add_sub_id")
        query = str(config.get("add_tmdb_query") or "").strip()
        keyword = (config.get("add_keyword") or "").strip()
        title = (config.get("add_title") or "").strip()
        tmdb_id = str(config.get("add_tmdb_id") or "").strip()
        if not (add_sub or query or keyword or title or tmdb_id):
            return False
        season = config.get("add_season") or 1
        found = None
        if add_sub:
            try:
                sub_id = int(add_sub)
            except (TypeError, ValueError):
                sub_id = None
            info = (subs or {}).get(sub_id) if sub_id else None
            if info:
                found = migrate_legacy([sub_id], None,
                                       {sub_id: info})[0]
            else:
                logger.warning("综艺资源管理器：所选订阅不存在，未添加")
                return True
        elif query.isdigit():
            hits = self._search_media(query)
            hit = next((h for h in hits
                        if h.get("tmdb_id") == int(query)), None)
            found = hit or {"tmdb_id": int(query),
                            "title": self._tmdb_title_by_id(int(query))
                            or f"TMDB {query}", "year": ""}
            if found["title"].startswith("TMDB "):
                logger.warning(
                    f"综艺资源管理器：TMDB {query} 标题未查到，"
                    "请在资源面板填搜索词")
        elif query or keyword:
            hits = self._search_media(query or keyword)
            if hits:
                found = hits[0]
            else:
                logger.warning(
                    f"综艺资源管理器：搜索「{query or keyword}」"
                    "无结果，未添加")
                return True
        elif tmdb_id.isdigit():
            found = {"tmdb_id": int(tmdb_id), "title": title,
                     "year": str(config.get("add_year") or "")}
        else:
            found = {"tmdb_id": None, "title": title,
                     "year": str(config.get("add_year") or "")}
        if not found.get("title"):
            return True
        res = normalize_resource({**found, "season":
                                  found.get("season") or season})
        if any(r["key"] == res["key"] for r in resources):
            logger.info(f"综艺资源管理器：{res['title']} 已在管理中")
            return True
        resources.append(res)
        logger.info(f"综艺资源管理器：已添加管理资源 {res['title']}")
        return True

    def _tmdb_title_by_id(self, tmdb_id: int) -> str:
        """按 TMDB ID 查剧名（防御式多入口），失败返回空。"""
        try:
            from app.modules.themoviedb.tmdbapi import TmdbApi
            api = TmdbApi()
            for name in ("get_tv_detail", "tv_detail", "get_detail"):
                fn = getattr(api, name, None)
                if not fn:
                    continue
                try:
                    raw = fn(tmdb_id) or {}
                except TypeError:
                    raw = fn(tmdbid=tmdb_id) or {}
                get = (lambda k: raw.get(k)) if isinstance(raw, dict) \
                    else (lambda k: getattr(raw, k, None))
                title = get("name") or get("title") or \
                    get("original_name")
                if title:
                    return str(title)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TMDB ID 查标题失败 {err}")
        return ""

    def _search_media(self, keyword: str) -> list[dict]:
        """TMDB 剧集搜索（防御式多入口），返回 [{tmdb_id,title,year}]。"""
        candidates = []
        try:
            from app.chain.media import MediaChain
            chain = MediaChain()
            for name in ("search_medias", "search_media", "search"):
                fn = getattr(chain, name, None)
                if fn:
                    try:
                        candidates = fn(keyword) or []
                    except TypeError:
                        candidates = fn(title=keyword) or []
                    if candidates:
                        break
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：MediaChain 搜索失败 {err}")
        if not candidates:
            try:
                from app.modules.themoviedb.tmdbapi import TmdbApi
                api = TmdbApi()
                for name in ("search_tv", "search_multi", "search"):
                    fn = getattr(api, name, None)
                    if fn:
                        raw = fn(keyword) or []
                        candidates = raw.get("results") if isinstance(raw, dict) else raw
                        if candidates:
                            break
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：TmdbApi 搜索失败 {err}")
        results = []
        for item in candidates or []:
            get = (lambda k, d=None: item.get(k, d)) if isinstance(item, dict)                 else (lambda k, d=None: getattr(item, k, d))
            media_type = str(get("media_type") or get("type") or "")
            if media_type and media_type not in ("tv", "电视剧", "MediaType.TV"):
                continue
            tmdb_id = get("tmdb_id") or get("id") or get("media_id")
            title = get("title") or get("name") or get("original_title")
            date = str(get("first_air_date") or get("release_date")
                       or get("year") or "")
            if title:
                try:
                    tmdb_id = int(tmdb_id) if tmdb_id else None
                except (TypeError, ValueError):
                    tmdb_id = None
                results.append({"tmdb_id": tmdb_id,
                                "title": str(title),
                                "year": clean_year(date)})
        return results

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return [{"cmd": "/variety_run", "event": EventType.PluginAction,
                 "desc": "执行综艺资源管理器", "category": "插件命令",
                 "data": {"action": "variety_run"}}]

    @eventmanager.register(EventType.PluginAction)
    def _on_command(self, event: Event) -> None:
        if (event.event_data or {}).get("action") == "variety_run" and self.get_state():
            self.run_once()

    def get_service(self) -> list[dict[str, Any]]:
        if not self.get_state():
            return []
        minutes = parse_interval_minutes(self._cron)
        if minutes:
            from apscheduler.triggers.interval import IntervalTrigger
            trigger = IntervalTrigger(minutes=minutes)
        else:
            trigger = CronTrigger.from_crontab(self._cron)
        return [{"id": "VarietyResourceManager.Run", "name": "综艺资源管理器定时运行",
                 "trigger": trigger,
                 "func": self.run_once, "kwargs": {}}]

    # ---------- 宿主数据 ----------
    def _tv_subscribes(self) -> list:
        try:
            from app.db.oper.subscribe import SubscribeOper
        except ImportError:  # 旧路径兼容
            from app.db.subscribe_oper import SubscribeOper  # type: ignore
        subs = SubscribeOper().list() or []
        return [s for s in subs if str(getattr(s, "type", "")) == MediaType.TV.value]

    def _tmdb_specials(self, tmdb_id: int) -> list[TmdbEpisode]:
        """TMDB Season 0 集列表（稀疏编号，绝不顺序猜号）。

        M9：TmdbChain 失败/为空时兜底 TmdbApi.get_tv_season_detail。
        """
        raw: list = []
        try:
            from app.chain.tmdb import TmdbChain
            raw = TmdbChain().tmdb_episodes(tmdbid=tmdb_id, season=0) or []
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TmdbChain 取 S0 失败 {err}")
        if not raw:
            try:
                from app.modules.themoviedb.tmdbapi import TmdbApi
                detail = TmdbApi().get_tv_season_detail(tmdb_id, 0) or {}
                raw = (detail.get("episodes") if isinstance(detail, dict)
                       else getattr(detail, "episodes", None)) or []
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：TmdbApi 取 S0 失败 {err}")
        episodes = []
        for ep in raw:
            get = (lambda k, d=None: ep.get(k, d)) if isinstance(ep, dict) \
                else (lambda k, d=None: getattr(ep, k, d))
            num = get("episode_number")
            if num is None:
                continue
            try:
                num = int(num)
            except (TypeError, ValueError):
                continue
            episodes.append(TmdbEpisode(episode_number=num,
                                        name=str(get("name") or ""),
                                        season_number=0,
                                        air_date=str(get("air_date") or "")))
        return episodes

    # ---------- 活动事件 ----------
    def _emit(self, event_type: str, res: Optional[dict] = None,
              title: str = "", detail: str = "",
              stats: Optional[dict] = None) -> None:
        self._event_buffer.append(
            make_event(event_type, res, title, detail, stats))

    def _flush_events(self) -> None:
        if self._event_buffer:
            events = append_events(self.get_data("events") or [],
                                   self._event_buffer)
            self.save_data("events", events)
            self._event_buffer = []

    def _specials_for(self, res: dict) -> list[TmdbEpisode]:
        tmdb_id = res.get("tmdb_id")
        if not tmdb_id:
            return []
        if tmdb_id not in self._specials_cache:
            self._specials_cache[tmdb_id] = self._tmdb_specials(tmdb_id)
            if self._specials_cache[tmdb_id]:
                self._save_s0_cache(tmdb_id,
                                    self._specials_cache[tmdb_id])
        episodes = self._specials_cache[tmdb_id]
        if episodes:  # 应入库总数先攒内存，run_once 末尾统一落盘（M10）
            if "_s0_totals_pending" not in self.__dict__:
                self._s0_totals_pending: dict = {}
            self._s0_totals_pending[res["key"]] = s0_target_total(
                episodes, res["include"], res["exclude"], res.get("season"))
        return episodes

    # S0 集列表持久缓存：数据页打开时不必每次回源 TMDB，
    # TMDB 不可用时也能用上次缓存展示集列表（v1.5.1）
    _S0_CACHE_TTL = 24 * 3600

    def _save_s0_cache(self, tmdb_id: int,
                       episodes: list[TmdbEpisode]) -> None:
        if getattr(self, "_suppress_s0_cache_write", False):
            return
        try:
            cache = self.get_data("s0_cache") or {}
            cache[str(tmdb_id)] = {
                "ts": int(time.time()),
                "episodes": [{"episode_number": e.episode_number,
                              "name": e.name, "air_date": e.air_date}
                             for e in episodes]}
            self.save_data("s0_cache", cache)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：S0 缓存落盘失败 {err}")

    def _specials_cached(self, res: dict) -> tuple[list[TmdbEpisode], bool]:
        """数据页用：内存→持久缓存（24h 内直接用）→回源刷新。

        返回 (集列表, 是否来自过期缓存/TMDB 不可用时的兜底)。
        无 tmdb_id 或回源失败且无缓存时返回 ([], True)。
        """
        tmdb_id = res.get("tmdb_id")
        if not tmdb_id:
            return [], True
        if self._specials_cache.get(tmdb_id):
            return self._specials_cache[tmdb_id], False
        cached = (self.get_data("s0_cache") or {}).get(str(tmdb_id)) or {}
        episodes = [TmdbEpisode(int(e["episode_number"]),
                                str(e.get("name") or ""), 0,
                                str(e.get("air_date") or ""))
                    for e in cached.get("episodes") or []
                    if e.get("episode_number") is not None]
        if episodes and time.time() - int(cached.get("ts") or 0) \
                < self._S0_CACHE_TTL:
            self._specials_cache[tmdb_id] = episodes
            return episodes, False
        fresh = self._tmdb_specials(tmdb_id)
        if fresh:
            self._specials_cache[tmdb_id] = fresh
            self._save_s0_cache(tmdb_id, fresh)
            return fresh, False
        return episodes, True  # 过期缓存兜底（可能为空）

    def _specials_available(self, res: dict) -> bool:
        """S0 是否可用（M9）：无 tmdb_id 视为不可用（只能待确认）。"""
        return bool(res.get("tmdb_id")) and bool(self._specials_for(res))

    def _keyword_candidates(self, res: dict) -> list[str]:
        """v1.12.0：从 TMDB Season 0 单集标题提取包含关键字候选。

        复用 _specials_cached 的 24h 持久缓存（内存→s0_cache→回源），
        避免每次打开配置页都打 TMDB；无 tmdb_id/拉取失败时回退预置词。
        """
        try:
            episodes, _stale = self._specials_cached(res)
            titles = [ep.name for ep in episodes if ep.name]
            return s0_keyword_candidates(titles)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：提取 S0 关键字候选失败 {err}")
            return s0_keyword_candidates([])

    # ---------- 主流程 ----------
    def run_once(self) -> None:
        if not self.get_state():
            return
        if not self._run_lock.acquire(blocking=False):  # H5 防并发
            logger.info("综艺资源管理器：已有一轮在运行，跳过本次")
            return
        self._data_lock.acquire()
        records: dict = {}
        pending: list = []
        records_loaded = False
        pending_loaded = False
        try:
            self._specials_cache = {}
            self._s0_totals_pending = {}
            try:
                records = self.get_data("records") or {}
                records_loaded = True
                pending = self.get_data("pending") or []
                pending_loaded = True
            except Exception as err:  # noqa: BLE001
                # INV-02：读取失败不可用空集合覆盖既有存储
                logger.error(f"综艺资源管理器：读取 records/pending 失败，跳过本轮 {err}")
                return
            # M11：历史记录里的 page_url 可能含 passkey，清除不落盘
            for record in list(records.values()) + list(pending):
                if isinstance(record, dict):
                    record.pop("page_url", None)
            run_stats = {"resources": 0, "candidates": 0, "downloaded_new": 0,
                         "pending_new": 0, "organized_new": 0}
            for res in self._resources:
                if not res.get("enabled", True):
                    continue
                run_stats["resources"] += 1
                try:
                    stats = self._process_resource(res, records, pending)
                    for k in ("candidates", "downloaded_new", "pending_new"):
                        run_stats[k] += stats.get(k, 0)
                except Exception as err:  # noqa: BLE001
                    logger.error(f"综艺资源管理器：处理资源 {res.get('title')} 失败 {err}")
                    self._emit("error", res, f"{res.get('title')} 处理失败", str(err))
            try:
                run_stats["organized_new"] = self._organize_downloaded(
                    records, pending)
            except Exception as err:  # noqa: BLE001
                logger.error(f"综艺资源管理器：整理阶段失败 {err}")
                self._emit("error", None, "整理阶段失败", str(err))
            try:
                self._backfill_contract_images(records)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：契约补图检查失败 {err}")
            self._emit("run", None, "运行一轮完成",
                       f"资源 {run_stats['resources']} 个 · 候选 {run_stats['candidates']} 项 · "
                       f"新下载 {run_stats['downloaded_new']} · 待确认 {run_stats['pending_new']} · "
                       f"新入库 {run_stats['organized_new']}", run_stats)
        finally:
            # H2：无论中途异常与否，记录/待确认/事件都落盘；
            # INV-02：只有成功读取的存储才允许写回，避免空值覆盖
            try:
                if records_loaded and records:
                    self.save_data("records", records)
                if pending_loaded:
                    self.save_data("pending", pending)
                totals_pending = getattr(self, "_s0_totals_pending", {})
                if totals_pending:
                    totals = self.get_data("s0_totals") or {}
                    totals.update(totals_pending)
                    self.save_data("s0_totals", totals)
                self._flush_events()
            except Exception as err:  # noqa: BLE001
                logger.error(f"综艺资源管理器：落盘失败 {err}")
            self._run_lock.release()
            self._data_lock.release()

    def _process_resource(self, res: dict, records: dict,
                          pending: list) -> dict:
        """单资源一轮搜索（M12 合并为一次搜索、本地过滤、带预算），
        同集多候选择优（M9），失败记录可重试（H1/H8）。"""
        from app.chain.search import SearchChain
        stats = {"candidates": 0, "related": 0, "matched": 0,
                 "downloaded_new": 0, "pending_new": 0, "exists": 0,
                 "failed": 0, "rules_skipped": 0,
                 "keywords": list(res["include"])}
        rule_params = build_subscription_filter_params(res)
        rule_groups = list((res.get("sub_rules") or {}).get("filter_groups") or [])
        base_keyword = res["keyword"] or res["title"]
        # v1.9.2：站点对「第4季」这种阿拉伯数字搜索常 0 条（实测彩虹岛），
        # 先搜中文数字「第四季」，空了再退阿拉伯数字
        variants = []
        if res.get("season"):
            variants = [season_label(res.get("season")),
                        f"第{res['season']}季"]
        keywords = []
        for suffix in variants or [""]:
            kw = f"{base_keyword} {suffix}".strip()
            if kw and kw not in keywords:
                keywords.append(kw)
        deadline = time.time() + self._search_budget_seconds
        # rule_groups=[] 关默认过滤，避免衍生资源被规则丢弃
        contexts = []
        queried: set[str] = set()

        def _search_one(query: str) -> list:
            if not query or query in queried:
                return []
            queried.add(query)
            try:
                return SearchChain().search_by_title(
                    title=query, sites=res.get("sites") or None,
                    mtype=MediaType.TV, rule_groups=rule_groups or []) or []
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    f"综艺资源管理器：{res.get('title')} 搜索 {query} 失败 {err}")
                return []

        # 基础查询：先中文季，空了再退阿拉伯季（原逻辑）
        for keyword in keywords:
            if time.time() > deadline:
                logger.warning(
                    f"综艺资源管理器：{res['title']} 搜索超预算，截断候选")
                break
            found = _search_one(keyword)
            if found:
                contexts.extend(found)
                break
        # v1.16.0：按 include 关键字补搜（单站 ~100 条截断时，S0 花絮/
        # 加更可能不在基础查询结果里），每个 include 词最多一组季变体，
        # 结果全部合并，后续由 seen_keys 去重；include 为空不额外查。
        season_suffixes = variants or [""]
        include_terms = [str(w).strip() for w in (res.get("include") or [])
                         if str(w).strip()]
        for term in include_terms:
            if time.time() > deadline:
                logger.warning(
                    f"综艺资源管理器：{res['title']} 搜索超预算，截断候选")
                break
            if any(term in kw for kw in keywords):
                continue  # 关键字已在基础查询里，跳过重复
            for suffix in season_suffixes:
                query = f"{base_keyword} {suffix} {term}".strip()
                if query in queried:
                    continue
                if time.time() > deadline:
                    logger.warning(
                        f"综艺资源管理器：{res['title']} 搜索超预算，截断候选")
                    break
                found = _search_one(query)
                if found:
                    contexts.extend(found)
                    break
        specials = self._specials_for(res) if res.get("tmdb_id") else []
        # v1.11.0：跨季去重清单（记录已入库 + 媒体库 S0/SN 实际文件）
        inventory = self._cross_season_inventory(res, records)
        # 收集候选并按目标集分组
        groups: dict = {}
        seen_keys = set()
        for ctx in contexts:
            if time.time() > deadline:
                logger.warning(f"综艺资源管理器：{res['title']} 搜索超预算，截断候选")
                break
            torrent = ctx.torrent_info
            if torrent is None:
                continue
            enclosure = getattr(torrent, "enclosure", "") or ""
            key = dedupe_key(torrent.site_name, torrent.title, torrent.size,
                             enclosure, magnet_hash(enclosure) or "")
            legacy_key = f"{torrent.site_name}|{torrent.title}|{torrent.size}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            # 旧去重键记录迁移到新键，避免重复下载
            if key not in records and legacy_key in records:
                records[key] = records.pop(legacy_key)
                records[key]["key"] = key
            stats["candidates"] += 1
            text = f"{torrent.title or ''} {torrent.description or ''}"
            if res["title"] not in text and base_keyword not in text:
                continue
            stats["related"] += 1
            if not match_include_exclude(text, res["include"], res["exclude"]):
                continue
            # v1.18.0：按订阅规则（包含/排除/质量/特效/音频）与本资源清晰度筛选
            if not subscription_rules_pass(torrent, rule_params):
                stats["rules_skipped"] += 1
                continue
            info = parse_extra(torrent.title or "", torrent.description or "")
            if info.season is None:
                info.season = res.get("season")
            # v1.9.2：规则定了默认季时只收该季候选，防别季整包混进来
            if res.get("season") and info.season and info.season != res["season"]:
                continue
            # v1.11.0：跨季去重——已有同期号+上下+类型的内容（S0 或 SN）不再下载
            if not info.collection and info.period is not None \
                    and info.extra_type and inventory_has(
                        inventory, info.period, info.part,
                        info.extra_type, season=res.get("season")):
                stats["exists"] += 1
                continue
            # v1.14.0：活跃记录内容意图去重——已有 downloading/pending_downloaded
            # 同内容（含无 s0_episode 的特别加更，兼容 加更/特别加更 字段差异）
            # 时，另一分辨率/另一 key 的种子不得重复下载。
            if not info.collection and info.period is not None \
                    and self._find_active_intent(res, records, info,
                                                 exclude_key=key) is not None:
                logger.info(
                    f"综艺资源管理器：{res['title']} 第{info.period}期"
                    f"{info.extra_type or ''} 已有下载中/待整理记录，"
                    f"跳过重复候选 {torrent.title}")
                stats["exists"] += 1
                continue
            # v1.12.3：整期多视频包——描述已枚举的组件（含上/下/加更/还有加更）
            # 全部在库存时跳过整个资源；只缺部分组件则进入选集，仅下载缺失组件
            if info.collection and pack_components_all_present(
                    torrent.description or "", res["include"],
                    res["exclude"], inventory,
                    season=res.get("season")):
                stats["exists"] += 1
                continue
            existing = records.get(key)
            if existing is not None:
                # H8：手动映射无 hash / 待确认无 hash → 本轮重新下载
                # H1：失败类状态退避后重试；其余状态跳过
                if existing.get("status") == "organized" or \
                        not should_retry(existing):
                    stats["exists"] += 1
                    continue
            # INV-10：matched 只计进入本轮处理的候选（已存在跳过不计入）
            stats["matched"] += 1
            episode = match_tmdb_special(specials, info) if specials else None
            if existing is not None and existing.get("s0_episode"):
                # 手动映射集号优先于自动匹配
                ep_num = existing["s0_episode"]
                episode = next((e for e in specials
                                if e.episode_number == ep_num), episode)
            group_id = (episode.episode_number if episode else
                        ("pending", info.period, info.part, info.extra_type,
                         info.collection))
            groups.setdefault(group_id, []).append(
                (candidate_score(torrent.seeders, torrent.size,
                                 torrent.title or ""), ctx, info, key,
                 episode))
        for group_id, candidates in groups.items():
            candidates.sort(key=lambda c: c[0], reverse=True)
            _, ctx, info, key, episode = candidates[0]
            stats["exists"] += len(candidates) - 1  # 择优落选不下载
            outcome = self._handle_candidate(res, ctx, info, key,
                                             records, pending, episode)
            if outcome == "downloading":
                stats["downloaded_new"] += 1
            elif outcome == "pending":
                # INV-10：pending_new 仅统计未下载的新待确认，避免与
                # downloaded_new 重复计数
                stats["pending_new"] += 1
            elif outcome == "pending_downloaded":
                stats["downloaded_new"] += 1
            elif outcome == "exists":
                stats["exists"] += 1
            elif outcome == "download_failed":
                stats["failed"] += 1
        explain_stats = dict(stats)
        if stats["exists"]:
            # why_none 的 matched 表示符合条件总数（含已存在跳过项）
            explain_stats["matched"] = stats["matched"] + stats["exists"]
        explanation = why_none(explain_stats)
        detail = (f"关键字 {'、'.join(res['include']) or '全部'} · 候选 {stats['candidates']} 项 · "
                  f"相关 {stats['related']} 项 · 符合条件 {stats['matched']} 项 · "
                  f"已存在/跳过 {stats['exists']} 项 · "
                  f"新下载 {stats['downloaded_new']} 项 · 待确认 {stats['pending_new']} 项")
        if explanation:
            detail += f"\n为什么没有下载：{explanation}"
        self._emit("search", res,
                   f"{res['title']} 搜索匹配"
                   + (f"（新下载 {stats['downloaded_new']}）"
                      if stats["downloaded_new"] else "（无可下载资源）"),
                   detail, stats)
        return stats

    def _handle_candidate(self, res: dict, ctx, info: ExtraInfo, key: str,
                          records: dict, pending: list,
                          episode=None) -> str:
        torrent = ctx.torrent_info
        tmdb_id = res.get("tmdb_id")
        self._active_records = records
        existing = records.get(key) or {}
        # INV-01：失败状态退避后重试，必须丢弃旧 hash/files，重新搜索下载
        retrying_failed = existing.get("status") in ("torrent_missing",
                                                     "download_failed")
        if retrying_failed:
            pending[:] = [p for p in pending if p.get("key") != key]
        if episode is None and existing.get("s0_episode"):
            ep_title = existing.get("ep_title") or ""
            episode = TmdbEpisode(existing["s0_episode"], ep_title)
        elif episode is None and tmdb_id:
            episode = match_tmdb_special(self._specials_for(res), info)
        s0_available = self._specials_available(res) if tmdb_id else False
        # 白名单拷贝种子字段，绝不保存/记录 site_cookie/passkey/page_url
        record = {
            **existing,
            "key": key, "sub_id": res["key"], "show": res["title"],
            "year": clean_year(res.get("year")),
            "download_dir": res.get("download_dir") or "",
            "library_dir": res.get("library_dir") or "",
            "downloader": self._downloader_name(res),
            "title": torrent.title, "description": torrent.description,
            "site_name": torrent.site_name, "size": torrent.size,
            "seeders": torrent.seeders,
            "season": info.season, "period": info.period,
            "part": info.part, "collection": bool(info.collection),
            "extra_type": info.extra_type, "tmdb_id": tmdb_id,
            # v1.9.2：整包（collection）只下选中的单个文件，包级匹配到的集号
            # 不代表真正下载的文件；集号留给逐文件拆分出的子记录
            "s0_episode": (existing.get("s0_episode") if info.collection
                           else (episode.episode_number if episode
                                 else existing.get("s0_episode"))),
            "ep_title": (existing.get("ep_title") if info.collection
                         else (episode.name if episode
                               else existing.get("ep_title"))),
            "status": "matched" if episode else "pending",
            "hash": None if retrying_failed else existing.get("hash"),
            "files": [] if retrying_failed else (existing.get("files") or []),
            "retry_count": int(existing.get("retry_count") or 0),
            "missing_rounds": 0,
            "created": existing.get("created") or int(time.time()),
        }
        if retrying_failed:
            record.pop("unresolved_files", None)
        record.pop("page_url", None)
        # 已入库/下载中同集跳过（合集逐文件拆分时不走此路）
        if episode is not None and not info.collection and any(
                r.get("key") != key and r.get("sub_id") == res["key"]
                and r.get("s0_episode") == episode.episode_number
                and r.get("status") in ("organized", "downloading")
                for r in records.values()):
            record["status"] = "exists"
            records[key] = record
            self._emit("exists", res,
                       f"{res['title']} S00E{episode.episode_number:02d} 已入库跳过",
                       f"源种子：{torrent.title}（{torrent.site_name}）")
            return "exists"
        # v1.12.3：整期多视频包，描述枚举组件全部已在库存 → 整包跳过
        if info.collection and pack_components_all_present(
                torrent.description or "", res.get("include") or [],
                res.get("exclude") or [],
                self._cross_season_inventory(res, records),
                season=res.get("season")):
            record["status"] = "exists"
            records[key] = record
            self._emit("exists", res,
                       f"{res['title']} 第{info.period}期整包组件已存在跳过",
                       f"源种子：{torrent.title}（{torrent.site_name}）\n"
                       "描述枚举的组件均已在库存，不重复下载整包。")
            return "exists"
        # v1.9.6：同季同期整包跨站去重（如馒头/彩虹岛同含第9期花絮特辑）：
        # 已有同季同期整包在下载/待整理/已入库时，别站的整包不再重复下载
        if info.collection and info.period is not None and any(
                r.get("key") != key and r.get("sub_id") == res["key"]
                and r.get("collection") and r.get("hash")
                and str(r.get("season") or "") == str(info.season or "")
                and str(r.get("period")) == str(info.period)
                and r.get("status") in ("downloading", "pending_downloaded",
                                        "organized")
                for r in records.values()):
            record["status"] = "exists"
            records[key] = record
            self._emit("exists", res,
                       f"{res['title']} 第{info.period}期整包已存在跳过",
                       f"源种子：{torrent.title}（{torrent.site_name}）\n"
                       "同季同期整包已有下载/入库记录，不重复下载。")
            return "exists"
        # v1.14.0：非整包同一内容意图已有活跃下载/待整理记录 → 跳过
        if not info.collection and info.period is not None and \
                self._find_active_intent(res, records, info,
                                         exclude_key=key) is not None:
            record["status"] = "exists"
            records[key] = record
            self._emit("exists", res,
                       f"{res['title']} 第{info.period}期"
                       f"{info.extra_type or ''} 已存在下载中/待整理记录跳过",
                       f"源种子：{torrent.title}（{torrent.site_name}）\n"
                       "同内容已有下载中/待整理记录（含不同分辨率），不重复下载。")
            return "exists"
        # M9：S0 不可用且未匹配时只记录不下载（可配置放行），避免盲目全量下载
        if episode is None and tmdb_id and not s0_available \
                and not self._download_when_s0_unavailable \
                and not record.get("hash"):
            record["status"] = "pending"
            records[key] = record
            if not any(p["key"] == key for p in pending):
                pending.append(record)
            self._emit("pending", res,
                       f"{res['title']} 第{info.period}期{info.extra_type or ''} 待确认",
                       "TMDB Season 0 暂不可用，仅记录不下载；"
                       "S0 恢复后下轮自动匹配下载（或配置放行先下载）。")
            return "pending"
        had_hash = bool(record.get("hash"))
        if not record.get("hash"):
            record["last_attempt"] = int(time.time())
            record["hash"] = self._download(res, ctx)
            if record["hash"] == "":
                # v1.9.2：整包里没有符合 include 规则的目标文件，任务已移除
                record["hash"] = None
                record["status"] = "no_target"
                records[key] = record
                self._emit("error", res,
                           f"{res['title']} 整包内没有目标文件",
                           f"源种子：{torrent.title}（{torrent.site_name}）\n"
                           "按 include 关键字 + TMDB S0 逐文件匹配后无可下载文件，"
                           "未下载整包。")
                return "no_target"
            if not record["hash"]:
                record["retry_count"] += 1
        # v1.10.0：仅本次真正新加种成功时发一次下载通知（防每轮重复）
        if record.get("hash") and not had_hash:
            self._notify_download(res, record, episode, info)
        if episode is None or info.collection:
            # 未匹配/合集：先下载到自有目录，整理时逐文件拆分或手动映射
            record["status"] = ("pending_downloaded" if record["hash"]
                                else "download_failed")
            records[key] = record
            if record["hash"]:
                if not any(p["key"] == key for p in pending):
                    pending.append(record)
                self._emit("pending", res,
                           f"{res['title']} 第{info.period}期{info.extra_type or ''} 待确认",
                           ("合集种子，下载完成后逐文件拆分匹配。\n"
                            if info.collection else
                            "未匹配 TMDB Season 0 集号，已先下载等待手动映射。\n")
                           + f"源种子：{torrent.title}（{torrent.site_name}）")
                return "pending_downloaded"
            self._emit("error", res,
                       f"{res['title']} 第{info.period}期{info.extra_type or ''} 下载提交失败",
                       f"源种子：{torrent.title}（{torrent.site_name}），"
                       f"第 {record['retry_count']} 次失败，退避后重试。")
            return "download_failed"
        record["status"] = "downloading" if record["hash"] else "download_failed"
        records[key] = record
        if record["hash"]:
            self._emit("download_added", res,
                       f"{res['title']} S00E{episode.episode_number:02d} 提交下载",
                       f"{episode.name}\n源种子：{torrent.title}（{torrent.site_name}）"
                       f"\nHash：{record['hash']}")
        else:
            self._emit("error", res,
                       f"{res['title']} S00E{episode.episode_number:02d} 下载提交失败",
                       f"源种子：{torrent.title}（{torrent.site_name}），"
                       f"第 {record['retry_count']} 次失败，退避后重试。")
        return record["status"]

    def _downloader_name(self, res: Optional[dict] = None) -> str:
        return self._downloader or ((res or {}).get("downloader") or "") \
            or "__manual__"

    # ---------- 通知（v1.10.0：对齐 MP 通知模板） ----------
    def _mp_render_notify(self, ctype: str, context: dict,
                          default_title: str,
                          default_text: str) -> tuple[str, str]:
        """按 MP 已配置的通知模板渲染 (标题, 正文)，失败回退内置文案。

        ctype 用 MP 通知模板键：downloadAdded / organizeSuccess。
        模板是 MP 系统配置里的 NotificationTemplates（字符串形式的 dict，
        正文/标题为 Jinja 模板）；本环境缺模块或渲染报错都不影响主流程。
        """
        try:
            from app.application.configuration import \
                get_configured_system_config
            from app.schemas.types import SystemConfigKey
            from app.application.messaging.message import TemplateHelper
            templates = get_configured_system_config().get(
                SystemConfigKey.NotificationTemplates) or {}
            tpl = templates.get(ctype)
            if tpl:
                rendered = TemplateHelper().render(tpl, **context)
                if isinstance(rendered, dict) and rendered.get("title") \
                        and rendered.get("text"):
                    return str(rendered["title"]), str(rendered["text"])
        except Exception as err:  # noqa: BLE001
            logger.warning(
                f"综艺资源管理器：MP 通知模板不可用，改用内置文案 {err}")
        return default_title, default_text

    def _notify_title_year(self, res: Optional[dict],
                           record: dict) -> str:
        """通知里的剧名 (年)，如「现在就出发 (2023)」。"""
        record = record or {}
        show = str(record.get("show") or (res or {}).get("title") or "").strip()
        year = str(record.get("year") or (res or {}).get("year") or "").strip()
        if show and year:
            return f"{show} ({year})"
        return show

    def _notify_download(self, res: Optional[dict], record: dict,
                         episode=None, info=None) -> None:
        """A1 下载通知（mtype=Download，ctype=downloadAdded）。

        仅在本次真正新加种成功时调用一次；复用 MP 通知模板变量
        title_year / season_episode / type / site_name / resource_term /
        size / torrent_title / seeders / file_count / total_size。
        """
        try:
            record = record or {}
            if episode is not None:
                season_episode = (
                    f"S00E{int(episode.episode_number):02d} "
                    f"{getattr(episode, 'name', '') or ''}").strip()
            elif getattr(info, "period", None):
                season_episode = (
                    f"第{getattr(info, 'period')}期"
                    f"{getattr(info, 'extra_type', '') or ''}").strip()
            else:
                season_episode = ""
            size = record.get("size")
            if record.get("collection") and record.get("hash"):
                # 整包只下选中文件：尽量按 qB 文件清单求和，失败回退种子大小
                try:
                    client = self._qb_client(
                        res, record.get("downloader") or "")
                    files = (client.torrent_files(record["hash"])
                             if client else [])
                    total = sum(int(f.get("size") or 0)
                                for f in (files or [])
                                if int(f.get("priority") or 0) > 0)
                    if total > 0:
                        size = total
                except Exception as err:  # noqa: BLE001
                    logger.warning(
                        f"综艺资源管理器：统计合集大小失败 {err}")
            size_text = format_size_text(size)
            term = resource_term_from_title(record.get("title") or "")
            title_year = self._notify_title_year(res, record)
            default_title = f"{title_year} {season_episode} 开始下载".strip()
            lines = []
            if record.get("site_name"):
                lines.append(f"站点：{record['site_name']}")
            if term:
                lines.append(f"质量：{term}")
            if size_text:
                lines.append(f"大小：{size_text}")
            if record.get("title"):
                lines.append(f"种子：{record['title']}")
            if record.get("seeders") not in (None, ""):
                lines.append(f"做种数：{record['seeders']}")
            default_text = "\n".join(lines)
            context = {
                "title_year": title_year,
                "season_episode": season_episode,
                "type": "电视剧",
                "site_name": record.get("site_name") or "",
                "resource_term": term,
                "size": size_text,
                "torrent_title": record.get("title") or "",
                "seeders": record.get("seeders") or "",
                "file_count": "",
                "total_size": "",
            }
            title, text = self._mp_render_notify(
                "downloadAdded", context, default_title, default_text)
            self.post_message(mtype=MessageType.Download,
                              title=title, text=text)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：下载通知发送失败 {err}")

    def _notify_organized(self, res: Optional[dict], record: dict,
                          new_entries: list) -> None:
        """A2 入库通知（mtype=Organize，ctype=organizeSuccess）。

        只在本次新硬链成功时发一次；res 可能为 None（资源已被移除但记录
        还在整理），所有字段都从 record/entry 兜底。
        """
        try:
            record = record or {}
            entries = [e for e in (new_entries or []) if e]
            if not entries:
                return
            labels = []
            for entry in entries:
                name = str(entry.get("ep_title") or "").strip()
                if not name:
                    try:
                        name = f"S00E{int(entry.get('s0_episode')):02d}"
                    except (TypeError, ValueError):
                        name = ""
                if name:
                    labels.append(name)
            if len(labels) > 3:
                season_episode = "、".join(labels[:3]) + f" 等{len(labels)}个"
            else:
                season_episode = "、".join(labels)
            total_bytes = 0
            for entry in entries:
                try:
                    total_bytes += os.stat(str(entry.get("dst") or "")).st_size
                except (OSError, ValueError):
                    continue
            size_text = format_size_text(total_bytes)
            term = resource_term_from_title(record.get("title") or "")
            title_year = self._notify_title_year(res, record)
            file_count = len(entries)
            default_title = f"{title_year} {season_episode} 已入库".strip()
            parts = ["类型：电视剧"]
            if term:
                parts.append(f"质量：{term}")
            parts.append(f"共{file_count}个文件")
            if size_text:
                parts.append(f"大小：{size_text}")
            default_text = "，".join(parts)
            context = {
                "title_year": title_year,
                "season_episode": season_episode,
                "type": "电视剧",
                "site_name": record.get("site_name") or "",
                "resource_term": term,
                "size": size_text,
                "torrent_title": record.get("title") or "",
                "seeders": record.get("seeders") or "",
                "file_count": file_count,
                "total_size": size_text,
            }
            title, text = self._mp_render_notify(
                "organizeSuccess", context, default_title, default_text)
            self.post_message(mtype=MessageType.Organize,
                              title=title, text=text)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：入库通知发送失败 {err}")

    # ---------- qB 直连（绕开 MP 下载链/历史） ----------
    def _contract_image_target(self, video: Path) -> Path:
        """受管单集图片目标：已有 .jpg / -thumb.jpg 视为已有图。"""
        for cand in (video.with_suffix(".jpg"),
                     video.with_name(video.stem + "-thumb.jpg")):
            if cand.is_file():
                return cand
        return video.with_suffix(".jpg")

    def _refresh_contract_still(self, entry: dict, tmdb_id: str) -> str:
        """快照 still_path 缺失/失效时，查单片 TMDB 单集详情并缓存最新 still。"""
        eid = entry.get("tmdb_episode_id")
        if eid is None:
            return ""
        key = str(eid)
        try:
            from app.modules.themoviedb.tmdbapi import TmdbApi
            detail = TmdbApi().get_tv_episode_detail(
                int(tmdb_id), int(entry.get("season") or 0),
                int(entry.get("episode") or 0)) or {}
            still = str(detail.get("still_path") or "").strip()
        except Exception as err:  # noqa: BLE001
            logger.warning(
                f"综艺资源管理器：刷新单集剧照失败 {entry.get('title')} {err}")
            return ""
        if still:
            stills = dict(self.get_data("contract_stills") or {})
            stills[key] = still
            try:
                self.save_data("contract_stills", stills)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：保存单集剧照缓存失败 {err}")
        return still

    def _resolve_contract_still(self, entry: dict, tmdb_id: str) -> str:
        """契约单集剧照解析：缓存/快照优先，空占位值允许刷新覆盖。"""
        eid = entry.get("tmdb_episode_id")
        if eid is None:
            return ""
        cached = str((self.get_data("contract_stills") or {})
                     .get(str(eid)) or "").strip()
        if cached:
            return cached
        snaps = self.get_data("tmdb_snapshots") or {}
        img = canonical.precise_image_lookup(snaps, entry)
        still = str((img or {}).get("still_path") or "").strip()
        if still:
            is_remote = still.startswith(("http://", "https://"))
            if is_remote or Path(still).is_file():
                return still
        return self._refresh_contract_still(entry, tmdb_id)

    def _ensure_contract_image(self, video: Path, entry: dict,
                               tmdb_id: str) -> bool:
        """缺图/标记为占位图时补下载；已有正式图默认不覆盖。

        占位图登记在插件数据 image_placeholders（路径 -> true）；没有实体占位图
        时 Emby 默认灰底不是文件，真图到位后直接写入 <base>.jpg。
        """
        if not video.exists():
            return False
        target = self._contract_image_target(video)
        placeholders = dict(self.get_data("image_placeholders") or {})
        if target.is_file() and str(target) not in placeholders:
            return False
        still = self._resolve_contract_still(entry, tmdb_id)
        retry = dict(self.get_data("contract_image_retry") or {})
        if not still:
            retry[str(target)] = int(time.time())
            try:
                self.save_data("contract_image_retry", retry)
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            if still.startswith(("http://", "https://")):
                uri = still
            else:
                src = Path(still)
                if src.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(src.read_bytes())
                    uri = ""
                else:
                    uri = _tmdb_image_url(still)
            if uri:
                import urllib.request as _uq
                req = _uq.Request(
                    uri, headers={"User-Agent": "VarietyResourceManager/1.17"})
                with _uq.urlopen(req, timeout=40) as resp:
                    data = resp.read(20 * 1024 * 1024)
                    if getattr(resp, "status", 200) != 200:
                        raise OSError(f"HTTP {getattr(resp, 'status', '?')}")
                if not data:
                    raise OSError("empty image response")
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, target)
            retry.pop(str(target), None)
            placeholders.pop(str(target), None)
            self.save_data("contract_image_retry", retry)
            self.save_data("image_placeholders", placeholders)
            logger.info(f"综艺资源管理器：已按契约补图 {target}")
            return True
        except Exception as err:  # noqa: BLE001
            retry[str(target)] = int(time.time())
            try:
                self.save_data("contract_image_retry", retry)
            except Exception:  # noqa: BLE001
                pass
            logger.warning(f"综艺资源管理器：按契约补图失败 {target} {err}")
            return False

    def _backfill_contract_images(self, records: dict) -> int:
        """v1.17.0：已入库契约记录缺图/占位图按天重试，拿到 TMDB 真图后覆盖。"""
        retry = self.get_data("contract_image_retry") or {}
        now = int(time.time())
        due = []
        for record in records.values():
            if record.get("status") != "organized":
                continue
            contract = self._contract_for_resource(
                {"sub_id": record.get("sub_id"), "key": record.get("key")})
            if contract is None:
                continue
            for f in record.get("files") or []:
                dst = str(f.get("dst") or "").strip()
                if not dst:
                    continue
                entry = (canonical.resolve_by_rel_path(contract, dst)
                         if hasattr(canonical, "resolve_by_rel_path") else None)
                if entry is None and f.get("content_key"):
                    ck = list(f.get("content_key") or [])
                    if len(ck) >= 4:
                        entry = canonical.contract_lookup(
                            contract, ck[0], ck[1], ck[2], ck[3])
                if entry is None or entry.get("tmdb_episode_id") is None:
                    continue
                video = Path(dst)
                if not video.exists():
                    continue
                target = self._contract_image_target(video)
                placeholders = self.get_data("image_placeholders") or {}
                if target.is_file() and str(target) not in (placeholders or {}):
                    continue
                if now - int(retry.get(str(target)) or 0) < 86400:
                    continue
                due.append(record)
                break
        for record in due[:20]:
            try:
                self._scrape_and_refresh(record)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：补图重试失败 {err}")
        return len(due[:20])

    def _scrape_and_refresh(self, record: dict) -> None:
        """v1.5.4：入库成功后，用 MP 内核对 files[].dst 写精确 TMDB nfo，
        再按配置刷新 Emby 同剧同季同集全部版本（mkv+strm）。
        全程防御式：任何失败只记日志，绝不影响入库主流程。"""
        if not getattr(self, "_scrape_after_organize", True):
            return
        import hashlib as _hl
        import json as _js
        import datetime as _dt
        import urllib.request as _uq
        import urllib.error as _ue
        import urllib.parse as _up
        try:
            from app.core.config import settings as _st
            _token = getattr(_st, "API_TOKEN", "") or ""
            _port = str(getattr(_st, "PORT", 3003) or "3003")
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：刮削取 MP 配置失败 {_e}")
            return
        tmdb_id = str(record.get("tmdb_id") or "").strip()
        if not tmdb_id:
            logger.info("综艺资源管理器：记录无 tmdb_id，跳过刮削")
            return
        done = dict(self.get_data("scraped_sigs") or {})
        scraped_paths = []
        for f in record.get("files", []) or []:
            dst = str(f.get("dst") or "").strip()
            if not dst:
                continue
            try:
                from pathlib import Path as _Path
                p = _Path(dst)
                contract = self._contract_for_resource(
                    {"sub_id": record.get("sub_id"), "key": record.get("key")})
                if contract is not None:
                    # v1.13.0：受管订阅走契约 NFO（标题锁定 + lockdata=true，
                    # 不调用 TMDB 全季重抓；图片按 tmdb_episode_id 精确补）
                    entry = canonical.resolve_by_rel_path(contract, dst)
                    if entry is None and f.get("content_key"):
                        ck = list(f.get("content_key") or [])
                        if len(ck) >= 4:
                            entry = canonical.contract_lookup(
                                contract, ck[0], ck[1], ck[2], ck[3])
                    if entry is None:
                        logger.warning(
                            f"综艺资源管理器：受管文件未命中契约，跳过刮削 {dst}")
                        continue
                    sig = _hl.sha256((dst + "|" + tmdb_id + "|cv"
                                      + str(contract.get("contract_version")))
                                     .encode("utf-8")).hexdigest()[:16]
                    if not p.exists():
                        logger.warning(f"综艺资源管理器：刮削目标不存在 {dst}")
                        continue
                    if done.get(sig):
                        # v1.17.0：NFO 已写不重复写，但仍检查缺图/占位图是否可补
                        if self._ensure_contract_image(p, entry, tmdb_id):
                            scraped_paths.append(dst)
                        continue
                    nfo = p.with_suffix(".nfo")
                    nfo_result = canonical.write_locked_nfo(nfo, entry)
                    if nfo_result.get("status") == "skipped":
                        logger.warning(
                            f"综艺资源管理器：NFO 保留原文跳过写入 {nfo} "
                            f"{nfo_result.get('error', '')}")
                    self._ensure_contract_image(p, entry, tmdb_id)
                    done[sig] = True
                    scraped_paths.append(dst)
                    if nfo_result.get("status") == "written":
                        logger.info(f"综艺资源管理器：已按契约写入锁定 NFO {nfo}")
                    continue
                sig = _hl.sha256((dst + "|" + tmdb_id).encode("utf-8")).hexdigest()[:16]
                nfo = p.with_suffix(".nfo")
                # 已有真 TMDB nfo -> 跳过，避免覆盖用户精修
                if done.get(sig) or (nfo.exists() and 'type="tmdb"' in
                                     nfo.read_text(encoding="utf-8", errors="replace")):
                    done[sig] = True
                    continue
                if not p.exists():
                    logger.warning(f"综艺资源管理器：刮削目标不存在 {dst}")
                    continue
                # overwrite 前备份原 nfo
                if nfo.exists():
                    ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
                    try:
                        nfo.with_name(nfo.name + ".bak_scrape_" + ts).write_bytes(nfo.read_bytes())
                    except Exception:  # noqa: BLE001
                        pass
                q = _up.urlencode({"media_source": "tmdb", "media_id": tmdb_id,
                                   "type_name": "电视剧"})
                body = {"path": dst, "storage": "local", "type": "file", "name": p.stem}
                req = _uq.Request(
                    "http://127.0.0.1:%s/api/v1/media/scrape/local?%s" % (_port, q),
                    data=_js.dumps(body).encode("utf-8"),
                    headers={"X-API-Key": _token, "Content-Type": "application/json"},
                    method="POST")
                with _uq.urlopen(req, timeout=90) as _r:
                    _r.read()
                if nfo.exists():
                    done[sig] = True
                    scraped_paths.append(dst)
                    logger.info(f"综艺资源管理器：已精确刮削 {p.name}")
            except Exception as _e:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：刮削失败 {dst} -> {_e}")
        if done:
            self.save_data("scraped_sigs", done)
        # Emby 刷新（可选）：优先用下拉选中的 MP 已配置服务器；手填值可覆盖
        if not scraped_paths:
            return
        _base, _key = "", ""
        _srv = getattr(self, "_emby_server", "") or ""
        if _srv:
            try:
                _cfg = (self._mp_emby_configs() or {}).get(_srv) or {}
                _base = _cfg.get("host", "")
                _key = _cfg.get("apikey", "")
            except Exception as _e:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：读取选中 Emby 配置失败 {_e}")
        # v1.5.4 手动覆盖（兼容旧配置）
        if getattr(self, "_emby_url", ""):
            _base = self._emby_url
        if getattr(self, "_emby_api_key", ""):
            _key = self._emby_api_key
        if not _base or not _key:
            return
        try:
            _hdr = {"X-Emby-Token": _key}
            _req = _uq.Request(
                _base + "/emby/Items?Recursive=true&IncludeItemTypes=Episode&"
                        "Fields=Path,SeriesId,IndexNumber,ParentIndexNumber",
                headers=_hdr)
            items = _js.load(_uq.urlopen(_req, timeout=60)).get("Items", [])
            refreshed = set()
            for p in scraped_paths:
                anchor_item = next((i for i in items if i.get("Path") == p), None)
                if not anchor_item:
                    continue
                sid = anchor_item.get("SeriesId")
                sea = anchor_item.get("ParentIndexNumber")
                ep = anchor_item.get("IndexNumber")
                for i in [x for x in items if x.get("SeriesId") == sid
                          and x.get("ParentIndexNumber") == sea and x.get("IndexNumber") == ep]:
                    iid = i.get("Id")
                    if not iid or iid in refreshed:
                        continue
                    try:
                        rq = _uq.Request(_base + f"/emby/Items/{iid}/Refresh?Recursive=false",
                                         data=b"", method="POST", headers=_hdr)
                        _uq.urlopen(rq, timeout=30).read()
                        refreshed.add(iid)
                    except Exception:  # noqa: BLE001
                        pass
            logger.info(f"综艺资源管理器：Emby 刷新 {len(refreshed)} 条")
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：Emby 刷新失败 {_e}")

    @staticmethod
    def _conf_get(conf, *keys):
        for key in keys:
            value = conf.get(key) if isinstance(conf, dict) else getattr(conf, key, None)
            if value not in (None, ""):
                return value
        return None

    def _mp_qb_configs(self) -> dict:
        """MP 已配置的 qBittorrent 下载器 {name: conf}；读不到返回 {}。"""
        try:
            from app.sdk.services import DownloaderHelper
            configs = DownloaderHelper().get_configs() or {}
        except Exception:  # noqa: BLE001
            return {}
        result = {}
        for name, conf in configs.items():
            dtype = str(self._conf_get(conf, "type") or "").lower()
            if dtype and "qbittorrent" not in dtype and dtype != "qb":
                continue
            result[name] = conf
        return result

    def _mp_emby_configs(self) -> dict:
        """MP 已配置的 Emby 媒体服务器 {name: {"host":..,"apikey":..}}。
        复用 MP 自己的连接配置（凭据不落插件配置/日志）；读不到返回 {}。"""
        try:
            from app.sdk.services import MediaServerHelper
            configs = MediaServerHelper().get_configs() or {}
        except Exception:  # noqa: BLE001
            try:
                from app.sdk.services import ServiceConfigHelper
                configs = {c.name: c for c in
                           (ServiceConfigHelper.get_mediaserver_configs() or [])
                           if getattr(c, "name", None)}
            except Exception:  # noqa: BLE001
                return {}
        result = {}
        for name, conf in (configs or {}).items():
            stype = str(self._conf_get(conf, "type") or "").lower()
            if stype and "emby" not in stype:
                continue
            cc = self._conf_get(conf, "config") or {}
            host = str(self._conf_get(cc, "host", "url", "base_url") or "").strip().rstrip("/")
            key = str(self._conf_get(cc, "apikey", "api_key", "token") or "").strip()
            enabled = self._conf_get(conf, "enabled")
            if not host or not key or enabled is False:
                continue
            result[name] = {"host": host, "apikey": key}
        return result

    def _qb_client(self, res: Optional[dict] = None,
                   downloader: str = "") -> Optional[QbClient]:
        """优先复用 MP 下载器配置的连接信息（凭据不落插件配置/日志）。

        H4：按下载器名缓存 client，整理时用记录里存的下载器。
        """
        name = downloader or self._downloader_name(res)
        cache = getattr(self, "_qb_clients", None)
        if cache is None:
            cache = self._qb_clients = {}
        if name in cache:
            return cache[name]
        client = self._build_qb_client(name)
        if client is not None:
            cache[name] = client
        return client

    def _build_qb_client(self, name: str) -> Optional[QbClient]:
        if name and name != "__manual__":
            conf = self._mp_qb_configs().get(name)
            if conf is not None:
                inner = self._conf_get(conf, "config") or conf
                host = self._conf_get(inner, "host", "hostname", "url", "address")
                if host:
                    host = str(host).rstrip("/")
                    if "://" not in host:
                        ssl = bool(self._conf_get(inner, "ssl", "use_ssl", "https"))
                        port = self._conf_get(inner, "port")
                        host = f"{'https' if ssl else 'http'}://{host}"
                        if port:
                            host = f"{host}:{port}"
                    return QbClient(
                        host,
                        str(self._conf_get(inner, "username", "user") or ""),
                        str(self._conf_get(inner, "password", "passwd") or ""))
            logger.warning(f"综艺资源管理器：MP 下载器 {name} 配置不可读，回退手动填写")
        if self._qb_host:
            host = self._qb_host.rstrip("/")
            if "://" not in host:
                host = f"{'https' if self._qb_ssl else 'http'}://{host}"
                if self._qb_port:
                    host = f"{host}:{self._qb_port}"
            return QbClient(host, self._qb_username, self._qb_password)
        return None

    @staticmethod
    def _open_torrent_url(url: str, headers: dict, *, method: str = "GET",
                          data: bytes | None = None, domain: str = "",
                          cross_redirect: bool = False, timeout: int = 30):
        """种子链路单次请求：仅公网 http/https，重定向逐跳校验。

        cross_redirect=True 用于配方换票后的临时下载地址（常 302 到站点 CDN），
        重定向目标只要求公网 http/https（种子内容仍由 bencode 校验把关）。
        """
        import urllib.request
        if not check_torrent_url(url, domain):
            raise ValueError("种子链接校验失败（协议/域名/内网地址）")

        class _ValidatedRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                allowed = (check_torrent_url(newurl, "") if cross_redirect
                           else check_torrent_url(newurl, domain))
                if not allowed:
                    raise ValueError("种子链接重定向目标非法，已拒绝")
                return super().redirect_request(
                    req, fp, code, msg, headers, newurl)

        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method.upper())
        opener = urllib.request.build_opener(_ValidatedRedirect)
        return opener.open(req, timeout=timeout)

    def _resolve_recipe_url(self, recipe: dict, site_domain: str,
                            ua: str, cookie: str) -> str:
        """执行站点下载配方换票（如馒头 genDlToken），返回临时下载地址。

        换票地址与结果地址都要通过 check_torrent_url；配方载荷内含站点
        API Key，只在内存中使用，不写日志/不进异常消息。
        """
        base_url = str(recipe.get("url") or "")
        params = recipe.get("params") or {}
        method = str(params.get("method") or "post").lower()
        query = params.get("params") if isinstance(params.get("params"), dict) else {}
        headers = {"User-Agent": ua or "Mozilla/5.0"}
        extra = params.get("header")
        if isinstance(extra, dict):
            for name, value in extra.items():
                if str(name).lower() != "host":
                    headers[str(name)] = str(value)
        if params.get("cookie") and cookie:
            headers["Cookie"] = cookie
        url = base_url
        if query:
            sep = "&" if "?" in base_url else "?"
            url = f"{base_url}{sep}{urllib.parse.urlencode(query)}"
        data = None if method == "get" else b""
        with self._open_torrent_url(url, headers, method=method, data=data,
                                    domain=site_domain) as resp:
            raw = resp.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            raise ValueError("换票响应过大")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as err:
            raise ValueError("换票响应不是有效 JSON") from err
        if isinstance(payload, dict) and payload.get("success") is False:
            raise ValueError("站点换票被拒绝")
        result = recipe_result(payload, str(params.get("result") or ""))
        if result and result.startswith("magnet:"):
            raise ValueError("换票返回磁力链接，暂不支持")
        if not result or not check_torrent_url(result, ""):
            raise ValueError("换票未返回有效下载地址")
        return result

    def _fetch_torrent_bytes(self, torrent) -> bytes:
        """进程内带站点 cookie 拉 .torrent（H6 安全校验）。

        支持 MP 下载配方「[base64]URL」（馒头等换票接口）：先换票取临时
        下载地址（允许 302 到站点 CDN，不携带站点 cookie）再拉种子；
        普通 enclosure 仍要求同域重定向。仅 http/https、拒绝内网地址、
        响应限 10MB、bencode 结构校验；cookie 绝不保存/记录。
        """
        enclosure = getattr(torrent, "enclosure", "") or ""
        site_domain = ""
        for attr in ("site_domain", "site_url", "domain", "site"):
            value = getattr(torrent, attr, "") or ""
            if value and ("." in str(value)):
                site_domain = str(value)
                break
        ua = getattr(torrent, "site_ua", "") or "Mozilla/5.0"
        cookie = getattr(torrent, "site_cookie", "") or ""
        recipe = parse_torrent_recipe(enclosure)
        if recipe is not None:
            url = self._resolve_recipe_url(recipe, site_domain, ua, cookie)
            # 换票地址多为带签名临时 URL，不把站点 cookie 带给 CDN
            with self._open_torrent_url(
                    url, {"User-Agent": ua}, domain=site_domain,
                    cross_redirect=True) as resp:
                content = resp.read(10 * 1024 * 1024 + 1)
        else:
            if not check_torrent_url(enclosure, site_domain):
                raise ValueError("种子链接校验失败（协议/域名/内网地址）")
            origin_host = urllib.parse.urlparse(enclosure).hostname or ""
            headers = {"User-Agent": ua}
            if cookie:
                headers["Cookie"] = cookie
            with self._open_torrent_url(
                    enclosure, headers, domain=origin_host) as resp:
                content = resp.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            raise ValueError("种子文件超过 10MB 上限")
        if not validate_torrent_bytes(content):
            raise ValueError("站点返回的不是种子文件（可能是登录页）")
        return content

    def _delete_qb_task(self, client, info_hash: str, reason: str) -> bool:
        """删除 qB 任务并校验返回值；失败必须告警，不得宣称已移除。"""
        try:
            ok = bool(client.delete_torrent(info_hash))
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：{reason}后删除任务异常 {err}")
            ok = False
        if not ok:
            logger.error(
                "综艺资源管理器：%s后删除 qB 任务失败 hash=%s，任务可能残留需人工清理",
                reason, info_hash)
        return ok

    def _download(self, res: dict, ctx) -> Optional[str]:
        """直连 qB Web API 加种到插件目录/<剧名>，返回 infohash。

        v1.9.2：整包（collection）不再整包下载——参考 MP 下载链的选集做法：
        暂停加种 → 读文件清单 → 只把「命中 include 规则且能匹配 TMDB S0」
        的文件设优先级 1，其余设 0 → 恢复任务。包内无目标文件则移除任务并
        返回空串（调用方记为 no_target，不下载整包）。
        """
        torrent = ctx.torrent_info
        client = self._qb_client(res)
        if client is None:
            logger.warning("综艺资源管理器：未配置 qB 下载器")
            return None
        save_path = str(Path(res.get("download_dir") or self._download_dir) / safe_name(res["title"]))
        tags = self._tag_name if self._use_tag else ""
        category = self._category_name if self._use_category else ""
        enclosure = torrent.enclosure or ""
        info = parse_extra(torrent.title or "", torrent.description or "")
        is_collection = bool(info.collection)
        known_hash = ""
        try:
            if enclosure.startswith("magnet:"):
                known_hash = magnet_hash(enclosure) or ""
                info_hash = client.add_torrent(
                    url=enclosure, save_path=save_path,
                    category=category, tags=tags, paused=is_collection)
            else:
                content = self._fetch_torrent_bytes(torrent)
                known_hash = torrent_hash(content) or ""
                info_hash = client.add_torrent(
                    content=content, save_path=save_path,
                    category=category, tags=tags, paused=is_collection)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：qB 加种异常 {err}")
            info_hash = None
        # INV-06/F1/F2：请求超时/异常但任务可能已创建，按已知 hash 对账复用，
        # 避免失败后下一轮重复加种产生孤儿/重复任务。
        if not info_hash and known_hash:
            try:
                state, _existing = client.torrent_info_result(known_hash)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：加种后按 hash 对账异常 {err}")
                state = "error"
            if state == "ok":
                logger.info(f"综艺资源管理器：加种异常但任务已存在，按 hash 复用 {known_hash}")
                info_hash = known_hash
        if not info_hash and tags:
            # 解析不出 hash 时按标签反查：名称全等 + save_path 一致（M5）
            try:
                tagged = client.find_by_tag(tags)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：按标签反查任务异常 {err}")
                tagged = None
            for item in tagged or []:
                if not isinstance(item, dict):
                    continue
                if item.get("name") == (torrent.title or "") and \
                        str(item.get("save_path") or "").rstrip("/") == \
                        save_path.rstrip("/"):
                    info_hash = item.get("hash") or ""
                    break
        if not info_hash:
            return None
        if is_collection:
            wanted = self._select_pack_files(client, info_hash, res, torrent)
            if wanted is None:
                # QB-F3：临时 API 错误/校验失败保留任务，后续轮次复用
                logger.warning("综艺资源管理器：整包选文件失败/暂不可用，保留任务稍后重试")
                return None
            if not wanted:
                if self._delete_qb_task(client, info_hash, "整包无目标文件"):
                    logger.info("综艺资源管理器：整包内没有符合规则的目标文件，已移除任务")
                    return ""
                return None
            try:
                resumed = (client.resume_torrent(info_hash)
                           or client.resume_torrent(info_hash))
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：恢复任务异常 {err}")
                resumed = False
            if not resumed:
                logger.warning("综艺资源管理器：选完文件后恢复任务失败，回滚删除任务")
                self._delete_qb_task(client, info_hash, "恢复任务失败")
                return None
        return info_hash

    def _select_pack_files(self, client, info_hash: str,
                           res: dict, torrent=None) -> Optional[list[int]]:
        """整包选文件：只给目标文件设优先级 1、其余 0（v1.9.2）。

        v1.12.3：传入整包标题/描述用于多视频包逐组件映射，并按跨季库存
        过滤已存在的同期同上下同类型组件（已有组件不再设优先级 1）。
        返回选中文件 id 列表；[]=包内没有目标文件；None=选文件失败。
        """
        files = client.wait_torrent_files(info_hash, retries=3, interval=0.5)
        if files is None:
            # QB-F3：临时 API 错误，返回 None 交由调用方保留任务稍后重试
            return None
        if not files:
            # 磁力暂停时不取元数据：先启动拿到文件清单再暂停（同 MP）
            if not client.resume_torrent(info_hash):
                return None
            files = client.wait_torrent_files(info_hash, retries=30, interval=1.0)
            client.pause_torrent(info_hash)
            if files is None:
                return None
        if not files:
            return None
        pairs = []
        for idx, f in enumerate(files):
            fid = f.get("index")
            if fid is None:
                fid = f.get("id", idx)
            pairs.append((int(fid), f.get("name") or ""))
        specials = self._specials_for(res) if res.get("tmdb_id") else []
        inventory = self._cross_season_inventory(res)
        wanted, items = select_pack_files(
            pairs, res.get("include") or [], res.get("exclude") or [],
            specials, res.get("season"), inventory=inventory,
            title=getattr(torrent, "title", "") if torrent else "",
            description=getattr(torrent, "description", "") if torrent else "")
        if not wanted:
            return []
        wanted_set = set(wanted)
        unwanted = [fid for fid, _ in pairs if fid not in wanted_set]
        if unwanted and not client.set_file_priority(info_hash, unwanted, 0):
            return None
        if not client.set_file_priority(info_hash, wanted, 1):
            return None
        logger.info(
            f"综艺资源管理器：整包只选 {len(wanted)}/{len(pairs)} 个文件下载："
            + "、".join(f"{it['ep_title']}（{Path(it['name']).name}）"
                       for it in items))
        return wanted

    def _find_active_intent(self, res: dict, records: dict, info: ExtraInfo,
                            exclude_key: str = "") -> Optional[dict]:
        """v1.14.0：查找同资源同内容意图的活跃下载/待整理记录。

        以内容意图键（内容季/期号/上下/归一类型）判重，兼容「加更」与
        「特别加更」的字段解析差异；整包不在此路径（保留原有合集判重）。
        """
        if not isinstance(records, dict) or info is None or info.collection:
            return None
        mine = {str(res.get("key") or ""), str(res.get("sub_id") or "")}
        mine.discard("")
        intent = content_intent_key(
            info.season if info.season is not None else res.get("season"),
            info.period, info.part, info.extra_type, False)
        for rec in records.values():
            if not isinstance(rec, dict):
                continue
            if exclude_key and rec.get("key") == exclude_key:
                continue
            if str(rec.get("sub_id") or "") not in mine:
                continue
            if rec.get("collection"):
                continue
            if rec.get("status") not in ("downloading", "pending_downloaded"):
                continue
            if not rec.get("hash"):
                continue
            rec_intent = content_intent_key(
                rec.get("season") if rec.get("season") is not None
                else res.get("season"),
                rec.get("period"), rec.get("part"), rec.get("extra_type"),
                False)
            if rec_intent == intent:
                return rec
        return None

    def _rematch_pending_episode(self, record: dict,
                                 res: Optional[dict]) -> Optional[TmdbEpisode]:
        """v1.14.0：对无 s0_episode 的 pending_downloaded 记录重试 TMDB S0 匹配。

        匹配成功只更新记录 s0_episode/ep_title，由原整理流程入库，不重新下载。
        """
        if not isinstance(record, dict) or record.get("collection"):
            return None
        if record.get("s0_episode"):
            return None
        if not res or not res.get("tmdb_id"):
            return None
        specials = self._specials_for(res)
        if not specials:
            return None
        info = ExtraInfo(
            season=(record.get("season") if record.get("season") is not None
                    else res.get("season")),
            period=record.get("period"), part=record.get("part"),
            extra_type=record.get("extra_type"),
            collection=bool(record.get("collection")))
        if info.period is None or not info.extra_type:
            parsed = parse_extra(record.get("title") or "",
                                 record.get("description") or "")
            if info.period is None:
                info.period = parsed.period
            if info.part is None:
                info.part = parsed.part
            if not info.extra_type:
                info.extra_type = parsed.extra_type
            if info.season is None:
                info.season = parsed.season
        episode = match_tmdb_special(specials, info)
        if episode is None:
            return None
        record["s0_episode"] = episode.episode_number
        record["ep_title"] = episode.name
        logger.info(
            f"综艺资源管理器：{record.get('show')} 第{info.period}期"
            f"{info.extra_type or ''} 重匹配 TMDB S00E"
            f"{episode.episode_number:02d}（{episode.name}）")
        return episode

    def _handle_torrent_missing(self, record: dict, pending: list,
                                res: Optional[dict]) -> None:
        """H3：连续 3 轮 qB 找不到该任务才判 torrent_missing 并移出 pending。"""
        record["missing_rounds"] = int(record.get("missing_rounds") or 0) + 1
        if record["missing_rounds"] < 3:
            return
        rounds = record["missing_rounds"]
        record["status"] = "torrent_missing"
        record["retry_count"] = int(record.get("retry_count") or 0) + 1
        record["last_attempt"] = int(time.time())
        record["missing_rounds"] = 0
        record.pop("unresolved_files", None)
        # INV-01：转 torrent_missing 时同步移出 pending，避免残留
        pending[:] = [p for p in pending
                      if p.get("key") != record.get("key")]
        self._emit("error", res,
                   f"{record.get('show')} 种子已删除",
                   f"Hash：{record.get('hash')}，连续 "
                   f"{rounds} 轮 qB 中找不到该任务；"
                   "退避后将重新搜索下载。")

    def _check_pending_missing(self, record: dict, pending: list,
                               res: Optional[dict]) -> None:
        """v1.14.0：无集号待确认记录只做 qB 存活/丢失收敛，不触发入库整理。"""
        if not record.get("hash"):
            return
        client = self._qb_client(res, record.get("downloader") or "")
        if client is None:
            return
        state, _info = client.torrent_info_result(record["hash"])
        if state == "error":
            return
        if state == "missing":
            self._handle_torrent_missing(record, pending, res)
        else:
            record["missing_rounds"] = 0

    def _organize_downloaded(self, records: dict, pending: list) -> int:
        """按 hash 轮询 qB 完成状态并硬链接入库。

        H2 逐条异常隔离；H3 请求失败不误判删除（连续 3 轮 missing
        才判 torrent_missing）；H4 按记录存的下载器取 client；
        H7 多文件种子逐文件解析期号/类型分别入库，拆不开进待确认。
        v1.14.0：无集号 pending_downloaded 每轮重试 TMDB S0 匹配，匹配成功
        走原整理流程；仍未匹配的仅做 qB 丢失收敛（清理已删任务孤儿记录）。
        """
        organized_count = 0
        # 已入库记录不应再残留旧的未整理告警字段
        for record in records.values():
            if record.get("status") == "organized":
                record.pop("unresolved_files", None)
        res_by_key = {r["key"]: r for r in self._resources}
        for record in list(records.values()):
            if record.get("status") not in ("downloading",
                                            "pending_downloaded",
                                            "matched_manual"):
                continue
            if not record.get("hash"):
                continue
            res = res_by_key.get(record.get("sub_id"))
            if record.get("status") == "pending_downloaded" \
                    and not record.get("s0_episode") \
                    and not record.get("collection"):
                try:
                    if self._rematch_pending_episode(record, res):
                        for item in pending:
                            if item.get("key") == record.get("key"):
                                item["s0_episode"] = record.get("s0_episode")
                                item["ep_title"] = record.get("ep_title")
                except Exception as err:  # noqa: BLE001
                    logger.warning(
                        f"综艺资源管理器：重匹配 {record.get('show')} "
                        f"{record.get('title')} 失败 {err}")
            # 非合集且无集号的待确认：仍未匹配则只做丢失收敛，不整理
            if not record.get("s0_episode") and not record.get("collection"):
                if record.get("status") == "pending_downloaded":
                    try:
                        self._check_pending_missing(record, pending, res)
                    except Exception as err:  # noqa: BLE001
                        logger.error(
                            f"综艺资源管理器：检查待确认任务 {record.get('show')} "
                            f"{record.get('title')} 失败 {err}")
                continue
            try:
                organized_count += self._organize_one(
                    record, records, pending, res_by_key)
            except Exception as err:  # noqa: BLE001
                logger.error(f"综艺资源管理器：整理 {record.get('show')} "
                             f"{record.get('title')} 失败 {err}")
                record["last_error"] = str(err)
                self._emit("error", res_by_key.get(record.get("sub_id")),
                           f"{record.get('show')} 整理失败",
                           f"{record.get('title')}\n{err}")
        return organized_count

    def _organize_one(self, record: dict, records: dict, pending: list,
                      res_by_key: dict) -> int:
        res = res_by_key.get(record.get("sub_id"))
        client = self._qb_client(res, record.get("downloader") or "")
        if client is None:
            return 0
        state, info = client.torrent_info_result(record["hash"])
        if state == "error":
            return 0  # H3：请求失败本轮跳过，不改状态
        if state == "missing":
            self._handle_torrent_missing(record, pending, res)
            return 0
        record["missing_rounds"] = 0
        record["progress"] = info.get("progress")
        if not QbClient.is_complete(info):
            return 0
        save_path = Path(info.get("save_path") or
                         Path(record.get("download_dir") or self._download_dir)
                         / safe_name(record["show"]))
        files = client.torrent_files(record["hash"])
        if files is None:
            return 0  # QB-F3：临时 API 错误，下轮再整理
        if any("priority" in f for f in files):
            # v1.9.2：整包只下了选中的文件（priority=0 的没下载，不能算未拆开）
            files = [f for f in files if int(f.get("priority") or 0) > 0]
        names = [f["name"] for f in files] or [info.get("name") or ""]
        video_names = [n for n in names
                       if Path(n).suffix.lower() in VIDEO_EXTS]
        if not video_names:
            return 0
        specials = self._specials_for(res) if res and res.get("tmdb_id") else []
        linked_srcs = {f.get("src") for f in record.get("files") or []}
        contract = self._contract_for_resource(res)
        unresolved = []
        new_entries = []  # v1.10.0：本次新硬链成功的条目（用于入库通知）
        for name in video_names:
            src = save_path / name
            if not is_within(src, save_path):  # M8 路径穿越
                unresolved.append(name)
                continue
            if str(src) in linked_srcs:
                # INV-03：已有链接不算本轮新增组织/通知
                continue
            if not src.is_file():
                content_path = Path(info.get("content_path") or "")
                # INV-04：content_path 仅文件且在保存目录内、为视频后缀时可用；
                # 多文件任务 content_path 是目录，绝不能传给 hardlink
                if (content_path.is_file()
                        and is_within(content_path, save_path)
                        and content_path.suffix.lower() in VIDEO_EXTS):
                    src = content_path
                else:
                    unresolved.append(name)
                    continue
            # 逐文件定集：文件名自带期号/类型优先；单文件用记录集号
            episode = None
            contract_entry = None
            file_info = parse_extra(Path(name).name, "")
            if file_info.season is None:
                file_info.season = record.get("season")
            if contract is not None:
                # v1.13.0：受管订阅只认本地契约（单写者），未命中/歧义进 staging
                contract_entry = canonical.resolve_contract_target(
                    contract, Path(name).name,
                    default_season=contract.get("season"))
                if contract_entry is None:
                    unresolved.append(name)
                    continue
                try:
                    episode = TmdbEpisode(
                        int(contract_entry.get("episode") or 0),
                        str(contract_entry.get("title") or ""),
                        int(contract_entry.get("season") or 0))
                except (TypeError, ValueError):
                    unresolved.append(name)
                    continue
            else:
                if specials and file_info.period is not None:
                    episode = match_tmdb_special(specials, file_info)
                if episode is None and len(video_names) == 1 \
                        and record.get("s0_episode"):
                    episode = TmdbEpisode(record["s0_episode"],
                                          record.get("ep_title") or "")
            if episode is None:
                unresolved.append(name)
                continue
            # v1.8.0：全局入库根目录优先；记录/资源上的旧值仅作兼容回退，
            # 防止历史快照盖住用户在设置页改过的新目录。
            root = Path(self._library_dir
                        or record.get("library_dir")
                        or (res or {}).get("library_dir") or "")
            target_season = int(contract_entry.get("season") or 0) \
                if contract_entry else 0
            dst = None
            rel = (contract_entry or {}).get("rel_path") or ""
            if rel and str(root):
                candidate = root / rel
                if is_within(candidate, root):
                    dst = candidate
            if dst is None:
                dst = build_target_path(
                    self._library_dir
                    or record.get("library_dir")
                    or (res or {}).get("library_dir"),
                    record["show"], record["year"], target_season,
                    episode.episode_number, episode.name,
                    src.suffix, self._season_dir_fmt)
            mode = hardlink(src, dst)
            entry = {"src": str(src), "dst": str(dst), "mode": mode,
                     "s0_episode": episode.episode_number,
                     "ep_title": episode.name}
            if contract_entry is not None:
                entry["contract_version"] = contract.get("contract_version")
                entry["content_key"] = list(contract_entry.get("content_key")
                                            or [])
            if self._second_link_dir:
                dst2 = build_target_path(
                    self._second_link_dir, record["show"], record["year"],
                    target_season, episode.episode_number, episode.name,
                    src.suffix, self._season_dir_fmt)
                entry["dst2"] = str(dst2)
                entry["mode2"] = hardlink(src, dst2)
            record.setdefault("files", []).append(entry)
            new_entries.append(entry)
            logger.info(f"综艺资源管理器：已入库 {dst}（{mode}）")
            # 合集拆分出的子集单独建记录，文件统计可见
            if record.get("collection") or \
                    episode.episode_number != record.get("s0_episode"):
                child_key = f"{record['key']}#S00E{episode.episode_number}"
                if child_key not in records:
                    records[child_key] = {
                        **record, "key": child_key,
                        "s0_episode": episode.episode_number,
                        "ep_title": episode.name, "status": "organized",
                        "collection": False, "files": [entry],
                        "organized_at": int(time.time())}
        if unresolved:
            # H7：拆不开的部分进待确认，不把多文件链到同一目标
            prev_unresolved = record.get("unresolved_files") or []
            changed = set(prev_unresolved) != set(unresolved)
            record["status"] = "pending_downloaded"
            record["unresolved_files"] = unresolved
            # v1.13.0：未匹配/未知文件只登记 staging（不猜号/不移动/不覆盖/不删除）
            for uname in unresolved:
                try:
                    self._stage_unmatched_file(
                        res, str(save_path / uname),
                        reason="contract_unmatched" if contract
                        else "unmatched")
                except Exception as err:  # noqa: BLE001
                    logger.warning(f"综艺资源管理器：登记 staging 失败 {uname} {err}")
            if not any(p.get("key") == record.get("key") for p in pending):
                pending.append(record)
            if changed:
                # INV-03：unresolved 集合首次出现/变化才通知，避免每轮重复
                self._emit("pending", res,
                           f"{record['show']} 有 {len(unresolved)} 个文件待确认",
                           ("受管契约未命中/歧义，未自动入库（已进 staging）：\n"
                            if contract else
                            "逐文件匹配 TMDB Season 0 失败，未自动入库：\n")
                           + "\n".join(unresolved))
            return 1 if new_entries else 0
        if not new_entries:
            # 已有链接但状态未收尾：静默标记，不计新增/不重复通知
            if record.get("status") != "organized":
                record["status"] = "organized"
                record["organized_at"] = int(time.time())
                record.pop("unresolved_files", None)
                pending[:] = [p for p in pending
                              if p.get("key") != record.get("key")]
            return 0
        if new_entries:
            record["status"] = "organized"
            record["organized_at"] = int(time.time())
            record.pop("unresolved_files", None)
            if not record.get("collection") and not record.get("s0_episode") \
                    and record.get("files"):
                record["s0_episode"] = record["files"][0].get("s0_episode")
                record["ep_title"] = record["files"][0].get("ep_title")
            pending[:] = [p for p in pending if p["key"] != record["key"]]
            self._emit("download_completed", res,
                       f"{record['show']} 下载完成",
                       f"源种子：{record.get('title')}（{record.get('site_name')}）")
            paths = "\n".join(
                f"下载：{f['src']}\n入库：{f['dst']}"
                + (f"\n第二链接：{f['dst2']}" if f.get("dst2") else "")
                for f in record.get("files", []))
            self._emit("linked", res,
                       f"{record['show']} 已入库",
                       f"{record.get('ep_title') or ''}\n{paths}")
            # v1.10.0：入库通知复用 MP 通知模板（organizeSuccess），无模板用内置文案
            self._notify_organized(res, record, new_entries)
            # v1.5.4：入库成功后精确刮削 + 刷 Emby（失败只记日志，不影响入库）
            try:
                self._scrape_and_refresh(record)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：刮削/刷新环节异常 {err}")
            return 1
        return 0

    # ---------- v1.11.0：TMDB 集号校对 / 跨季硬链接 ----------
    _SEASON_CACHE_TTL = 24 * 3600

    def _find_resource(self, sub_id: str = "",
                       key: str = "") -> Optional[dict]:
        want = str(sub_id or key or "").strip()
        if not want:
            return None
        for res in self._resources:
            if want in (str(res.get("key")), str(res.get("sub_id"))):
                return res
        return None

    def _fetch_season_episodes(self, tmdb_id: int,
                               season: int) -> list[TmdbEpisode]:
        """拉 TMDB 某季集列表（TmdbChain 优先，TmdbApi 兜底）。"""
        raw: list = []
        try:
            from app.chain.tmdb import TmdbChain
            raw = TmdbChain().tmdb_episodes(tmdbid=tmdb_id,
                                            season=season) or []
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TmdbChain 取 S{season} 失败 {err}")
        if not raw:
            try:
                from app.modules.themoviedb.tmdbapi import TmdbApi
                detail = TmdbApi().get_tv_season_detail(tmdb_id,
                                                        season) or {}
                raw = (detail.get("episodes") if isinstance(detail, dict)
                       else getattr(detail, "episodes", None)) or []
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    f"综艺资源管理器：TmdbApi 取 S{season} 失败 {err}")
        episodes = []
        for ep in raw:
            get = (lambda k, d=None: ep.get(k, d)) if isinstance(ep, dict) \
                else (lambda k, d=None: getattr(ep, k, d))
            num = get("episode_number")
            if num is None:
                continue
            try:
                num = int(num)
            except (TypeError, ValueError):
                continue
            episodes.append(TmdbEpisode(
                episode_number=num,
                name=str(get("name") or ""),
                season_number=season,
                air_date=str(get("air_date") or ""),
                tmdb_episode_id=self._episode_id(get),
                overview=str(get("overview") or ""),
                still_path=str(get("still_path") or "")))
        return episodes

    @staticmethod
    def _episode_id(get) -> Optional[int]:
        raw = get("tmdb_episode_id") or get("episode_id") or get("id")
        try:
            return int(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return None

    def _tmdb_season_episodes(self, tmdb_id: int, season: int,
                              refresh: bool = False) -> list[TmdbEpisode]:
        """某季集列表：内存无 → 持久缓存(24h) → 回源；refresh 强制回源。"""
        cache_key = f"{tmdb_id}:{season}"
        cache = self.get_data("season_cache") or {}
        item = cache.get(cache_key) or {}
        episodes = [TmdbEpisode(int(e["episode_number"]),
                                str(e.get("name") or ""), season,
                                str(e.get("air_date") or ""),
                                tmdb_episode_id=(int(e["tmdb_episode_id"])
                                                 if e.get("tmdb_episode_id")
                                                 not in (None, "") else None),
                                overview=str(e.get("overview") or ""),
                                still_path=str(e.get("still_path") or ""))
                    for e in item.get("episodes") or []
                    if e.get("episode_number") is not None]
        if not refresh and episodes and \
                time.time() - int(item.get("ts") or 0) < self._SEASON_CACHE_TTL:
            return episodes
        fresh = self._fetch_season_episodes(tmdb_id, season)
        if fresh:
            cache[cache_key] = {
                "ts": int(time.time()),
                "episodes": [{"episode_number": e.episode_number,
                              "name": e.name, "air_date": e.air_date,
                              "tmdb_episode_id": e.tmdb_episode_id,
                              "overview": e.overview,
                              "still_path": e.still_path}
                             for e in fresh]}
            try:
                self.save_data("season_cache", cache)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：季缓存落盘失败 {err}")
            return fresh
        return episodes

    def _season_map(self, res: dict, season: int,
                    refresh: bool = False) -> tuple[list[dict], str]:
        tmdb_id = res.get("tmdb_id")
        if not tmdb_id:
            return [], "资源未绑定 TMDB ID"
        eps = self._tmdb_season_episodes(int(tmdb_id), int(season), refresh)
        if not eps:
            return [], f"TMDB 第 {season} 季无集列表（未收录或网络不可用）"
        # v1.13.0：每次读取 TMDB 季数据记录快照签名（同签名不重复落盘）
        try:
            self._snapshot_season(int(tmdb_id), int(season), eps)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：记录 TMDB 快照失败 {err}")
        return build_tmdb_episode_map(eps, season=int(season)), ""

    def _show_dir(self, res: dict) -> Optional[Path]:
        root = self._library_dir or res.get("library_dir") or ""
        if not root:
            return None
        year = clean_year(res.get("year"))
        name = f"{safe_name(res.get('title'))} ({year})" if year \
            else safe_name(res.get("title"))
        return Path(root) / name

    def _season_dir(self, res: dict, season: int) -> Optional[Path]:
        show_dir = self._show_dir(res)
        if show_dir is None:
            return None
        return show_dir / safe_season_dir(self._season_dir_fmt, season)

    def _cross_season_inventory(self, res: dict,
                                records: Optional[dict] = None) -> dict:
        """v1.11.0 跨季去重：记录里已入库路径 + 媒体库 S0/SN 实际文件。"""
        files: list[str] = []
        mine = {str(res.get("key")), str(res.get("sub_id"))}
        all_records = (records if records is not None
                       else (getattr(self, "_active_records", None)
                             or self.get_data("records") or {}))
        for rec in all_records.values():
            if not isinstance(rec, dict) or str(rec.get("sub_id")) not in mine:
                continue
            for f in rec.get("files") or []:
                if isinstance(f, dict) and f.get("dst"):
                    files.append(f["dst"])
        show_dir = self._show_dir(res)
        if show_dir is not None and show_dir.exists():
            for season in (0, int(res.get("season") or 1)):
                d = show_dir / safe_season_dir(self._season_dir_fmt, season)
                if d.exists():
                    files.extend(str(p) for p in find_video_files(d))
        return cross_season_inventory(files)

    # ---------- API ----------
    def get_api(self) -> list[dict[str, Any]]:
        return [
            {"path": "/records", "endpoint": self.api_records, "methods": ["GET"],
             "auth": "bear", "summary": "整理记录与待确认列表"},
            {"path": "/init_existing", "endpoint": self.api_init_existing,
             "methods": ["POST"], "auth": "bear",
             "summary": ("一次性补写已有 qB 种子/媒体库 S0 文件为 organized 记录"
                         "（默认预览，需 confirm=true 才写入）")},
            {"path": "/pending/map", "endpoint": self.api_map_pending,
             "methods": ["POST"], "auth": "bear", "summary": "手动映射待确认资源到 S0 集号"},
            {"path": "/run", "endpoint": self.api_run, "methods": ["POST"],
             "auth": "bear", "summary": "立即运行一轮"},
            {"path": "/resources", "endpoint": self.api_resources,
             "methods": ["GET"], "auth": "bear", "summary": "纳入管理资源列表"},
            {"path": "/resources/add", "endpoint": self.api_add_resource,
             "methods": ["POST"], "auth": "bear",
             "summary": "添加管理资源（keyword 搜索或 title/tmdb_id 直接添加）"},
            {"path": "/resources/update", "endpoint": self.api_update_resource,
             "methods": ["POST"], "auth": "bear", "summary": "更新管理资源规则"},
            {"path": "/resources/delete", "endpoint": self.api_delete_resource,
             "methods": ["POST"], "auth": "bear", "summary": "移除管理资源"},
            {"path": "/resources/add_selected", "endpoint": self.api_add_selected,
             "methods": ["POST"], "auth": "bear",
             "summary": "添加下拉框选中的订阅资源"},
            {"path": "/ui/state", "endpoint": self.api_ui_state,
             "methods": ["POST"], "auth": "bear",
             "summary": "数据页 UI 状态（页签/选中资源/待添加订阅）"},
            {"path": "/search_media", "endpoint": self.api_search_media,
             "methods": ["GET"], "auth": "bear", "summary": "TMDB 剧集搜索"},
            {"path": "/stats", "endpoint": self.api_stats,
             "methods": ["GET"], "auth": "bear",
             "summary": "文件统计（每资源下载/入库进度）"},
            {"path": "/check_path", "endpoint": self.api_check_path,
             "methods": ["POST"], "auth": "bear",
             "summary": "检测目录可达/可写（下载目录检测按钮）"},
            {"path": "/events", "endpoint": self.api_events,
             "methods": ["GET"], "auth": "bear",
             "summary": "订阅活动事件（可按 type/resource 过滤）"},
            {"path": "/tmdb_map", "endpoint": self.api_tmdb_map,
             "methods": ["GET"], "auth": "bear",
             "summary": "当前季 TMDB 集号映射（refresh=1 强制刷新缓存）"},
            {"path": "/reconcile/preview", "endpoint": self.api_reconcile_preview,
             "methods": ["GET"], "auth": "bear",
             "summary": "集号校对预览（只读，返回 diff/conflict 汇总）"},
            {"path": "/reconcile/apply", "endpoint": self.api_reconcile_apply,
             "methods": ["POST"], "auth": "bear",
             "summary": "按校对计划改名（需 confirm=true；写回滚清单）"},
            {"path": "/reconcile/rollback", "endpoint": self.api_reconcile_rollback,
             "methods": ["POST"], "auth": "bear",
             "summary": "按 manifest_id 回滚改名"},
            {"path": "/link_s0/preview", "endpoint": self.api_link_s0_preview,
             "methods": ["GET"], "auth": "bear",
             "summary": "Season 0 衍生集映射到当前季官方集号（只读预览）"},
            {"path": "/link_s0/apply", "endpoint": self.api_link_s0_apply,
             "methods": ["POST"], "auth": "bear",
             "summary": "创建 S0→Season N 跨季硬链接（需 confirm=true，不覆盖）"},
            {"path": "/contracts", "endpoint": self.api_contracts,
             "methods": ["GET"], "auth": "bear",
             "summary": "v1.13.0 本地编排契约列表（只读）"},
            {"path": "/contract", "endpoint": self.api_contract,
             "methods": ["GET"], "auth": "bear",
             "summary": "读取受管订阅契约（字段/版本/条目）"},
            {"path": "/contract/confirm", "endpoint": self.api_contract_confirm,
             "methods": ["POST"], "auth": "bear",
             "summary": "人工确认新契约版本（需 confirm=true，版本只增）"},
            {"path": "/contract/title/decide",
             "endpoint": self.api_contract_title_decide,
             "methods": ["POST"], "auth": "bear",
             "summary": ("大面积标题变更人工二选一：action=keep 保留现状 / "
                         "adopt 采用新标题（需 confirm=true；adopt 升契约"
                         "版本并更新锁定 NFO，不重命名文件）")},
            {"path": "/contract/title/rollback",
             "endpoint": self.api_contract_title_rollback,
             "methods": ["POST"], "auth": "bear",
             "summary": ("按 manifest_id 回滚标题采用（需 confirm=true；"
                         "升新契约版本并恢复 NFO 标题）")},
            {"path": "/staging", "endpoint": self.api_staging,
             "methods": ["GET"], "auth": "bear",
             "summary": "未匹配/未知文件 staging（待确认，不移动不删除）"},
        ]

    def api_records(self) -> dict:
        records = list((self.get_data("records") or {}).values())
        pending = self.get_data("pending") or []
        for record in records + pending:  # M11 page_url 可能含 passkey
            if isinstance(record, dict):
                record.pop("page_url", None)
        return {"success": True, "message": "",
                "data": {"records": records, "pending": pending}}

    @_data_locked
    def api_init_existing(self, confirm: bool = False,
                          sub_id: str = "", key: str = "",
                          payload: dict = Body(default=None)) -> dict:
        """v1.16.0：一次性把已有 qB 种子/媒体库文件补成 organized 记录。

        默认 dry-run 只读扫描；仅 confirm 严格为 true 时写入 records。
        不下载、不移动/改名/删除文件、不改 qB/pending/契约、不触发 Emby。
        """
        if payload:
            if "confirm" in payload:
                confirm = payload.get("confirm")
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
        confirm_ok = _strict_confirm(confirm)
        only = str(sub_id or key or "").strip()
        records = self.get_data("records") or {}
        if not isinstance(records, dict):
            records = {}
        plan_items: list[dict] = []
        scanned = 0
        existing_count = 0
        resource_count = 0
        now = int(time.time())

        for res in list(self._resources or []):
            if not res.get("enabled", True):
                continue
            if only and only not in (str(res.get("key") or ""),
                                     str(res.get("sub_id") or "")):
                continue
            if not res.get("tmdb_id"):
                continue
            contract = self._contract_for_resource(res)
            if contract is None:
                continue
            resource_count += 1
            old_suppress = getattr(self, "_suppress_s0_cache_write", False)
            self._suppress_s0_cache_write = True
            try:
                specials = self._specials_for(res)
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    f"综艺资源管理器：初始化读取 S0 失败 {res.get('title')} {err}")
                specials = []
            finally:
                self._suppress_s0_cache_write = old_suppress
            target_eps = filter_s0_episodes(
                specials, res.get("include") or [],
                res.get("exclude") or [], res.get("season"))
            contract_s0: dict[int, dict] = {}
            for entry in contract.get("entries") or []:
                try:
                    if int(entry.get("season")) != 0:
                        continue
                    ep_num = int(entry.get("episode"))
                except (TypeError, ValueError):
                    continue
                contract_s0.setdefault(ep_num, entry)
            existing_eps: set[int] = set()
            for rec in records.values():
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("sub_id") or "") != str(res.get("key") or ""):
                    continue
                try:
                    existing_eps.add(int(rec.get("s0_episode")))
                except (TypeError, ValueError):
                    continue
            # 只读读取 qB 全部种子，按 content_path 的 (dev, ino) 建索引
            torrents: list = []
            client = self._qb_client(res)
            if client is not None:
                try:
                    torrents = client.list_torrents() or []
                except Exception as err:  # noqa: BLE001
                    logger.warning(
                        f"综艺资源管理器：初始化读取 qB 种子失败 {err}")
                    torrents = []

            def _seeders(info: dict) -> int:
                for field in ("num_complete", "num_seeds", "seeders"):
                    if info.get(field) is not None:
                        try:
                            return int(info.get(field) or 0)
                        except (TypeError, ValueError):
                            return 0
                return 0

            qb_by_inode: dict[tuple, dict] = {}
            for info in torrents:
                if not isinstance(info, dict):
                    continue
                content_path = str(info.get("content_path") or "").strip()
                if not content_path:
                    continue
                try:
                    if not os.path.isfile(content_path):
                        continue
                    st = os.stat(content_path)
                except OSError:
                    continue
                inode = (st.st_dev, st.st_ino)
                prev = qb_by_inode.get(inode)
                if prev is None or _seeders(info) > _seeders(prev):
                    qb_by_inode[inode] = info

            for ep in target_eps:
                scanned += 1
                ep_num = int(ep.episode_number)
                if ep_num in existing_eps:
                    existing_count += 1
                    continue
                entry = contract_s0.get(ep_num)
                if entry is None:
                    continue
                rel = str(entry.get("rel_path") or "").strip()
                if not rel:
                    continue
                dst: Optional[Path] = None
                for root in self._reconcile_roots(res):
                    try:
                        cand = Path(root) / rel
                        if is_within(cand, Path(root)) and cand.is_file():
                            dst = cand
                            break
                    except (OSError, TypeError, ValueError):
                        continue
                if dst is None:
                    continue
                try:
                    st = os.stat(dst)
                except OSError:
                    continue
                init_key = f"init|{res.get('key')}|S00E{ep_num}"
                if init_key in records:
                    existing_count += 1
                    continue
                qb_info = qb_by_inode.get((st.st_dev, st.st_ino))
                ck = list(entry.get("content_key") or [])
                period = ck[1] if len(ck) > 1 else None
                part = str(ck[2] or "") if len(ck) > 2 else ""
                extra_type = str(ck[3] or "") if len(ck) > 3 else ""
                try:
                    fallback = parse_extra(ep.name or "", "")
                except Exception:  # noqa: BLE001
                    fallback = ExtraInfo()
                if period is None:
                    period = fallback.period
                if not part:
                    part = fallback.part or ""
                if not extra_type:
                    extra_type = fallback.extra_type or ""
                ep_title = ep.name or str(entry.get("title") or "")
                file_entry: dict = {
                    "dst": str(dst), "s0_episode": ep_num,
                    "ep_title": ep_title,
                    "contract_version": contract.get("contract_version"),
                    "content_key": ck,
                }
                if qb_info is not None:
                    content_path = str(qb_info.get("content_path") or "")
                    file_entry["src"] = content_path
                    file_entry["mode"] = "link"
                    title = str(qb_info.get("name")
                                or qb_info.get("title") or "qB 既有种子")
                    site_name = "qB 既有种子"
                    hash_val = qb_info.get("hash") or None
                    try:
                        size = int(qb_info.get("size")
                                   or qb_info.get("total_size") or 0)
                    except (TypeError, ValueError):
                        size = 0
                    seeders = _seeders(qb_info)
                    init_source = "existing_qb"
                else:
                    file_entry["mode"] = "existing"
                    title = "已有本地资源（非本插件下载）"
                    site_name = ""
                    hash_val = None
                    size = int(getattr(st, "st_size", 0) or 0)
                    seeders = 0
                    init_source = "existing_file"
                record = {
                    "key": init_key, "sub_id": res.get("key"),
                    "show": res.get("title"),
                    "year": clean_year(res.get("year")),
                    "title": title, "site_name": site_name, "size": size,
                    "seeders": seeders, "hash": hash_val,
                    "season": res.get("season"), "period": period,
                    "part": part, "collection": False,
                    "extra_type": extra_type,
                    "tmdb_id": res.get("tmdb_id"), "s0_episode": ep_num,
                    "ep_title": ep_title, "status": "organized",
                    "files": [file_entry],
                    "downloader": self._downloader_name(res),
                    "download_dir": (res.get("download_dir")
                                     or self._download_dir or ""),
                    "library_dir": (res.get("library_dir")
                                    or self._library_dir or ""),
                    "created": now, "organized_at": now,
                    "retry_count": 0, "missing_rounds": 0, "progress": 1,
                    "init_source": init_source,
                }
                plan_items.append({
                    "key": init_key, "sub_id": res.get("key"),
                    "s0_episode": ep_num, "ep_title": ep_title,
                    "title": title, "site_name": site_name,
                    "hash": hash_val, "size": size,
                    "dst": str(dst), "source": init_source,
                    "files": [file_entry], "record": record,
                })

        if confirm_ok and plan_items:
            updated = dict(records)
            for item in plan_items:
                updated[item["key"]] = item["record"]
            self.save_data("records", updated)
        imported = len(plan_items) if confirm_ok else 0
        if confirm_ok:
            message = (f"已补写 {imported} 条既有资源记录"
                       if imported else "无可导入记录（已幂等/无匹配）")
        else:
            message = (f"预览：可导入 {len(plan_items)} 条"
                       "（未写入，需 confirm=true）")
        return {"success": True, "message": message, "data": {
            "confirm": confirm_ok, "dry_run": not confirm_ok,
            "resources": resource_count, "scanned": scanned,
            "existing": existing_count, "imported": imported,
            "importable": len(plan_items), "items": plan_items,
        }}

    @_data_locked
    def api_map_pending(self, key: str = "", s0_episode: int = 0,
                        ep_title: str = "",
                        payload: dict = Body(default=None)) -> dict:
        # v1.9.1: 前端 POST 以 JSON body 传参；兼容直接调用
        if payload:
            key = payload.get("key", key)
            s0_episode = payload.get("s0_episode", s0_episode)
            ep_title = payload.get("ep_title", ep_title) or ""
        records: dict = self.get_data("records") or {}
        pending: list = self.get_data("pending") or []
        record = records.get(key)
        if not record:
            return {"success": False, "message": "记录不存在", "data": None}
        try:
            s0_episode = int(s0_episode)
        except (TypeError, ValueError):
            return {"success": False, "message": "集号非法", "data": None}
        # M11：集号冲突校验（同资源已入库同集）
        if any(r.get("key") != key and r.get("sub_id") == record.get("sub_id")
               and r.get("s0_episode") == s0_episode
               and r.get("status") == "organized"
               for r in records.values()):
            return {"success": False,
                    "message": f"S00E{s0_episode:02d} 已入库，不能重复映射",
                    "data": None}
        record["s0_episode"] = s0_episode
        record["ep_title"] = ep_title or record.get("ep_title") or f"第{record.get('period')}期{record.get('extra_type') or ''}"
        record.pop("page_url", None)
        # H8：无 hash 的手动映射记录保持 matched_manual，
        # 由 should_retry() 依据「状态 + 无 hash」判定下一轮重新搜索下载。
        record["status"] = "downloading" if record.get("hash") else "matched_manual"
        record["retry_count"] = 0
        record["last_attempt"] = 0
        pending = [p for p in pending if p.get("key") != key]
        self.save_data("records", records)
        self.save_data("pending", pending)
        return {"success": True,
                "message": "已映射，下一轮运行将"
                           + ("入库" if record.get("hash") else "重新搜索下载并入库"),
                "data": record}

    def api_run(self) -> dict:
        self.run_once()
        return {"success": True, "message": "已运行", "data": None}


    def api_resources(self) -> dict:
        return {"success": True, "message": "", "data": self._resources}

    def api_search_media(self, keyword: str) -> dict:
        return {"success": True, "message": "",
                "data": self._search_media(keyword)}

    def api_check_path(self, path: str = "",
                       payload: dict = Body(default=None)) -> dict:
        if payload:
            path = payload.get("path", path) or ""
        result = check_path(path or self._download_dir)
        return {"success": result["ok"], "message": result["message"],
                "data": result}

    @_data_locked
    def api_add_resource(self, keyword: str = "", title: str = "",
                         tmdb_id: int = 0, year: str = "",
                         season: int = 1, sub_id: int = 0,
                         query: str = "",
                         payload: dict = Body(default=None)) -> dict:
        """「添加」按钮入口：sub_id=订阅添加，query=TMDB 名字/ID。"""
        # v1.9.1: 兼容前端 POST body
        if payload:
            keyword = payload.get("keyword", keyword) or ""
            title = payload.get("title", title) or ""
            tmdb_id = payload.get("tmdb_id", tmdb_id) or 0
            year = payload.get("year", year) or ""
            season = payload.get("season", season) or 1
            sub_id = payload.get("sub_id", sub_id) or 0
            query = payload.get("query", query) or ""
        config = {"add_keyword": keyword, "add_title": title,
                  "add_tmdb_id": str(tmdb_id or ""), "add_year": year,
                  "add_season": season,
                  "add_sub_id": sub_id or None,
                  "add_tmdb_query": query}
        resources = list(self._resources)
        subs, _ok = self._subs_by_id()
        before_keys = {r["key"] for r in resources}
        if not self._maybe_add_resource(config, resources, subs):
            return {"success": False, "message": "未找到或参数不足", "data": None}
        self._resources = resources
        self.save_data("managed_resources", resources)
        added = [r for r in resources if r["key"] not in before_keys]
        if not added:
            return {"success": False,
                    "message": "已在管理中或未找到该资源", "data": None}
        return {"success": True,
                "message": f"已添加 {added[0]['title']} 到资源列表"
                           "（页面自动刷新）",
                "data": added[0]}

    @_data_locked
    def api_update_resource(self, key: str = "",
                            enabled: Optional[bool] = None,
                            season: Optional[int] = None,
                            keyword: Optional[str] = None,
                            include: Optional[str] = None,
                            exclude: Optional[str] = None,
                            resolution: Optional[str] = None,
                            library_dir: Optional[str] = None,
                            download_dir: Optional[str] = None,
                            payload: dict = Body(default=None)) -> dict:
        """部分更新（M11）：未传字段不覆盖；include/exclude 传空串=清空。

        v1.9.1: 前端 POST JSON body（{key, include|exclude|enabled|season}），
        散参数被 FastAPI 当 query 会 422；改 payload 接收并兼容直接调用。
        """
        if payload:
            key = payload.get("key", key)
            if "enabled" in payload: enabled = payload["enabled"]
            if "season" in payload: season = payload["season"]
            if "keyword" in payload: keyword = payload["keyword"]
            if "include" in payload: include = payload["include"]
            if "exclude" in payload: exclude = payload["exclude"]
            if "resolution" in payload: resolution = payload["resolution"]
            if "library_dir" in payload: library_dir = payload["library_dir"]
            if "download_dir" in payload: download_dir = payload["download_dir"]
        for i, res in enumerate(self._resources):
            if res["key"] == key:
                updated = dict(res)
                if enabled is not None:
                    updated["enabled"] = enabled
                if season is not None:
                    updated["season"] = season
                if keyword is not None:
                    updated["keyword"] = keyword
                if include is not None:
                    updated["include"] = include
                if exclude is not None:
                    updated["exclude"] = exclude
                if resolution is not None:
                    updated["resolution"] = normalize_resolution(resolution)
                if library_dir is not None:
                    updated["library_dir"] = library_dir
                if download_dir is not None:
                    updated["download_dir"] = download_dir
                self._resources[i] = normalize_resource(updated)
                self.save_data("managed_resources", self._resources)
                return {"success": True, "message": "已更新",
                        "data": self._resources[i]}
        return {"success": False, "message": "资源不存在", "data": None}

    @_data_locked
    def api_delete_resource(self, key: str = "",
                            payload: dict = Body(default=None)) -> dict:
        if payload:
            key = payload.get("key", key)
        before = len(self._resources)
        self._resources = [r for r in self._resources if r["key"] != key]
        self.save_data("managed_resources", self._resources)
        ok = len(self._resources) < before
        if ok:
            state = dict(self.get_data("ui_state") or {})
            if state.get("selected_resource") == key:
                state["selected_resource"] = (self._resources[0]["key"]
                                              if self._resources else "")
                self.save_data("ui_state", state)
        return {"success": ok, "message": "已移除" if ok else "资源不存在",
                "data": None}

    def api_ui_state(self, tab: Optional[str] = None,
                     selected_resource: Optional[str] = None,
                     pending_sub_id: Optional[str] = None,
                     payload: dict = Body(default=None)) -> dict:
        """数据页页签 / 左侧选中资源 / 下拉框待添加订阅。

        PageRender 没有 model 回传通道，选中态由按钮点击先存到这里，
        宿主刷新页面后 get_page 按新状态渲染（tab 切换、左列表选中、
        下拉框显示当前选中项）。
        """
        # v1.9.1: 兼容前端 POST body
        if payload:
            if "tab" in payload: tab = payload["tab"]
            if "selected_resource" in payload:
                selected_resource = payload["selected_resource"]
            if "pending_sub_id" in payload:
                pending_sub_id = payload["pending_sub_id"]
        state = dict(self.get_data("ui_state") or {})
        if tab is not None:
            if tab not in ("rules", "stats"):
                return {"success": False, "message": "未知页签",
                        "data": state}
            state["tab"] = tab
        if selected_resource is not None:
            state["selected_resource"] = str(selected_resource)
        if pending_sub_id is not None:
            state["pending_sub_id"] = str(pending_sub_id)
        self.save_data("ui_state", state)
        return {"success": True, "message": "", "data": state}

    @_data_locked
    def api_add_selected(self) -> dict:
        """「添加」按钮：把下拉框选中的订阅电视剧纳入管理。"""
        state = dict(self.get_data("ui_state") or {})
        raw = str(state.get("pending_sub_id") or "").strip()
        if not raw:
            return {"success": False,
                    "message": "请先在下拉框选择订阅电视剧", "data": None}
        try:
            sub_id = int(raw)
        except (TypeError, ValueError):
            return {"success": False, "message": "所选订阅无效", "data": None}
        result = self.api_add_resource(sub_id=sub_id)
        if result.get("success"):
            state["pending_sub_id"] = ""
            added = result.get("data") or {}
            if added.get("key"):
                state["selected_resource"] = added["key"]
            self.save_data("ui_state", state)
        return result

    def api_stats(self) -> dict:
        records = list((self.get_data("records") or {}).values())
        totals = self.get_data("s0_totals") or {}
        return {"success": True, "message": "", "data": [
            resource_stats(r, records, totals.get(r["key"]))
            for r in self._resources]}

    def api_events(self, type: str = "", resource: str = "",
                   limit: int = 100) -> dict:
        events = self.get_data("events") or []
        if type:
            events = [e for e in events if e.get("type") == type]
        if resource:
            events = [e for e in events
                      if e.get("resource_key") == resource]
        try:
            limit = int(limit or 100)
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, 500))  # M11 上限
        return {"success": True, "message": "",
                "data": list(reversed(events[-limit:]))}

    # ---------- v1.11.0 API：集号校对 / 跨季硬链接 ----------
    def _reconcile_roots(self, res: dict) -> list[Path]:
        roots = []
        for value in (self._library_dir, (res or {}).get("library_dir"),
                      self._second_link_dir):
            if value and str(value).strip():
                roots.append(Path(str(value).strip()))
        return roots

    @staticmethod
    def _path_in_roots(path: str, roots: list[Path]) -> bool:
        if not path or not str(path).strip() or not roots:
            return False
        try:
            target = Path(str(path).strip())
        except (TypeError, ValueError):
            return False
        return any(is_within(target, root) for root in roots)

    def _reconcile_scan(self, res: dict, season: int, path: str = "",
                        filename_fmt: str = "", strm_dir: str = "",
                        contract: Optional[dict] = None):
        """主季目录（或指定 path）+ strm 目录里扫视频，生成校对计划。

        v1.13.0：受管订阅的集号映射源来自本地契约（单写者），不读 live TMDB。
        """
        roots = self._reconcile_roots(res)
        # INV-09：path/strm_dir 白名单 resolve 校验，防扫描/改名任意目录
        if path and not self._path_in_roots(path, roots):
            return None, "path 不在允许的入库/第二链接目录内"
        if strm_dir and not self._path_in_roots(strm_dir, roots):
            return None, "strm_dir 不在允许的入库/第二链接目录内"
        managed = contract if contract is not None \
            else self._contract_for_resource(res)
        if managed is not None:
            episodes = canonical.contract_episode_map(
                managed, target_season=season)
            err = ""
        else:
            episodes, err = self._season_map(res, season)
            if err:
                return None, err
        files: list[str] = []
        if path:
            root = Path(path)
            if root.exists():
                files = [str(p) for p in find_video_files(root)]
        else:
            d = self._season_dir(res, season)
            if d is not None and d.exists():
                files = [str(p) for p in find_video_files(d)]
            strm_root = strm_dir or self._second_link_dir or ""
            if strm_root:
                year = clean_year(res.get("year"))
                show = (f"{safe_name(res.get('title'))} ({year})" if year
                        else safe_name(res.get("title")))
                sd = (Path(strm_root) / show
                      / safe_season_dir(self._season_dir_fmt, season))
                if sd.exists():
                    files.extend(str(p) for p in find_video_files(sd))
        plan = reconcile_plan(files, episodes,
                              filename_fmt or DEFAULT_FILENAME_FMT,
                              season=season)
        return plan, ""

    def api_tmdb_map(self, sub_id: str = "", key: str = "",
                     season: str = "", refresh: int = 0,
                     payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            season = payload.get("season", season) or ""
            refresh = payload.get("refresh", refresh) or 0
        res = self._find_resource(sub_id=sub_id, key=key)
        if not res:
            return {"success": False, "message": "资源不存在", "data": None}
        try:
            sn = int(season) if str(season) not in ("", "None") \
                else int(res.get("season") or 1)
        except (TypeError, ValueError):
            return {"success": False, "message": "季号非法", "data": None}
        entries, err = self._season_map(res, sn, bool(refresh))
        if err:
            return {"success": False, "message": err,
                    "data": {"entries": [], "season": sn, "summary": {}}}
        return {"success": True, "message": "", "data": {
            "sub_id": res.get("sub_id"), "key": res.get("key"),
            "title": res.get("title"), "tmdb_id": res.get("tmdb_id"),
            "season": sn, "entries": entries}}

    def api_reconcile_preview(self, sub_id: str = "", key: str = "",
                              path: str = "", strm_dir: str = "",
                              filename_fmt: str = "",
                              payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            path = payload.get("path", path) or ""
            strm_dir = payload.get("strm_dir", strm_dir) or ""
            filename_fmt = payload.get("filename_fmt", filename_fmt) or ""
        res = self._find_resource(sub_id=sub_id, key=key)
        if not res:
            return {"success": False, "message": "资源不存在", "data": None}
        season = int(res.get("season") or 1)
        contract = self._contract_for_resource(res)
        if contract is not None:
            # v1.13.0：受管预览只读：契约 vs 当前 TMDB 差异（不移动文件）
            drift, _snaps, derr = self._contract_drift_status(
                res, contract, refresh=True)
            if derr:
                return {"success": False, "message": derr,
                        "data": {"entries": [], "summary": reconcile_summary([]),
                                 "managed": True}}
            plan, err = self._reconcile_scan(
                res, season, path, filename_fmt, strm_dir, contract=contract)
            if err:
                return {"success": False, "message": err,
                        "data": {"entries": [], "summary": reconcile_summary([]),
                                 "managed": True}}
            confirmed = canonical.is_contract_confirmed(contract)
            blocked = bool(drift["detected"]) or not confirmed
            block_reason = canonical.drift_block_reason(drift) \
                if drift["detected"] else (
                    "" if confirmed else "契约版本未经人工确认，禁止 apply")
            return {"success": True, "message": "", "data": {
                "key": res.get("key"), "title": res.get("title"),
                "season": season,
                "managed": True,
                "contract_version": contract.get("contract_version"),
                "confirmed_version": contract.get("confirmed_version"),
                "contract_confirmed": confirmed,
                "drift": drift,
                "low_risk": drift.get("low_risk") or [],
                "contract_diff": drift.get("summary") or [],
                "blocked": blocked, "block_reason": block_reason,
                "entries": reconcile_diff(plan),
                "summary": reconcile_summary(plan),
                "plan": plan}}
        plan, err = self._reconcile_scan(res, season, path, filename_fmt,
                                        strm_dir)
        if err:
            return {"success": False, "message": err,
                    "data": {"entries": [], "summary": reconcile_summary([])}}
        return {"success": True, "message": "", "data": {
            "key": res.get("key"), "title": res.get("title"),
            "season": season,
            "entries": reconcile_diff(plan),
            "summary": reconcile_summary(plan),
            "plan": plan}}

    def api_reconcile_apply(self, sub_id: str = "", key: str = "",
                            path: str = "", filename_fmt: str = "",
                            confirm: bool = False,
                            payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            path = payload.get("path", path) or ""
            filename_fmt = payload.get("filename_fmt", filename_fmt) or ""
            if "confirm" in payload:
                confirm = payload.get("confirm")
        if not _strict_confirm(confirm):
            return {"success": False,
                    "message": "需传 confirm=true 才执行改名（默认只预览）",
                    "data": None}
        res = self._find_resource(sub_id=sub_id, key=key)
        if not res:
            return {"success": False, "message": "资源不存在", "data": None}
        season = int(res.get("season") or 1)
        contract = self._contract_for_resource(res)
        if contract is not None:
            # v1.13.0：漂移熔断 + 未确认版本阻断（绝不自动 adopt/移动）
            drift, _snaps, derr = self._contract_drift_status(
                res, contract, refresh=True)
            if derr:
                return {"success": False, "message": derr, "data": None}
            if drift["detected"]:
                reason = canonical.drift_block_reason(drift)
                return {"success": False, "blocked": True,
                        "message": reason,
                        "data": {"blocked": True, "reason": reason,
                                 "drift": drift,
                                 "low_risk": drift.get("low_risk") or [],
                                 "managed": True,
                                 "contract_version":
                                     contract.get("contract_version"),
                                 "confirmed_version":
                                     contract.get("confirmed_version"),
                                 "entries": [], "summary": {}}}
            if not canonical.is_contract_confirmed(contract):
                reason = "契约版本未经人工确认，禁止 apply（需 /contract/confirm）"
                return {"success": False, "blocked": True,
                        "message": reason,
                        "data": {"blocked": True, "reason": reason,
                                 "managed": True,
                                 "contract_version":
                                     contract.get("contract_version"),
                                 "confirmed_version":
                                     contract.get("confirmed_version"),
                                 "entries": [], "summary": {}}}
            plan, err = self._reconcile_scan(
                res, season, path, filename_fmt, contract=contract)
            if err:
                return {"success": False, "message": err, "data": None}
            result = apply_rename_plan(plan)
            manifest_id = f"{int(time.time())}-{res.get('key')}"
            manifest = dict(result["rollback"])
            manifest.update({"id": manifest_id, "key": res.get("key"),
                             "title": res.get("title"), "season": season,
                             "contract_version":
                                 contract.get("contract_version"),
                             "created_at": int(time.time()),
                             "failed": result["failed"]})
            manifests = dict(self.get_data("reconcile_manifests") or {})
            manifests[manifest_id] = manifest
            for old in sorted(manifests)[:-20]:
                manifests.pop(old, None)
            self.save_data("reconcile_manifests", manifests)
            return {"success": not result["failed"], "message": "已改名",
                    "data": {"manifest_id": manifest_id,
                             "done": result["done"],
                             "failed": result["failed"],
                             "managed": True,
                             "contract_version":
                                 contract.get("contract_version"),
                             "low_risk": drift.get("low_risk") or [],
                             "summary": reconcile_summary(plan)}}
        plan, err = self._reconcile_scan(res, season, path, filename_fmt)
        if err:
            return {"success": False, "message": err, "data": None}
        result = apply_rename_plan(plan)
        manifest_id = f"{int(time.time())}-{res.get('key')}"
        manifest = dict(result["rollback"])
        manifest.update({"id": manifest_id, "key": res.get("key"),
                         "title": res.get("title"), "season": season,
                         "created_at": int(time.time()),
                         "failed": result["failed"]})
        manifests = dict(self.get_data("reconcile_manifests") or {})
        manifests[manifest_id] = manifest
        for old in sorted(manifests)[:-20]:
            manifests.pop(old, None)
        self.save_data("reconcile_manifests", manifests)
        return {"success": not result["failed"], "message": "已改名",
                "data": {"manifest_id": manifest_id, "done": result["done"],
                         "failed": result["failed"],
                         "summary": reconcile_summary(plan)}}

    def api_reconcile_rollback(self, manifest_id: str = "",
                               payload: dict = Body(default=None)) -> dict:
        if payload:
            manifest_id = payload.get("manifest_id", manifest_id) or ""
        manifests = dict(self.get_data("reconcile_manifests") or {})
        manifest = manifests.get(manifest_id)
        if not manifest:
            return {"success": False, "message": "回滚清单不存在",
                    "data": None}
        result = rollback_manifest(manifest)
        manifest["rolled_back_at"] = int(time.time())
        manifests[manifest_id] = manifest
        self.save_data("reconcile_manifests", manifests)
        return {"success": not result["skipped"], "message": "已回滚",
                "data": result}

    def _link_s0_plan(self, res: dict, season: int):
        """扫描 <库>/<剧名 (年)>/Season 0，生成 S0→Season N 硬链接计划。"""
        episodes, err = self._season_map(res, season)
        if err:
            return None, err
        show_dir = self._show_dir(res)
        if show_dir is None:
            return None, "未配置入库目录"
        s0_dir = show_dir / safe_season_dir(self._season_dir_fmt, 0)
        s0_files = (find_video_files(s0_dir) if s0_dir.exists() else [])
        plan = plan_s0_to_sn_links(s0_files, episodes, season,
                                   show=res.get("title") or "",
                                   season_dir_fmt=self._season_dir_fmt,
                                   show_root=str(show_dir))
        return plan, ""

    def api_link_s0_preview(self, sub_id: str = "", key: str = "",
                            payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
        res = self._find_resource(sub_id=sub_id, key=key)
        if not res:
            return {"success": False, "message": "资源不存在", "data": None}
        season = int(res.get("season") or 1)
        plan, err = self._link_s0_plan(res, season)
        if err:
            return {"success": False, "message": err,
                    "data": {"entries": [], "created": 0, "skipped": 0}}
        created = sum(1 for p in plan if p["status"] == "ok")
        skipped = sum(1 for p in plan if p["status"] == "skip")
        return {"success": True, "message": "", "data": {
            "key": res.get("key"), "title": res.get("title"),
            "season": season, "entries": plan,
            "created": created, "skipped": skipped}}

    def api_link_s0_apply(self, sub_id: str = "", key: str = "",
                          confirm: bool = False,
                          payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            if "confirm" in payload:
                confirm = payload.get("confirm")
        res = self._find_resource(sub_id=sub_id, key=key)
        contract = self._contract_for_resource(res) if res else None
        if contract is not None:
            reason = ("受管订阅已禁用 link_s0/apply：S0 与主季映射由本地编排"
                      "契约单写者管理，请走 reconcile/preview → 人工确认 → "
                      "reconcile/apply（漂移熔断期间 blocked）")
            return {"success": False, "blocked": True, "message": reason,
                    "data": {"blocked": True, "reason": reason,
                             "managed": True,
                             "contract_version":
                                 contract.get("contract_version")}}
        if not _strict_confirm(confirm):
            return {"success": False,
                    "message": "需传 confirm=true 才创建硬链接（默认只预览）",
                    "data": None}
        if not res:
            return {"success": False, "message": "资源不存在", "data": None}
        season = int(res.get("season") or 1)
        plan, err = self._link_s0_plan(res, season)
        if err:
            return {"success": False, "message": err, "data": None}
        created, skipped, failed = [], [], []
        for item in plan:
            if item["status"] != "ok":
                if item["status"] == "skip":
                    skipped.append(item)
                continue
            try:
                mode = hardlink(Path(item["src"]), Path(item["dst"]))
                created.append({**item, "mode": mode})
            except Exception as err2:  # noqa: BLE001
                failed.append({**item, "error": str(err2)})
        # v1.12.1：新硬链的 S4 文件同样要精确刮削（TMDB nfo/jpg），
        # 否则只剩 Emby 扫出来的占位 nfo；已链过但缺 TMDB nfo 的跳过项也补刮。
        scrape_files = [{"dst": c["dst"]} for c in created]
        for item in skipped:
            try:
                src, dst = Path(item["src"]), Path(item["dst"])
                if not (src.exists() and dst.exists()):
                    continue
                st_src, st_dst = os.stat(src), os.stat(dst)
                if (st_src.st_dev, st_src.st_ino) != (st_dst.st_dev, st_dst.st_ino):
                    continue
                nfo = dst.with_suffix(".nfo")
                if nfo.exists() and 'type="tmdb"' in nfo.read_text(
                        encoding="utf-8", errors="replace"):
                    continue
                scrape_files.append({"dst": str(dst)})
            except OSError:
                continue
        scraped = 0
        if scrape_files:
            try:
                self._scrape_and_refresh({"tmdb_id": res.get("tmdb_id"),
                                          "files": scrape_files})
                scraped = len(scrape_files)
            except Exception as err2:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：跨季硬链刮削失败 {err2}")
        # v1.12.1：TMDB 当前季部分花絮缺 still（刮削不出 jpg），
        # 用同集 Season 0 源旁 jpg 兜底补一份，仅补缺失、不覆盖已有图片。
        jpg_copied = 0
        for item in list(created) + list(skipped):
            try:
                src, dst = Path(item["src"]), Path(item["dst"])
                if not (src.exists() and dst.exists()):
                    continue
                st_src, st_dst = os.stat(src), os.stat(dst)
                if (st_src.st_dev, st_src.st_ino) != (st_dst.st_dev, st_dst.st_ino):
                    continue
                src_jpg, dst_jpg = src.with_suffix(".jpg"), dst.with_suffix(".jpg")
                if dst_jpg.exists() or not src_jpg.exists():
                    continue
                dst_jpg.write_bytes(src_jpg.read_bytes())
                jpg_copied += 1
            except OSError:
                continue
        return {"success": not failed, "message": "跨季硬链接完成",
                "data": {"created": created, "skipped": skipped,
                         "failed": failed, "scraped": scraped,
                         "jpg_copied": jpg_copied}}

    # ---------- v1.13.0：契约 API ----------
    def api_contracts(self, payload: dict = Body(default=None)) -> dict:
        items = []
        for _key, raw in self._contracts_store().items():
            contract = canonical.normalize_contract(raw)
            if not contract:
                continue
            items.append({
                "key": contract.get("key"),
                "sub_id": contract.get("sub_id"),
                "tmdb_id": contract.get("tmdb_id"),
                "show": contract.get("show"),
                "season": contract.get("season"),
                "contract_version": contract.get("contract_version"),
                "confirmed_version": contract.get("confirmed_version"),
                "confirmed": canonical.is_contract_confirmed(contract),
                "entries": len(contract.get("entries") or []),
                "entries_by_season": _entries_by_season(contract),
                "updated_at": contract.get("updated_at"),
                "confirmed_at": contract.get("confirmed_at"),
            })
        return {"success": True, "message": "", "data": {"items": items,
                                                         "count": len(items)}}

    def api_contract(self, sub_id: str = "", key: str = "",
                     payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
        res = self._find_resource(sub_id=sub_id, key=key)
        contract = self._contract_for_resource(res) if res else None
        if contract is None:
            store = self._contracts_store()
            for want in (key, sub_id):
                if want and want in store:
                    contract = canonical.normalize_contract(store[want])
                    if contract:
                        break
        if contract is None:
            return {"success": False, "message": "契约不存在", "data": None}
        return {"success": True, "message": "", "data": {
            "contract": contract,
            "contract_version": contract.get("contract_version"),
            "confirmed_version": contract.get("confirmed_version"),
            "confirmed": canonical.is_contract_confirmed(contract),
            "entry_count": len(contract.get("entries") or []),
            "history_count": len(contract.get("history") or [])}}

    def api_contract_confirm(self, sub_id: str = "", key: str = "",
                             confirm: bool = False, reason: str = "",
                             entries=None,
                             payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            reason = payload.get("reason", reason) or ""
            if "confirm" in payload:
                confirm = payload.get("confirm")
            if "entries" in payload:
                entries = payload.get("entries")
        if not _strict_confirm(confirm):
            return {"success": False,
                    "message": "需传 confirm=true 人工确认才能保存/变更契约版本",
                    "data": None}
        res = self._find_resource(sub_id=sub_id, key=key)
        contract = self._contract_for_resource(res) if res else None
        if contract is None:
            store = self._contracts_store()
            for want in (key, sub_id):
                if want and want in store:
                    contract = canonical.normalize_contract(store[want])
                    if contract:
                        break
        if contract is None and res is None:
            return {"success": False, "message": "资源不存在", "data": None}
        old_version = int((contract or {}).get("contract_version") or 0)
        if entries is not None:
            source_entries = list(entries)
        elif contract is None:
            return {"success": False,
                    "message": "新建契约必须显式传 entries（不自动从 TMDB 生成）",
                    "data": None}
        elif not res:
            source_entries = list(contract.get("entries") or [])
        else:
            try:
                candidates = self._contract_entries_from_tmdb(
                    res or {}, contract, refresh=True)
            except Exception as err:  # noqa: BLE001
                return {"success": False,
                        "message": f"读取 TMDB 契约候选失败 {err}",
                        "data": None}
            # 已有契约未显式传 entries：只保留旧契约已有 content_key 集合，
            # 避免把未纳入的 S0（TMDB 全量 217 条）自动吸收进新版本。
            allowed_keys = {
                tuple(e.get("content_key") or [])
                for e in contract.get("entries") or []}
            source_entries = [
                e for e in candidates
                if tuple(e.get("content_key") or []) in allowed_keys]
        if not source_entries:
            return {"success": False, "message": "无可用契约条目",
                    "data": None}
        new_contract, err = canonical.confirm_contract_version(
            contract, source_entries, confirm=True,
            reason=reason,
            show=(res or {}).get("title") or (contract or {}).get("show") or "",
            year=(res or {}).get("year") or (contract or {}).get("year") or "",
            key=(res or {}).get("key") or (contract or {}).get("key") or key
            or sub_id,
            sub_id=(res or {}).get("sub_id") or (contract or {}).get("sub_id")
            or sub_id,
            tmdb_id=(res or {}).get("tmdb_id") or (contract or {}).get("tmdb_id"),
            season=(res or {}).get("season") or (contract or {}).get("season"))
        if not new_contract:
            return {"success": False, "message": err, "data": None}
        self._save_contract(new_contract)
        return {"success": True, "message": "契约版本已人工确认",
                "data": {"contract": new_contract,
                         "previous_version": old_version,
                         "contract_version":
                             new_contract.get("contract_version"),
                         "confirmed_version":
                             new_contract.get("confirmed_version"),
                         "entry_count": len(new_contract.get("entries") or [])}}

    # ---------- v1.15.0：大面积标题变更人工确认 / 采用新标题 / 回滚 ----------
    def _collect_title_nfo_targets(self, res: Optional[dict],
                                   pairs: list[tuple[dict, dict, dict]]
                                   ) -> dict[str, dict]:
        """定位受管条目在 library / 第二硬链根目录中已存在的 NFO。"""
        roots = []
        seen_roots = set()
        for root in self._reconcile_roots(res or {}):
            tag = str(root)
            if tag and tag not in seen_roots:
                seen_roots.add(tag)
                roots.append(root)
        targets: dict[str, dict] = {}
        for old_entry, new_entry, change in pairs or []:
            rel = str((old_entry or {}).get("rel_path")
                      or (new_entry or {}).get("rel_path") or "").strip()
            if not rel:
                continue
            for root in roots:
                try:
                    candidate = root / rel
                    if not is_within(candidate, root):
                        continue
                    nfo_path = candidate.with_suffix(".nfo")
                    if not is_within(nfo_path, root) or not nfo_path.is_file():
                        continue
                    tag = str(nfo_path.resolve())
                    if tag in targets:
                        continue
                    targets[tag] = {
                        "path": nfo_path,
                        "old_entry": old_entry,
                        "new_entry": new_entry,
                        "meta": {
                            "tmdb_episode_id": (change or {}).get(
                                "tmdb_episode_id"),
                            "old_title": (change or {}).get("old_title", ""),
                            "new_title": (change or {}).get("new_title", ""),
                        },
                    }
                except (OSError, ValueError):
                    continue
        return targets

    @staticmethod
    def _plan_title_nfo_writes(targets: dict[str, dict]):
        """写前预演：读取并解析全部现有 NFO；任一失败整单中止。"""
        plan = []
        for tag in sorted(targets):
            item = targets[tag]
            path = item["path"]
            try:
                old_text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as err:
                return None, f"读取 NFO 失败，已中止：{path}（{err}）"
            new_text, perr = canonical.update_nfo_xml(old_text,
                                                      item["new_entry"])
            if perr:
                return None, f"NFO 解析失败，已中止：{path}（{perr}）"
            plan.append({**item, "old_text": old_text,
                         "will_change": old_text != new_text})
        return plan, ""

    @staticmethod
    def _restore_title_nfos(written: list[dict]) -> None:
        for item in reversed(written or []):
            path = item.get("path")
            backup = item.get("backup")
            try:
                p = Path(str(path))
                if backup and Path(str(backup)).is_file():
                    p.write_bytes(Path(str(backup)).read_bytes())
                elif item.get("old_text") is not None:
                    p.write_text(str(item.get("old_text")), encoding="utf-8")
            except OSError as err:
                logger.warning(
                    f"综艺资源管理器：回滚 NFO 失败 {path}：{err}")

    def _write_title_nfo_targets(self, targets: dict[str, dict]
                                 ):  # noqa: E501
        """预演 + 事务性更新 NFO；任一步失败恢复全部已写文件。"""
        plan, err = self._plan_title_nfo_writes(targets)
        if err:
            return None, [], err
        records: list[dict] = []
        written: list[dict] = []
        try:
            for item in plan:
                path = item["path"]
                if not item.get("will_change"):
                    records.append({
                        "path": str(path), "status": "unchanged",
                        "backup": "", **item.get("meta", {})})
                    continue
                result = canonical.write_locked_nfo(path, item["new_entry"])
                status = result.get("status")
                if status == "skipped" or result.get("error"):
                    raise RuntimeError(result.get("error") or "NFO 写入被跳过")
                record = {"path": str(path), "status": status,
                          "backup": result.get("backup") or "",
                          **item.get("meta", {})}
                records.append(record)
                if status == "written":
                    written.append({
                        "path": str(path),
                        "backup": result.get("backup") or "",
                        "old_text": item.get("old_text"),
                    })
        except Exception as exc:  # noqa: BLE001
            self._restore_title_nfos(written)
            return None, [], f"更新 NFO 失败，已回滚全部已写 NFO：{exc}"
        return records, written, ""

    @_data_locked
    def api_contract_title_decide(self, sub_id: str = "", key: str = "",
                                  action: str = "", confirm: bool = False,
                                  reason: str = "",
                                  payload: dict = Body(default=None)) -> dict:
        """大面积标题变更人工二选一：keep 保留现状 / adopt 采用新标题。"""
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
            action = payload.get("action", action) or ""
            reason = payload.get("reason", reason) or ""
            if "confirm" in payload:
                confirm = payload.get("confirm")
        if not _strict_confirm(confirm):
            return {"success": False,
                    "message": ("需传 confirm=true 人工确认才能执行"
                                "保留现状/采用新标题"),
                    "data": None}
        act = str(action or "").strip().lower()
        if act not in ("keep", "adopt"):
            return {"success": False,
                    "message": "action 非法（仅支持 keep 或 adopt）",
                    "data": None}
        res, contract = self._resolve_contract_target(sub_id=sub_id, key=key)
        if contract is None:
            return {"success": False, "message": "契约不存在", "data": None}
        drift_res = res if res is not None else {
            "tmdb_id": contract.get("tmdb_id"),
            "season": contract.get("season") or 1}
        drift, _snaps, derr = self._contract_drift_status(
            drift_res, contract, refresh=True)
        if derr:
            return {"success": False, "message": derr, "data": None}
        gate = drift.get("title_gate") or {}
        if not gate.get("mass"):
            return {"success": False,
                    "message": ("当前不属于大面积标题变更"
                                f"（{gate.get('count', 0)}/{gate.get('total', 0)} 条，"
                                f"阈值：{gate.get('threshold_text')}，"
                                f"本契约需 ≥{gate.get('required')} 条）"),
                    "data": {"title_gate": gate}}
        ckey = self._contract_identity(contract, key or sub_id)
        if act == "keep":
            existing = self._title_ack_for(contract, res)
            if (existing and gate.get("acknowledged")
                    and existing.get("signature") == gate.get("signature")
                    and str(existing.get("contract_version"))
                    == str(contract.get("contract_version"))):
                return {"success": True,
                        "message": "已确认保留旧标题（幂等）",
                        "data": {"action": "keep", "acknowledged": True,
                                 "title_gate": gate, "ack": existing}}
            ack = {
                "contract_key": ckey,
                "contract_version": contract.get("contract_version"),
                "signature": gate.get("signature"),
                "count": gate.get("count"),
                "total": gate.get("total"),
                "required": gate.get("required"),
                "action": "keep",
                "decided_at": int(time.time()),
            }
            self._save_title_ack(ckey, ack)
            new_gate = dict(gate)
            new_gate.update({"acknowledged": True, "ack": ack,
                             "ack_stale": False})
            return {"success": True,
                    "message": (f"已确认保留旧标题（共 {gate.get('count')} 条"
                                "标题差异不应用，契约与 NFO 保持不变）"),
                    "data": {"action": "keep", "acknowledged": True,
                             "title_gate": new_gate, "ack": ack}}
        # adopt：仅当无其它结构性漂移才允许
        others = [x for x in drift.get("structural") or []
                  if isinstance(x, dict)
                  and x.get("kind") != "mass_title_change"]
        if others:
            msg = ("存在其它结构性漂移，不能采用新标题："
                   + "；".join(str(x.get("reason") or x.get("kind") or "")
                              for x in others[:3]))
            return {"success": False, "blocked": True, "message": msg,
                    "data": {"drift": drift, "title_gate": gate}}
        new_entries, changed, berr = canonical.build_adopted_title_entries(
            contract, drift)
        if berr:
            return {"success": False, "message": berr, "data": None}
        old_entries = list(contract.get("entries") or [])
        old_by_eid = {str(e.get("tmdb_episode_id")): e for e in old_entries}
        new_by_eid = {str(e.get("tmdb_episode_id")): e
                      for e in new_entries or []}
        pairs = []
        for change in changed:
            eid = str(change.get("tmdb_episode_id"))
            pairs.append((old_by_eid.get(eid), new_by_eid.get(eid), change))
        old_version = int(contract.get("contract_version") or 0)
        new_contract, cerr = canonical.confirm_contract_version(
            contract, new_entries, confirm=True,
            reason=reason or (f"采用新标题（大面积标题变更 "
                              f"{gate.get('count')} 条）"),
            show=contract.get("show") or contract.get("title") or "",
            year=contract.get("year") or "",
            key=ckey, sub_id=contract.get("sub_id"),
            tmdb_id=contract.get("tmdb_id"),
            season=contract.get("season") or 1)
        if not new_contract:
            return {"success": False, "message": cerr, "data": None}
        targets = self._collect_title_nfo_targets(drift_res, pairs)
        records, written, nerr = self._write_title_nfo_targets(targets)
        if nerr:
            return {"success": False, "message": nerr, "data": None}
        manifest_id = f"{int(time.time() * 1000)}-{ckey}"
        manifest = {
            "id": manifest_id,
            "key": ckey,
            "sub_id": contract.get("sub_id"),
            "title": contract.get("show") or contract.get("title") or "",
            "created_at": int(time.time()),
            "old_contract_version": old_version,
            "new_contract_version": new_contract.get("contract_version"),
            "old_contract": json.loads(json.dumps(contract,
                                                   ensure_ascii=False)),
            "changes": changed,
            "nfo": records,
            "reason": reason or "",
        }
        old_store = self._contracts_store()
        old_manifests = dict(self.get_data("contract_title_rollbacks") or {})
        try:
            self._save_contract(new_contract)
            manifests = dict(old_manifests)
            manifests[manifest_id] = manifest
            trim = sorted(
                manifests,
                key=lambda k: (manifests[k].get("created_at") or 0, k))
            for old_id in trim[:-20]:
                manifests.pop(old_id, None)
            self.save_data("contract_title_rollbacks", manifests)
        except Exception as exc:  # noqa: BLE001
            try:
                self.save_data("canonical_contracts", old_store)
            except Exception as rollback_err:  # noqa: BLE001
                logger.warning(
                    f"综艺资源管理器：恢复旧契约版本失败 {rollback_err}")
            self._restore_title_nfos(written)
            return {"success": False,
                    "message": f"保存契约/采用清单失败，已回滚：{exc}",
                    "data": None}
        self._clear_title_ack(ckey, contract)
        return {"success": True,
                "message": (f"已采用新标题：契约 v{old_version}→"
                            f"v{new_contract.get('contract_version')}，"
                            f"更新 {len([r for r in records if r.get('status') == 'written'])} 个锁定 NFO"
                            "（未重命名/未移动媒体文件）"),
                "data": {
                    "action": "adopt",
                    "manifest_id": manifest_id,
                    "previous_version": old_version,
                    "contract_version": new_contract.get("contract_version"),
                    "confirmed_version": new_contract.get("confirmed_version"),
                    "changed_count": len(changed),
                    "changes": changed,
                    "nfo": records,
                    "nfo_written": len([r for r in records
                                        if r.get("status") == "written"]),
                    "contract": new_contract,
                }}

    @_data_locked
    def api_contract_title_rollback(self, manifest_id: str = "",
                                    confirm: bool = False,
                                    payload: dict = Body(default=None)) -> dict:
        """按 adopt manifest 回滚标题：版本只增 + 恢复 NFO 标题。"""
        if payload:
            manifest_id = payload.get("manifest_id", manifest_id) or ""
            if "confirm" in payload:
                confirm = payload.get("confirm")
        if not _strict_confirm(confirm):
            return {"success": False,
                    "message": "需传 confirm=true 才能回滚标题采用",
                    "data": None}
        manifests = dict(self.get_data("contract_title_rollbacks") or {})
        manifest = manifests.get(str(manifest_id or ""))
        if not isinstance(manifest, dict):
            return {"success": False, "message": "回滚清单不存在",
                    "data": None}
        if manifest.get("rolled_back_at"):
            return {"success": True,
                    "message": "该标题采用已回滚（幂等）",
                    "data": {"manifest_id": manifest_id,
                             "rolled_back_at": manifest.get("rolled_back_at"),
                             "idempotent": True}}
        ckey = str(manifest.get("key") or "")
        store = self._contracts_store()
        raw = store.get(ckey)
        contract = canonical.normalize_contract(raw) if raw else None
        if contract is None:
            _res, contract = self._resolve_contract_target(
                key=ckey, sub_id=str(manifest.get("sub_id") or ""))
        if contract is None:
            return {"success": False,
                    "message": "当前契约不存在，无法回滚标题", "data": None}
        old_contract = canonical.normalize_contract(
            manifest.get("old_contract") or {})
        old_by_eid = {str(e.get("tmdb_episode_id")): e
                      for e in (old_contract or {}).get("entries") or []}
        changes = list(manifest.get("changes") or [])
        changed_eids = {str(c.get("tmdb_episode_id")) for c in changes}
        cur_entries = list(contract.get("entries") or [])
        new_entries = []
        found = set()
        for raw_entry in cur_entries:
            entry = dict(raw_entry)
            eid = str(entry.get("tmdb_episode_id"))
            if eid in changed_eids and eid in old_by_eid:
                entry["title"] = old_by_eid[eid].get("title") or ""
                found.add(eid)
            new_entries.append(entry)
        if found != changed_eids:
            return {"success": False,
                    "message": "回滚清单中的部分条目在当前契约中不存在",
                    "data": None}
        old_version = int(contract.get("contract_version") or 0)
        new_contract, cerr = canonical.confirm_contract_version(
            contract, new_entries, confirm=True,
            reason=f"回滚标题采用 manifest {manifest_id}",
            show=contract.get("show") or contract.get("title") or "",
            year=contract.get("year") or "",
            key=ckey, sub_id=contract.get("sub_id"),
            tmdb_id=contract.get("tmdb_id"),
            season=contract.get("season") or 1)
        if not new_contract:
            return {"success": False, "message": cerr, "data": None}
        targets: dict[str, dict] = {}
        for record in manifest.get("nfo") or []:
            if not isinstance(record, dict):
                continue
            eid = str(record.get("tmdb_episode_id") or "")
            old_entry = old_by_eid.get(eid)
            path_text = str(record.get("path") or "")
            if not old_entry or not path_text:
                continue
            try:
                path = Path(path_text)
                if not path.is_file():
                    continue
                targets[str(path.resolve())] = {
                    "path": path, "old_entry": None,
                    "new_entry": old_entry,
                    "meta": {"tmdb_episode_id": eid,
                             "old_title": (record.get("new_title") or ""),
                             "new_title": (record.get("old_title") or "")},
                }
            except (OSError, ValueError):
                continue
        records, written, nerr = self._write_title_nfo_targets(targets)
        if nerr:
            return {"success": False, "message": nerr, "data": None}
        old_store = self._contracts_store()
        try:
            self._save_contract(new_contract)
            manifests = dict(self.get_data("contract_title_rollbacks") or {})
            saved = dict(manifest)
            saved["rolled_back_at"] = int(time.time())
            saved["rollback_contract_version"] = new_contract.get(
                "contract_version")
            saved["rollback_nfo"] = records
            manifests[str(manifest_id)] = saved
            self.save_data("contract_title_rollbacks", manifests)
        except Exception as exc:  # noqa: BLE001
            try:
                self.save_data("canonical_contracts", old_store)
            except Exception as rollback_err:  # noqa: BLE001
                logger.warning(
                    f"综艺资源管理器：恢复契约失败 {rollback_err}")
            self._restore_title_nfos(written)
            return {"success": False,
                    "message": f"保存回滚结果失败，已恢复：{exc}",
                    "data": None}
        self._clear_title_ack(ckey, contract)
        return {"success": True,
                "message": (f"已回滚标题采用：契约 v{old_version}→"
                            f"v{new_contract.get('contract_version')}，"
                            f"恢复 {len([r for r in records if r.get('status') == 'written'])} 个 NFO"),
                "data": {
                    "manifest_id": manifest_id,
                    "previous_version": old_version,
                    "contract_version": new_contract.get("contract_version"),
                    "confirmed_version": new_contract.get("confirmed_version"),
                    "contract": new_contract,
                    "nfo": records,
                    "nfo_written": len([r for r in records
                                        if r.get("status") == "written"]),
                }}

    def api_staging(self, sub_id: str = "", key: str = "",
                    payload: dict = Body(default=None)) -> dict:
        if payload:
            sub_id = payload.get("sub_id", sub_id) or ""
            key = payload.get("key", key) or ""
        items = list(self.get_data("staging") or [])
        want = str(sub_id or key or "").strip()
        if want:
            items = [i for i in items if isinstance(i, dict)
                     and str(i.get("res_key") or "") == want]
        pending = sum(1 for i in items if isinstance(i, dict)
                      and i.get("status") == canonical.STAGING_STATUS_PENDING)
        return {"success": True, "message": "",
                "data": {"items": items, "count": len(items),
                         "pending": pending}}

    # ---------- 配置页 / 详情页 ----------
    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """基础配置（v1.8.0 起只保留全局基础设置）。

        框架分层：
        - 本页：启用、定时、全局下载/入库/第二链接目录、下载器、标签分类、
          刮削/Emby、S0 可用性、季目录格式、搜索预算等「全局基础设施」。
        - 查看数据页：纳入哪些资源、每个资源的规则（季/包含排除关键字/
          启停/移除），以及按规则从 TMDB 查到的每集下载入库情况。
        资源与个性化规则全部由数据页 API 维护，点击即保存生效。
        """
        _dl_check = check_path(self._download_dir)
        _lib_check = check_path(self._library_dir)
        downloader_items = [{"title": f"{name}（MP 配置）", "value": name}
                            for name in self._mp_qb_configs()]
        try:
            emby_items = list(self._mp_emby_configs().keys())
        except Exception:  # noqa: BLE001
            emby_items = []
        # 旧配置 downloader=__manual__ 时后端仍读已存 qb_* 兼容，
        # 但表单不再暴露手动 qB 连接填写。

        def field(component, model, label, cols=12, md=6, **props):
            return {"component": "VCol", "props": {"cols": cols, "md": md},
                    "content": [{"component": component,
                                 "props": {"model": model, "label": label,
                                           **props}}]}

        def check_alert(pending_model, result, prefix):
            return {"component": "VAlert", "props": {
                "type": ("success" if result["ok"] else "warning"),
                "variant": "tonal", "class": "mb-3",
                "text": "{{ " + pending_model + " ? "
                        "'已记录检测请求：保存后此处刷新为新目录检测结果' "
                        ": '" + prefix + result["message"] + "' }}"}}

        basic = [
            {"component": "VAlert", "props": {
                "type": "info", "variant": "tonal", "class": "mb-3",
                "text": "此处仅设置全局基础项。要管理综艺资源与每个资源的"
                        "规则（默认季、包含/排除关键字、启停、移除），"
                        "并查看 TMDB 每集下载入库情况，请到「查看数据」页。"}},
            {"component": "VRow", "props": {"class": "mt-2"}, "content": [
                field("VSwitch", "enabled", "启用插件", cols=6, md=6),
                field("VSwitch", "onlyonce", "立即运行一次",
                      cols=6, md=6),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "cron", "定时 Cron / 分钟间隔", md=6,
                      hint="如 0 */6 * * * 表示每 6 小时；或 interval:99 表示每 99 分钟",
                      **{"persistent-hint": True}),
                field("VTextField", "search_budget_seconds",
                      "搜索预算（秒）", md=6, type="number",
                      hint="单资源一轮搜索的时间上限",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "download_dir", "插件下载目录", md=9,
                      hint="必须在 MP 监控整理目录之外，避免被整理管线误刮削；"
                           "每剧自动建同名子目录",
                      **{"persistent-hint": True}),
                # v1.6.0 按钮写法（FormRender 源码确认）：标签放节点 text，
                # onclick 用字符串函数只改 model 标记，保存时执行真实动作。
                {"component": "VCol", "props": {"cols": 12, "md": 3},
                 "content": [{"component": "VBtn",
                              "text": "检测目录",
                              "props": {
                                  "color": "primary", "variant": "tonal",
                                  "block": True, "height": 56,
                                  "prepend-icon": "mdi-folder-check-outline",
                                  "onclick":
                                      "function(e) { "
                                      "model._dl_check_pending = true; }"}}]},
            ]},
            check_alert("_dl_check_pending", _dl_check, "下载目录检测："),
            {"component": "VRow", "content": [
                field("VTextField", "library_dir", "整理入库根目录", md=12,
                      hint="全局入库根目录；每剧在其下自动建「剧名 (年)/Season 0」",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "second_link_dir", "第二硬链接目录", md=6,
                      hint="可选，如 115 上传监控目录，留空不链",
                      **{"persistent-hint": True}),
                field("VSelect", "downloader", "qB 下载器", md=6,
                      items=downloader_items, clearable=True,
                      hint="直连 Web API；复用 MP 配置凭据",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "season_dir_fmt", "季目录格式", md=6,
                      hint="默认 Season {season}",
                      **{"persistent-hint": True}),
                field("VSwitch", "download_when_s0_unavailable",
                      "S0 不可用时仍下载", md=6,
                      hint="关=仅记录不下载，S0 恢复后自动下载",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VSwitch", "scrape_after_organize", "入库后精准刮削", md=6,
                      hint="入库后调 MP 内核写精确 TMDB nfo",
                      **{"persistent-hint": True}),
                field("VSelect", "emby_server", "刷新用 Emby 服务器", md=6,
                      items=[{"title": f"{n}（MP 配置）", "value": n}
                             for n in emby_items],
                      clearable=True,
                      hint="留空则只刮削不刷新",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VSwitch", "use_tag", "加标签", cols=6, md=4),
                field("VTextField", "tag_name", "标签名", md=8),
            ]},
            {"component": "VRow", "content": [
                field("VSwitch", "use_category", "设分类", cols=6, md=4),
                field("VTextField", "category_name", "分类名", md=8),
            ]},
        ]

        # v1.10.0：每剧关键字手动输入（配置表单通道）。
        # PageRender 数据页没有 model 双向绑定，无法在规则卡片里放文本框，
        # 因此在配置表单为每个资源生成 include/exclude 两个 VTextField；
        # 保存后 init_plugin → _apply_keyword_form 同步进 managed_resources，
        # 并把这两个字段写进 kw_form_snapshot（只应用「与上次展示值不同」
        # 的字段，避免数据页上的改动被旧快照覆盖）。
        kw_fields: dict[str, Any] = {}
        kw_pick_fields: dict[str, Any] = {}
        kw_rows = []
        for res in list(getattr(self, "_resources", None) or []):
            key = res.get("key") or ""
            inc_name = kw_form_field(key, "include")
            exc_name = kw_form_field(key, "exclude")
            pick_name = kw_pick_field(key)
            kw_fields[inc_name] = ",".join(res.get("include") or [])
            kw_fields[exc_name] = ",".join(res.get("exclude") or [])
            candidates = self._keyword_candidates(res)
            selected = [w for w in (res.get("include") or [])
                        if w in candidates]
            kw_pick_fields[pick_name] = selected
            show = res.get("title") or key or ""
            kw_rows.append({
                "component": "VRow", "props": {"class": "mt-1"},
                "content": [
                    field("VTextField", inc_name, f"{show} · 包含关键字",
                          md=4, hint="手动输入，留空=包含全收",
                          **{"persistent-hint": True}),
                    field("VSelect", pick_name,
                          f"{show} · S0 候选关键字（勾选）", md=4,
                          items=[{"title": c, "value": c}
                                 for c in candidates],
                          multiple=True, chips=True, clearable=True,
                          hint="来自 TMDB Season 0 单集标题",
                          **{"persistent-hint": True}),
                    field("VTextField", exc_name, f"{show} · 排除关键字",
                          md=4, hint="留空=不排除",
                          **{"persistent-hint": True}),
                ]})
        self.save_data("kw_pick_snapshot",
                       {k: ",".join(v) for k, v in kw_pick_fields.items()})
        if kw_rows:
            basic.append({"component": "VAlert", "props": {
                "type": "info", "variant": "tonal", "class": "mt-3",
                "title": "每剧关键字（手动输入）",
                "text": "候选项从 TMDB Season 0 单集标题自动提取，"
                        "勾选后与手动输入合并（逗号/空格/顿号分隔，去重）；"
                        "留空=包含全收/排除不排除。保存后同步到数据页规则。"}})
            basic.extend(kw_rows)
        self.save_data("kw_form_snapshot", kw_fields)

        form = [{"component": "VForm", "content": basic}]
        defaults: dict[str, Any] = {
            "enabled": False, "onlyonce": False,
            "cron": "0 */6 * * *", "download_dir": "", "library_dir": "",
            "second_link_dir": "", "downloader": "", "use_tag": True,
            "tag_name": "VarietyResourceManager", "use_category": False,
            "category_name": "综艺衍生", "qb_host": "", "qb_port": "",
            "qb_username": "", "qb_password": "", "qb_ssl": False,
            "season_dir_fmt": "Season {season}",
            "download_when_s0_unavailable": False,
            "search_budget_seconds": 180,
            "scrape_after_organize": True, "emby_server": "",
            "emby_url": "", "emby_api_key": "",
            "_dl_check_pending": False,
        }
        # v1.10.0：每剧关键字文本框的初始值（GET form 合并 model 用）
        defaults.update(kw_fields)
        # v1.12.0：S0 候选关键字勾选控件初始值
        defaults.update(kw_pick_fields)
        return form, defaults

    def get_page(self) -> list[dict]:
        """详情页（v1.9.0）：总览 + tab 页签（资源配置规则 / TMDB 资源情况）。

        PageRender 只透传 props、不做 model 双向绑定（见 MP 前端
        PageRender.vue），VTabs/VSelect 选中值无法回传插件。故页签、
        订阅下拉选中、左侧资源选中都用「按钮点击 → 调 API 存 ui_state
        → 宿主自动刷新页面」实现，视觉上仍是 tab + 下拉框 + 左列表右详情：
        - 页签：资源配置规则 / TMDB 资源 · 每集下载与入库情况；
        - 规则页签：上方下拉框选订阅剧 + 添加；下方左列资源名、
          右侧显示所选资源的规则（启停/默认季/关键字/移除），点击即生效；
        - 统计页签：按规则到 TMDB Season 0 查到的每集下载与入库情况。
        """
        records = list((self.get_data("records") or {}).values())
        pending = self.get_data("pending") or []
        totals = self.get_data("s0_totals") or {}
        stats_by_key = {r["key"]: resource_stats(r, records,
                                                  totals.get(r["key"]))
                        for r in self._resources}
        ui = dict(self.get_data("ui_state") or {})
        tab = ui.get("tab") if ui.get("tab") in ("rules", "stats") else "rules"
        res_keys = [r["key"] for r in self._resources]
        selected_key = ui.get("selected_resource") or ""
        if selected_key not in res_keys:
            selected_key = res_keys[0] if res_keys else ""
        selected_res = next((r for r in self._resources
                             if r["key"] == selected_key), None)

        # ---- 通用小组件（与 get_form 资源管理页一致的风格）----
        def span(text):
            return {"component": "span", "text": str(text)}

        def div(content, cls=None):
            node = {"component": "div", "content": content}
            if cls:
                node["props"] = {"class": cls}
            return node

        def chip(text, color=None):
            props = {"size": "small", "variant": "tonal", "class": "ma-1"}
            if color:
                props["color"] = color
            return {"component": "VChip", "props": props,
                    "content": [span(text)]}

        def card(title_content, body, cls="mb-3"):
            content = []
            if title_content:
                content.append({"component": "VCardTitle",
                                "content": title_content})
            content.append({"component": "VCardText", "content": body})
            return {"component": "VCard",
                    "props": {"variant": "outlined", "class": cls},
                    "content": content}

        def alert(text, kind="info"):
            return {"component": "VAlert", "props": {
                "type": kind, "variant": "tonal", "class": "mb-3",
                "text": text}}

        def tile(label, value, color=None, cols=6, md=2):
            value_node = div([span(value)],
                             "text-h6 font-weight-bold"
                             + (f" text-{color}" if color else ""))
            return {"component": "VCol",
                    "props": {"cols": cols, "sm": 4, "md": md},
                    "content": [{"component": "VCard",
                                 "props": {"variant": "outlined",
                                           "class": "h-100"},
                                 "content": [{"component": "VCardText",
                                              "props": {"class": "pa-3"},
                                              "content": [
                        div([span(label)],
                            "text-caption text-medium-emphasis"),
                        value_node]}]}]}

        def progress(label, value, total, pct, color):
            return {"component": "VCol", "props": {"cols": 12, "md": 6},
                    "content": [
                        div([span(f"{label}　"),
                             span(f"{value}/{total}"),
                             chip(f"{pct}%", color)],
                            "text-subtitle-2 mb-1"),
                        {"component": "VProgressLinear",
                         "props": {"model-value": pct, "color": color,
                                   "height": 8, "rounded": True}}]}

        def res_title(res):
            return res["title"] + (f" ({res['year']})"
                                    if res["year"] else "")

        def res_header(res, extra=()):
            header = [span(f"{res_title(res)}　"),
                      chip("管理中" if res["enabled"] else "已停用",
                           "success" if res["enabled"] else "warning"),
                      chip(f"第 {res['season']} 季", "primary"),
                      chip("订阅" if res["source"] == "sub"
                           else "手动添加")]
            if res["tmdb_id"]:
                header.append(chip(f"TMDB {res['tmdb_id']}"))
            header.extend(extra)
            return header

        def kw_chips(res):
            body = [div([span("包含关键字")],
                        "text-caption text-medium-emphasis")]
            body.append(div([chip(w, "success") for w in res["include"]]
                            or [chip("全收")]))
            if res["exclude"]:
                body.append(div([span("排除关键字")],
                                "text-caption text-medium-emphasis mt-2"))
                body.append(div([chip(w, "error")
                                 for w in res["exclude"]]))
            return body

        status_color = {"organized": "success", "downloading": "info",
                        "download_failed": "error",
                        "torrent_missing": "error",
                        "no_target": "error",
                        "pending": "warning",
                        "pending_downloaded": "warning",
                        "matched_manual": "warning"}

        # ---- 顶部总览条 ----
        agg = {k: sum(s[k] for s in stats_by_key.values())
               for k in ("organized", "downloading", "pending", "failed")}
        overview = card(None, [{"component": "VRow", "content": [
            tile("管理中资源",
                 f"{sum(1 for r in self._resources if r['enabled'])}"
                 f" / {len(self._resources)}", "primary"),
            tile("已入库", agg["organized"], "success"),
            tile("下载中", agg["downloading"], "info"),
            tile("失败", agg["failed"],
                 "error" if agg["failed"] else None),
            tile("记录总数", len(records)),
        ]}])

        # ---- 数据页交互按钮 / 页签条 ----
        # PageRender events.click={api,method,params}：点击调插件 API
        # 后宿主自动重新拉取本页（handleAction），params 为服务端静态值，
        # 故每个按钮/页签/下拉项的参数在此算好；选中态存 ui_state。
        def api_btn(text, path, params, color="primary",
                    variant="tonal", size="small", extra_props=None):
            props = {"variant": variant, "size": size, "class": "ma-1"}
            if color:
                props["color"] = color
            if extra_props:
                props.update(extra_props)
            return {"component": "VBtn", "text": text, "props": props,
                    "events": {"click": {
                        "api": f"plugin/VarietyResourceManager{path}",
                        "method": "post", "params": params}}}

        def tab_btn(label, key):
            active = tab == key
            props = {
                "variant": "text", "class": "text-none px-4",
                "ripple": False,
                "style": "border-radius:0;border-bottom:2px solid "
                         + ("rgb(var(--v-theme-primary))" if active
                            else "transparent"),
            }
            if active:
                props["color"] = "primary"
            return {"component": "VBtn", "text": label, "props": props,
                    "events": {"click": {
                        "api": "plugin/VarietyResourceManager/ui/state",
                        "method": "post", "params": {"tab": key}}}}

        tab_bar = {"component": "div", "props": {"class": "mb-3"},
                   "content": [
                       {"component": "div",
                        "props": {"class": "d-flex align-center flex-wrap"},
                        "content": [
                            tab_btn("资源配置规则", "rules"),
                            tab_btn("TMDB 资源 · 每集下载与入库情况",
                                    "stats"),
                        ]},
                       {"component": "VDivider"}]}

        # ---- 文件统计：左选资源 → 右选集（TMDB S0 按关键字规则
        # 过滤）→ 集详情；未获取的集也列出（v1.5.1）----
        def record_lines(r):
            lines = []
            if r.get("title"):
                lines.append(f"源种子：{r['title']}"
                             + (f"（{r['site_name']}）"
                                if r.get("site_name") else ""))
            if r.get("hash"):
                lines.append(f"Hash：{r['hash']}")
            for f in r.get("files") or []:
                if f.get("src"):
                    lines.append(f"下载：{f['src']}")
                if f.get("dst"):
                    lines.append(f"入库：{f['dst']}"
                                 + (f"（{f['mode']}）"
                                    if f.get("mode") else ""))
                if f.get("dst2"):
                    lines.append(f"第二链接：{f['dst2']}")
            if r.get("unresolved_files"):
                lines.append("未整理文件："
                             + "、".join(r["unresolved_files"]))
            return lines

        def record_detail(r):
            return [div([chip(status_label(r),
                              status_color.get(r.get("status")))]
                        + ([chip(r["extra_type"])]
                           if r.get("extra_type") else [])),
                    *[div([span(line)],
                          "text-caption text-medium-emphasis text-break")
                      for line in record_lines(r)]]

        if not self._resources:
            files_tab = [alert(
                "尚未纳入管理资源：请在「资源配置规则」页签的上方"
                "下拉框选择订阅电视剧并点击「添加」。", "warning")]
        else:
            res_panels = []
            # 规则页签不查 TMDB（避免每资源回源拖慢打开速度），
            # 仅统计页签渲染时构建集列表。
            for res in (self._resources if tab == "stats" else []):
                mine = [r for r in records
                        if r.get("sub_id") == res["key"]]
                episodes, s0_stale = self._specials_cached(res)
                rows = s0_episode_rows(episodes, res["include"],
                                       res["exclude"], res.get("season"),
                                       mine) if episodes else []
                # 总数以规则过滤后的集列表为准，与下方列表同口径
                stats = resource_stats(
                    res, records,
                    len(rows) if episodes else totals.get(res["key"]))
                res_dot = "●" if res["enabled"] else "○"
                body = [
                    {"component": "VRow", "content": [
                        tile("应获取", stats["total"], md=2),
                        tile("已入库", stats["organized"], "success", md=2),
                        tile("下载中", stats["downloading"], "info", md=2),
                        tile("未获取",
                             sum(1 for row in rows
                                 if row["status"] == "missing")
                             if rows else "—", md=2),
                        tile("失败", stats["failed"],
                             "error" if stats["failed"] else None, md=2),
                    ]},
                    {"component": "VRow", "props": {"class": "mt-1"},
                     "content": [
                        progress("下载进度", stats["downloaded"],
                                 stats["total"], stats["download_pct"],
                                 "info"),
                        progress("入库进度", stats["organized"],
                                 stats["total"], stats["organized_pct"],
                                 "success")]},
                    div(kw_chips(res), "mt-3"),
                ]
                extra = []
                if not episodes:
                    extra.append(chip("TMDB 集列表不可用", "warning"))
                elif s0_stale:
                    extra.append(chip("集列表为缓存数据", "warning"))
                panel = [card(res_header(res, extra), body)]
                if rows:
                    ep_panels = []
                    for row in rows[:200]:
                        ep = row["episode_number"]
                        missing = row["status"] == "missing"
                        label = ("未获取" if missing else
                                 status_label(row["records"][0]))
                        ep_title = [div([
                            div([span(f"S00E{ep:02d} · {label}")],
                                "text-subtitle-2"),
                            div([span(row["name"] or "")],
                                "text-caption text-medium-emphasis"),
                        ], "text-left py-1")]
                        detail = [
                            div([chip(f"S00E{ep:02d}", "primary"),
                                 chip(label, None if missing else
                                      status_color.get(row["status"]))]
                                + ([chip(f"播出 {row['air_date']}")]
                                   if row["air_date"] else [])),
                            div([span(row["name"] or "")],
                                "text-subtitle-1 mt-1"),
                        ]
                        if missing:
                            detail.append(div(
                                [chip("下载：未下载", "warning"),
                                 chip("入库：未入库")]))
                            detail.append(alert(
                                "未获取：TMDB 上有这一集，尚未搜索到"
                                "符合关键字规则的资源，或还没运行一轮。"))
                        else:
                            best = row["records"][0]
                            dl = ("已下载" if best.get("status") in
                                  ("organized", "pending_downloaded")
                                  or best.get("files") else
                                  status_label(best)
                                  if best.get("status") == "downloading"
                                  else "未下载")
                            detail.append(div([
                                chip(f"下载：{dl}",
                                     "success" if dl == "已下载"
                                     else "info" if "下载中" in dl
                                     else "warning"),
                                chip("入库：已入库"
                                     if row["status"] == "organized"
                                     else "入库：未入库",
                                     "success"
                                     if row["status"] == "organized"
                                     else None)]))
                            for r in row["records"]:
                                detail.extend(record_detail(r))
                        ep_panels.append({
                            "component": "VExpansionPanel",
                            "props": {"value": ep},
                            "content": [
                                {"component": "VExpansionPanelTitle",
                                 "content": ep_title},
                                {"component": "VExpansionPanelText",
                                 "content": detail}]})
                    panel.append(card(
                        [span(f"集列表（{len(rows)} 集，"
                              "按关键字规则从 TMDB Season 0 过滤，"
                              "点集展开详情）")],
                        [{"component": "VExpansionPanels",
                          "props": {"variant": "accordion"},
                          "content": ep_panels}], cls=""))
                    if len(rows) > 200:
                        panel.append(alert(
                            f"集列表仅展示前 200 集，共 {len(rows)} 集。"))
                elif not episodes:
                    panel.append(alert(
                        "TMDB Season 0 集列表暂不可用（无 TMDB ID 或"
                        "回源失败且无缓存），下方只显示已发现的记录；"
                        "运行一轮或 TMDB 恢复后这里会按关键字规则"
                        "列出应获取的集。", "warning"))
                else:
                    panel.append(alert(
                        "TMDB Season 0 中没有符合当前关键字规则的集，"
                        "检查包含/排除关键字与默认季设置。", "warning"))
                res_panels.append({
                    "component": "VExpansionPanel",
                    "props": {"value": res["key"]},
                    "content": [
                        {"component": "VExpansionPanelTitle",
                         "content": [div(
                             [span(f"{res_dot} {res['title']} "
                                   f"S{res['season']:02d}　"),
                              chip(f"已入库 {stats['organized']}"
                                   f"/{stats['total']}", "success")]
                             + ([chip(f"下载中 {stats['downloading']}",
                                      "info")]
                                if stats["downloading"] else []))]},
                        {"component": "VExpansionPanelText",
                         "content": panel}]})
            files_tab = [
                div([span(f"资源列表（{len(self._resources)}），"
                          "点资源展开文件统计与集列表")],
                    "text-subtitle-2 mb-2"),
                {"component": "VExpansionPanels",
                 "props": {"variant": "accordion"},
                 "content": res_panels}]


        # ---- v1.9.0 规则页签：下拉框选订阅添加 + 左资源列表 / 右规则 ----
        subs_by_id, subs_ok = self._subs_by_id()
        managed_keys = {r["key"] for r in self._resources}
        pending_raw = str(ui.get("pending_sub_id") or "").strip()
        try:
            pending_id = int(pending_raw) if pending_raw else None
        except (TypeError, ValueError):
            pending_id = None
        pending_info = (subs_by_id.get(pending_id)
                        if pending_id is not None else None)
        pending_managed = (pending_id is not None
                           and resource_key(sub_id=pending_id)
                           in managed_keys)

        def kw_toggle_row(res, field_name, label, color):
            cur = list(res[field_name])
            # v1.10.0：预设 + 当前已有词（含配置页手动输入的自定义词）的并集，
            # 保证自定义词在数据页也能看到并一键点掉。
            words = list(KEYWORD_PRESETS)
            for w in cur:
                if w not in words:
                    words.append(w)
            btns = []
            for w in words:
                on = w in cur
                new = [x for x in cur if x != w] if on else cur + [w]
                btns.append(api_btn(
                    ("✓ " if on else "") + w, "/resources/update",
                    {"key": res["key"],
                     field_name: ",".join(new)},
                    color=color if on else None,
                    variant="flat" if on else "outlined"))
            return [div([span(f"{label}（点击切换，✓=已选；全不选=全收/不排除。"
                              "自定义词请在「插件设置」页的「每剧关键字"
                              "（手动输入）」里填写、保存）")],
                        "text-caption text-medium-emphasis mt-2"),
                    div(btns)]

        def res_rules_panel(res):
            if res is None:
                return alert("请在左侧选择资源。", "info")
            stat = stats_by_key.get(res["key"]) or {}
            body = [
                div([
                    api_btn("停用" if res["enabled"] else "启用",
                            "/resources/update",
                            {"key": res["key"],
                             "enabled": not res["enabled"]},
                            color="warning" if res["enabled"]
                            else "success"),
                    api_btn("默认季 −", "/resources/update",
                            {"key": res["key"],
                             "season": max(0, res["season"] - 1)}),
                    chip(f"默认季 {res['season']}", "primary"),
                    api_btn("默认季 ＋", "/resources/update",
                            {"key": res["key"],
                             "season": res["season"] + 1}),
                    api_btn("× 移除管理", "/resources/delete",
                            {"key": res["key"]}, color="error"),
                ]),
                div([span("默认季 = 搜索与期号映射用的季：搜索词"
                          "带「第X季」、TMDB 集名按第X季过滤。"
                          "综艺跨季时改这里。")],
                    "text-caption text-medium-emphasis"),
            ]
            cur_resolution = normalize_resolution(res.get("resolution"))
            res_btns = []
            for value in RESOLUTION_OPTIONS:
                selected = cur_resolution == value
                res_btns.append(api_btn(
                    ("✓ " if selected else "") + RESOLUTION_LABELS.get(value, value),
                    "/resources/update",
                    {"key": res["key"], "resolution": value},
                    color="primary" if selected else None,
                    variant="flat" if selected else "outlined"))
            body.append(div([span(
                "清晰度（点击切换并保存；默认 2160p；"
                "自动=跟随订阅规则、不额外限制清晰度）")],
                "text-caption text-medium-emphasis mt-2"))
            body.append(div(res_btns))
            sub_rules = res.get("sub_rules") or {}
            if sub_rules:
                rule_bits = []
                if sub_rules.get("filter_groups"):
                    rule_bits.append("过滤组 " + ", ".join(sub_rules["filter_groups"]))
                for field_key, label in (
                        ("include", "包含"), ("exclude", "排除"),
                        ("quality", "质量"), ("effect", "特效"),
                        ("resolution", "订阅分辨率")):
                    if sub_rules.get(field_key):
                        rule_bits.append(f"{label} {sub_rules[field_key]}")
                if rule_bits:
                    body.append(div([span(
                        "已继承订阅规则：" + "；".join(rule_bits))],
                        "text-caption text-medium-emphasis mt-1"))
            body += kw_toggle_row(res, "include", "包含关键字",
                                  "success")
            body += kw_toggle_row(res, "exclude", "排除关键字",
                                  "error")
            body.append(div([
                span(f"搜索词：{res['title']}（默认用剧名）　"
                     f"TMDB：{res['tmdb_id'] or '未绑定'}　"
                     f"已入库 {stat.get('organized', 0)}/"
                     f"{stat.get('total', 0)}")],
                "text-caption text-medium-emphasis mt-3"))
            return card(res_header(res), body, cls="h-100")

        # 下拉框：VMenu activator="parent" 把父 div 变成激活器（Vuetify 3
        # 原生支持），点击弹出所有订阅电视剧；选中项通过 API 存 ui_state，
        # 刷新后下拉框显示当前选中，再点「添加」提交。
        pick_rows = []
        subs_sorted = sorted(
            subs_by_id.items(),
            key=lambda kv: (str((kv[1] or {}).get("title") or ""), kv[0]))
        for sub_id, info in subs_sorted:
            title = (info or {}).get("title") or f"订阅 {sub_id}"
            season = (info or {}).get("season") or 1
            label = f"{title} · 第{season}季"
            if resource_key(sub_id=sub_id) in managed_keys:
                pick_rows.append({
                    "component": "VBtn",
                    "text": label + "（已纳入）",
                    "props": {"variant": "text", "block": True,
                              "class": "text-none justify-start",
                              "disabled": True, "ripple": False}})
                continue
            picked = sub_id == pending_id
            props = {"variant": "tonal" if picked else "text",
                     "block": True, "ripple": False,
                     "class": "text-none justify-start"}
            if picked:
                props["color"] = "primary"
            pick_rows.append({
                "component": "VBtn",
                "text": ("✓ " if picked else "") + label,
                "props": props,
                "events": {"click": {
                    "api": "plugin/VarietyResourceManager/ui/state",
                    "method": "post",
                    "params": {"pending_sub_id": str(sub_id)}}}})

        if pending_info is not None:
            season = pending_info.get("season") or 1
            selector_text = (f"{pending_info.get('title') or '订阅'}"
                             f" · 第{season}季"
                             + ("（已纳入管理）" if pending_managed else ""))
            selector_cls = "text-body-2"
        else:
            selector_text = "请选择要添加的订阅电视剧…"
            selector_cls = "text-body-2 text-medium-emphasis"

        menu = {
            "component": "VMenu",
            "props": {"activator": "parent", "location": "bottom start",
                      "close-on-content-click": True},
            "content": [
                {"component": "VCard", "props": {"class": "pa-1"},
                 "content": [
                     {"component": "div",
                      "props": {"style": "max-height: 340px; min-width: 280px;"
                                         " max-width: 440px; overflow-y: auto;"
                                         " padding: 4px;"},
                      "content": pick_rows or [div(
                          [span("暂无订阅电视剧")],
                          "text-caption text-medium-emphasis pa-3")]}]}]}
        selector_box = {
            "component": "div",
            "props": {"class": "d-flex align-center justify-space-between "
                               "px-3 py-2 rounded border",
                      "style": "cursor: pointer; min-height: 44px;"},
            "content": [
                menu,
                {"component": "div",
                 "props": {"class": "flex-grow-1 " + selector_cls},
                 "content": [span(selector_text)]},
                {"component": "span", "text": "▾",
                 "props": {"class": "text-medium-emphasis ml-2"}},
            ]}

        add_bar = []
        if not subs_ok:
            add_bar.append(alert(
                "读取订阅失败，暂时无法添加；请稍后刷新重试。", "warning"))
        elif not subs_by_id:
            add_bar.append(alert(
                "当前没有订阅电视剧，请先在 MP 中订阅剧集。", "warning"))
        else:
            can_add = pending_info is not None and not pending_managed
            btns = [api_btn(
                "添加", "/resources/add_selected", {}, variant="flat",
                extra_props={"disabled": not can_add})]
            if pending_id is not None:
                btns.append(api_btn("取消选择", "/ui/state",
                                    {"pending_sub_id": ""},
                                    color=None, variant="text"))
            btns.append(chip(f"共 {len(subs_by_id)} 个订阅"))
            add_bar.append({
                "component": "VRow", "props": {"class": "align-center ga-2"},
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 8},
                     "content": [selector_box]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4},
                     "content": [div(btns,
                                     "d-flex align-center flex-wrap")]},
                ]})

        rules_body = [
            alert("资源配置规则点击即保存生效，下一轮运行按新规则执行。"
                  "搜索候选会按继承的订阅规则（包含/排除、质量、特效、过滤规则组等）"
                  "与本资源清晰度筛选；清晰度默认 2160p。"
                  "搜索词默认用剧名；下载/入库目录在「设置」页全局配置，"
                  "每剧自动建同名子目录。", "info"),
            div([span("添加管理资源")], "text-subtitle-2 mb-2"),
            *add_bar,
            div([span(f"资源列表（{len(self._resources)}）　"
                      "左侧选择资源，右侧查看并调整规则")],
                "text-subtitle-2 mt-4 mb-2"),
        ]
        if not self._resources:
            rules_body.append(alert(
                "尚未纳入管理资源：请在上方下拉框选择订阅电视剧，"
                "再点击「添加」。", "info"))
        else:
            left_items = []
            for res in self._resources:
                active = res["key"] == selected_key
                stat = stats_by_key.get(res["key"]) or {}
                props = {"variant": "tonal" if active else "text",
                         "block": True, "ripple": False,
                         "class": "text-none justify-start mb-1 px-3",
                         "rounded": "lg"}
                if active:
                    props["color"] = "primary"
                left_items.append({
                    "component": "VBtn", "props": props,
                    "events": {"click": {
                        "api": "plugin/VarietyResourceManager/ui/state",
                        "method": "post",
                        "params": {"selected_resource": res["key"]}}},
                    "content": [
                        {"component": "div",
                         "props": {"class": "text-left py-1"},
                         "content": [
                             div([span(
                                 f"{'●' if res['enabled'] else '○'} "
                                 f"{res['title']} S{res['season']:02d}")],
                                 "text-subtitle-2 font-weight-medium"),
                             div([span(
                                 f"{'订阅' if res['source'] == 'sub' else '手动'}"
                                 f" · {'启用' if res['enabled'] else '停用'}"
                                 f" · 清晰度 {RESOLUTION_LABELS.get(normalize_resolution(res.get('resolution')), '2160p')}"
                                 f" · 已入库 {stat.get('organized', 0)}/"
                                 f"{stat.get('total', 0)}")],
                                 "text-caption text-medium-emphasis")]}]})
            left = {
                "component": "VCard", "props": {"variant": "outlined",
                                                "class": "h-100"},
                "content": [
                    {"component": "VCardText", "props": {"class": "pa-2"},
                     "content": left_items}]}
            rules_body.append({
                "component": "VRow", "props": {"class": "mt-1"},
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 4},
                     "content": [left]},
                    {"component": "VCol", "props": {"cols": 12, "md": 8},
                     "content": [res_rules_panel(selected_res)]},
                ]})

        contract_section = None
        if tab == "stats":
            # v1.13.x：只读契约状态可视化（不发网络请求/不写契约/不改文件）
            try:
                raw_store = self._contracts_store()
                normalized = []
                for store_key, raw in raw_store.items():
                    contract = canonical.normalize_contract(raw)
                    if contract:
                        normalized.append((store_key, contract))
                res_order = {str(r.get("key") or ""): idx
                             for idx, r in enumerate(self._resources)}
                normalized.sort(key=lambda kv: (
                    res_order.get(str(kv[1].get("key") or kv[0]), 9999),
                    str(kv[1].get("key") or kv[0])))
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：读取契约状态失败 {err}")
                normalized = []
            snap_store = self.get_data("tmdb_snapshots") or {}
            if not isinstance(snap_store, dict):
                snap_store = {}
            staging_items = self.get_data("staging") or []
            if not isinstance(staging_items, list):
                staging_items = []
            contract_panels = []
            for store_key, contract in normalized:
                ckey = str(contract.get("key") or store_key or "")
                sub_id = contract.get("sub_id")
                res = None
                for r in self._resources:
                    if str(r.get("key") or "") == ckey or \
                            (sub_id is not None
                             and str(r.get("sub_id")) == str(sub_id)):
                        res = r
                        break
                show = (contract.get("show") or contract.get("title")
                        or (res or {}).get("title") or ckey)
                tmdb_id = contract.get("tmdb_id") or (res or {}).get("tmdb_id")
                cv = contract.get("contract_version")
                conf_v = contract.get("confirmed_version")
                confirmed = canonical.is_contract_confirmed(contract)
                entries = list(contract.get("entries") or [])
                season_counts = _entries_by_season(contract)
                split_text = " / ".join(
                    f"S{s} {c}" for s, c in sorted(
                        ((int(k), v) for k, v in season_counts.items()),
                        reverse=True)) or "—"
                updated_text = _fmt_local_ts(
                    contract.get("confirmed_at") or contract.get("updated_at"))

                # 缓存漂移：只用本地 TMDB 快照，绝不回源
                snaps = []
                if tmdb_id:
                    main_season = int(contract.get("season")
                                      or (res or {}).get("season") or 1)
                    seasons = [main_season]
                    if any(int(e.get("season") or 0) == 0
                           for e in entries):
                        seasons.append(0)
                    for sn in seasons:
                        snap = snap_store.get(
                            canonical.snapshot_key(tmdb_id, sn))
                        if isinstance(snap, dict):
                            snaps.append(snap)
                if not snaps:
                    drift_state = "暂无快照"
                    drift_reason = ""
                    drift_color = None
                    low_risk_count = 0
                    drift = None
                    gate = {}
                else:
                    drift = canonical.detect_drift(
                        contract, snaps,
                        title_ack=self._title_ack_for(contract, res))
                    gate = drift.get("title_gate") or {}
                    blocked = bool(drift.get("detected"))
                    mass_ack = bool(gate.get("mass")
                                    and gate.get("acknowledged"))
                    if blocked:
                        drift_state = "熔断中"
                    elif mass_ack:
                        drift_state = "已确认保留旧标题"
                    else:
                        drift_state = "正常"
                    drift_reason = (canonical.drift_block_reason(drift)
                                    if blocked else "")
                    drift_color = ("error" if blocked
                                   else ("info" if mass_ack else "success"))
                    low_risk_count = len(drift.get("low_risk") or [])

                ids = {ckey}
                if res is not None:
                    ids.add(str(res.get("key") or ""))
                if sub_id is not None:
                    ids.add(str(sub_id))
                if res is not None and res.get("sub_id") is not None:
                    ids.add(str(res.get("sub_id")))
                staging_pending = sum(
                    1 for item in staging_items
                    if isinstance(item, dict)
                    and item.get("status") == canonical.STAGING_STATUS_PENDING
                    and str(item.get("res_key") or "") in ids)

                root_val = (self._library_dir
                            or (res or {}).get("library_dir") or "")
                root = Path(root_val) if str(root_val).strip() else None

                title_nodes = [
                    span(f"{show}　"),
                    chip(ckey, "primary"),
                    chip(f"TMDB {tmdb_id}" if tmdb_id else "TMDB 未绑定"),
                    chip(f"版本 v{cv}"),
                    chip(f"已确认 v{conf_v}" if confirmed
                         else f"待确认（已确认 v{conf_v}）",
                         "success" if confirmed else "warning"),
                    chip(f"条目 {len(entries)}"),
                    chip(f"漂移：{drift_state}", drift_color),
                ]
                if staging_pending:
                    title_nodes.append(chip(f"staging 待处理 {staging_pending}",
                                            "warning"))

                detail = [
                    div([span(f"资源 key：{ckey}　TMDB ID：{tmdb_id or '未绑定'}")],
                        "text-caption text-medium-emphasis"),
                    div([span(f"契约版本 v{cv} / 已确认版本 v{conf_v}"
                              f"（{'已确认' if confirmed else '待确认'}）")],
                        "text-caption"),
                    div([span(f"条目总数 {len(entries)}（{split_text}）")],
                        "text-caption"),
                    div([span(f"最近确认/更新：{updated_text}")],
                        "text-caption"),
                ]
                drift_line = f"缓存漂移：{drift_state}"
                if drift is not None:
                    if drift_reason:
                        drift_line += f" · {drift_reason}"
                    drift_line += f" · 低风险差异 {low_risk_count} 条"
                    if not drift_reason and low_risk_count:
                        drift_line += "（仅预览，不移动/不改编号）"
                detail.append(div([span(drift_line)],
                                  "text-caption"
                                  + (" text-error" if drift_color == "error"
                                     else " text-medium-emphasis")))
                if gate.get("mass"):
                    changes = list(gate.get("changes") or [])
                    if not gate.get("acknowledged"):
                        detail.append(alert(
                            f"大面积标题变更：{gate.get('count')}/"
                            f"{gate.get('total')} 条标题发生变化（阈值："
                            f"{gate.get('threshold_text')}，本契约需 "
                            f"≥{gate.get('required')} 条，占比 "
                            f"{gate.get('ratio_pct')}%）。请人工二选一："
                            "「保留现状」不改契约/NFO；「采用新标题」升契约"
                            "版本并更新已存在的锁定 NFO，不重命名/不移动文件。",
                            "warning"))
                        for change in changes[:5]:
                            try:
                                sn = int(change.get("season") or 0)
                                ep = int(change.get("episode") or 0)
                            except (TypeError, ValueError):
                                sn = ep = 0
                            detail.append(div([span(
                                f"S{sn:02d}E{ep:02d}："
                                f"{change.get('contract_title') or '—'}"
                                f" → {change.get('tmdb_title') or '—'}")],
                                "text-caption"))
                        if len(changes) > 5:
                            detail.append(div([span(
                                f"…其余 {len(changes) - 5} 条（共 "
                                f"{len(changes)} 条）")],
                                "text-caption text-medium-emphasis"))
                        detail.append(div([
                            api_btn(
                                "保留现状", "/contract/title/decide",
                                {"key": ckey, "action": "keep",
                                 "confirm": True},
                                color="secondary",
                                extra_props={
                                    "prepend-icon": "mdi-lock-outline"}),
                            api_btn(
                                "采用新标题（升契约版本并更新锁定 NFO，"
                                "不重命名文件）",
                                "/contract/title/decide",
                                {"key": ckey, "action": "adopt",
                                 "confirm": True},
                                color="warning",
                                extra_props={
                                    "prepend-icon":
                                        "mdi-check-decagram-outline"}),
                        ], "mt-1"))
                    else:
                        ack_info = gate.get("ack") or {}
                        decided = _fmt_local_ts(ack_info.get("decided_at"))
                        detail.append(alert(
                            f"已确认保留旧标题（{decided} 确认）：契约与 "
                            "NFO 保持现状；TMDB 标题集合再次变化或契约版本"
                            "变更后会重新提示。", "info"))
                        detail.append(div([
                            api_btn(
                                "改用新标题（升契约版本并更新锁定 NFO，"
                                "不重命名文件）",
                                "/contract/title/decide",
                                {"key": ckey, "action": "adopt",
                                 "confirm": True},
                                color="warning",
                                extra_props={
                                    "prepend-icon":
                                        "mdi-check-decagram-outline"}),
                        ], "mt-1"))
                detail.append(div([span(
                    f"staging 待处理：{staging_pending} 条")],
                    "text-caption text-medium-emphasis"))

                # 条目详情：按目标季分组，只读检查文件与 .nfo
                groups: dict[int, list[tuple[int, dict]]] = {}
                for idx, entry in enumerate(entries):
                    try:
                        sn = int(entry.get("season"))
                    except (TypeError, ValueError):
                        sn = 0
                    groups.setdefault(sn, []).append((idx, entry))
                season_panels = []
                for sn in sorted(groups, reverse=True):
                    items = sorted(
                        groups[sn],
                        key=lambda pair: (
                            int(pair[1].get("episode") or 0), pair[0]))
                    entry_panels = []
                    for idx, entry in items:
                        ep = entry.get("episode")
                        ep_int = int(ep) if ep is not None else 0
                        title = str(entry.get("title") or "")
                        ck = list(entry.get("content_key") or [])
                        ck_s = ck[0] if len(ck) > 0 else ""
                        ck_p = ck[1] if len(ck) > 1 else ""
                        ck_part = ck[2] if len(ck) > 2 else ""
                        ck_kind = ck[3] if len(ck) > 3 else ""
                        ck_text = (f"季 {ck_s} / 期 {ck_p} / "
                                   f"上下 {ck_part or '-'} / "
                                   f"类型 {ck_kind or '-'}")
                        rel_path = str(entry.get("rel_path") or "")
                        fstate = _contract_entry_file_state(entry, root)
                        ep_label = f"S{sn:02d}E{ep_int:02d}"
                        entry_panels.append({
                            "component": "VExpansionPanel",
                            "props": {"value": f"contract:{ckey}:S{sn}:{idx}"},
                            "content": [
                                {"component": "VExpansionPanelTitle",
                                 "content": [div([
                                     span(f"{ep_label} · {title}"),
                                     chip(f"文件：{fstate['file']}",
                                          "success" if fstate["file"] == "存在"
                                          else None),
                                     chip(f"NFO：{fstate['nfo']}",
                                          "success"
                                          if "lockdata=true" in fstate["nfo"]
                                          else None),
                                 ], "text-left py-1")]},
                                {"component": "VExpansionPanelText",
                                 "content": [
                                     div([span(f"{ep_label}　{title}")],
                                         "text-subtitle-2"),
                                     div([span(
                                         f"tmdb_episode_id：{entry.get('tmdb_episode_id')}")],
                                         "text-caption"),
                                     div([span(f"content_key：{ck_text}")],
                                         "text-caption"),
                                     div([span(f"rel_path：{rel_path or '—'}")],
                                         "text-caption text-break"),
                                     div([span(
                                         f"文件：{fstate['file']}　"
                                         f"NFO：{fstate['nfo']}")],
                                         "text-caption"),
                                 ]}]})
                    season_panels.append(div(
                        [span(f"S{sn} · {len(items)} 条")],
                        "text-subtitle-2 mt-3 mb-1"))
                    season_panels.append({
                        "component": "VExpansionPanels",
                        "props": {"variant": "accordion"},
                        "content": entry_panels})
                detail.append(div(
                    [span("契约条目（按目标季分组，点条目展开只读详情）")],
                    "text-subtitle-2 mt-3"))
                if season_panels:
                    detail.extend(season_panels)
                else:
                    detail.append(alert("该契约暂无条目。", "info"))

                contract_panels.append({
                    "component": "VExpansionPanel",
                    "props": {"value": f"contract:{ckey}"},
                    "content": [
                        {"component": "VExpansionPanelTitle",
                         "content": [div(title_nodes, "text-left py-1")]},
                        {"component": "VExpansionPanelText",
                         "content": detail}]})

            if contract_panels:
                contract_body = [
                    div([span("呈现契约版本/确认状态、缓存 TMDB 漂移与低风险"
                              "差异、staging 待处理；默认只读，不发网络请求、"
                              "不写契约、不移动文件。仅大面积标题变更时提供"
                              "「保留现状 / 采用新标题」人工确认按钮。")],
                        "text-caption text-medium-emphasis mb-2"),
                    {"component": "VExpansionPanels",
                     "props": {"variant": "accordion"},
                     "content": contract_panels},
                ]
            else:
                contract_body = [
                    alert("暂无本地契约（尚未创建/确认任何契约版本）。"
                          "受管订阅的契约生成与确认请通过契约 API/人工流程完成。",
                          "info")]
            contract_section = card(
                [span("契约状态（本地编排）")], contract_body)

        if tab == "stats":
            # 统计页签：按规则到 TMDB Season 0 查对应资源，
            # 展示每集的下载 / 入库情况。
            return [overview, tab_bar,
                    contract_section or card(
                        [span("契约状态（本地编排）")],
                        [alert("暂无本地契约（尚未创建/确认任何契约版本）。",
                               "info")]),
                    card([span("TMDB 资源 · 每集下载与入库情况")], files_tab)]
        return [overview, tab_bar, card(None, rules_body, cls="")]
