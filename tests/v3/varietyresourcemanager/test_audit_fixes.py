"""v1.4.0 审计修复测试：H1-H8 + 关键 Medium。"""
import hashlib
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
sys.path.insert(0, str(PLUGIN_DIR))
from core import (TmdbEpisode, build_target_path, candidate_score,
                  check_torrent_url, clean_year, dedupe_key, hardlink,
                  is_within, match_tmdb_special, normalize_resource,
                  parse_extra, resource_stats, safe_name, safe_season_dir,
                  should_retry)
from qb import QbClient, torrent_hash, validate_torrent_bytes

S0 = [TmdbEpisode(189, "第4季 第7期加更"),
      TmdbEpisode(190, "第4季 第7期还有加更"),
      TmdbEpisode(191, "第4季 第7期花絮"),
      TmdbEpisode(192, "第4季 第7期花絮特辑"),
      TmdbEpisode(193, "第4季 第1期上加更"),
      TmdbEpisode(194, "第4季 第1期下加更"),
      TmdbEpisode(150, "第3季 第7期加更"),
      TmdbEpisode(10, "第7期加更")]


def test_type_proximity_to_period():
    info = parse_extra("", "现在就出发 第四季 第7期加更【含花絮】")
    assert info.extra_type == "加更" and not info.collection
    info = parse_extra("", "第四季 第7期花絮【含加更】")
    assert info.extra_type == "花絮"


def test_collection_bundle_detected():
    info = parse_extra("", "第四季 第7期【含还有加更+加更+花絮特辑】")
    assert info.collection
    info = parse_extra("", "第四季 第7期加更 第8期加更")
    assert info.collection


def test_part_up_down_distinguished():
    up = parse_extra("", "第四季 第1期上 加更")
    down = parse_extra("", "第四季 第1期下 加更")
    assert up.part == "上" and down.part == "下"
    assert match_tmdb_special(S0, up).episode_number == 193
    assert match_tmdb_special(S0, down).episode_number == 194
    assert match_tmdb_special(S0, parse_extra("", "第四季 第1期 加更")) is None


def test_no_period_no_auto_match():
    assert match_tmdb_special(S0, parse_extra("", "第四季 加更")) is None


def test_type_exact_first():
    ep = match_tmdb_special(S0, parse_extra("", "第四季 第7期 花絮"))
    assert ep.episode_number == 191
    only_special = [TmdbEpisode(192, "第4季 第7期花絮特辑")]
    assert match_tmdb_special(
        only_special, parse_extra("", "第四季 第7期 花絮")) is None


def test_no_season_marker_episode_rejected_for_later_season():
    only = [TmdbEpisode(10, "第7期加更")]
    assert match_tmdb_special(
        only, parse_extra("", "第四季 第7期 加更")) is None
    assert match_tmdb_special(
        only, parse_extra("", "第一季 第7期 加更")).episode_number == 10


def test_should_retry_backoff_and_cap():
    now = int(time.time())
    rec = {"status": "download_failed", "retry_count": 1,
           "last_attempt": now}
    assert not should_retry(rec, now)
    assert should_retry(rec, now + 3601)
    rec["retry_count"] = 5
    assert not should_retry(rec, now + 999999)
    assert should_retry({"status": "matched_manual", "hash": None}, now)
    assert not should_retry({"status": "organized"}, now)
    assert not should_retry({"status": "downloading", "hash": "x"}, now)


def test_dedupe_key_prefers_hash_then_enclosure_digest():
    assert dedupe_key("s", "t", 1, "magnet:?x", "ABC") == "hash:abc"
    k1 = dedupe_key("s", "t", 1, "https://x/dl?passkey=secret1")
    k2 = dedupe_key("s", "t", 1, "https://x/dl?passkey=secret2")
    assert k1 != k2 and "secret" not in k1
    assert dedupe_key("s", "t", 1) == "s|t|1"


def test_candidate_score_order():
    assert candidate_score(10, 100, "x 1080p") > candidate_score(5, 999, "x 2160p")
    assert candidate_score(5, 100, "x 2160p") > candidate_score(5, 999, "x 1080p")


def test_include_clearable_and_enabled_string():
    r = normalize_resource({"title": "x", "include": [], "enabled": "false",
                            "year": "../../2023"})
    assert r["include"] == [] and r["enabled"] is False
    assert r["year"] == "2023"
    assert normalize_resource({"title": "x"})["include"]


def test_safe_name_and_paths():
    assert safe_name("..") == "unknown"
    assert "/" not in safe_name("a/b") and "\\" not in safe_name("a\\b")
    assert clean_year("../../x") == ""
    assert safe_season_dir("../{season}", 0) == "Season 0"
    assert safe_season_dir("{foo}", 0) == "Season 0"
    assert safe_season_dir("Specials", 0) == "Specials"
    p = build_target_path("/lib", "../剧", "../../2023", 0, 1, "标题", ".mkv",
                          "../{season}")
    assert ".." not in p.parts and "Season 0" in p.parts


def test_is_within(tmp_path):
    assert is_within(tmp_path / "a.mkv", tmp_path)
    assert not is_within(tmp_path / ".." / "evil.mkv", tmp_path)


def test_hardlink_exists_validation(tmp_path):
    src = tmp_path / "a.mkv"; src.write_bytes(b"1234")
    dst = tmp_path / "lib" / "b.mkv"
    assert hardlink(src, dst) == "link"
    assert hardlink(src, dst) == "exists"
    other = tmp_path / "c.mkv"; other.write_bytes(b"xy")
    try:
        hardlink(other, dst)
        raise AssertionError("内容不一致应抛错")
    except FileExistsError:
        pass
    try:
        hardlink(tmp_path / "missing.mkv", tmp_path / "lib" / "d.mkv")
        raise AssertionError("源不存在应抛错")
    except OSError:
        pass


def test_stats_pct_clamped_and_zero_total_known():
    res = {"key": "k", "title": "x"}
    recs = [{"sub_id": "k", "status": "organized", "s0_episode": 1},
            {"sub_id": "k", "status": "organized", "s0_episode": 2}]
    assert resource_stats(res, recs, s0_total=1)["organized_pct"] == 100
    st = resource_stats(res, [], s0_total=0)
    assert st["s0_total_known"] is True and st["total"] == 0


def test_check_torrent_url():
    assert check_torrent_url("https://pt.example.com/dl?id=1", "example.com")
    assert check_torrent_url("https://example.com/dl", "https://example.com/")
    assert not check_torrent_url("file:///etc/passwd")
    assert not check_torrent_url("ftp://example.com/x")
    assert not check_torrent_url("http://127.0.0.1:8080/x")
    assert not check_torrent_url("http://192.168.1.10/x")
    assert not check_torrent_url("http://localhost/x")
    assert not check_torrent_url("https://evil.com/dl?c=1", "example.com")
    assert not check_torrent_url("https://example.com.evil.com/dl",
                                 "example.com")


INFO = b"d4:name4:test6:lengthi123ee"
TORRENT = b"d8:announce3:url4:info" + INFO + b"e"
HASH = hashlib.sha1(INFO).hexdigest()


def test_torrent_hash_ignores_info_literal_in_announce():
    tricky = b"d8:announce9:x4:infoyz4:info" + INFO + b"e"
    assert torrent_hash(tricky) == HASH
    assert validate_torrent_bytes(TORRENT)
    assert not validate_torrent_bytes(b"<html>login</html>")
    assert not validate_torrent_bytes(b"d4:name4:teste")
    deep = b"d4:info" + b"l" * 500 + b"e" * 500 + b"e"
    assert torrent_hash(deep) is None


class ScriptedQb:
    def __init__(self, script):
        self.script = list(script)

    def __call__(self, method, url, headers, body):
        for suffix, response in self.script:
            if suffix in url:
                return response
        return 404, {}, b""


def test_qb_403_relogin_retry():
    state = {"info_calls": 0}

    def transport(method, url, headers, body):
        if url.endswith("/auth/login"):
            return 200, {"Set-Cookie": "SID=new; path=/"}, b"Ok."
        if "/torrents/info" in url:
            state["info_calls"] += 1
            if state["info_calls"] == 1:
                return 403, {}, b"Forbidden"
            return 200, {}, json.dumps([{"hash": HASH}]).encode()
        return 404, {}, b""

    client = QbClient("http://qb:8080", "u", "p", transport=transport)
    client._cookie = "SID=old"
    state_name, info = client.torrent_info_result(HASH)
    assert state_name == "ok" and info["hash"] == HASH


def test_qb_missing_vs_error():
    missing = QbClient("http://qb", transport=ScriptedQb(
        [("/torrents/info", (200, {}, b"[]"))]))
    assert missing.torrent_info_result(HASH)[0] == "missing"
    error = QbClient("http://qb", transport=ScriptedQb(
        [("/torrents/info", (0, {}, b""))]))
    assert error.torrent_info_result(HASH)[0] == "error"


def test_qb_add_fails_body_rejected():
    fake = ScriptedQb([("/torrents/add", (200, {}, b"Fails."))])
    client = QbClient("http://qb", transport=fake)
    assert client.add_torrent(url=f"magnet:?xt=urn:btih:{HASH}") is None


def test_qb_add_verify_missing_rejected():
    fake = ScriptedQb([("/torrents/add", (200, {}, b"Ok.")),
                       ("/torrents/info", (200, {}, b"[]"))])
    client = QbClient("http://qb", transport=fake)
    assert client.add_torrent(url=f"magnet:?xt=urn:btih:{HASH}") is None


def _load_plugin():
    for name in list(sys.modules):
        if name == "vrm_plugin" or name.startswith("vrm_plugin."):
            del sys.modules[name]
    app = types.ModuleType("app")
    plugins = types.ModuleType("app.plugins")

    class PluginBase:
        def __init__(self):
            self._data = {}
            self.config = {}
            self.messages = []

        def get_data(self, key):
            return self._data.get(key)

        def save_data(self, key, value):
            self._data[key] = value

        def update_config(self, config):
            self.config = config

        def post_message(self, **kwargs):
            self.messages.append(kwargs)

    plugins._PluginBase = PluginBase
    schemas = types.ModuleType("app.schemas.types")
    schemas.EventType = types.SimpleNamespace(PluginAction="PluginAction")
    schemas.MediaType = types.SimpleNamespace(
        TV=types.SimpleNamespace(value="电视剧"))
    # v1.10.0：MP 通知类型（下载/入库通知）
    schemas.MessageType = types.SimpleNamespace(
        Download="资源下载", Organize="整理入库")
    sdk_events = types.ModuleType("app.sdk.events")
    sdk_events.Event = object
    sdk_events.eventmanager = types.SimpleNamespace(
        register=lambda *_: (lambda fn: fn))
    sdk_logging = types.ModuleType("app.sdk.logging")
    sdk_logging.logger = types.SimpleNamespace(
        info=lambda *a: None, warning=lambda *a: None,
        error=lambda *a: None)
    aps = types.ModuleType("apscheduler.triggers.cron")
    aps.CronTrigger = types.SimpleNamespace(from_crontab=lambda expr: expr)
    sys.modules.update({
        "app": app, "app.plugins": plugins,
        "app.schemas": types.ModuleType("app.schemas"),
        "app.schemas.types": schemas,
        "app.sdk": types.ModuleType("app.sdk"),
        "app.sdk.events": sdk_events, "app.sdk.logging": sdk_logging,
        "apscheduler": types.ModuleType("apscheduler"),
        "apscheduler.triggers": types.ModuleType("apscheduler.triggers"),
        "apscheduler.triggers.cron": aps,
    })
    spec = importlib.util.spec_from_file_location(
        "vrm_plugin", PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["vrm_plugin"] = module
    spec.loader.exec_module(module)
    return module


def _make_plugin(tmp_path, search_contexts=None, specials=None):
    module = _load_plugin()
    plugin = module.VarietyResourceManager()
    plugin._data["managed_resources"] = [{
        "key": "sub35", "source": "sub", "sub_id": 35, "tmdb_id": 231620,
        "title": "现在就出发", "year": "2023", "season": 4,
        "include": ["加更", "还有加更", "花絮"], "exclude": ["纯享"],
        "resolution": "auto", "enabled": True}]
    plugin._tv_subscribes = lambda: []
    plugin._subs_by_id = lambda: ({35: {
        "title": "现在就出发", "year": "2023", "season": 4,
        "tmdb_id": 231620, "sites": None, "downloader": ""}}, True)
    plugin.init_plugin({
        "enabled": True, "download_dir": str(tmp_path / "dl"),
        "library_dir": str(tmp_path / "lib"), "managed_subs": [35]})
    plugin._tmdb_specials = lambda tmdb_id: list(
        S0 if specials is None else specials)
    if search_contexts is not None:
        search_mod = types.ModuleType("app.chain.search")
        search_mod.SearchChain = lambda: types.SimpleNamespace(
            search_by_title=lambda **kw: search_contexts)
        sys.modules["app.chain"] = types.ModuleType("app.chain")
        sys.modules["app.chain.search"] = search_mod
    return module, plugin


def _ctx(title, description, enclosure, seeders=10, size=1000):
    torrent = types.SimpleNamespace(
        title=title, description=description, site_name="站A",
        size=size, seeders=seeders, enclosure=enclosure,
        page_url="https://pt.example.com/details?id=1&passkey=SECRET",
        site_cookie="c=1", site_ua="")
    return types.SimpleNamespace(torrent_info=torrent)


def test_run_once_lock_and_persist_on_organize_error(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    plugin._organize_downloaded = lambda r, p: (_ for _ in ()).throw(
        RuntimeError("boom"))
    plugin.run_once()
    assert plugin._data.get("events")
    assert plugin._run_lock.acquire(blocking=False)
    plugin._run_lock.release()
    plugin._run_lock.acquire()
    try:
        plugin.run_once()
    finally:
        plugin._run_lock.release()


def test_search_merged_pick_best_and_no_page_url(tmp_path):
    contexts = [
        _ctx("Natural High S04E07 Plus 1080p", "现在就出发 第四季 第7期 加更",
             f"magnet:?xt=urn:btih:{'a' * 40}", seeders=3),
        _ctx("Natural High S04E07 Plus 2160p", "现在就出发 第四季 第7期 加更",
             f"magnet:?xt=urn:btih:{'b' * 40}", seeders=50),
    ]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(
        ctx.torrent_info.enclosure) or "b" * 40
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    records = plugin._data["records"]
    assert len(records) == 1 and len(downloads) == 1
    assert "b" * 40 in downloads[0]
    record = next(iter(records.values()))
    assert record["s0_episode"] == 189 and "page_url" not in record
    assert record["downloader"]


def test_failed_record_retried_after_backoff(tmp_path):
    contexts = [_ctx("Natural High Plus", "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}")]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    plugin._download = lambda res, ctx: None
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    record = next(iter(plugin._data["records"].values()))
    assert record["status"] == "download_failed"
    assert record["retry_count"] == 1
    plugin.run_once()
    assert record["retry_count"] == 1
    record["last_attempt"] -= 7200
    plugin._download = lambda res, ctx: "a" * 40
    plugin.run_once()
    record = next(iter(plugin._data["records"].values()))
    assert record["status"] == "downloading" and record["hash"] == "a" * 40


def test_s0_unavailable_records_only_no_download(tmp_path):
    contexts = [_ctx("Natural High Plus", "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}")]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts,
                                  specials=[])
    called = []
    plugin._download = lambda res, ctx: called.append(1) or "a" * 40
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert not called
    record = next(iter(plugin._data["records"].values()))
    assert record["status"] == "pending" and not record["hash"]


def test_manual_map_without_hash_redownloads(tmp_path):
    contexts = [_ctx("Natural High Plus", "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}")]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts,
                                  specials=[])
    plugin._download_when_s0_unavailable = True
    plugin._download = lambda res, ctx: None
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    key = next(iter(plugin._data["records"]))
    result = plugin.api_map_pending(key, 189, "第4季 第7期加更")
    assert result["success"]
    record = plugin._data["records"][key]
    assert record["status"] == "matched_manual"
    plugin._download = lambda res, ctx: "a" * 40
    plugin.run_once()
    record = plugin._data["records"][key]
    assert record["status"] == "downloading" and record["hash"] == "a" * 40
    record["status"] = "organized"
    plugin._data["records"]["other"] = {**record, "key": "other",
                                        "status": "pending"}
    assert not plugin.api_map_pending("other", 189)["success"]


def test_organize_missing_rounds_and_isolation(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    save = tmp_path / "dl" / "现在就出发"
    save.mkdir(parents=True)
    good = save / "第7期加更.mkv"; good.write_bytes(b"x" * 10)
    records = {
        "bad": {"key": "bad", "sub_id": "sub35", "show": "现在就出发",
                "year": "2023", "status": "downloading", "hash": "c" * 40,
                "s0_episode": 190, "ep_title": "第4季 第7期还有加更",
                "downloader": "__manual__", "files": []},
        "good": {"key": "good", "sub_id": "sub35", "show": "现在就出发",
                 "year": "2023", "status": "downloading", "hash": "d" * 40,
                 "s0_episode": 189, "ep_title": "第4季 第7期加更",
                 "downloader": "__manual__", "files": []},
    }

    class FakeClient:
        def torrent_info_result(self, h):
            if h == "c" * 40:
                return "missing", None
            return "ok", {"progress": 1.0, "state": "stalledUP",
                          "amount_left": 0, "save_path": str(save),
                          "content_path": str(good), "name": good.name}

        def torrent_files(self, h):
            return [{"name": good.name}]

    plugin._qb_client = lambda res=None, downloader="": FakeClient()
    pending = []
    assert plugin._organize_downloaded(records, pending) == 1
    assert records["good"]["status"] == "organized"
    assert records["bad"]["status"] == "downloading"
    assert records["bad"]["missing_rounds"] == 1
    plugin._organize_downloaded(records, pending)
    plugin._organize_downloaded(records, pending)
    assert records["bad"]["status"] == "torrent_missing"


def test_organize_collection_split_per_file(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    save = tmp_path / "dl" / "现在就出发"
    save.mkdir(parents=True)
    f1 = save / "现在就出发 第四季 第7期加更.mkv"; f1.write_bytes(b"a" * 10)
    f2 = save / "现在就出发 第四季 第7期花絮.mkv"; f2.write_bytes(b"b" * 20)
    f3 = save / "unknown.mkv"; f3.write_bytes(b"c" * 30)
    records = {"pack": {
        "key": "pack", "sub_id": "sub35", "show": "现在就出发",
        "year": "2023", "status": "pending_downloaded", "hash": "e" * 40,
        "s0_episode": None, "collection": True, "season": 4,
        "downloader": "__manual__", "files": []}}

    class FakeClient:
        def torrent_info_result(self, h):
            return "ok", {"progress": 1.0, "state": "stalledUP",
                          "amount_left": 0, "save_path": str(save),
                          "name": "pack"}

        def torrent_files(self, h):
            return [{"name": f1.name}, {"name": f2.name}, {"name": f3.name}]

    plugin._qb_client = lambda res=None, downloader="": FakeClient()
    pending = []
    plugin._organize_downloaded(records, pending)
    assert records["pack#S00E189"]["status"] == "organized"
    assert records["pack#S00E191"]["status"] == "organized"
    assert records["pack"]["status"] == "pending_downloaded"
    assert records["pack"]["unresolved_files"] == [f3.name]
    dsts = {f["dst"] for f in records["pack"]["files"]}
    assert len(dsts) == 2


def test_global_library_dir_overrides_legacy_snapshot(tmp_path):
    """v1.8.0：入库根目录是配置页全局项，资源/记录里的旧目录不得覆盖它。"""
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    global_lib = str(tmp_path / "lib")
    plugin._resources[0]["library_dir"] = str(tmp_path / "old_res_lib")
    save = tmp_path / "dl" / "现在就出发"
    save.mkdir(parents=True)
    f1 = save / "现在就出发 第四季 第7期加更.mkv"
    f1.write_bytes(b"a" * 10)
    records = {"legacy": {
        "key": "legacy", "sub_id": "sub35", "show": "现在就出发",
        "year": "2023", "status": "pending_downloaded", "hash": "e" * 40,
        "s0_episode": None, "collection": True, "season": 4,
        "downloader": "__manual__",
        "library_dir": str(tmp_path / "old_record_lib"), "files": []}}

    class FakeClient:
        def torrent_info_result(self, h):
            return "ok", {"progress": 1.0, "state": "stalledUP",
                          "amount_left": 0, "save_path": str(save),
                          "name": "legacy"}

        def torrent_files(self, h):
            return [{"name": f1.name}]

    plugin._qb_client = lambda res=None, downloader="": FakeClient()
    plugin._organize_downloaded(records, [])
    assert records["legacy"]["status"] == "organized"
    dst = records["legacy"]["files"][0]["dst"]
    assert dst.startswith(global_lib), dst


def test_api_partial_update_and_events_limit(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    result = plugin.api_update_resource("sub35", include="")
    assert result["success"] and result["data"]["include"] == []
    assert result["data"]["enabled"] is True
    assert result["data"]["season"] == 4
    plugin._data["events"] = [{"ts": i, "type": "search"}
                               for i in range(600)]
    assert len(plugin.api_events(limit=99999)["data"]) == 500


def test_migration_not_persisted_on_subscribe_failure(tmp_path):
    module = _load_plugin()
    plugin = module.VarietyResourceManager()
    plugin._subs_by_id = lambda: ({}, False)
    plugin.init_plugin({"enabled": True,
                        "download_dir": str(tmp_path / "dl"),
                        "library_dir": str(tmp_path / "lib"),
                        "managed_subs": ["bad", 35]})
    assert "managed_resources" not in plugin._data
    assert plugin._managed_subs == [35]
