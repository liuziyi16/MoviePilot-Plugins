"""v1.13.0 原型测试：本地编排契约 / 单写者闸门 / TMDB 漂移熔断。

覆盖：契约字段与版本确认、快照幂等、drift 检测（20→51 再回退、移集/删除、
低风险变化）、受管 link_s0/apply 禁用、reconcile preview/apply 熔断与人工
确认后改名/回滚、NFO lockdata 与按 episode_id 精确补图、staging 幂等、
TransferIntercept/RenameBuild/Rename 命中与未命中放行。
"""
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
from test_audit_fixes import _make_plugin  # noqa: E402


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _ep(i: int, *, name=None, season: int = 4, eid=None, **kw):
    return TmdbEpisode(
        episode_number=i, name=name if name is not None else f"第{i}期",
        season_number=season,
        tmdb_episode_id=eid if eid is not None else 1000 + i, **kw)


def _s4_entries(n: int = 20, *, version: int = 1):
    entries = []
    for i in range(1, n + 1):
        title = f"第{i}期"
        entries.append({
            "content_key": [4, i, "", "正片"],
            "season": 4, "episode": i, "title": title,
            "tmdb_episode_id": 1000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 4, i, title),
            "title_locked": True, "contract_version": version,
        })
    return entries


def _s4_contract(n: int = 20, *, version: int = 1):
    return cn.new_contract(
        "sub35", _s4_entries(n, version=version), sub_id=35,
        tmdb_id=231620, season=4, show="现在就出发", year="2023",
        version=version)


def _attach(plugin, contract, key: str = "sub35"):
    plugin._data["canonical_contracts"] = {key: contract}


def _contract_with_derivative():
    return cn.new_contract(
        "sub35", [
            {"content_key": [4, 7, "", "正片"], "season": 4, "episode": 7,
             "title": "第7期", "tmdb_episode_id": 1007,
             "rel_path": "现在就出发 (2023)/Season 4/"
                         "现在就出发 - S04E07 - 第7期.mkv"},
            {"content_key": [4, 7, "", "加更"], "season": 0, "episode": 189,
             "title": "第4季 第7期加更", "tmdb_episode_id": 9001,
             "rel_path": "现在就出发 (2023)/Season 0/"
                         "现在就出发 - S00E189 - 第4季 第7期加更.mkv"},
        ], sub_id=35, tmdb_id=231620, season=4, show="现在就出发",
        year="2023", version=1)


# ---------- 契约字段 / 版本 ----------
def test_contract_fields_and_manual_versioning():
    contract = _s4_contract()
    assert contract["contract_version"] == 1
    assert contract["confirmed_version"] == 1
    assert cn.is_contract_confirmed(contract)
    entry = contract["entries"][0]
    for field in ("content_key", "season", "episode", "title",
                  "tmdb_episode_id", "rel_path", "title_locked",
                  "contract_version"):
        assert field in entry
    assert entry["content_key"] == [4, 1, "", "正片"]
    assert entry["title_locked"] is True
    assert entry["contract_version"] == 1

    normalized = cn.normalize_contract(contract)
    assert normalized["contract_version"] == 1
    assert len(normalized["entries"]) == 20

    # 未经 confirm=True 不得改版本
    denied, msg = cn.confirm_contract_version(
        contract, _s4_entries(21), confirm=False)
    assert denied is None and "confirm" in msg
    assert contract["contract_version"] == 1

    old_snapshot = contract["entries"]
    new_entries = _s4_entries(20)
    new_entries[0]["title"] = "第1期改名"
    new, err = cn.confirm_contract_version(
        contract, new_entries, confirm=True, reason="人工调整标题")
    assert err == "" and new["contract_version"] == 2
    assert new["confirmed_version"] == 2
    assert new["entries"][0]["title"] == "第1期改名"
    assert new["entries"][0]["contract_version"] == 2
    assert len(new["history"]) == 1
    assert new["history"][0]["contract_version"] == 1
    assert new["history"][0]["entries"] == old_snapshot
    # 原对象不被就地改写
    assert contract["contract_version"] == 1
    assert contract["entries"][0]["title"] == "第1期"


def test_contract_api_read_write_and_confirm(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _s4_contract())
    listed = plugin.api_contracts()
    assert listed["success"] and listed["data"]["count"] == 1
    assert listed["data"]["items"][0]["entries"] == 20
    read = plugin.api_contract(payload={"sub_id": "35"})
    assert read["success"] and read["data"]["contract_version"] == 1
    assert read["data"]["confirmed"] is True

    denied = plugin.api_contract_confirm(
        payload={"sub_id": "35", "confirm": False})
    assert denied["success"] is False
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1

    entries = _s4_entries(2)
    entries[0]["title"] = "第1期新契约标题"
    confirmed = plugin.api_contract_confirm(payload={
        "sub_id": "35", "confirm": True, "entries": entries,
        "reason": "人工确认 2 集版本"})
    assert confirmed["success"], confirmed
    data = confirmed["data"]
    assert data["previous_version"] == 1
    assert data["contract_version"] == 2
    assert data["confirmed_version"] == 2
    stored = plugin._data["canonical_contracts"]["sub35"]
    assert stored["contract_version"] == 2
    assert stored["entries"][0]["title"] == "第1期新契约标题"
    assert len(stored["history"]) == 1
    reread = plugin.api_contract(payload={"sub_id": "35"})
    assert reread["data"]["contract_version"] == 2
    assert reread["data"]["history_count"] == 1


# ---------- 快照签名 / 幂等 ----------
def test_snapshot_cache_idempotent(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    saved = []
    original_save = plugin.save_data

    def spy_save(key, value):
        saved.append(key)
        original_save(key, value)

    plugin.save_data = spy_save
    eps = [_ep(i) for i in range(1, 6)]
    snap1, changed1 = plugin._snapshot_season(231620, 4, eps, now=1000)
    assert changed1 is True and saved.count("tmdb_snapshots") == 1
    assert snap1["content_hash"] == cn.snapshot_signature(eps)
    # 同内容签名（不同 fetched_at）不重复写
    snap2, changed2 = plugin._snapshot_season(
        231620, 4, [_ep(i) for i in range(1, 6)], now=2000)
    assert changed2 is False and saved.count("tmdb_snapshots") == 1
    assert snap2["content_hash"] == snap1["content_hash"]
    assert snap2["fetched_at"] == 1000
    # 内容变化才更新
    eps_changed = [_ep(i) for i in range(1, 6)]
    eps_changed[0] = _ep(1, name="第1期改名")
    snap3, changed3 = plugin._snapshot_season(
        231620, 4, eps_changed, now=3000)
    assert changed3 is True and saved.count("tmdb_snapshots") == 2
    assert snap3["content_hash"] != snap1["content_hash"]
    assert snap3["fetched_at"] == 3000


# ---------- 漂移检测 ----------
def test_drift_detection_20_to_51_and_back():
    contract = _s4_contract(20)
    snap20 = cn.build_tmdb_snapshot(231620, 4, [_ep(i) for i in range(1, 21)])
    d0 = cn.detect_drift(contract, [snap20])
    assert d0["detected"] is False
    assert d0["structural"] == [] and d0["low_risk"] == []

    snap51 = cn.build_tmdb_snapshot(231620, 4, [_ep(i) for i in range(1, 52)])
    d1 = cn.detect_drift(contract, [snap51])
    assert d1["detected"] is True
    count_drift = [x for x in d1["structural"]
                   if x["kind"] == "episode_count_changed"]
    assert count_drift and count_drift[0]["contract_count"] == 20
    assert count_drift[0]["tmdb_count"] == 51

    # 回退到 20 集后熔断解除
    d2 = cn.detect_drift(contract, [snap20])
    assert d2["detected"] is False and d2["structural"] == []


def test_drift_detects_moved_deleted_and_low_risk_title():
    contract = _s4_contract(20)
    # 仅标题变化 → 低风险，不熔断、不移动
    eps_low = [_ep(i) for i in range(1, 21)]
    eps_low[0] = _ep(1, name="第1期改名")
    low = cn.detect_drift(
        contract, [cn.build_tmdb_snapshot(231620, 4, eps_low)])
    assert low["detected"] is False
    assert [x["kind"] for x in low["low_risk"]] == ["title_changed"]

    # 已登记 episode_id 被移集号 / 删除（集数保持 20）
    eps_moved = [_ep(i) for i in range(1, 21)]
    eps_moved[1] = _ep(30, eid=1002)          # id 1002 从集 2 移到集 30
    eps_moved[2] = _ep(3, eid=9993)           # id 1003 被替换/删除
    moved = cn.detect_drift(
        contract, [cn.build_tmdb_snapshot(231620, 4, eps_moved)])
    assert moved["detected"] is True
    kinds = {x["kind"] for x in moved["structural"]}
    assert "episode_moved" in kinds and "episode_deleted" in kinds
    assert any(x["kind"] == "episode_moved" and x["tmdb_episode_id"] == 1002
               for x in moved["structural"])
    assert any(x["kind"] == "episode_deleted" and x["tmdb_episode_id"] == 1003
               for x in moved["structural"])


# ---------- reconcile preview/apply 熔断 + 回退 ----------
def test_reconcile_preview_shows_drift_and_apply_blocked(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _s4_contract(20))
    state = {"eps": [_ep(i) for i in range(1, 21)]}
    plugin._fetch_season_episodes = lambda tmdb_id, season: (
        list(state["eps"]) if int(season) == 4 else [])
    season4 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 4"
    original = _touch(season4 / "现在就出发 - S04E06 - 第7期.mkv", "video")

    prev = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev["success"], prev
    assert prev["data"]["managed"] is True
    assert prev["data"]["blocked"] is False
    assert prev["data"]["drift"]["detected"] is False
    assert original.exists()

    state["eps"] = [_ep(i) for i in range(1, 52)]
    prev2 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev2["success"], prev2
    assert prev2["data"]["blocked"] is True
    assert prev2["data"]["drift"]["detected"] is True
    assert prev2["data"]["contract_version"] == 1
    assert "漂移" in prev2["data"]["block_reason"]
    # 预览只读：不移动、不改契约版本
    assert original.exists()
    assert not (season4 / "现在就出发 - S04E07 - 第7期.mkv").exists()
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1

    denied = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": True})
    assert denied["success"] is False
    assert denied["blocked"] is True
    assert "漂移" in denied["message"]
    assert denied["data"]["drift"]["detected"] is True
    assert original.exists()
    assert "reconcile_manifests" not in plugin._data

    # 20→51 再回退：熔断解除
    state["eps"] = [_ep(i) for i in range(1, 21)]
    prev3 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev3["data"]["blocked"] is False
    assert prev3["data"]["drift"]["detected"] is False


def test_confirm_new_version_then_apply_and_rollback(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _s4_contract(20))
    state = {"eps": [_ep(i) for i in range(1, 52)]}
    plugin._fetch_season_episodes = lambda tmdb_id, season: (
        list(state["eps"]) if int(season) == 4 else [])
    season4 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 4"
    original = _touch(season4 / "现在就出发 - S04E06 - 第7期.mkv", "video")
    assert plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": True})["blocked"] is True

    explicit_entries = plugin._contract_entries_from_tmdb(
        plugin._resources[0], None, refresh=True)
    assert len(explicit_entries) == 51
    confirmed = plugin.api_contract_confirm(payload={
        "sub_id": "sub35", "confirm": True,
        "entries": explicit_entries,
        "reason": "人工确认 20→51"})
    assert confirmed["success"], confirmed
    assert confirmed["data"]["contract_version"] == 2
    assert confirmed["data"]["confirmed_version"] == 2
    assert confirmed["data"]["entry_count"] == 51
    saved_contract = plugin._data["canonical_contracts"]["sub35"]
    assert saved_contract["contract_version"] == 2
    assert len(saved_contract["entries"]) == 51
    assert saved_contract["history"][0]["contract_version"] == 1

    # 新契约与当前 TMDB 对齐 → 漂移解除，允许 apply
    prev = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev["data"]["blocked"] is False
    assert prev["data"]["drift"]["detected"] is False
    applied = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": True})
    assert applied["success"], applied
    assert applied["data"]["managed"] is True
    assert applied["data"]["contract_version"] == 2
    renamed = season4 / "现在就出发 - S04E07 - 第7期.mkv"
    assert renamed.exists() and not original.exists()
    assert renamed.read_text() == "video"
    manifest_id = applied["data"]["manifest_id"]
    assert plugin._data["reconcile_manifests"][manifest_id][
        "contract_version"] == 2

    rolled = plugin.api_reconcile_rollback(
        payload={"manifest_id": manifest_id})
    assert rolled["success"], rolled
    assert original.exists() and not renamed.exists()
    assert plugin._data["reconcile_manifests"][manifest_id].get(
        "rolled_back_at")


# ---------- 单写者：link_s0/apply 对受管 blocked，未受管保持旧行为 ----------
def test_link_s0_apply_blocked_for_managed_and_legacy_unmanaged(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _s4_contract(20))
    s0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    src = _touch(s0 / "现在就出发 - S00E138 - 第4季 第1期加更.mkv", "v")
    for confirm in (False, True):
        res = plugin.api_link_s0_apply(
            payload={"sub_id": "sub35", "confirm": confirm})
        assert res["success"] is False
        assert res["blocked"] is True
        assert "契约" in res["message"] and "link_s0" in res["message"]
        assert res["data"]["blocked"] is True
    assert src.exists()
    assert not list((tmp_path / "lib").rglob("S04E*.mkv"))
    # 未受管资源保持旧行为（仍要求 confirm，不返回 blocked）
    _module2, plugin2 = _make_plugin(tmp_path, search_contexts=[])
    legacy = plugin2.api_link_s0_apply(payload={"sub_id": "35"})
    assert legacy["success"] is False
    assert "confirm=true" in legacy["message"]
    assert "blocked" not in legacy


# ---------- staging：未匹配进 staging（不猜号/不移动/幂等） ----------
class _OrgClient:
    def __init__(self, info, files):
        self.info = info
        self.files = files

    def torrent_info_result(self, _h):
        return "ok", self.info

    def torrent_files(self, _h):
        return self.files


def test_unmatched_file_goes_to_staging_idempotent(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _s4_contract(20))
    dl = tmp_path / "dl"
    dl.mkdir()
    matched = "现在就出发 - S04E07 - 第7期.mkv"
    unknown = "mystery.mkv"
    (dl / matched).write_bytes(b"video")
    (dl / unknown).write_bytes(b"unknown")
    info = {"state": "stalledUP", "progress": 1.0, "amount_left": 0,
            "save_path": str(dl), "content_path": str(dl), "name": matched}
    client = _OrgClient(info, [
        {"name": matched, "priority": 1},
        {"name": unknown, "priority": 1}])
    plugin._qb_client = lambda res=None, downloader="": client
    record = {"key": "pack", "sub_id": "sub35", "show": "现在就出发",
              "year": "2023", "title": "t", "site_name": "s",
              "hash": "e" * 40, "status": "pending_downloaded",
              "collection": True, "season": 4, "files": []}
    records, pending = {}, []
    res = plugin._resources[0]
    first = plugin._organize_one(record, records, pending,
                                 {"sub35": res})
    assert first == 1
    expected_dst = (tmp_path / "lib" / "现在就出发 (2023)" / "Season 4"
                    / matched)
    assert expected_dst.exists()
    assert record["files"][0]["dst"] == str(expected_dst)
    assert record["files"][0]["contract_version"] == 1
    assert record["unresolved_files"] == [unknown]
    assert record["status"] == "pending_downloaded"
    staging = plugin._data["staging"]
    assert len(staging) == 1
    assert staging[0]["path"] == str(dl / unknown)
    assert staging[0]["status"] == "pending"
    assert staging[0]["reason"] == "contract_unmatched"
    assert (dl / unknown).exists()  # 原文件不动
    listed = plugin.api_staging()
    assert listed["data"]["count"] == 1 and listed["data"]["pending"] == 1

    # 第二轮：不重复入库、不重复 staging
    second = plugin._organize_one(record, records, pending,
                                  {"sub35": res})
    assert second == 0
    assert len(plugin._data["staging"]) == 1


# ---------- NFO：契约标题 + lockdata=true；精确补图；幂等 ----------
def test_contract_nfo_locked_and_precise_image(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    contract = cn.new_contract(
        "sub35", [{
            "content_key": [4, 7, "", "正片"], "season": 4, "episode": 7,
            "title": "契约锁定标题", "tmdb_episode_id": 1007,
            "rel_path": "现在就出发 (2023)/Season 4/"
                         "现在就出发 - S04E07 - 第7期.mkv"}],
        sub_id=35, tmdb_id=231620, season=4, show="现在就出发",
        year="2023", version=1)
    _attach(plugin, contract)
    season4 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 4"
    video = _touch(season4 / "现在就出发 - S04E07 - 第7期.mkv", "video")
    nfo = video.with_suffix(".nfo")
    nfo.write_text("<episodedetails><title>旧占位</title></episodedetails>",
                   encoding="utf-8")
    still_match = _touch(tmp_path / "still_1007.jpg", "match-image")
    still_other = _touch(tmp_path / "still_1008.jpg", "other-image")
    plugin._data["tmdb_snapshots"] = {"231620:4": cn.build_tmdb_snapshot(
        231620, 4, [
            _ep(7, eid=1007, still_path=str(still_match)),
            _ep(8, eid=1008, still_path=str(still_other)),
        ])}
    # 提供最小宿主配置 stub（受管分支不会发起 MP 刮削请求）
    core_mod = types.ModuleType("app.core")
    cfg = types.ModuleType("app.core.config")
    cfg.settings = types.SimpleNamespace(API_TOKEN="t", PORT=3003)
    core_mod.config = cfg
    sys.modules["app.core"] = core_mod
    sys.modules["app.core.config"] = cfg
    record = {"sub_id": "sub35", "tmdb_id": "231620",
              "files": [{"dst": str(video),
                         "content_key": [4, 7, "", "正片"]}]}
    plugin._scrape_and_refresh(record)
    text = nfo.read_text(encoding="utf-8")
    assert "<title>契约锁定标题</title>" in text
    assert "<lockdata>true</lockdata>" in text
    assert '<uniqueid type="tmdb" default="true">1007</uniqueid>' in text
    jpg = video.with_suffix(".jpg")
    assert jpg.exists() and jpg.read_text() == "match-image"
    backups = list(season4.glob("*.bak_contract_*"))
    assert len(backups) == 1
    assert "旧占位" in backups[0].read_text(encoding="utf-8")

    # 幂等：同一契约版本再次调用不重写 NFO / 不新增备份
    plugin._scrape_and_refresh(record)
    assert nfo.read_text(encoding="utf-8") == text
    assert len(list(season4.glob("*.bak_contract_*"))) == 1


# ---------- 链式事件：命中受管契约 / 未命中与歧义原样放行 ----------
def _event(data):
    return types.SimpleNamespace(event_data=data)


def test_transfer_rename_build_hit_and_passthrough(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _contract_with_derivative())
    assert plugin._enabled is True
    assert getattr(plugin, "_events_registered", False) is True

    hit = {"mediainfo": {"title": "现在就出发"},
           "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
           "rename_dict": {"title": "现在就出发", "season": 1,
                           "season_fmt": "S01", "episode": 1,
                           "episode_title": "旧标题", "part": ""}}
    plugin._on_transfer_rename_build(_event(hit))
    rd = hit["rename_dict"]
    assert rd["season"] == 4 and rd["season_fmt"] == "S04"
    assert rd["episode"] == 7 and rd["episode_title"] == "第7期"
    assert rd["title"] == "现在就出发" and rd["part"] == ""  # 其他字段保留

    # 派生 S0 契约条目命中
    hit_s0 = {"mediainfo": {"title": "现在就出发"},
              "source_path": "/dl/现在就出发 第四季 第7期加更.mkv",
              "rename_dict": {"title": "现在就出发", "season": 4,
                              "episode": 7, "episode_title": "x"}}
    plugin._on_transfer_rename_build(_event(hit_s0))
    assert hit_s0["rename_dict"]["season"] == 0
    assert hit_s0["rename_dict"]["season_fmt"] == "S00"
    assert hit_s0["rename_dict"]["episode"] == 189
    assert hit_s0["rename_dict"]["episode_title"] == "第4季 第7期加更"

    # 未命中（别的剧）与歧义（契约无此期）→ 原样放行
    for source, title in (
            ("/dl/别的剧 - S01E01 - 第1期.mkv", "别的剧"),
            ("/dl/现在就出发 - S04E07 - 第99期.mkv", "现在就出发")):
        data = {"mediainfo": {"title": title}, "source_path": source,
                "rename_dict": {"title": title, "season": 1,
                                "episode": 1, "episode_title": "keep"}}
        plugin._on_transfer_rename_build(_event(data))
        assert data["rename_dict"]["season"] == 1
        assert data["rename_dict"]["episode"] == 1
        assert data["rename_dict"]["episode_title"] == "keep"


def test_transfer_rename_and_intercept_hit_and_passthrough(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    _attach(plugin, _contract_with_derivative())

    # TransferRename 命中：按契约修正渲染结果（保留父目录）
    hit = {"mediainfo": {"title": "现在就出发"},
           "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
           "render_str": "Season 4/现在就出发 - S04E99 - 第7期.mkv"}
    plugin._on_transfer_rename(_event(hit))
    assert hit["updated"] is True
    assert hit["updated_str"] == "Season 4/现在就出发 - S04E07 - 第7期.mkv"
    assert hit["source"] == "VarietyResourceManager"

    # TransferIntercept：受管目标与契约不符 → 熔断
    bad = {"mediainfo": {"title": "现在就出发"},
           "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
           "target_path": "/lib/现在就出发 (2023)/Season 4/"
                          "现在就出发 - S04E51 - 第7期.mkv"}
    plugin._on_transfer_intercept(_event(bad))
    assert bad["cancel"] is True
    assert bad["source"] == "VarietyResourceManager"
    assert "熔断" in bad["reason"]

    # 受管但目标与契约一致 → 不取消
    good = {"mediainfo": {"title": "现在就出发"},
            "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
            "target_path": "/lib/现在就出发 (2023)/Season 4/"
                           "现在就出发 - S04E07 - 第7期.mkv"}
    plugin._on_transfer_intercept(_event(good))
    assert not good.get("cancel")

    # 其他媒体（含未受管、未命中）三个 handler 全部原样放行
    other = {"mediainfo": {"title": "别的剧"},
             "source_path": "/dl/别的剧 - S01E01 - 第1期.mkv",
             "target_path": "/lib/别的剧 (2024)/Season 1/"
                            "别的剧 - S01E01 - 第1期.mkv",
             "render_str": "Season 1/别的剧 - S01E01 - 第1期.mkv",
             "rename_dict": {"title": "别的剧", "season": 1, "episode": 1,
                             "episode_title": "第1期"}}
    before = dict(other["rename_dict"])
    plugin._on_transfer_intercept(_event(other))
    plugin._on_transfer_rename_build(_event(other))
    plugin._on_transfer_rename(_event(other))
    assert not other.get("cancel")
    assert not other.get("updated")
    assert other["render_str"] == "Season 1/别的剧 - S01E01 - 第1期.mkv"
    assert other["rename_dict"] == before
