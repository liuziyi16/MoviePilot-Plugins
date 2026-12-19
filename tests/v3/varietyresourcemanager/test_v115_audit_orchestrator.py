"""v1.12.x 审计确认回归：编排状态机 / pending 数据安全 / API 安全。"""
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import TmdbEpisode, dedupe_key  # noqa: E402
from test_audit_fixes import _ctx, _make_plugin  # noqa: E402
from test_pack_select import (S0_S4, _FakePackClient, _pack_ctx)  # noqa: E402


def _magnet(h: str) -> str:
    return f"magnet:?xt=urn:btih:{h}"


def _pending_events(plugin) -> list:
    return [e for e in plugin._event_buffer if e.get("type") == "pending"]


class _OrgClient:
    def __init__(self, info, files=None):
        self.info = info
        self.files = files
        self.deleted = 0

    def torrent_info_result(self, _h):
        return "ok", self.info

    def torrent_files(self, _h):
        return self.files

    def delete_torrent(self, _h, delete_files=False):
        self.deleted += 1
        return True


# ---------- INV-01：失败状态重试清旧 hash / missing 转态清 pending ----------
def test_inv01_torrent_missing_retry_clears_old_hash_and_downloads(tmp_path):
    new_hash = "a" * 40
    old_hash = "b" * 40
    enclosure = _magnet(new_hash)
    contexts = [_ctx("Natural High S04E07 Plus 1080p",
                     "现在就出发 第四季 第7期 加更", enclosure)]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    key = dedupe_key("站A", "Natural High S04E07 Plus 1080p", 1000,
                     enclosure, new_hash)
    old = {"key": key, "sub_id": "sub35", "show": "现在就出发",
           "year": "2023", "title": "old", "status": "torrent_missing",
           "hash": old_hash, "files": [{"src": str(tmp_path / "old")}],
           "s0_episode": 189, "retry_count": 1, "last_attempt": 0}
    plugin._data["records"] = {key: old}
    plugin._data["pending"] = [old]
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or new_hash
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert len(downloads) == 1
    record = plugin._data["records"][key]
    assert record["hash"] == new_hash
    assert record["status"] == "downloading"
    assert record["files"] == []
    assert all(p.get("key") != key for p in plugin._data["pending"])


def test_inv01_missing_threshold_moves_torrent_missing_and_cleans_pending(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    rec = {"key": "k", "sub_id": "sub35", "show": "现在就出发",
           "title": "t", "hash": "d" * 40, "status": "pending_downloaded",
           "collection": True, "missing_rounds": 2, "retry_count": 0,
           "files": []}
    pending = [rec]
    records = {"k": rec}

    class _Missing:
        def torrent_info_result(self, _h):
            return "missing", None

    plugin._qb_client = lambda res=None, downloader="": _Missing()
    count = plugin._organize_one(rec, records, pending,
                                 {"sub35": plugin._resources[0]})
    assert count == 0
    assert rec["status"] == "torrent_missing"
    assert rec["missing_rounds"] == 0
    assert rec["retry_count"] == 1 and rec["last_attempt"] > 0
    assert pending == []


# ---------- INV-02：读取异常不得用空值覆盖存储 ----------
def test_inv02_read_failure_preserves_records_and_pending(tmp_path):
    for failing in ("records", "pending"):
        module, plugin = _make_plugin(tmp_path, search_contexts=[])
        original_records = {"keep": {"key": "keep", "status": "organized"}}
        original_pending = [{"key": "p", "status": "pending_downloaded"}]
        plugin._data["records"] = original_records
        plugin._data["pending"] = original_pending
        original_get = plugin.get_data
        saved = []
        original_save = plugin.save_data

        def bad_get(name, _orig=original_get, _fail=failing):
            if name == _fail:
                raise RuntimeError("storage read boom")
            return _orig(name)

        def spy_save(name, value, _orig=original_save):
            saved.append(name)
            _orig(name, value)

        plugin.get_data = bad_get
        plugin.save_data = spy_save
        plugin.run_once()
        assert plugin._data["records"] == original_records
        assert plugin._data["pending"] == original_pending
        assert failing not in saved


# ---------- INV-03：部分 unresolved 不重复计数/通知 ----------
def test_inv03_partial_unresolved_second_round_zero_and_no_duplicate_event(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0_S4)
    dl = tmp_path / "dl"
    dl.mkdir()
    matched = "现在就出发 - S04E09 - 第4季 第9期加更.mkv"
    unresolved = "mystery.mkv"
    (dl / matched).write_bytes(b"video")
    (dl / unresolved).write_bytes(b"video")
    info = {"state": "stalledUP", "progress": 1.0, "amount_left": 0,
            "save_path": str(dl), "content_path": str(dl), "name": matched}
    client = _OrgClient(info, [
        {"name": matched, "priority": 1},
        {"name": unresolved, "priority": 1}])
    plugin._qb_client = lambda res=None, downloader="": client
    res = plugin._resources[0]
    record = {"key": "pack", "sub_id": "sub35", "show": "现在就出发",
              "year": "2023", "title": "t", "site_name": "s",
              "hash": "e" * 40, "status": "pending_downloaded",
              "collection": True, "season": 4, "files": []}
    records, pending = {}, []
    first = plugin._organize_one(record, records, pending,
                                 {"sub35": res})
    assert first == 1
    assert len(_pending_events(plugin)) == 1
    assert record["unresolved_files"] == [unresolved]
    assert len(pending) == 1
    second = plugin._organize_one(record, records, pending,
                                  {"sub35": res})
    assert second == 0
    assert len(_pending_events(plugin)) == 1
    assert len(pending) == 1


# ---------- INV-04：content_path 目录不可传给 hardlink ----------
def test_inv04_content_path_directory_not_hardlinked(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0_S4)
    dl = tmp_path / "dl"
    dl.mkdir()
    info = {"state": "stalledUP", "progress": 1.0, "amount_left": 0,
            "save_path": str(dl), "content_path": str(dl), "name": "missing.mkv"}
    client = _OrgClient(info, [{"name": "missing.mkv", "priority": 1}])
    plugin._qb_client = lambda res=None, downloader="": client

    def _boom(*_a, **_k):
        raise AssertionError("目录不应传给 hardlink")

    module.hardlink = _boom
    record = {"key": "pack2", "sub_id": "sub35", "show": "现在就出发",
              "year": "2023", "title": "t", "site_name": "s",
              "hash": "e" * 40, "status": "pending_downloaded",
              "collection": True, "season": 4, "files": []}
    pending = []
    count = plugin._organize_one(record, {}, pending,
                                 {"sub35": plugin._resources[0]})
    assert count == 0
    assert record["unresolved_files"] == ["missing.mkv"]
    assert record["status"] == "pending_downloaded"


# ---------- INV-05：resume 失败回滚删除任务 ----------
class _FailResumePackClient(_FakePackClient):
    def resume_torrent(self, info_hash):
        self.resumed += 1
        return False


def test_inv05_resume_failure_rolls_back_delete(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_S4)
    plugin._resources[0]["include"] = ["花絮"]
    fake = _FailResumePackClient()
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], _pack_ctx()) is None
    assert fake.resumed >= 1
    assert fake.deleted == 1


# ---------- INV-06：add 异常/超时但任务已创建，按 hash 对账复用 ----------
def test_inv06_download_reconciles_created_task_after_add_timeout(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None)
    h = "a" * 40

    class _TimeoutClient:
        def __init__(self):
            self.info_calls = 0

        def add_torrent(self, **kwargs):
            raise TimeoutError("add timeout")

        def torrent_info_result(self, _h):
            self.info_calls += 1
            return "ok", {"hash": h}

        def find_by_tag(self, tag):
            return []

    fake = _TimeoutClient()
    plugin._qb_client = lambda res=None, downloader="": fake
    ctx = _ctx("Natural High Plus", "现在就出发 第四季 第7期 加更", _magnet(h))
    assert plugin._download(plugin._resources[0], ctx) == h
    assert fake.info_calls == 1


# ---------- INV-07：confirm 严格布尔 ----------
def test_inv07_confirm_string_false_rejected(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    plugin._reconcile_scan = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("不应进入扫描"))
    plugin._link_s0_plan = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("不应进入计划"))
    for bad in ("false", "0", "", None):
        res = plugin.api_reconcile_apply(
            payload={"sub_id": "sub35", "confirm": bad})
        assert not res["success"], bad
        res = plugin.api_link_s0_apply(
            payload={"sub_id": "sub35", "confirm": bad})
        assert not res["success"], bad
    assert not plugin.api_reconcile_apply(sub_id="sub35",
                                          confirm="false")["success"]
    assert not plugin.api_link_s0_apply(sub_id="sub35",
                                        confirm="0")["success"]


def test_inv07_confirm_strict_true_accepted(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    plugin._reconcile_scan = lambda *a, **k: ([], "")
    result = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": "true"})
    assert result["success"]
    plugin._link_s0_plan = lambda res, season: ([], "")
    result = plugin.api_link_s0_apply(
        payload={"sub_id": "sub35", "confirm": True})
    assert result["success"]


# ---------- INV-08：API 与长跑 run_once 共享锁，不丢手工映射 ----------
def test_inv08_api_map_waits_run_once_and_is_not_overwritten(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    key = "k"
    record = {"key": key, "sub_id": "sub35", "show": "现在就出发",
              "title": "t", "hash": "e" * 40, "status": "pending_downloaded",
              "season": 4, "period": 7, "files": []}
    plugin._data["records"] = {key: record}
    plugin._data["pending"] = [dict(record)]
    started = threading.Event()
    release = threading.Event()

    def slow_process(res, records, pending):
        started.set()
        assert release.wait(3)
        return {"candidates": 0, "downloaded_new": 0, "pending_new": 0}

    plugin._process_resource = slow_process
    plugin._organize_downloaded = lambda r, p: 0
    run_thread = threading.Thread(target=plugin.run_once)
    run_thread.start()
    assert started.wait(2)
    result_box = {}

    def call_api():
        result_box.update(plugin.api_map_pending(
            key=key, s0_episode=189, ep_title="第4季 第7期加更"))

    api_thread = threading.Thread(target=call_api)
    api_thread.start()
    time.sleep(0.15)
    assert api_thread.is_alive(), "API 应等待 run_once 持有的数据锁"
    release.set()
    run_thread.join(3)
    api_thread.join(3)
    assert not run_thread.is_alive() and not api_thread.is_alive()
    assert result_box.get("success") is True
    final = plugin._data["records"][key]
    assert final["status"] == "downloading"
    assert final["s0_episode"] == 189


# ---------- INV-09：reconcile path/strm_dir 白名单 ----------
def test_inv09_reconcile_rejects_paths_outside_allowed_roots(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    lib = tmp_path / "lib"
    lib.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    video = outside / "现在就出发 - S00E189 - 第4季 第7期加更.mkv"
    video.write_bytes(b"x")
    res = plugin._resources[0]
    roots = plugin._reconcile_roots(res)
    assert plugin._path_in_roots(str(lib / "x"), roots)
    assert not plugin._path_in_roots(str(outside), roots)
    link = lib / "escape"
    link.symlink_to(outside, target_is_directory=True)
    assert not plugin._path_in_roots(str(link), roots)
    preview = plugin.api_reconcile_preview(
        payload={"sub_id": "sub35", "path": str(outside)})
    assert not preview["success"] and "不在允许" in preview["message"]
    preview = plugin.api_reconcile_preview(
        payload={"sub_id": "sub35", "strm_dir": str(outside)})
    assert not preview["success"] and "不在允许" in preview["message"]
    applied = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "path": str(outside), "confirm": True})
    assert not applied["success"]
    assert video.exists()  # 未改名
    plugin._season_map = lambda res, season: ([], "")
    plan, err = plugin._reconcile_scan(res, 4, path=str(lib), strm_dir="")
    assert err == "" and plan is not None


# ---------- INV-10：统计口径互斥/不虚高 ----------
def test_inv10_existing_skipped_not_counted_as_matched(tmp_path):
    h = "a" * 40
    ctx = _ctx("Natural High S04E07 Plus 1080p",
               "现在就出发 第四季 第7期 加更", _magnet(h))
    module, plugin = _make_plugin(tmp_path, search_contexts=[ctx])
    key = dedupe_key("站A", "Natural High S04E07 Plus 1080p", 1000,
                     _magnet(h), h)
    records = {key: {"key": key, "sub_id": "sub35", "status": "organized",
                     "hash": h, "files": []}}
    stats = plugin._process_resource(plugin._resources[0], records, [])
    assert stats["matched"] == 0
    assert stats["exists"] >= 1


def test_inv10_pending_downloaded_not_double_counted(tmp_path):
    h = "a" * 40
    ctx = _ctx("Natural High S04E07 Plus 1080p",
               "现在就出发 第四季 第7期 加更", _magnet(h))
    # pending_downloaded：S0 不可用但放行下载 -> 只计新下载
    module, plugin = _make_plugin(tmp_path, search_contexts=[ctx], specials=[])
    plugin._download_when_s0_unavailable = True
    plugin._download = lambda res, ctx: h
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert stats["downloaded_new"] == 1 and stats["pending_new"] == 0
    # pending：S0 不可用且不放行 -> 只计待确认
    module, plugin = _make_plugin(tmp_path, search_contexts=[ctx], specials=[])
    plugin._download = lambda res, ctx: (_ for _ in ()).throw(
        AssertionError("不应下载"))
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert stats["downloaded_new"] == 0 and stats["pending_new"] == 1
