"""综艺资源管理器

MP 订阅只认 SxxExx 正片；本插件接管综艺衍生内容（加更/还有加更/花絮/预告等）：
按订阅剧名+关键字搜站（衍生词在种子副标题 description 里匹配），下载到插件
自有目录（须在 MP 监控整理目录之外，避免被整理管线误刮削），完成后按 TMDB
Season 0（Specials）稀疏集号硬链接进媒体库：
  <库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - 第4季 第7期加更.mkv
刮削不碰（外部工具负责）。未匹配 TMDB 的进待确认列表，可手动映射。
"""
from __future__ import annotations

import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

from apscheduler.triggers.cron import CronTrigger

from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger

from .core import (DEFAULT_EXCLUDE, DEFAULT_INCLUDE, KEYWORD_PRESETS,
                   VIDEO_EXTS, ExtraInfo, TmdbEpisode, append_events,
                   apply_form_values, build_target_path, candidate_score,
                   check_torrent_url, clean_year, dedupe_key,
                   group_events_by_date, hardlink, is_within, make_event,
                   match_include_exclude, match_tmdb_special, migrate_legacy,
                   normalize_resource, parse_extra, resource_key,
                   sync_managed_form,
                   resource_stats, s0_target_total, safe_name,
                   safe_season_dir, should_retry, status_label, why_none)
from .qb import QbClient, magnet_hash, validate_torrent_bytes



class VarietyResourceManager(_PluginBase):
    plugin_name = "综艺资源管理器"
    plugin_desc = "接管综艺加更/花絮/预告等衍生内容：搜索、下载、按 TMDB Season 0 硬链接入库。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.5.0"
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
    _resources: list = []
    _event_buffer: list = []
    _specials_cache: dict = {}
    _qb_clients: dict = {}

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
        self._qb_ssl = bool(config.get("qb_ssl"))
        self._season_dir_fmt = config.get("season_dir_fmt") or "Season {season}"
        # M8：非法季目录格式回退默认，不在整理时抛错/穿越
        if safe_season_dir(self._season_dir_fmt, 0) != \
                self._season_dir_fmt.format(season=0) \
                if "{season}" in self._season_dir_fmt else False:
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
        self._onlyonce = bool(config.get("onlyonce"))
        if self._onlyonce:
            self._onlyonce = False
            self.update_config({**config, "onlyonce": False})
            if self.get_state():
                self.run_once()

    def get_state(self) -> bool:
        return bool(self._enabled and self._download_dir and self._library_dir)

    def stop_service(self) -> None:
        pass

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
                    "downloader": getattr(sub, "downloader", "") or ""}
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：读取订阅失败 {err}")
            return result, False
        return result, True

    def _load_resources(self, config: dict) -> None:
        """加载/迁移/回写纳入管理资源，持久化到插件数据。"""
        stored = self.get_data("managed_resources")
        subs, subs_ok = self._subs_by_id()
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
            # 订阅勾选同步：新勾选的加入，取消勾选的订阅资源移除
            # （订阅读取失败时不同步，避免误移除）
            if "managed_subs" in config and subs_ok:
                checked = set(self._managed_subs)
                resources = [r for r in resources
                             if r["source"] != "sub" or r["sub_id"] in checked]
                have = {r["sub_id"] for r in resources if r["source"] == "sub"}
                for sub_id in checked - have:
                    if sub_id in subs:
                        resources += migrate_legacy([sub_id], None,
                                                    {sub_id: subs[sub_id]})
            # 刷新订阅源资源的标题/季/tmdb（保留用户规则）
            for r in resources:
                if r["source"] == "sub" and r["sub_id"] in subs:
                    info = subs[r["sub_id"]]
                    r["title"] = info["title"] or r["title"]
                    r["year"] = info["year"] or r["year"]
                    r["tmdb_id"] = info["tmdb_id"] or r["tmdb_id"]
                    r["sites"] = info["sites"]
                    if not r["downloader"]:
                        r["downloader"] = info["downloader"]
        synced = sync_managed_form(resources, subs, config) \
            if subs_ok else None
        resources = synced if synced is not None else \
            apply_form_values(resources, config)
        # 搜索/手动添加（保存时触发，添加后清空字段）
        added = self._maybe_add_resource(config, resources)
        self._resources = resources
        self.save_data("managed_resources", resources)
        if added:
            self.update_config({**config, "add_keyword": "",
                                "add_title": "", "add_tmdb_id": "",
                                "add_year": ""})

    def _maybe_add_resource(self, config: dict, resources: list) -> bool:
        keyword = (config.get("add_keyword") or "").strip()
        title = (config.get("add_title") or "").strip()
        tmdb_id = str(config.get("add_tmdb_id") or "").strip()
        if not (keyword or title or tmdb_id):
            return False
        season = config.get("add_season") or 1
        found = None
        if tmdb_id.isdigit():
            found = {"tmdb_id": int(tmdb_id), "title": title or keyword,
                     "year": str(config.get("add_year") or "")}
        elif keyword:
            hits = self._search_media(keyword)
            if hits:
                found = hits[0]
            else:
                logger.warning(f"综艺资源管理器：搜索「{keyword}」无结果，未添加")
                return False
        else:
            found = {"tmdb_id": None, "title": title,
                     "year": str(config.get("add_year") or "")}
        if not found.get("title"):
            return False
        res = normalize_resource({**found, "season": season})
        if any(r["key"] == res["key"] for r in resources):
            logger.info(f"综艺资源管理器：{res['title']} 已在管理中")
            return True
        resources.append(res)
        logger.info(f"综艺资源管理器：已添加管理资源 {res['title']}")
        return True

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
        return [{"id": "VarietyResourceManager.Run", "name": "综艺资源管理器定时运行",
                 "trigger": CronTrigger.from_crontab(self._cron),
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
        episodes = self._specials_cache[tmdb_id]
        if episodes:  # 应入库总数先攒内存，run_once 末尾统一落盘（M10）
            if "_s0_totals_pending" not in self.__dict__:
                self._s0_totals_pending: dict = {}
            self._s0_totals_pending[res["key"]] = s0_target_total(
                episodes, res["include"], res["exclude"], res.get("season"))
        return episodes

    def _specials_available(self, res: dict) -> bool:
        """S0 是否可用（M9）：无 tmdb_id 视为不可用（只能待确认）。"""
        return bool(res.get("tmdb_id")) and bool(self._specials_for(res))

    # ---------- 主流程 ----------
    def run_once(self) -> None:
        if not self.get_state():
            return
        if not self._run_lock.acquire(blocking=False):  # H5 防并发
            logger.info("综艺资源管理器：已有一轮在运行，跳过本次")
            return
        records: dict = {}
        pending: list = []
        try:
            self._specials_cache = {}
            self._s0_totals_pending = {}
            records = self.get_data("records") or {}
            pending = self.get_data("pending") or []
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
            self._emit("run", None, "运行一轮完成",
                       f"资源 {run_stats['resources']} 个 · 候选 {run_stats['candidates']} 项 · "
                       f"新下载 {run_stats['downloaded_new']} · 待确认 {run_stats['pending_new']} · "
                       f"新入库 {run_stats['organized_new']}", run_stats)
        finally:
            # H2：无论中途异常与否，记录/待确认/事件都落盘
            try:
                if records:
                    self.save_data("records", records)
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

    def _process_resource(self, res: dict, records: dict,
                          pending: list) -> dict:
        """单资源一轮搜索（M12 合并为一次搜索、本地过滤、带预算），
        同集多候选择优（M9），失败记录可重试（H1/H8）。"""
        from app.chain.search import SearchChain
        stats = {"candidates": 0, "related": 0, "matched": 0,
                 "downloaded_new": 0, "pending_new": 0, "exists": 0,
                 "failed": 0, "keywords": list(res["include"])}
        base_keyword = res["keyword"] or res["title"]
        season_cn = f"第{res['season']}季" if res.get("season") else ""
        keyword = f"{base_keyword} {season_cn}".strip()
        deadline = time.time() + self._search_budget_seconds
        # rule_groups=[] 关默认过滤，避免衍生资源被规则丢弃
        contexts = SearchChain().search_by_title(
            title=keyword, sites=res.get("sites") or None,
            mtype=MediaType.TV, rule_groups=[]) or []
        specials = self._specials_for(res) if res.get("tmdb_id") else []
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
            stats["matched"] += 1
            info = parse_extra(torrent.title or "", torrent.description or "")
            if info.season is None:
                info.season = res.get("season")
            existing = records.get(key)
            if existing is not None:
                # H8：手动映射无 hash / 待确认无 hash → 本轮重新下载
                # H1：失败类状态退避后重试；其余状态跳过
                if existing.get("status") == "organized" or \
                        not should_retry(existing):
                    stats["exists"] += 1
                    continue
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
            elif outcome in ("pending", "pending_downloaded"):
                stats["pending_new"] += 1
                if outcome == "pending_downloaded":
                    stats["downloaded_new"] += 1
            elif outcome == "exists":
                stats["exists"] += 1
            elif outcome == "download_failed":
                stats["failed"] += 1
        explanation = why_none(stats)
        detail = (f"关键字 {'、'.join(res['include']) or '全部'} · 候选 {stats['candidates']} 项 · "
                  f"相关 {stats['related']} 项 · 符合条件 {stats['matched']} 项 · "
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
        existing = records.get(key) or {}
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
            "s0_episode": episode.episode_number if episode else
                          existing.get("s0_episode"),
            "ep_title": episode.name if episode else existing.get("ep_title"),
            "status": "matched" if episode else "pending",
            "hash": existing.get("hash"),
            "files": existing.get("files") or [],
            "retry_count": int(existing.get("retry_count") or 0),
            "missing_rounds": 0,
            "created": existing.get("created") or int(time.time()),
        }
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
        if not record.get("hash"):
            record["last_attempt"] = int(time.time())
            record["hash"] = self._download(res, ctx)
            if not record["hash"]:
                record["retry_count"] += 1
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

    # ---------- qB 直连（绕开 MP 下载链/历史） ----------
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

    def _fetch_torrent_bytes(self, torrent) -> bytes:
        """进程内带站点 cookie 拉 .torrent（H6 安全校验）。

        仅 http/https、拒绝内网地址、已知站点域名时同后缀、重定向
        不跨域、响应限 10MB、bencode 结构校验；cookie 绝不保存/记录。
        """
        import urllib.request
        url = getattr(torrent, "enclosure", "") or ""
        site_domain = ""
        for attr in ("site_domain", "site_url", "domain", "site"):
            value = getattr(torrent, attr, "") or ""
            if value and ("." in str(value)):
                site_domain = str(value)
                break
        if not check_torrent_url(url, site_domain):
            raise ValueError("种子链接校验失败（协议/域名/内网地址）")
        origin_host = urllib.parse.urlparse(url).hostname or ""

        class _SameDomainRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                new_host = urllib.parse.urlparse(newurl).hostname or ""
                if not check_torrent_url(newurl, origin_host):
                    raise ValueError("种子链接重定向跨域，已拒绝")
                return super().redirect_request(
                    req, fp, code, msg, headers, newurl)

        headers = {"User-Agent": getattr(torrent, "site_ua", "") or "Mozilla/5.0"}
        cookie = getattr(torrent, "site_cookie", "") or ""
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(url, headers=headers)
        opener = urllib.request.build_opener(_SameDomainRedirect)
        with opener.open(req, timeout=30) as resp:
            content = resp.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            raise ValueError("种子文件超过 10MB 上限")
        if not validate_torrent_bytes(content):
            raise ValueError("站点返回的不是种子文件（可能是登录页）")
        return content

    def _downloader_name(self, res: Optional[dict] = None) -> str:
        return self._downloader or ((res or {}).get("downloader") or "") \
            or "__manual__"

    # ---------- qB 直连（绕开 MP 下载链/历史） ----------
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

    def _fetch_torrent_bytes(self, torrent) -> bytes:
        """进程内带站点 cookie 拉 .torrent；cookie 绝不保存/记录。"""
        import urllib.request
        headers = {"User-Agent": getattr(torrent, "site_ua", "") or "Mozilla/5.0"}
        cookie = getattr(torrent, "site_cookie", "") or ""
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(torrent.enclosure, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            content = resp.read()
        if not content.startswith(b"d"):
            raise ValueError("站点返回的不是种子文件（可能是登录页）")
        return content

    def _download(self, res: dict, ctx) -> Optional[str]:
        """直连 qB Web API 加种到插件目录/<剧名>，返回 infohash。"""
        torrent = ctx.torrent_info
        client = self._qb_client(res)
        if client is None:
            logger.warning("综艺资源管理器：未配置 qB 下载器")
            return None
        save_path = str(Path(res.get("download_dir") or self._download_dir) / safe_name(res["title"]))
        tags = self._tag_name if self._use_tag else ""
        category = self._category_name if self._use_category else ""
        enclosure = torrent.enclosure or ""
        try:
            if enclosure.startswith("magnet:"):
                info_hash = client.add_torrent(
                    url=enclosure, save_path=save_path,
                    category=category, tags=tags)
            else:
                content = self._fetch_torrent_bytes(torrent)
                info_hash = client.add_torrent(
                    content=content, save_path=save_path,
                    category=category, tags=tags)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：qB 加种失败 {err}")
            return None
        if info_hash is None:
            logger.warning("综艺资源管理器：qB 加种被拒绝（登录或参数问题）")
            return None
        if not info_hash and tags:
            # 解析不出 hash 时按标签反查：名称全等 + save_path 一致（M5）
            for item in client.find_by_tag(tags):
                if item.get("name") == (torrent.title or "") and \
                        str(item.get("save_path") or "").rstrip("/") == \
                        save_path.rstrip("/"):
                    info_hash = item.get("hash") or ""
                    break
        return info_hash or None

    def _organize_downloaded(self, records: dict, pending: list) -> int:
        """按 hash 轮询 qB 完成状态并硬链接入库。

        H2 逐条异常隔离；H3 请求失败不误判删除（连续 3 轮 missing
        才判 torrent_missing）；H4 按记录存的下载器取 client；
        H7 多文件种子逐文件解析期号/类型分别入库，拆不开进待确认。
        """
        organized_count = 0
        res_by_key = {r["key"]: r for r in self._resources}
        for record in list(records.values()):
            if record.get("status") not in ("downloading",
                                            "pending_downloaded",
                                            "matched_manual"):
                continue
            if not record.get("hash"):
                continue
            # 非合集且无集号的待确认：等手动映射，不整理
            if not record.get("s0_episode") and not record.get("collection"):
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
            record["missing_rounds"] = int(record.get("missing_rounds") or 0) + 1
            if record["missing_rounds"] >= 3:
                record["status"] = "torrent_missing"
                record["retry_count"] = int(record.get("retry_count") or 0) + 1
                record["last_attempt"] = int(time.time())
                self._emit("error", res,
                           f"{record.get('show')} 种子已删除",
                           f"Hash：{record.get('hash')}，连续 "
                           f"{record['missing_rounds']} 轮 qB 中找不到该任务；"
                           "退避后将重新搜索下载。")
            return 0
        record["missing_rounds"] = 0
        record["progress"] = info.get("progress")
        if not QbClient.is_complete(info):
            return 0
        save_path = Path(info.get("save_path") or
                         Path(record.get("download_dir") or self._download_dir)
                         / safe_name(record["show"]))
        files = client.torrent_files(record["hash"])
        names = [f["name"] for f in files] or [info.get("name") or ""]
        video_names = [n for n in names
                       if Path(n).suffix.lower() in VIDEO_EXTS]
        if not video_names:
            return 0
        specials = self._specials_for(res) if res and res.get("tmdb_id") else []
        linked_srcs = {f.get("src") for f in record.get("files") or []}
        organized_any = False
        unresolved = []
        for name in video_names:
            src = save_path / name
            if not is_within(src, save_path):  # M8 路径穿越
                unresolved.append(name)
                continue
            if str(src) in linked_srcs:
                organized_any = True
                continue
            if not src.exists():
                content_path = Path(info.get("content_path") or "")
                if content_path.exists() and is_within(content_path, save_path):
                    src = content_path
                else:
                    unresolved.append(name)
                    continue
            # 逐文件定集：文件名自带期号/类型优先；单文件用记录集号
            episode = None
            file_info = parse_extra(Path(name).name, "")
            if file_info.season is None:
                file_info.season = record.get("season")
            if specials and file_info.period is not None:
                episode = match_tmdb_special(specials, file_info)
            if episode is None and len(video_names) == 1 \
                    and record.get("s0_episode"):
                episode = TmdbEpisode(record["s0_episode"],
                                      record.get("ep_title") or "")
            if episode is None:
                unresolved.append(name)
                continue
            dst = build_target_path(
                record.get("library_dir") or self._library_dir,
                record["show"], record["year"], 0,
                episode.episode_number, episode.name,
                src.suffix, self._season_dir_fmt)
            mode = hardlink(src, dst)
            entry = {"src": str(src), "dst": str(dst), "mode": mode,
                     "s0_episode": episode.episode_number,
                     "ep_title": episode.name}
            if self._second_link_dir:
                dst2 = build_target_path(
                    self._second_link_dir, record["show"], record["year"], 0,
                    episode.episode_number, episode.name,
                    src.suffix, self._season_dir_fmt)
                entry["dst2"] = str(dst2)
                entry["mode2"] = hardlink(src, dst2)
            record.setdefault("files", []).append(entry)
            organized_any = True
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
            record["status"] = "pending_downloaded"
            record["unresolved_files"] = unresolved
            if not any(p["key"] == record["key"] for p in pending):
                pending.append(record)
            self._emit("pending", res,
                       f"{record['show']} 有 {len(unresolved)} 个文件待确认",
                       "逐文件匹配 TMDB Season 0 失败，未自动入库：\n"
                       + "\n".join(unresolved))
            return 1 if organized_any else 0
        if organized_any:
            record["status"] = "organized"
            record["organized_at"] = int(time.time())
            if not record.get("s0_episode") and record.get("files"):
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
            try:
                self.post_message(
                    title="综艺衍生内容已入库",
                    text=f"{record['show']} {record.get('ep_title') or ''}")
            except Exception as err:  # noqa: BLE001
                logger.warning(f"综艺资源管理器：通知发送失败 {err}")
            return 1
        return 0

    # ---------- API ----------
    def get_api(self) -> list[dict[str, Any]]:
        return [
            {"path": "/records", "endpoint": self.api_records, "methods": ["GET"],
             "auth": "bear", "summary": "整理记录与待确认列表"},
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
            {"path": "/search_media", "endpoint": self.api_search_media,
             "methods": ["GET"], "auth": "bear", "summary": "TMDB 剧集搜索"},
            {"path": "/stats", "endpoint": self.api_stats,
             "methods": ["GET"], "auth": "bear",
             "summary": "文件统计（每资源下载/入库进度）"},
            {"path": "/events", "endpoint": self.api_events,
             "methods": ["GET"], "auth": "bear",
             "summary": "订阅活动事件（可按 type/resource 过滤）"},
        ]

    def api_records(self) -> dict:
        records = list((self.get_data("records") or {}).values())
        pending = self.get_data("pending") or []
        for record in records + pending:  # M11 page_url 可能含 passkey
            if isinstance(record, dict):
                record.pop("page_url", None)
        return {"success": True, "message": "",
                "data": {"records": records, "pending": pending}}

    def api_map_pending(self, key: str, s0_episode: int, ep_title: str = "") -> dict:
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
        # H8：无 hash 时标记待重新搜索下载，下一轮搜索命中即下载
        record["status"] = "downloading" if record.get("hash") else "matched_manual"
        record["needs_redownload"] = not record.get("hash")
        record["retry_count"] = 0
        record["last_attempt"] = 0
        pending = [p for p in pending if p["key"] != key]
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

    def api_add_resource(self, keyword: str = "", title: str = "",
                         tmdb_id: int = 0, year: str = "",
                         season: int = 1) -> dict:
        config = {"add_keyword": keyword, "add_title": title,
                  "add_tmdb_id": str(tmdb_id or ""), "add_year": year,
                  "add_season": season}
        resources = list(self._resources)
        before_keys = {r["key"] for r in resources}
        if not self._maybe_add_resource(config, resources):
            return {"success": False, "message": "未找到或参数不足", "data": None}
        self._resources = resources
        self.save_data("managed_resources", resources)
        added = [r for r in resources if r["key"] not in before_keys]
        return {"success": True, "message": "已添加",
                "data": added[0] if added else None}

    def api_update_resource(self, key: str, enabled: Optional[bool] = None,
                            season: Optional[int] = None,
                            keyword: Optional[str] = None,
                            include: Optional[str] = None,
                            exclude: Optional[str] = None) -> dict:
        """部分更新（M11）：未传字段不覆盖；include/exclude 传空串=清空。"""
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
                self._resources[i] = normalize_resource(updated)
                self.save_data("managed_resources", self._resources)
                return {"success": True, "message": "已更新",
                        "data": self._resources[i]}
        return {"success": False, "message": "资源不存在", "data": None}

    def api_delete_resource(self, key: str) -> dict:
        before = len(self._resources)
        self._resources = [r for r in self._resources if r["key"] != key]
        self.save_data("managed_resources", self._resources)
        ok = len(self._resources) < before
        return {"success": ok, "message": "已移除" if ok else "资源不存在",
                "data": None}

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
        limit = max(1, min(int(limit or 100), 500))  # M11 上限
        return {"success": True, "message": "",
                "data": list(reversed(events[-limit:]))}

    # ---------- 配置页 / 详情页 ----------
    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        """两页签：基础配置 / 资源管理（动态生成，保存后重新生成）。"""
        try:
            sub_items = [{"title": f"{s.name} S{s.season or 1:02d}（{s.id}）",
                          "value": s.id} for s in self._tv_subscribes()]
        except Exception:  # noqa: BLE001
            sub_items = []
        downloader_items = [{"title": f"{name}（MP 配置）", "value": name}
                            for name in self._mp_qb_configs()]
        downloader_items.append({"title": "手动填写 qB 连接", "value": "__manual__"})

        def field(component, model, label, cols=12, md=6, **props):
            return {"component": "VCol", "props": {"cols": cols, "md": md},
                    "content": [{"component": component,
                                 "props": {"model": model, "label": label,
                                           **props}}]}

        basic = [
            {"component": "VRow", "content": [
                field("VSwitch", "enabled", "启用插件", md=4),
                field("VSwitch", "onlyonce", "立即运行一次", md=4),
                field("VTextField", "cron", "定时运行 Cron", md=4),
            ]},
            {"component": "VRow", "content": [
                field("VSwitch", "download_when_s0_unavailable",
                      "TMDB Season 0 不可用时仍先下载", md=6,
                      hint="关=只记录不下载，S0 恢复后自动匹配下载",
                      **{"persistent-hint": True}),
                field("VTextField", "search_budget_seconds",
                      "单资源搜索预算（秒）", md=6, type="number"),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "download_dir", "插件下载目录",
                      hint="必须在 MP 监控整理目录之外，避免被整理管线误刮削",
                      **{"persistent-hint": True}),
                field("VTextField", "library_dir", "整理入库根目录",
                      hint="如 /video/mpv2links/tv/综艺",
                      **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "second_link_dir", "第二硬链接目录（可选）",
                      hint="如 115 上传监控目录，留空不链",
                      **{"persistent-hint": True}),
                field("VSelect", "downloader", "qB 下载器（直连 Web API）", md=3,
                      items=downloader_items, clearable=True,
                      hint="空=用资源的下载器；复用 MP 配置凭据",
                      **{"persistent-hint": True}),
                field("VTextField", "season_dir_fmt", "季目录格式", md=3,
                      hint="Season {season}", **{"persistent-hint": True}),
            ]},
            {"component": "VRow", "content": [
                field("VSwitch", "use_tag", "加标签", cols=6, md=3),
                field("VTextField", "tag_name", "标签名", cols=6, md=3),
                field("VSwitch", "use_category", "设分类", cols=6, md=3),
                field("VTextField", "category_name", "分类名", cols=6, md=3),
            ]},
            {"component": "VRow", "content": [
                field("VTextField", "qb_host", "手动 qB 地址（选手动时填）", md=4,
                      hint="如 192.168.1.10 或 http://192.168.1.10:8080",
                      **{"persistent-hint": True}),
                field("VTextField", "qb_port", "端口", cols=6, md=2),
                field("VTextField", "qb_username", "用户名", cols=6, md=2),
                field("VTextField", "qb_password", "密码", cols=6, md=2,
                      type="password"),
                field("VSwitch", "qb_ssl", "HTTPS", cols=6, md=2),
            ]},
        ]

        # ---- 资源管理页签（v1.5.0 左右分栏，仿站点刷流）----
        # 联动机制：左侧 VTabs（纵向列表）与右侧 VWindow 共用
        # model=_selected_resource，点击左侧即切换右侧配置面板，
        # 与外层基础/资源页签同一套已验证的 schema 联动方式；
        # 顶部搜索框 VAutocomplete 同 model，搜到即跳转对应面板。
        # 候选 = 全部当前订阅 + 手动资源，每项都有配置面板，
        # 「纳入管理」开关决定是否纳入（不再有保存后才出现的卡片）。
        defaults: dict[str, Any] = {}
        subs_by_id, _subs_ok = self._subs_by_id()
        existing = {r["key"]: r for r in self._resources}
        candidates: list[tuple[dict, bool]] = []  # (资源, 是否纳入)
        for sub_id, info in subs_by_id.items():
            key = resource_key(sub_id=sub_id)
            res = existing.get(key) or migrate_legacy(
                [sub_id], None, {sub_id: info})[0]
            candidates.append((res, key in existing))
        for res in self._resources:
            if res["source"] != "sub":
                candidates.append((res, True))
        preset_items = [{"title": w, "value": w} for w in KEYWORD_PRESETS]

        def span(text):
            return {"component": "span", "text": str(text)}

        def chip(text, color=None):
            props = {"size": "small", "variant": "tonal"}
            if color:
                props["color"] = color
            return {"component": "VChip", "props": props,
                    "content": [span(text)]}

        search_items = [
            {"title": f"{r['title']} S{r['season']:02d}"
                      + ("（管理中）" if managed else ""),
             "value": r["key"]}
            for r, managed in candidates]
        manage = [
            {"component": "VCard", "props": {"variant": "outlined",
             "class": "mb-3"}, "content": [
                {"component": "VCardText", "content": [
                    {"component": "VRow", "content": [
                        field("VAutocomplete", "_selected_resource",
                              "搜索订阅 / 资源（选中即定位到其配置）",
                              md=12, items=search_items, clearable=True,
                              **{"prepend-inner-icon": "mdi-magnify"}),
                    ]},
                    {"component": "VRow", "content": [
                        field("VTextField", "add_keyword",
                              "TMDB 搜索添加（保存时添加首个剧集结果）",
                              md=4),
                        field("VTextField", "add_title", "或直接填剧名", md=3),
                        field("VTextField", "add_tmdb_id", "TMDB ID",
                              cols=6, md=2),
                        field("VTextField", "add_year", "年份",
                              cols=6, md=1),
                        field("VTextField", "add_season", "默认季",
                              cols=6, md=1, type="number"),
                        {"component": "VCol", "props": {"cols": 6, "md": 1},
                         "content": [chip(f"管理中 "
                                          f"{sum(1 for _, m in candidates if m)}"
                                          f" / {len(candidates)}",
                                          "primary")]},
                    ]},
                ]},
             ]},
        ]
        if not candidates:
            manage.append({"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal",
                "text": "暂无当前电视剧订阅：可用上方 TMDB 搜索添加资源，"
                        "保存后出现在左侧列表。"}})
        else:
            left_tabs, right_items = [], []
            for res, managed in candidates:
                key = res["key"]
                prefix = f"res_{key}_"
                defaults[prefix + "managed"] = managed
                defaults[prefix + "enabled"] = res["enabled"]
                defaults[prefix + "season"] = res["season"]
                defaults[prefix + "keyword"] = res["keyword"]
                defaults[prefix + "include"] = res["include"]
                defaults[prefix + "exclude"] = res["exclude"]
                defaults[prefix + "download_dir"] = res["download_dir"]
                defaults[prefix + "library_dir"] = res["library_dir"]
                defaults[prefix + "delete"] = False
                src = "订阅" if res["source"] == "sub" else "手动添加"
                status = ("管理中" if managed and res["enabled"]
                          else "已停用" if managed else "未纳入")
                status_color = ("success" if status == "管理中"
                                else "warning" if status == "已停用"
                                else None)
                kw_summary = "、".join(res["include"][:4]) or "全收"
                left_tabs.append({
                    "component": "VTab",
                    "props": {"value": key, "class": "text-left"},
                    "content": [{"component": "div",
                                 "props": {"class": "text-left py-1"},
                                 "content": [
                        {"component": "div", "content": [
                            span("● " if managed else "○ "),
                            span(res["title"])]},
                        {"component": "div", "content": [
                            span(f"{src} · S{res['season']:02d} · "
                                 f"{kw_summary}")]},
                    ]}]})
                title = res["title"] + (
                    f" ({res['year']})" if res["year"] else "")
                header = [span(f"{title}　"),
                          chip(status, status_color),
                          chip(f"第 {res['season']} 季", "primary"),
                          chip(src)]
                if res["tmdb_id"]:
                    header.append(chip(f"TMDB {res['tmdb_id']}"))
                summary = [
                    {"component": "div", "content": [
                        span(f"运行状态：{status} · 默认季 "
                             f"S{res['season']:02d} · 包含关键字 "
                             f"{'、'.join(res['include']) or '（全收）'}"
                             + (f" · 排除 {'、'.join(res['exclude'])}"
                                if res["exclude"] else ""))]},
                ]
                toggles = [
                    field("VSwitch", prefix + "managed",
                          "纳入管理", cols=6, md=3,
                          hint="关=移出管理", **{"persistent-hint": True}),
                    field("VSwitch", prefix + "enabled", "启用",
                          cols=6, md=3),
                    field("VTextField", prefix + "season",
                          "默认 TMDB 季（搜索/期号映射）", cols=6, md=3,
                          type="number"),
                    field("VTextField", prefix + "keyword",
                          "搜索词（空=剧名）", cols=6, md=3),
                ]
                if res["source"] != "sub":
                    toggles.append(field(
                        "VSwitch", prefix + "delete",
                        "移除管理（保存生效）", cols=6, md=3))
                right_items.append({
                    "component": "VWindowItem", "props": {"value": key},
                    "content": [{"component": "VCard",
                                 "props": {"variant": "outlined"},
                                 "content": [
                        {"component": "VCardTitle", "content": header},
                        {"component": "VCardText", "content": [
                            *summary,
                            {"component": "VRow", "content": toggles},
                            {"component": "VRow", "content": [
                                field("VCombobox", prefix + "include",
                                      "包含关键字（可输入添加）", md=6,
                                      items=preset_items, multiple=True,
                                      chips=True,
                                      **{"closable-chips": True}),
                                field("VCombobox", prefix + "exclude",
                                      "排除关键字（可输入添加）", md=6,
                                      items=preset_items, multiple=True,
                                      chips=True,
                                      **{"closable-chips": True}),
                            ]},
                            {"component": "VRow", "content": [
                                field("VTextField", prefix + "download_dir",
                                      "下载目录覆盖（可选）", md=6),
                                field("VTextField", prefix + "library_dir",
                                      "入库目录覆盖（可选）", md=6),
                            ]},
                        ]},
                    ]}]})
            first_key = next(
                (r["key"] for r, m in candidates if m),
                candidates[0][0]["key"])
            defaults["_selected_resource"] = first_key
            manage.append({"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 4},
                 "content": [{"component": "VCard",
                              "props": {"variant": "outlined"},
                              "content": [
                    {"component": "VCardTitle", "content": [
                        span(f"资源列表（{len(candidates)}）")]},
                    {"component": "VTabs",
                     "props": {"model": "_selected_resource",
                               "direction": "vertical",
                               "color": "primary"},
                     "content": left_tabs},
                 ]}]},
                {"component": "VCol", "props": {"cols": 12, "md": 8},
                 "content": [{"component": "VWindow",
                              "props": {"model": "_selected_resource"},
                              "content": right_items}]},
            ]})

        form = [{"component": "VForm", "content": [
            {"component": "VTabs", "props": {"model": "_tab"}, "content": [
                {"component": "VTab", "props": {"value": "basic"},
                 "content": [{"component": "span", "text": "基础配置"}]},
                {"component": "VTab", "props": {"value": "manage"},
                 "content": [{"component": "span",
                              "text": f"资源管理（{len(self._resources)}）"}]},
            ]},
            {"component": "VWindow", "props": {"model": "_tab"}, "content": [
                {"component": "VWindowItem", "props": {"value": "basic"},
                 "content": basic},
                {"component": "VWindowItem", "props": {"value": "manage"},
                 "content": manage},
            ]},
        ]}]
        defaults.update({
            "_tab": "basic", "enabled": False, "onlyonce": False,
            "cron": "0 */6 * * *", "download_dir": "", "library_dir": "",
            "second_link_dir": "", "downloader": "", "use_tag": True,
            "tag_name": "VarietyResourceManager", "use_category": False,
            "category_name": "综艺衍生", "qb_host": "", "qb_port": "",
            "qb_username": "", "qb_password": "", "qb_ssl": False,
            "season_dir_fmt": "Season {season}",
            "download_when_s0_unavailable": False,
            "search_budget_seconds": 180,
            "managed_subs": [r["sub_id"] for r in self._resources
                             if r["source"] == "sub"],
            "add_keyword": "", "add_title": "", "add_tmdb_id": "",
            "add_year": "", "add_season": 1})
        return form, defaults

    def get_page(self) -> list[dict]:
        """详情页三页签：文件统计 / 订阅活动 / 纳入管理。

        v1.5.0 与配置页「资源管理」同一套视觉：顶部总览条 +
        左资源列表（纵向 VTabs）/ 右详情（VWindow）共用 model 联动，
        卡片 + chips + 进度条，手机端左右栏上下堆叠。
        """
        import datetime as _dt
        records = list((self.get_data("records") or {}).values())
        pending = self.get_data("pending") or []
        totals = self.get_data("s0_totals") or {}
        events = self.get_data("events") or []
        stats_by_key = {r["key"]: resource_stats(r, records,
                                                  totals.get(r["key"]))
                        for r in self._resources}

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

        def left_panel(title, model, items):
            """左栏资源列表：状态点 + 剧名 + 摘要，点击联动右栏。"""
            tabs = []
            for it in items:
                tabs.append({
                    "component": "VTab",
                    "props": {"value": it["key"], "class": "text-left"},
                    "content": [div([
                        div([span(it["dot"] + " "),
                             span(it["title"])],
                            "text-subtitle-2"),
                        div([span(it["sub"])],
                            "text-caption text-medium-emphasis"),
                    ], "text-left py-1")]})
            return {"component": "VCol", "props": {"cols": 12, "md": 4},
                    "content": [card([span(title)], [
                        {"component": "VTabs",
                         "props": {"model": model,
                                   "direction": "vertical",
                                   "color": "primary"},
                         "content": tabs}], cls="")]}

        def right_panel(model, items):
            return {"component": "VCol", "props": {"cols": 12, "md": 8},
                    "content": [{"component": "VWindow",
                                 "props": {"model": model},
                                 "content": items}]}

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
            tile("待确认", agg["pending"],
                 "warning" if agg["pending"] else None),
            tile("失败", agg["failed"],
                 "error" if agg["failed"] else None),
            tile("活动事件", len(events)),
        ]}])

        # ---- 文件统计：左资源列表 / 右进度 + S00E 卡片网格 ----
        if not self._resources:
            files_tab = [alert(
                "尚未纳入管理资源：到配置页「资源管理」打开订阅的"
                "「纳入管理」开关，或用 TMDB 搜索添加。", "warning")]
        else:
            left_items, right_items = [], []
            for res in self._resources:
                stats = stats_by_key[res["key"]]
                mine = sorted(
                    (r for r in records if r.get("sub_id") == res["key"]),
                    key=lambda r: (r.get("s0_episode") or 9999,
                                   -(r.get("created") or 0)))
                left_items.append({
                    "key": res["key"],
                    "dot": "●" if res["enabled"] else "○",
                    "title": res["title"],
                    "sub": (f"入库 {stats['organized']}/{stats['total']}"
                            f" · 下载中 {stats['downloading']}"
                            + (f" · 待确认 {stats['pending']}"
                               if stats["pending"] else ""))})
                body = [
                    {"component": "VRow", "content": [
                        tile("已发现", stats["discovered"], md=2),
                        tile("已下载", stats["downloaded"], "info", md=2),
                        tile("已入库", stats["organized"], "success", md=2),
                        tile("下载中", stats["downloading"], "info", md=2),
                        tile("待确认", stats["pending"],
                             "warning" if stats["pending"] else None, md=2),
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
                extra = ([] if stats["s0_total_known"]
                         else [chip("总数待首次运行确认", "warning")])
                panel = [card(res_header(res, extra), body)]
                if not mine:
                    panel.append(alert(
                        "暂无文件记录，运行一轮后这里显示下载/入库文件。"))
                else:
                    ep_cards = []
                    for r in mine[:60]:
                        s0 = (f"S00E{r['s0_episode']:02d}"
                              if r.get("s0_episode") else "S00E??")
                        ep_name = r.get("ep_title") or (
                            f"第{r.get('period')}期"
                            f"{r.get('extra_type') or ''}")
                        lines = []
                        if r.get("title"):
                            lines.append(
                                f"源种子：{r['title']}"
                                + (f"（{r['site_name']}）"
                                   if r.get("site_name") else ""))
                        if r.get("hash"):
                            lines.append(f"Hash：{r['hash']}")
                        for f in r.get("files") or []:
                            lines.append(f"下载：{f.get('src')}")
                            lines.append(
                                f"入库：{f.get('dst')}"
                                + (f"（{f.get('mode')}）"
                                   if f.get("mode") else ""))
                            if f.get("dst2"):
                                lines.append(f"第二链接：{f['dst2']}")
                        ep_cards.append({
                            "component": "VCol",
                            "props": {"cols": 12, "sm": 6, "lg": 4},
                            "content": [card(None, [
                                div([chip(s0, "primary"),
                                     chip(status_label(r),
                                          status_color.get(
                                              r.get("status")))]
                                    + ([chip(r["extra_type"])]
                                       if r.get("extra_type") else [])),
                                div([span(ep_name)],
                                    "text-subtitle-2 mt-1"),
                                *[div([span(line)],
                                      "text-caption "
                                      "text-medium-emphasis text-break")
                                  for line in lines],
                            ], cls="h-100")]})
                    panel.append(card(
                        [span(f"文件列表（{len(mine)}）")],
                        [{"component": "VRow", "content": ep_cards}],
                        cls=""))
                    if len(mine) > 60:
                        panel.append(alert(
                            f"仅展示前 60 项，共 {len(mine)} 项，"
                            "完整记录见 API /records。"))
                right_items.append({
                    "component": "VWindowItem",
                    "props": {"value": res["key"]}, "content": panel})
            files_tab = [{"component": "VRow", "content": [
                left_panel(f"资源列表（{len(self._resources)}）",
                           "_files_resource", left_items),
                right_panel("_files_resource", right_items)]}]

        # ---- 订阅活动：分类页签（带计数）+ 按日分组时间线卡片 ----
        type_color = {"error": "error", "linked": "success",
                      "download_completed": "success",
                      "download_added": "info", "pending": "warning",
                      "search": "primary", "run": "primary",
                      "exists": None, "skipped": None}

        def timeline(evts):
            if not evts:
                return [alert(
                    "暂无此类活动记录，运行一轮后这里显示"
                    "搜索/下载/入库过程。")]
            out = []
            if len(evts) > 200:
                out.append(alert(
                    f"仅展示最近 200 条，共 {len(evts)} 条，"
                    "完整记录见 API /events。"))
            for group in group_events_by_date(evts[-200:]):
                items = []
                for ev in group["events"]:
                    when = _dt.datetime.fromtimestamp(
                        ev.get("ts", 0)).strftime("%H:%M")
                    body = [div(
                        [chip(when),
                         chip(ev.get("type_label"),
                              type_color.get(ev.get("type")))]
                        + ([chip(ev["resource_title"])]
                           if ev.get("resource_title") else [])),
                        div([span(ev.get("title") or "")],
                            "text-subtitle-2 mt-1")]
                    body.extend(
                        div([span(line)],
                            "text-caption text-medium-emphasis text-break")
                        for line in str(ev.get("detail") or "").split("\n")
                        if line)
                    items.append({"component": "VTimelineItem", "props": {
                        "dot-color": (type_color.get(ev.get("type"))
                                      or "primary"),
                        "size": "small"},
                        "content": body})
                out.append(card(
                    [span(group["label"]),
                     chip(f"{len(group['events'])} 条", "primary")],
                    [{"component": "VTimeline",
                      "props": {"side": "end", "density": "compact"},
                      "content": items}]))
            return out

        activity_filters = [("all", "全部", None),
                            ("search", "搜索", {"search", "run"}),
                            ("download", "下载",
                             {"download_added", "download_completed"}),
                            ("linked", "入库", {"linked", "exists"}),
                            ("pending", "待确认", {"pending"}),
                            ("error", "错误", {"error"})]
        filtered = {key: (events if types is None else
                          [e for e in events if e.get("type") in types])
                    for key, _, types in activity_filters}
        activity_tab = [
            card(None, [
                {"component": "VTabs",
                 "props": {"model": "_activity_tab", "color": "primary"},
                 "content": [
                    {"component": "VTab", "props": {"value": key},
                     "content": [span(f"{label}（{len(filtered[key])}）")]}
                    for key, label, _ in activity_filters]}]),
            {"component": "VWindow", "props": {"model": "_activity_tab"},
             "content": [
                {"component": "VWindowItem", "props": {"value": key},
                 "content": timeline(filtered[key])}
                for key, _, _ in activity_filters]}]

        # ---- 纳入管理：左资源列表 / 右规则摘要（与配置页一致）----
        if not self._resources:
            manage_tab = [alert(
                "尚未纳入管理资源：到配置页「资源管理」打开订阅的"
                "「纳入管理」开关，或用 TMDB 搜索添加。", "warning")]
        else:
            left_items, right_items = [], []
            for res in self._resources:
                stats = stats_by_key[res["key"]]
                src = "订阅" if res["source"] == "sub" else "手动添加"
                left_items.append({
                    "key": res["key"],
                    "dot": "●" if res["enabled"] else "○",
                    "title": res["title"],
                    "sub": (f"{src} · S{res['season']:02d} · "
                            f"{'、'.join(res['include'][:4]) or '全收'}")})
                body = [
                    {"component": "VRow", "content": [
                        tile("已发现", stats["discovered"], cols=4, md=4),
                        tile("已入库", stats["organized"], "success",
                             cols=4, md=4),
                        tile("待确认", stats["pending"],
                             "warning" if stats["pending"] else None,
                             cols=4, md=4)]},
                    {"component": "VRow", "props": {"class": "mt-1"},
                     "content": [progress(
                         "入库进度", stats["organized"], stats["total"],
                         stats["organized_pct"], "success")]},
                    div(kw_chips(res), "mt-3"),
                    div([span("目录")],
                        "text-caption text-medium-emphasis mt-3"),
                    div([span("下载目录："
                              + (res["download_dir"] or "使用全局配置"))],
                        "text-body-2 text-break"),
                    div([span("入库目录："
                              + (res["library_dir"] or "使用全局配置"))],
                        "text-body-2 text-break"),
                    div([span(f"搜索词：{res['keyword'] or res['title']}"
                              f" · 默认季 S{res['season']:02d}")],
                        "text-body-2"),
                ]
                panel = [card(res_header(res), body)]
                mine_pending = [p for p in pending
                                if p.get("sub_id") == res["key"]]
                if mine_pending:
                    panel.append(card(
                        [span("待确认"), chip(f"{len(mine_pending)} 条",
                                              "warning")],
                        [div([chip(
                            f"S00E{p['s0_episode']:02d}"
                            if p.get("s0_episode") else "S00E??",
                            "warning"),
                            span(p.get("ep_title") or p.get("title")
                                 or "")], "mb-1")
                         for p in mine_pending[:20]]
                        + [div([span(
                            "可用 API /pending/map 手动映射 S0 集号。")],
                            "text-caption text-medium-emphasis mt-2")],
                        cls=""))
                right_items.append({
                    "component": "VWindowItem",
                    "props": {"value": res["key"]}, "content": panel})
            manage_tab = [
                alert(f"记录 {len(records)} 条，待确认 {len(pending)} 条。"
                      "规则修改在配置页「资源管理」：左侧选资源，"
                      "右侧改关键字/默认季/目录后保存。"),
                {"component": "VRow", "content": [
                    left_panel(f"资源列表（{len(self._resources)}）",
                               "_manage_resource", left_items),
                    right_panel("_manage_resource", right_items)]}]

        return [overview,
                {"component": "VTabs",
                 "props": {"model": "_page_tab", "color": "primary"},
                 "content": [
                    {"component": "VTab", "props": {"value": "files"},
                     "content": [span("文件统计")]},
                    {"component": "VTab", "props": {"value": "activity"},
                     "content": [span(f"订阅活动（{len(events)}）")]},
                    {"component": "VTab", "props": {"value": "manage"},
                     "content": [span(
                         f"纳入管理（{len(self._resources)}）")]}]},
                {"component": "VWindow", "props": {"model": "_page_tab"},
                 "content": [
                    {"component": "VWindowItem", "props": {"value": "files"},
                     "content": files_tab},
                    {"component": "VWindowItem",
                     "props": {"value": "activity"},
                     "content": activity_tab},
                    {"component": "VWindowItem", "props": {"value": "manage"},
                     "content": manage_tab}]}]
