"""综艺资源管理器

MP 订阅只认 SxxExx 正片；本插件接管综艺衍生内容（加更/还有加更/花絮/预告等）：
按订阅剧名+关键字搜站（衍生词在种子副标题 description 里匹配），下载到插件
自有目录（须在 MP 监控整理目录之外，避免被整理管线误刮削），完成后按 TMDB
Season 0（Specials）稀疏集号硬链接进媒体库：
  <库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - 第4季 第7期加更.mkv
刮削不碰（外部工具负责）。未匹配 TMDB 的进待确认列表，可手动映射。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

from apscheduler.triggers.cron import CronTrigger

from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaType
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger

from .core import (ExtraInfo, TmdbEpisode, build_target_path,
                   hardlink, match_include_exclude, match_tmdb_special,
                   parse_extra, safe_name)
from .qb import QbClient

DEFAULT_INCLUDE = ["加更", "还有加更", "花絮", "预告"]
DEFAULT_EXCLUDE = ["纯享", "Pure"]


class VarietyResourceManager(_PluginBase):
    plugin_name = "综艺资源管理器"
    plugin_desc = "接管综艺加更/花絮/预告等衍生内容：搜索、下载、按 TMDB Season 0 硬链接入库。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.1.0"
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
    _managed_subs: list = []  # 订阅 id 列表
    _rules_text = "{}"        # JSON: {"<sub_id>": {"include": [...], "exclude": [...], "keyword": "..."}}
    _onlyonce = False

    # ---------- 生命周期 ----------
    def init_plugin(self, config: Optional[dict] = None) -> None:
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
        self._managed_subs = [int(x) for x in (config.get("managed_subs") or [])]
        self._rules_text = config.get("rules_text") or "{}"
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

    def _rules_for(self, sub_id: int) -> dict:
        try:
            rules = json.loads(self._rules_text or "{}")
        except (ValueError, TypeError):
            rules = {}
        r = rules.get(str(sub_id)) or {}
        return {"include": r.get("include") or DEFAULT_INCLUDE,
                "exclude": r.get("exclude") or DEFAULT_EXCLUDE,
                "keyword": r.get("keyword") or ""}

    def _tmdb_specials(self, tmdb_id: int) -> list[TmdbEpisode]:
        """TMDB Season 0 集列表（稀疏编号，绝不顺序猜号）。"""
        raw: list = []
        try:
            from app.chain.tmdb import TmdbChain
            raw = TmdbChain().tmdb_episodes(tmdbid=tmdb_id, season=0) or []
        except Exception as err:  # noqa: BLE001
            logger.warning(f"综艺资源管理器：TmdbChain 取 S0 失败 {err}")
        episodes = []
        for ep in raw:
            get = (lambda k, d=None: ep.get(k, d)) if isinstance(ep, dict) \
                else (lambda k, d=None: getattr(ep, k, d))
            num = get("episode_number")
            if num is None:
                continue
            episodes.append(TmdbEpisode(episode_number=int(num),
                                        name=str(get("name") or ""),
                                        season_number=0,
                                        air_date=str(get("air_date") or "")))
        return episodes

    # ---------- 主流程 ----------
    def run_once(self) -> None:
        if not self.get_state():
            return
        records: dict = self.get_data("records") or {}
        pending: list = self.get_data("pending") or []
        for sub in self._tv_subscribes():
            if self._managed_subs and sub.id not in self._managed_subs:
                continue
            try:
                self._process_subscribe(sub, records, pending)
            except Exception as err:  # noqa: BLE001
                logger.error(f"综艺资源管理器：处理订阅 {sub.name} 失败 {err}")
        self._organize_downloaded(records, pending)
        self.save_data("records", records)
        self.save_data("pending", pending)

    def _process_subscribe(self, sub, records: dict, pending: list) -> None:
        from app.chain.search import SearchChain
        rules = self._rules_for(sub.id)
        base_keyword = rules["keyword"] or sub.keyword or sub.name
        season_cn = f"第{sub.season}季" if getattr(sub, "season", None) else ""
        seen_keys = set()
        for word in rules["include"]:
            keyword = f"{base_keyword} {season_cn} {word}".strip()
            # rule_groups=[] 关默认过滤，避免衍生资源被规则丢弃
            contexts = SearchChain().search_by_title(
                title=keyword, sites=getattr(sub, "sites", None) or None,
                mtype=MediaType.TV, rule_groups=[]) or []
            for ctx in contexts:
                torrent = ctx.torrent_info
                if torrent is None:
                    continue
                key = f"{torrent.site_name}|{torrent.title}|{torrent.size}"
                if key in seen_keys or key in records:
                    continue
                seen_keys.add(key)
                text = f"{torrent.title or ''} {torrent.description or ''}"
                if sub.name not in text and base_keyword not in text:
                    continue
                if not match_include_exclude(text, rules["include"], rules["exclude"]):
                    continue
                info = parse_extra(torrent.title or "", torrent.description or "")
                if info.season is None:
                    info.season = getattr(sub, "season", None)
                self._handle_candidate(sub, ctx, info, key, records, pending)

    def _handle_candidate(self, sub, ctx, info: ExtraInfo, key: str,
                          records: dict, pending: list) -> None:
        torrent = ctx.torrent_info
        tmdb_id = None
        if str(getattr(sub, "media_source", "")) in ("themoviedb", "MediaSource.TMDB"):
            tmdb_id = int(sub.media_id)
        episode = None
        if tmdb_id:
            episode = match_tmdb_special(self._tmdb_specials(tmdb_id), info)
        # 白名单拷贝种子字段，绝不保存/记录 site_cookie/passkey
        record = {
            "key": key, "sub_id": sub.id, "show": sub.name,
            "year": str(getattr(sub, "year", "") or ""),
            "title": torrent.title, "description": torrent.description,
            "site_name": torrent.site_name, "size": torrent.size,
            "seeders": torrent.seeders, "page_url": torrent.page_url,
            "season": info.season, "period": info.period,
            "extra_type": info.extra_type, "tmdb_id": tmdb_id,
            "s0_episode": episode.episode_number if episode else None,
            "ep_title": episode.name if episode else None,
            "status": "matched" if episode else "pending",
            "hash": None, "files": [], "created": int(time.time()),
        }
        if episode is None:
            # 未匹配也先下载到自有目录，手动映射后即可入库（同人工流程）
            record["hash"] = self._download(sub, ctx)
            record["status"] = "pending_downloaded" if record["hash"] else "pending"
            if not any(p["key"] == key for p in pending):
                pending.append(record)
            records[key] = record
            return
        # 已入库同集跳过
        if any(r.get("status") == "organized" and r.get("sub_id") == sub.id
               and r.get("s0_episode") == episode.episode_number
               for r in records.values()):
            record["status"] = "exists"
            records[key] = record
            return
        record["hash"] = self._download(sub, ctx)
        record["status"] = "downloading" if record["hash"] else "download_failed"
        records[key] = record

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

    def _qb_client(self, sub=None) -> Optional[QbClient]:
        """优先复用 MP 下载器配置的连接信息（凭据不落插件配置/日志）。"""
        name = self._downloader or (getattr(sub, "downloader", "") or "")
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

    def _download(self, sub, ctx) -> Optional[str]:
        """直连 qB Web API 加种到插件目录/<剧名>，返回 infohash。"""
        torrent = ctx.torrent_info
        client = self._qb_client(sub)
        if client is None:
            logger.warning("综艺资源管理器：未配置 qB 下载器")
            return None
        save_path = str(Path(self._download_dir) / safe_name(sub.name))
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
            # 解析不出 hash 时按标签+标题反查
            for item in client.find_by_tag(tags):
                if item.get("name") and item["name"] in (torrent.title or ""):
                    info_hash = item.get("hash") or ""
                    break
        return info_hash or None

    def _organize_downloaded(self, records: dict, pending: list) -> None:
        """按 hash 轮询 qB 完成状态，完成后按种子文件列表硬链接入库。"""
        client = None
        for record in records.values():
            if record.get("status") not in ("downloading", "pending_downloaded",
                                            "matched_manual"):
                continue
            if not record.get("s0_episode") or not record.get("hash"):
                continue
            if client is None:
                client = self._qb_client()
                if client is None:
                    return
            info = client.torrent_info(record["hash"])
            if not info:
                record["status"] = "torrent_missing"
                continue
            record["progress"] = info.get("progress")
            if not QbClient.is_complete(info):
                continue
            save_path = Path(info.get("save_path") or
                             Path(self._download_dir) / safe_name(record["show"]))
            files = client.torrent_files(record["hash"])
            names = [f["name"] for f in files] or [info.get("name") or ""]
            organized = False
            for name in names:
                src = save_path / name
                if src.suffix.lower() not in {".mkv", ".mp4", ".ts", ".avi",
                                              ".mov", ".wmv", ".flv", ".m2ts",
                                              ".iso", ".rmvb", ".webm"}:
                    continue
                if not src.exists():
                    # qB content_path 兜底（单文件种子）
                    content_path = Path(info.get("content_path") or "")
                    src = content_path if content_path.exists() else src
                dst = build_target_path(
                    self._library_dir, record["show"], record["year"], 0,
                    record["s0_episode"], record["ep_title"] or "",
                    src.suffix, self._season_dir_fmt)
                mode = hardlink(src, dst)
                record.setdefault("files", []).append(
                    {"src": str(src), "dst": str(dst), "mode": mode})
                if self._second_link_dir:
                    dst2 = build_target_path(
                        self._second_link_dir, record["show"], record["year"], 0,
                        record["s0_episode"], record["ep_title"] or "",
                        src.suffix, self._season_dir_fmt)
                    hardlink(src, dst2)
                organized = True
                logger.info(f"综艺资源管理器：已入库 {dst}（{mode}）")
            if organized:
                record["status"] = "organized"
                self.post_message(title="综艺衍生内容已入库",
                                  text=f"{record['show']} S00E{record['s0_episode']:02d} {record['ep_title']}")

    # ---------- API ----------
    def get_api(self) -> list[dict[str, Any]]:
        return [
            {"path": "/records", "endpoint": self.api_records, "methods": ["GET"],
             "auth": "bear", "summary": "整理记录与待确认列表"},
            {"path": "/pending/map", "endpoint": self.api_map_pending,
             "methods": ["POST"], "auth": "bear", "summary": "手动映射待确认资源到 S0 集号"},
            {"path": "/run", "endpoint": self.api_run, "methods": ["POST"],
             "auth": "bear", "summary": "立即运行一轮"},
        ]

    def api_records(self) -> dict:
        return {"success": True, "message": "",
                "data": {"records": list((self.get_data("records") or {}).values()),
                         "pending": self.get_data("pending") or []}}

    def api_map_pending(self, key: str, s0_episode: int, ep_title: str = "") -> dict:
        records: dict = self.get_data("records") or {}
        pending: list = self.get_data("pending") or []
        record = records.get(key)
        if not record:
            return {"success": False, "message": "记录不存在", "data": None}
        record["s0_episode"] = int(s0_episode)
        record["ep_title"] = ep_title or record.get("ep_title") or f"第{record.get('period')}期{record.get('extra_type') or ''}"
        record["status"] = "downloading" if record.get("hash") else "matched_manual"
        pending = [p for p in pending if p["key"] != key]
        self.save_data("records", records)
        self.save_data("pending", pending)
        return {"success": True, "message": "已映射，下一轮运行将下载入库", "data": record}

    def api_run(self) -> dict:
        self.run_once()
        return {"success": True, "message": "已运行", "data": None}

    # ---------- 配置页 / 详情页 ----------
    def get_form(self) -> tuple[list[dict], dict[str, Any]]:
        try:
            sub_items = [{"title": f"{s.name} S{s.season or 1:02d}（{s.id}）",
                          "value": s.id} for s in self._tv_subscribes()]
        except Exception:  # noqa: BLE001
            sub_items = []
        downloader_items = [{"title": f"{name}（MP 配置）", "value": name}
                            for name in self._mp_qb_configs()]
        downloader_items.append({"title": "手动填写 qB 连接", "value": "__manual__"})
        form = [{"component": "VForm", "content": [
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                    {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                    {"component": "VSwitch", "props": {"model": "onlyonce", "label": "立即运行一次"}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                    {"component": "VTextField", "props": {"model": "cron", "label": "定时运行 Cron"}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "download_dir", "label": "插件下载目录",
                        "hint": "必须在 MP 监控整理目录之外，避免被整理管线误刮削",
                        "persistent-hint": True}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "library_dir", "label": "整理入库根目录",
                        "hint": "如 /video/mpv2links/tv/综艺", "persistent-hint": True}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "second_link_dir", "label": "第二硬链接目录（可选）",
                        "hint": "如上传源目录，留空不链", "persistent-hint": True}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                    {"component": "VSelect", "props": {
                        "model": "downloader", "label": "qB 下载器（直连 Web API）",
                        "items": downloader_items, "clearable": True,
                        "hint": "空=用订阅的下载器；复用 MP 配置凭据",
                        "persistent-hint": True}}]},
                {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "season_dir_fmt", "label": "季目录格式",
                        "hint": "Season {season}", "persistent-hint": True}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VSwitch", "props": {"model": "use_tag", "label": "加标签"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VTextField", "props": {"model": "tag_name", "label": "标签名"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VSwitch", "props": {"model": "use_category", "label": "设分类"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VTextField", "props": {"model": "category_name", "label": "分类名"}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "qb_host", "label": "手动 qB 地址（选手动时填）",
                        "hint": "如 192.168.1.10 或 http://192.168.1.10:8080",
                        "persistent-hint": True}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 2}, "content": [
                    {"component": "VTextField", "props": {"model": "qb_port", "label": "端口"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 2}, "content": [
                    {"component": "VTextField", "props": {"model": "qb_username", "label": "用户名"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 2}, "content": [
                    {"component": "VTextField", "props": {
                        "model": "qb_password", "label": "密码", "type": "password"}}]},
                {"component": "VCol", "props": {"cols": 6, "md": 2}, "content": [
                    {"component": "VSwitch", "props": {"model": "qb_ssl", "label": "HTTPS"}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VSelect", "props": {
                        "model": "managed_subs", "label": "纳入管理的电视剧订阅（空=全部）",
                        "items": sub_items, "multiple": True, "chips": True}}]},
            ]},
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 12}, "content": [
                    {"component": "VTextarea", "props": {
                        "model": "rules_text", "label": "每剧筛选规则 JSON",
                        "hint": '{"订阅id": {"include": ["加更","花絮"], "exclude": ["纯享"], "keyword": "搜索词"}}',
                        "persistent-hint": True, "rows": 4}}]},
            ]},
        ]}]
        defaults = {"enabled": False, "onlyonce": False, "cron": "0 */6 * * *",
                    "download_dir": "", "library_dir": "", "second_link_dir": "",
                    "downloader": "", "use_tag": True,
                    "tag_name": "VarietyResourceManager",
                    "use_category": False, "category_name": "综艺衍生",
                    "qb_host": "", "qb_port": "", "qb_username": "",
                    "qb_password": "", "qb_ssl": False,
                    "season_dir_fmt": "Season {season}",
                    "managed_subs": [], "rules_text": "{}"}
        return form, defaults

    def get_page(self) -> list[dict]:
        records = list((self.get_data("records") or {}).values())
        pending = self.get_data("pending") or []
        rows = [{"show": r.get("show"), "type": r.get("extra_type"),
                 "period": r.get("period"),
                 "s0": f"S00E{r['s0_episode']:02d}" if r.get("s0_episode") else "-",
                 "ep_title": r.get("ep_title") or "-",
                 "status": r.get("status"), "site": r.get("site_name"),
                 "torrent": r.get("title")} for r in
                sorted(records, key=lambda x: x.get("created", 0), reverse=True)]
        return [
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal",
             "text": f"记录 {len(records)} 条，待确认 {len(pending)} 条（待确认可用 API /pending/map 手动映射 S0 集号）"}},
            {"component": "VDataTableVirtual", "props": {
                "headers": [{"title": "剧名", "key": "show"},
                            {"title": "类型", "key": "type"},
                            {"title": "期", "key": "period"},
                            {"title": "集号", "key": "s0"},
                            {"title": "TMDB标题", "key": "ep_title"},
                            {"title": "状态", "key": "status"},
                            {"title": "站点", "key": "site"},
                            {"title": "源种子", "key": "torrent"}],
                "items": rows, "height": 500, "density": "compact",
                "fixed-header": True, "hover": True}},
        ]
