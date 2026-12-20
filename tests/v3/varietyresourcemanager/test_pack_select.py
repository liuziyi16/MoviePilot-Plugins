"""v1.9.2 回归：整包只下目标文件（参考 MP 选集）+ 搜索词中文季 + SxxEyy 期号。"""
import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (TmdbEpisode, cn_number, parse_extra, season_label,
                  select_pack_files)
from qb import QbClient
from test_audit_fixes import _ctx, _load_plugin, _make_plugin

HASH = "e" * 40

S0_S4 = [TmdbEpisode(205, "第4季 第9期加更"),
         TmdbEpisode(207, "第4季 第9期还有加更"),
         TmdbEpisode(208, "第4季 第9期花絮特辑")]

PACK_FILES = [
    (0, "[现在就出发 第四季 加更篇].Natural.High.2026.S04E09.Extra.Version.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (1, "[现在就出发 第四季 花絮特辑].Natural.High.2026.S04E09.Behind.The.Scenes.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (2, "[现在就出发 第四季 还有加更].Natural.High.2026.S04E09.Extra2.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (3, "[现在就出发 第四季].Natural.High.2026.S04E09.Part1.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (4, "[现在就出发 第四季].Natural.High.2026.S04E09.Part2.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
]


def test_season_label_chinese_numerals():
    assert cn_number(1) == "一" and cn_number(9) == "九"
    assert cn_number(10) == "十" and cn_number(12) == "十二"
    assert cn_number(20) == "二十" and cn_number(23) == "二十三"
    assert season_label(4) == "第四季"
    assert season_label(10) == "第十季"
    assert season_label(None) == "" and season_label(0) == ""


def test_parse_extra_period_from_sxxeyy():
    info = parse_extra(PACK_FILES[1][1], "")
    assert info.season == 4 and info.period == 9
    assert info.extra_type == "花絮特辑"


def test_select_pack_files_only_target():
    wanted, items = select_pack_files(PACK_FILES, ["花絮"], [], S0_S4, 4)
    assert wanted == [1]
    assert items[0]["s0_episode"] == 208
    assert "花絮特辑" in items[0]["ep_title"]


def test_select_pack_files_empty_include_takes_all_specials():
    wanted, _ = select_pack_files(PACK_FILES, [], [], S0_S4, 4)
    assert wanted == [0, 1, 2]


def test_select_pack_files_nothing_matches():
    wanted, items = select_pack_files(PACK_FILES, ["预告"], [], S0_S4, 4)
    assert wanted == [] and items == []


def test_collection_detected_from_multi_sxx():
    assert parse_extra("现在就出发 第四季 S04E01-E10 2160p", "").collection
    assert parse_extra("", "S04E01 花絮\nS04E02 花絮").collection
    assert not parse_extra("", "第四季 第7期 花絮").collection


def test_qb_paused_add_priority_and_resume():
    calls = []
    state = {"added": False, "prio": {"0": 1, "1": 1, "2": 1}}

    def fake(method, url, headers, body):
        calls.append((method, url, body or b""))
        if url.endswith("/auth/login"):
            return 200, {"Set-Cookie": "SID=1; path=/"}, b"Ok."
        if url.endswith("/torrents/add"):
            state["added"] = True
            return 200, {}, b"Ok."
        if "/torrents/info" in url:
            if not state["added"]:
                return 200, {}, b"[]"
            return 200, {}, json.dumps([{"hash": HASH}]).encode()
        if "/torrents/files" in url:
            return 200, {}, json.dumps([
                {"id": fid, "name": name, "priority": int(state["prio"][str(fid)])}
                for fid, name in ((0, "a.mkv"), (1, "b.mkv"), (2, "readme.txt"))]).encode()
        if url.endswith("/torrents/filePrio"):
            params = urllib.parse.parse_qs((body or b"").decode())
            for fid in (params.get("id") or [""])[0].split("|"):
                if fid:
                    state["prio"][fid] = int((params.get("priority") or ["0"])[0])
            return 200, {}, b""
        if url.endswith("/torrents/resume") or url.endswith("/torrents/pause") \
                or url.endswith("/torrents/delete"):
            return 200, {}, b""
        return 404, {}, b""

    client = QbClient("http://qb:8080", "u", "p", transport=fake)
    assert client.add_torrent(url=f"magnet:?xt=urn:btih:{HASH}",
                              save_path="/dl", paused=True) == HASH
    add = [c for c in calls if c[1].endswith("/torrents/add")][0]
    params = urllib.parse.parse_qs(add[2].decode())
    assert params["paused"] == ["true"] and params["stopped"] == ["true"]
    assert client.set_file_priority(HASH, [0, 2], 0)
    assert client.set_file_priority(HASH, [1], 1)
    assert client.resume_torrent(HASH)
    prio = [c for c in calls if c[1].endswith("/torrents/filePrio")]
    assert urllib.parse.parse_qs(prio[0][2].decode())["id"] == ["0|2"]
    assert urllib.parse.parse_qs(prio[0][2].decode())["priority"] == ["0"]
    assert urllib.parse.parse_qs(prio[1][2].decode())["priority"] == ["1"]
    assert any(c[1].endswith("/torrents/resume") for c in calls)


class _FakePackClient:
    def __init__(self, files=None):
        self.files = files if files is not None else [
            {"id": fid, "name": name, "priority": 1} for fid, name in PACK_FILES]
        self.added = None
        self.prio = []
        self.resumed = 0
        self.deleted = 0

    def add_torrent(self, **kwargs):
        self.added = kwargs
        return HASH

    def wait_torrent_files(self, info_hash, retries=5, interval=0.5):
        return self.files

    def set_file_priority(self, info_hash, ids, priority):
        self.prio.append((tuple(ids), priority))
        return True

    def resume_torrent(self, info_hash):
        self.resumed += 1
        return True

    def pause_torrent(self, info_hash):
        return True

    def delete_torrent(self, info_hash, delete_files=False):
        self.deleted += 1
        return True


def _pack_ctx():
    return _ctx("现在就出发 第四季 第9期 2160p WEB-DL",
                "现在就出发 第四季 第9期【含还有加更+加更+花絮特辑】"
                "含花絮特辑 加更篇 还有加更 整期打包",
                "https://pt.example.com/dl?id=9")


def test_download_collection_selects_single_file(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None, specials=S0_S4)
    plugin._resources[0]["include"] = ["花絮"]
    fake = _FakePackClient()
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], _pack_ctx()) == HASH
    assert fake.added["paused"] is True
    assert fake.prio == [((0, 2, 3, 4), 0), ((1,), 1)]
    assert fake.resumed == 1 and fake.deleted == 0


def test_download_collection_without_target_deletes_task(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None, specials=S0_S4)
    plugin._resources[0]["include"] = ["预告"]
    fake = _FakePackClient()
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], _pack_ctx()) == ""
    assert fake.deleted == 1 and fake.resumed == 0


def test_organize_skips_unselected_files_and_keeps_parent_episode_empty(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None, specials=S0_S4)
    plugin._resources[0]["include"] = ["花絮"]
    save = tmp_path / "dl" / "现在就出发"
    save.mkdir(parents=True)
    # 只下载了选中的花絮特辑文件（其余 priority=0 没下）
    (save / Path(PACK_FILES[1][1]).name).write_bytes(b"b" * 20)
    records = {"pack": {
        "key": "pack", "sub_id": "sub35", "show": "现在就出发",
        "year": "2023", "status": "pending_downloaded", "hash": HASH,
        "s0_episode": None, "collection": True, "season": 4,
        "downloader": "__manual__", "files": []}}

    class FakeClient:
        def torrent_info_result(self, h):
            return "ok", {"progress": 1.0, "state": "stalledUP",
                          "amount_left": 0, "save_path": str(save),
                          "name": "pack"}

        def torrent_files(self, h):
            return [{"id": fid, "name": name,
                     "priority": 1 if fid == 1 else 0}
                    for fid, name in PACK_FILES]

    plugin._qb_client = lambda res=None, downloader="": FakeClient()
    pending = []
    assert plugin._organize_downloaded(records, pending) == 1
    assert records["pack"]["status"] == "organized"
    assert records["pack"]["s0_episode"] is None
    assert records["pack#S00E208"]["status"] == "organized"
    assert records["pack#S00E208"]["s0_episode"] == 208
    assert "unresolved_files" not in records["pack"]
    assert pending == []


def test_process_resource_searches_chinese_season_then_arabic(tmp_path):
    import types
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0_S4)
    calls = []

    class _SC:
        def search_by_title(self, **kw):
            calls.append(kw.get("title"))
            return []

    search_mod = types.ModuleType("app.chain.search")
    search_mod.SearchChain = lambda: _SC()
    sys.modules["app.chain"] = types.ModuleType("app.chain")
    sys.modules["app.chain.search"] = search_mod
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert calls[:2] == ["现在就出发 第四季", "现在就出发 第4季"]
    assert calls[2:] == [
        "现在就出发 第四季 加更", "现在就出发 第4季 加更",
        "现在就出发 第四季 还有加更", "现在就出发 第4季 还有加更",
        "现在就出发 第四季 花絮", "现在就出发 第4季 花絮"]
    assert stats["candidates"] == 0


def test_process_resource_skips_other_season_pack(tmp_path):
    ctx = _ctx("Natural High 2026 S05E09 2160p",
               "现在就出发 第五季 第09期【含还有加更+加更+花絮特辑】",
               "https://pt.example.com/dl?id=9")
    module, plugin = _make_plugin(tmp_path, search_contexts=[ctx], specials=S0_S4)
    plugin._download = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("别季候选不应下载"))
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert stats["matched"] == 0 and stats["downloaded_new"] == 0


PACK_TITLE = "Natural High 2026 S04E09 2160p 60fps WEB-DL HEVC 10bit FLAC 3Audios-QHstudIo"
PACK_DESC = "第09期【含还有加更+加更+花絮特辑】"


def _pack_res():
    return {"key": "sub35", "title": "现在就出发", "year": "2023",
            "season": 4, "tmdb_id": None, "include": ["花絮"], "exclude": []}


def test_collection_pack_dedup_across_sites(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    info = parse_extra(PACK_TITLE, PACK_DESC)
    assert info.collection is True and info.period == 9
    records = {"other": {"key": "other", "sub_id": "sub35", "collection": True,
                         "hash": "f" * 40, "status": "pending_downloaded",
                         "season": 4, "period": 9, "site_name": "站B"}}
    ctx = _ctx(PACK_TITLE, PACK_DESC, "magnet:?xt=urn:btih:" + "a" * 40)
    outcome = plugin._handle_candidate(_pack_res(), ctx, info, "mine", records, [])
    assert outcome == "exists"
    assert records["mine"]["status"] == "exists"
    assert records["mine"].get("hash") is None


def test_collection_pack_not_deduped_when_period_differs(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    plugin._download = lambda res, ctx: "b" * 40
    info = parse_extra(PACK_TITLE, PACK_DESC)
    records = {"other": {"key": "other", "sub_id": "sub35", "collection": True,
                         "hash": "f" * 40, "status": "pending_downloaded",
                         "season": 4, "period": 8, "site_name": "站B"}}
    ctx = _ctx(PACK_TITLE, PACK_DESC, "magnet:?xt=urn:btih:" + "a" * 40)
    outcome = plugin._handle_candidate(_pack_res(), ctx, info, "mine", records, [])
    assert outcome in ("pending_downloaded", "downloaded")
    assert records["mine"]["hash"] == "b" * 40
