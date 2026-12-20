"""v1.16.0：include 关键字补搜 + 一次性初始化已有资源（/init_existing）。

覆盖：include 查询追加并合并候选（S0E168 样例）；init_existing dry-run 不写；
confirm 按 qB inode + 契约文件补 organized 记录并映射字段；无 qB 用已有文件
也能建；已有同 s0_episode 记录不覆盖；第二次 confirm 幂等 imported=0；
不写 pending、不下载、不调用 add_torrent、不触发刮削/Emby。
"""
import os
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

import canonical as cn  # noqa: E402
from core import TmdbEpisode  # noqa: E402
from test_audit_fixes import _ctx, _load_plugin, _make_plugin  # noqa: E402


S0 = [
    TmdbEpisode(138, "第4季 第1期加更"),
    TmdbEpisode(139, "第4季 第1期还有加更"),
    TmdbEpisode(140, "第4季 第1期花絮"),
    TmdbEpisode(168, "第4季 第4期花絮特辑"),
    TmdbEpisode(141, "第4季 第1期纯享"),
    TmdbEpisode(150, "第3季 第7期加更"),
]


def _entry(episode, title, *, season=0, period=1, part="", kind="加更",
           show="现在就出发", year="2023", version=1):
    return {
        "content_key": [4, period, part, kind],
        "season": season, "episode": episode, "title": title,
        "tmdb_episode_id": 5000 + episode,
        "rel_path": cn.rel_path_for(show, year, season, episode, title),
        "title_locked": True, "contract_version": version,
    }


def _contract(entries=None):
    if entries is None:
        entries = [
            _entry(138, "第4季 第1期加更", kind="加更"),
            _entry(139, "第4季 第1期还有加更", kind="还有加更"),
            _entry(140, "第4季 第1期花絮", kind="花絮"),
            _entry(4, "第4期", season=4, period=4, kind="正片"),
        ]
    return cn.new_contract(
        "sub35", entries, sub_id=35, tmdb_id=231620, season=4,
        show="现在就出发", year="2023", version=1)


def _write(path: Path, data: bytes = b"video") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class _FakeQb:
    def __init__(self, torrents):
        self.torrents = list(torrents)
        self.add_calls = 0

    def list_torrents(self):
        return list(self.torrents)

    def add_torrent(self, **kwargs):
        self.add_calls += 1
        raise AssertionError("init_existing 不得调用 add_torrent")


def _setup(tmp_path, *, with_qb=True):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0)
    plugin._data["canonical_contracts"] = {"sub35": _contract()}
    plugin._data["pending"] = [{"key": "keep-pending"}]
    plugin._data["records"] = {
        "old140": {
            "key": "old140", "sub_id": "sub35", "status": "organized",
            "s0_episode": 140, "ep_title": "第4季 第1期花絮",
            "title": "既有记录不应覆盖", "files": [],
        },
    }
    root = tmp_path / "lib"
    # E138：媒体库文件 + qB content_path 同 inode（硬链接）
    e138_title = "第4季 第1期加更"
    e138_rel = cn.rel_path_for("现在就出发", "2023", 0, 138, e138_title)
    lib138 = _write(root / e138_rel, b"ep138-content")
    qb138 = tmp_path / "dl" / "NH-PLUS 第4季 第1期加更 2160p.mkv"
    qb138.parent.mkdir(parents=True, exist_ok=True)
    os.link(lib138, qb138)
    # E139：仅媒体库文件存在，无 qB 种子
    e139_title = "第4季 第1期还有加更"
    e139_rel = cn.rel_path_for("现在就出发", "2023", 0, 139, e139_title)
    _write(root / e139_rel, b"ep139-existing")
    # E140：已有记录，文件也存在
    e140_title = "第4季 第1期花絮"
    e140_rel = cn.rel_path_for("现在就出发", "2023", 0, 140, e140_title)
    _write(root / e140_rel, b"ep140")
    # S4 正片：契约存在但不应被初始化导入
    s4_rel = cn.rel_path_for("现在就出发", "2023", 4, 4, "第4期")
    _write(root / s4_rel, b"s4")
    torrents = [{
        "hash": "a" * 40, "name": "NH-PLUS 第4季 第1期加更 2160p",
        "content_path": str(qb138), "size": 12345, "num_complete": 7,
    }]
    fake_qb = _FakeQb(torrents) if with_qb else None
    plugin._qb_client = lambda res=None, downloader="": fake_qb
    plugin._scrape_and_refresh = lambda *a, **k: (
        _ for _ in ()).throw(AssertionError("不得触发刮削/Emby"))
    plugin._download = lambda *a, **k: (
        _ for _ in ()).throw(AssertionError("不得下载"))
    return plugin, fake_qb, {
        "e138": lib138, "e139": root / e139_rel, "e140": root / e140_rel,
        "qb138": qb138, "s4": root / s4_rel, "root": root,
    }


def _spy_saves(plugin):
    saved = []
    original = plugin.save_data

    def spy(key, value):
        saved.append(key)
        original(key, value)

    plugin.save_data = spy
    return saved


# ---------- ① include 关键字追加查询并合并候选 ----------
def test_include_keyword_search_merges_candidates_s0e168(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0)
    calls = []
    good_ctx = _ctx(
        "Natural High S04E04 Special 2160p",
        "现在就出发 第四季 第4期花絮特辑 第04期花絮",
        "https://pt.example.com/dl?id=168")

    class _SC:
        def search_by_title(self, **kw):
            title = kw.get("title")
            calls.append(title)
            if "花絮" in title and "第四季" in title:
                return [good_ctx]
            return []

    search_mod = types.ModuleType("app.chain.search")
    search_mod.SearchChain = lambda: _SC()
    sys.modules["app.chain"] = types.ModuleType("app.chain")
    sys.modules["app.chain.search"] = search_mod
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or "c" * 40
    plugin._organize_downloaded = lambda r, p: 0
    records = {}
    stats = plugin._process_resource(plugin._resources[0], records, [])
    # 基础查询仍按原逻辑（中文季、阿拉伯季都为空）
    assert calls[:2] == ["现在就出发 第四季", "现在就出发 第4季"]
    # include 词追加查询；中文季命中后不再查阿拉伯季
    assert "现在就出发 第四季 花絮" in calls
    assert "现在就出发 第4季 花絮" not in calls
    assert "现在就出发 第四季 加更" in calls
    assert "现在就出发 第四季 还有加更" in calls
    assert len(calls) == len(set(calls))
    assert stats["downloaded_new"] == 1 and len(downloads) == 1
    record = next(iter(records.values()))
    assert record["s0_episode"] == 168
    assert record["ep_title"] == "第4季 第4期花絮特辑"


def test_include_empty_does_not_add_extra_queries(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0)
    plugin._resources[0]["include"] = []
    calls = []

    class _SC:
        def search_by_title(self, **kw):
            calls.append(kw.get("title"))
            return []

    search_mod = types.ModuleType("app.chain.search")
    search_mod.SearchChain = lambda: _SC()
    sys.modules["app.chain"] = types.ModuleType("app.chain")
    sys.modules["app.chain.search"] = search_mod
    plugin._process_resource(plugin._resources[0], {}, [])
    assert calls == ["现在就出发 第四季", "现在就出发 第4季"]


def test_search_query_failure_does_not_abort_other_queries(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=S0)
    calls = []

    class _SC:
        def search_by_title(self, **kw):
            title = kw.get("title")
            calls.append(title)
            if title == "现在就出发 第4季":
                raise RuntimeError("站点超时")
            return []

    search_mod = types.ModuleType("app.chain.search")
    search_mod.SearchChain = lambda: _SC()
    sys.modules["app.chain"] = types.ModuleType("app.chain")
    sys.modules["app.chain.search"] = search_mod
    plugin._process_resource(plugin._resources[0], {}, [])
    assert calls[:2] == ["现在就出发 第四季", "现在就出发 第4季"]
    assert "现在就出发 第四季 花絮" in calls


# ---------- ②③④⑤⑥ init_existing ----------
def test_init_existing_dry_run_does_not_write(tmp_path):
    plugin, fake_qb, paths = _setup(tmp_path)
    plugin._data["pending"] = [{"key": "keep-pending"}]
    contract_before = dict(plugin._data["canonical_contracts"])
    saved = _spy_saves(plugin)
    result = plugin.api_init_existing()
    assert result["success"] is True
    data = result["data"]
    assert data["dry_run"] is True and data["confirm"] is False
    assert data["imported"] == 0
    assert data["importable"] == 2
    assert {item["s0_episode"] for item in data["items"]} == {138, 139}
    assert saved == []  # dry-run 完全不落盘（含 records/s0_cache）
    assert set(plugin._data["records"]) == {"old140"}
    assert plugin._data["pending"] == [{"key": "keep-pending"}]
    assert plugin._data["canonical_contracts"] == contract_before
    assert fake_qb.add_calls == 0


def test_init_existing_confirm_imports_from_qb_inode_and_existing_file(tmp_path):
    plugin, fake_qb, paths = _setup(tmp_path)
    plugin._data["pending"] = [{"key": "keep-pending"}]
    contract_before = dict(plugin._data["canonical_contracts"])
    saved = _spy_saves(plugin)
    # 非严格 confirm（字符串）仍是预览
    dry = plugin.api_init_existing(payload={"confirm": "yes"})
    assert dry["data"]["imported"] == 0 and saved == []

    result = plugin.api_init_existing(payload={"confirm": True})
    assert result["success"] is True
    data = result["data"]
    assert data["confirm"] is True and data["dry_run"] is False
    assert data["imported"] == 2 and data["importable"] == 2
    assert "records" in saved
    records = plugin._data["records"]
    assert set(records) == {"old140", "init|sub35|S00E138", "init|sub35|S00E139"}

    rec = records["init|sub35|S00E138"]
    assert rec["key"] == "init|sub35|S00E138"
    assert rec["sub_id"] == "sub35" and rec["show"] == "现在就出发"
    assert rec["year"] == "2023" and rec["tmdb_id"] == 231620
    assert rec["status"] == "organized" and rec["collection"] is False
    assert rec["s0_episode"] == 138
    assert rec["ep_title"] == "第4季 第1期加更"
    assert rec["season"] == 4 and rec["period"] == 1
    assert rec["part"] == "" and rec["extra_type"] == "加更"
    assert rec["title"] == "NH-PLUS 第4季 第1期加更 2160p"
    assert rec["site_name"] == "qB 既有种子"
    assert rec["hash"] == "a" * 40 and rec["size"] == 12345
    assert rec["seeders"] == 7
    assert rec["init_source"] == "existing_qb"
    assert rec["created"] and rec["organized_at"]
    assert rec["retry_count"] == 0 and rec["missing_rounds"] == 0
    assert rec["progress"] == 1
    assert rec["downloader"]
    assert rec["library_dir"] == str(tmp_path / "lib")
    assert rec["download_dir"] == str(tmp_path / "dl")
    f = rec["files"][0]
    assert f["mode"] == "link"
    assert f["src"] == str(paths["qb138"])
    assert f["dst"] == str(paths["e138"])
    assert f["s0_episode"] == 138 and f["ep_title"] == "第4季 第1期加更"
    assert f["contract_version"] == 1
    assert f["content_key"] == [4, 1, "", "加更"]

    rec2 = records["init|sub35|S00E139"]
    assert rec2["init_source"] == "existing_file"
    assert rec2["hash"] is None and rec2["title"] == "已有本地资源（非本插件下载）"
    assert rec2["site_name"] == "" and rec2["seeders"] == 0
    assert rec2["files"][0]["mode"] == "existing"
    assert rec2["files"][0]["dst"] == str(paths["e139"])
    assert "src" not in rec2["files"][0]

    # 已有同 s0_episode 记录不覆盖；不导入 S4 正片
    assert records["old140"]["title"] == "既有记录不应覆盖"
    assert "init|sub35|S00E140" not in records
    assert not any(k.endswith("|S00E4") for k in records)
    # 不写 pending、不改契约、不下载、不改 qB、不触发刮削/Emby
    assert plugin._data["pending"] == [{"key": "keep-pending"}]
    assert plugin._data["canonical_contracts"] == contract_before
    assert fake_qb.add_calls == 0
    assert paths["s4"].exists()

    # 幂等：第二次 confirm imported=0，记录不变
    saved.clear()
    again = plugin.api_init_existing(confirm=True)
    assert again["success"] is True
    assert again["data"]["imported"] == 0
    assert again["data"]["items"] == []
    assert set(plugin._data["records"]) == {
        "old140", "init|sub35|S00E138", "init|sub35|S00E139"}
    assert "records" not in saved


def test_init_existing_without_qb_uses_existing_file(tmp_path):
    plugin, _fake_qb, paths = _setup(tmp_path, with_qb=False)
    plugin._data["records"] = {}
    result = plugin.api_init_existing(confirm=True)
    assert result["success"] is True
    data = result["data"]
    assert data["imported"] == 3
    rec = plugin._data["records"]["init|sub35|S00E138"]
    assert rec["init_source"] == "existing_file"
    assert rec["title"] == "已有本地资源（非本插件下载）"
    assert rec["hash"] is None
    assert rec["files"][0]["mode"] == "existing"
    assert rec["files"][0]["dst"] == str(paths["e138"])


def test_init_existing_existing_record_same_episode_not_overwritten(tmp_path):
    plugin, _fake_qb, paths = _setup(tmp_path, with_qb=False)
    plugin._data["records"] = {
        "custom": {"key": "custom", "sub_id": "sub35",
                   "status": "organized", "s0_episode": 138,
                   "title": "人工记录", "files": [{"dst": "x"}]},
    }
    result = plugin.api_init_existing(confirm=True)
    assert result["success"] is True
    assert result["data"]["imported"] == 2  # 导入 139、140，跳过已有 138
    records = plugin._data["records"]
    assert "init|sub35|S00E138" not in records
    assert records["custom"]["title"] == "人工记录"
    assert "init|sub35|S00E139" in records and "init|sub35|S00E140" in records


def test_init_existing_route_registered(tmp_path):
    module = _load_plugin()
    plugin = module.VarietyResourceManager()
    routes = {a["path"]: a for a in plugin.get_api()}
    assert "/init_existing" in routes
    route = routes["/init_existing"]
    assert route["methods"] == ["POST"] and route["auth"] == "bear"
    assert "confirm=true" in route["summary"]
