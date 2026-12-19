"""v1.13.x：数据页只读契约状态可视化（契约摘要/版本确认/漂移/条目详情）。

只读页面必须：不发网络请求、不写契约、不触发 reconcile/apply，
没有缓存快照时显示「暂无快照」，条目文件/NFO 不可达时显示「未知」。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

import canonical as cn  # noqa: E402
from test_page import _load_plugin, _walk  # noqa: E402


def _make_entries(n_s4: int = 20, n_s0: int = 31):
    entries = []
    for i in range(1, n_s4 + 1):
        title = f"第{i}期"
        entries.append({
            "content_key": [4, i, "", "正片"],
            "season": 4, "episode": i, "title": title,
            "tmdb_episode_id": 1000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 4, i, title),
            "title_locked": True,
        })
    for i in range(1, n_s0 + 1):
        title = f"第4季 第{i}期加更"
        entries.append({
            "content_key": [4, i, "", "加更"],
            "season": 0, "episode": 100 + i, "title": title,
            "tmdb_episode_id": 2000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 0, 100 + i,
                                        title),
            "title_locked": True,
        })
    return entries


def _make_contract(n_s4: int = 20, n_s0: int = 31):
    return cn.new_contract(
        "sub35", _make_entries(n_s4, n_s0), sub_id=35, tmdb_id=231620,
        season=4, show="现在就出发", year="2023", version=1,
        now=1766000000)


def _episodes(n: int, *, base_id: int, season: int, name_fn):
    return [{
        "tmdb_episode_id": base_id + i,
        "season_number": season,
        "episode_number": i,
        "name": name_fn(i),
        "overview": "",
        "still_path": "",
    } for i in range(1, n + 1)]


def _setup(tmp_path, *, with_contract=True, with_snapshots=True):
    mod = _load_plugin()
    from varietyresourcemanager.core import normalize_resource
    plugin = mod.VarietyResourceManager()
    plugin._library_dir = str(tmp_path / "lib")
    res = normalize_resource({
        "key": "sub35", "title": "现在就出发", "year": "2023", "season": 4,
        "source": "sub", "sub_id": 35, "tmdb_id": 231620, "enabled": True,
        "include": ["加更"], "exclude": ["纯享"]})
    plugin._resources = [res]
    plugin._subs_by_id = lambda: ({
        35: {"title": "现在就出发", "year": "2023", "season": 4,
             "tmdb_id": 231620, "sites": None, "downloader": ""}}, True)

    # 任何网络路径都直接失败，证明页面渲染只读本地 store
    def _no_network(*_args, **_kwargs):
        raise AssertionError("get_page 不应触发 TMDB 网络请求")

    plugin._tmdb_season_episodes = _no_network
    plugin._fetch_season_episodes = _no_network
    plugin._tmdb_specials = _no_network

    data = {
        "ui_state": {"tab": "stats"},
        "records": {},
        "pending": [],
        "s0_totals": {},
        "s0_cache": {"231620": {"ts": int(time.time()), "episodes": [
            {"episode_number": 189, "name": "第4季 第7期加更",
             "air_date": ""},
            {"episode_number": 190, "name": "第4季 第8期加更",
             "air_date": ""},
        ]}},
    }
    if with_contract:
        contract = _make_contract()
        data["canonical_contracts"] = {"sub35": contract}
        data["staging"] = [
            {"id": "a", "res_key": "sub35", "path": "/u/a.mkv",
             "status": cn.STAGING_STATUS_PENDING},
            {"id": "b", "res_key": "sub35", "path": "/u/b.mkv",
             "status": cn.STAGING_STATUS_PENDING},
            {"id": "c", "res_key": "sub35", "path": "/u/c.mkv",
             "status": "resolved"},
            {"id": "d", "res_key": "sub999", "path": "/u/d.mkv",
             "status": cn.STAGING_STATUS_PENDING},
        ]
        # 首集落一个视频 + lockdata=true 的 NFO，验证只读存在性检查
        first_rel = cn.rel_path_for(
            "现在就出发", "2023", 4, 1, "第1期")
        video = tmp_path / "lib" / first_rel
        video.parent.mkdir(parents=True, exist_ok=True)
        video.write_bytes(b"video")
        video.with_suffix(".nfo").write_text(
            "<episodedetails><lockdata>true</lockdata></episodedetails>",
            encoding="utf-8")
    if with_snapshots and with_contract:
        # S4 快照 51 集（契约 20 集 → 集数突变熔断），第 1 集改名 → 低风险 1 条
        snap_s4 = cn.build_tmdb_snapshot(
            231620, 4,
            _episodes(51, base_id=1000, season=4,
                      name_fn=lambda i: "第1期改名" if i == 1
                      else f"第{i}期"),
            now=1766000100)
        snap_s0 = cn.build_tmdb_snapshot(
            231620, 0,
            [{"tmdb_episode_id": 2000 + i, "season_number": 0,
              "episode_number": 100 + i,
              "name": f"第4季 第{i}期加更",
              "overview": "", "still_path": ""}
             for i in range(1, 32)],
            now=1766000100)
        data["tmdb_snapshots"] = {
            cn.snapshot_key(231620, 4): snap_s4,
            cn.snapshot_key(231620, 0): snap_s0,
        }
    elif with_snapshots is False:
        data["tmdb_snapshots"] = {}
    plugin._data = data
    return plugin


def _page_text(plugin):
    return json.dumps(plugin.get_page(), ensure_ascii=False)


def test_contract_section_summary_drift_and_entries(tmp_path):
    plugin = _setup(tmp_path)
    saved = []
    original_save = plugin.save_data

    def spy_save(key, value):
        saved.append(key)
        original_save(key, value)

    plugin.save_data = spy_save
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)

    # 区块标题与 51 = S4 20 + S0 31 拆分
    for needle in ("契约状态（本地编排）", "条目总数 51（S4 20 / S0 31）",
                   "资源 key：sub35", "TMDB ID：231620",
                   "版本 v1", "已确认 v1", "最近确认/更新：",
                   "缓存漂移：熔断中", "20 → 51", "低风险差异 1 条",
                   "staging 待处理：2 条"):
        assert needle in text, needle
    # 确认状态：已确认契约显示「已确认」
    assert "已确认" in text and "待确认" not in text

    # 条目详情字段与只读文件/NFO 状态
    for needle in ("S04E01", "第1期",
                   "tmdb_episode_id：1001",
                   "content_key：季 4 / 期 1 / 上下 - / 类型 正片",
                   "rel_path：", "文件：存在",
                   "NFO：存在（lockdata=true）",
                   "文件：缺失", "S00E101", "第4季 第1期加更"):
        assert needle in text, needle

    # 只读：没有 reconcile/apply/确认写入按钮，也没有写契约/快照/暂存
    apis = [n["events"]["click"]["api"]
            for n in _walk(page)
            if n.get("component") == "VBtn"
            and n.get("events", {}).get("click")]
    assert not any("reconcile" in api or "contract" in api
                   or "contract_confirm" in api for api in apis), apis
    assert not [k for k in saved
                if k in ("canonical_contracts", "tmdb_snapshots", "staging")]
    # 快照未被页面改写
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1

    # api_contracts 摘要也补了按季计数（兼容既有字段）
    listed = plugin.api_contracts()
    item = listed["data"]["items"][0]
    assert item["entries"] == 51
    assert item["entries_by_season"] == {"4": 20, "0": 31}
    assert item["confirmed"] is True and item["updated_at"]


def test_contract_section_empty_state(tmp_path):
    plugin = _setup(tmp_path, with_contract=False, with_snapshots=False)
    text = _page_text(plugin)
    assert "契约状态（本地编排）" in text
    assert "暂无本地契约" in text
    # 空态下不出现契约面板
    panels = [n for n in _walk(plugin.get_page())
              if n.get("component") == "VExpansionPanel"
              and str(n.get("props", {}).get("value", "")).startswith(
                  "contract:")]
    assert panels == []


def test_contract_section_no_snapshot_and_unreachable_path(tmp_path):
    plugin = _setup(tmp_path, with_snapshots=False)
    # 入库根目录不存在 → 条目文件/NFO 必须是「未知」，不报错
    plugin._library_dir = str(tmp_path / "missing-root")
    text = _page_text(plugin)
    assert "缓存漂移：暂无快照" in text
    assert "文件：未知" in text and "NFO：未知" in text
    # 不显示熔断/正常（无快照不做判定）
    assert "熔断中" not in text


def test_contract_section_uses_unconfirmed_label(tmp_path):
    plugin = _setup(tmp_path)
    contract = plugin._data["canonical_contracts"]["sub35"]
    contract["contract_version"] = 2
    contract["confirmed_version"] = 1
    contract["confirmed_at"] = None
    text = _page_text(plugin)
    assert "版本 v2" in text and "待确认" in text
    assert "已确认版本 v1" in text
