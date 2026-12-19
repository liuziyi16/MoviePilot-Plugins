"""v1.11.0 纯逻辑测试：TMDB 集号校对/安全改名/捆绑改名/回滚/跨季硬链接/跨季去重。

覆盖稀疏集号、中文期号、零 diff 幂等、conflict 不覆盖、捆绑改名含 nfo+jpg、
回滚清单、S0→S4 映射与跳过、跨季 inventory。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
sys.path.insert(0, str(PLUGIN_DIR))

from core import TmdbEpisode  # noqa: E402
import reconcile as rc  # noqa: E402


def _s4_map():
    return rc.build_tmdb_episode_map([
        TmdbEpisode(1, "第1期上", 4),
        TmdbEpisode(2, "第1期下", 4),
        TmdbEpisode(3, "第1期加更", 4),          # 稀疏：官方集号 3
        TmdbEpisode(4, "第十期加更", 4),          # 中文期号
        TmdbEpisode(5, "第1期还有加更", 4),
        TmdbEpisode(6, "第1期花絮特辑", 4),
        TmdbEpisode(7, "第2期上", 4),
        TmdbEpisode(8, "第2期", 4),
    ], season=4)


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------- 类型分类 ----------
def test_classify_kind():
    assert rc.classify_kind("第1期上") == "正片"
    assert rc.classify_kind("第1期加更") == "加更"
    assert rc.classify_kind("第1期还有加更") == "还有加更"
    assert rc.classify_kind("第1期特别加更") == "特别加更"
    assert rc.classify_kind("第1期花絮特辑") == "花絮特辑"
    assert rc.classify_kind("第1期花絮") == "花絮"
    assert rc.classify_kind("先导片") == "先导片"
    assert rc.classify_kind("纯享版") == "纯享"
    assert rc.classify_kind("第4季 第7期加更【含花絮】") == "加更"


# ---------- 本地文件名解析 ----------
def test_parse_local_filename_forms():
    a = rc.parse_local_filename(
        "现在就出发 - S04E06 - 第2期上：接龙挑战.mkv")
    assert (a["season"], a["episode"], a["period"], a["part"], a["kind"]) == \
        (4, 6, 2, "上", "正片")
    old = rc.parse_local_filename("现在就出发 - S04E01 - 第 1 集.mkv")
    assert (old["season"], old["episode"], old["period"]) == (4, 1, 1)
    assert old["kind"] == "正片"
    cn = rc.parse_local_filename("现在就出发 - S04E09 - 第十期加更.mkv")
    assert (cn["period"], cn["kind"]) == (10, "加更")
    cn2 = rc.parse_local_filename("现在就出发 - S04E10 - 第十期下.mkv")
    assert (cn2["period"], cn2["part"], cn2["kind"]) == (10, "下", "正片")
    s0 = rc.parse_local_filename("现在就出发 - S00E138 - 第4季 第1期加更.mkv")
    assert (s0["season"], s0["episode"], s0["period"], s0["kind"]) == \
        (0, 138, 1, "加更")


# ---------- TMDB 映射（稀疏集号 + 中文期号） ----------
def test_build_map_sparse_and_lookup():
    m = _s4_map()
    assert rc.lookup_episode(m, 1, "上", "正片", season=4)["episode_number"] == 1
    assert rc.lookup_episode(m, 1, None, "加更", season=4)["episode_number"] == 3
    assert rc.lookup_episode(m, 10, None, "加更", season=4)["episode_number"] == 4
    assert rc.lookup_episode(m, 2, "上", "正片", season=4)["episode_number"] == 7
    # 期号/上下/类型任一不同都不能命中
    assert rc.lookup_episode(m, 1, "下", "加更", season=4) is None
    assert rc.lookup_episode(m, 1, "上", "加更", season=4) is None
    # 季不符不命中
    assert rc.lookup_episode(m, 1, None, "加更", season=5) is None


# ---------- 校对计划 ----------
def test_reconcile_rename_sparse_episode(tmp_path):
    src = _touch(tmp_path / "现在就出发 - S04E06 - 第1期加更.mkv")
    plan = rc.reconcile_plan([src], _s4_map())
    assert len(plan) == 1
    e = plan[0]
    assert e["status"] == "rename"
    assert e["suggested_episode"] == 3
    assert e["suggested_base"] == "现在就出发 - S04E03 - 第1期加更"
    assert [a["dst"] for a in e["actions"]] == [
        str(tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv")]


def test_reconcile_zero_diff_is_idempotent(tmp_path):
    src = _touch(tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv")
    plan = rc.reconcile_plan([src], _s4_map())
    assert plan[0]["status"] == "ok"
    assert plan[0]["actions"] == []
    assert rc.reconcile_diff(plan) == []
    assert rc.reconcile_plan([src], _s4_map())[0]["status"] == "ok"  # 幂等


def test_reconcile_conflict_never_overwrites(tmp_path):
    src = _touch(tmp_path / "现在就出发 - S04E06 - 第1期加更.mkv", "A")
    taken = _touch(tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv", "B")
    plan = rc.reconcile_plan([src], _s4_map())
    assert plan[0]["status"] == "conflict"
    assert plan[0]["actions"] == []
    res = rc.apply_rename_plan(plan)
    assert res["done"] == [] and res["failed"] == []
    assert src.exists() and src.read_text() == "A"
    assert taken.read_text() == "B"


def test_reconcile_unknown_and_title_mismatch(tmp_path):
    bad = _touch(tmp_path / "乱七八糟的名字.mkv")
    plan = rc.reconcile_plan([bad], _s4_map())
    assert plan[0]["status"] == "unknown"
    no_tmdb = _touch(tmp_path / "现在就出发 - S04E09 - 第99期加更.mkv")
    plan2 = rc.reconcile_plan([no_tmdb], _s4_map())
    assert plan2[0]["status"] == "unknown"
    # 集号已对齐但标题写法不同 → 仍算 ok，不改名
    old = _touch(tmp_path / "现在就出发 - S04E01 - 第1期加更 纯享版.mkv")
    m = rc.build_tmdb_episode_map([TmdbEpisode(1, "第1期加更", 4)], season=4)
    plan3 = rc.reconcile_plan([old], m)
    assert plan3[0]["status"] == "ok"
    assert "标题不同" in plan3[0]["reason"]


def test_reconcile_summary(tmp_path):
    files = [
        _touch(tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv"),
        _touch(tmp_path / "现在就出发 - S04E09 - 第1期还有加更.mkv"),
        _touch(tmp_path / "nowhere.mkv"),
    ]
    summary = rc.reconcile_summary(rc.reconcile_plan(files, _s4_map()))
    assert summary == {"total": 3, "ok": 1, "rename": 1, "conflict": 0,
                       "unknown": 1}


# ---------- 捆绑改名（mkv + nfo + jpg + strm）与回滚 ----------
def test_bundle_rename_includes_nfo_jpg_strm_and_rollback(tmp_path):
    base = "现在就出发 - S04E06 - 第1期加更"
    srcs = {
        ".mkv": _touch(tmp_path / f"{base}.mkv", "video"),
        ".nfo": _touch(tmp_path / f"{base}.nfo", "<nfo/>"),
        ".jpg": _touch(tmp_path / f"{base}.jpg", "jpg"),
        ".strm": _touch(tmp_path / f"{base}.strm", "http://x"),
        # 不同 base 的旁系文件不应被带走
    }
    _touch(tmp_path / "现在就出发 - S04E06 - 第1期还有加更.mkv", "other")
    plan = rc.reconcile_plan([srcs[".mkv"]], _s4_map())
    e = plan[0]
    assert e["status"] == "rename"
    assert sorted(Path(a["src"]).suffix for a in e["actions"]) == \
        [".jpg", ".mkv", ".nfo", ".strm"]
    new_base = "现在就出发 - S04E03 - 第1期加更"
    res = rc.apply_rename_plan(plan)
    assert len(res["done"]) == 4 and res["failed"] == []
    for ext in (".mkv", ".nfo", ".jpg", ".strm"):
        assert (tmp_path / f"{new_base}{ext}").exists()
        assert not (tmp_path / f"{base}{ext}").exists()
    assert (tmp_path / "现在就出发 - S04E06 - 第1期还有加更.mkv").exists()
    # 回滚清单：新→原；可一键还原
    manifest = res["rollback"]
    assert manifest["version"] == 1 and len(manifest["actions"]) == 4
    rb = rc.rollback_manifest(manifest)
    assert len(rb["restored"]) == 4 and rb["skipped"] == []
    for ext in (".mkv", ".nfo", ".jpg", ".strm"):
        assert (tmp_path / f"{base}{ext}").exists()


def test_rollback_skips_when_source_path_occupied(tmp_path):
    a = _touch(tmp_path / "A.mkv", "new")
    manifest = {"version": 1, "actions": [{"src": str(tmp_path / "B.mkv"),
                                          "dst": str(a)}],
                "rollback": [{"src": str(a), "dst": str(tmp_path / "B.mkv")}]}
    _touch(tmp_path / "B.mkv", "occupied")
    rb = rc.rollback_manifest(manifest)
    assert rb["restored"] == [] and len(rb["skipped"]) == 1
    assert a.read_text() == "new" and (tmp_path / "B.mkv").read_text() == "occupied"


def test_swap_chain_two_phase(tmp_path):
    """互换两集的集号：目标恰好是另一源文件，两阶段改名必须成功。"""
    e1 = _touch(tmp_path / "现在就出发 - S04E01 - 第1期加更.mkv", "one")
    e3 = _touch(tmp_path / "现在就出发 - S04E03 - 第1期上.mkv", "three")
    m = rc.build_tmdb_episode_map([
        TmdbEpisode(1, "第1期上", 4),
        TmdbEpisode(3, "第1期加更", 4),
    ], season=4)
    plan = rc.reconcile_plan([e1, e3], m)
    statuses = {Path(p["src"]).name: p["status"] for p in plan}
    assert statuses["现在就出发 - S04E01 - 第1期加更.mkv"] == "rename"
    assert statuses["现在就出发 - S04E03 - 第1期上.mkv"] == "rename"
    res = rc.apply_rename_plan(plan)
    assert len(res["done"]) == 2 and res["failed"] == []
    assert (tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv").read_text() == "one"
    assert (tmp_path / "现在就出发 - S04E01 - 第1期上.mkv").read_text() == "three"


def test_apply_blocks_if_target_appears_after_plan(tmp_path):
    src = _touch(tmp_path / "现在就出发 - S04E06 - 第1期加更.mkv", "A")
    plan = rc.reconcile_plan([src], _s4_map())
    assert plan[0]["status"] == "rename"
    _touch(tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv", "late")
    res = rc.apply_rename_plan(plan)
    assert res["done"] == [] and len(res["failed"]) == 1
    assert src.read_text() == "A"
    assert (tmp_path / "现在就出发 - S04E03 - 第1期加更.mkv").read_text() == "late"


# ---------- S0 → Season N 硬链接计划 ----------
def test_plan_s0_to_sn_links_and_skip(tmp_path):
    show = tmp_path / "现在就出发 (2023)"
    s0 = show / "Season 0"
    ep138 = _touch(s0 / "现在就出发 - S00E138 - 第4季 第1期加更.mkv", "v1")
    ep139 = _touch(s0 / "现在就出发 - S00E139 - 第4季 第2期上.mkv", "v2")  # 正片
    ep140 = _touch(s0 / "现在就出发 - S00E140 - 第4季 第2期加更.mkv", "v3")
    plan = rc.plan_s0_to_sn_links([ep138, ep139, ep140], _s4_map(), 4,
                                  show="现在就出发")
    by_name = {Path(p["src"]).name: p for p in plan}
    ok = by_name["现在就出发 - S00E138 - 第4季 第1期加更.mkv"]
    assert ok["status"] == "ok" and ok["episode"] == 3
    assert Path(ok["dst"]) == (show / "Season 4" /
                               "现在就出发 - S04E03 - 第1期加更.mkv")
    # 正片（第2期上）不跨季链接，避免和主季正片重复
    main = by_name["现在就出发 - S00E139 - 第4季 第2期上.mkv"]
    assert main["status"] == "unknown" and "非衍生类型" in main["reason"]
    # 目标已存在 → skip，不覆盖
    _touch(show / "Season 4" / "现在就出发 - S04E03 - 第1期加更.mkv", "existing")
    plan2 = rc.plan_s0_to_sn_links([ep138], _s4_map(), 4, show="现在就出发")
    assert plan2[0]["status"] == "skip"
    assert (show / "Season 4" / "现在就出发 - S04E03 - 第1期加更.mkv").read_text() == "existing"
    # 第2期加更不在 S4 映射 → unknown
    plan3 = rc.plan_s0_to_sn_links([ep140], _s4_map(), 4, show="现在就出发")
    assert plan3[0]["status"] == "unknown"


def test_plan_s0_duplicate_targets_only_one_ok(tmp_path):
    show = tmp_path / "现在就出发 (2023)"
    s0 = show / "Season 0"
    a = _touch(s0 / "现在就走 - S00E138 - 第4季 第1期加更.mkv", "a")
    b = _touch(s0 / "nowhere - S00E200 - 第4季 第1期加更.mkv", "b")
    plan = rc.plan_s0_to_sn_links([a, b], _s4_map(), 4, show="现在就出发")
    assert [p["status"] for p in plan] == ["ok", "skip"]


# ---------- 跨季去重 inventory ----------
def test_cross_season_inventory_and_has(tmp_path):
    files = [
        "现在就出发 - S00E138 - 第4季 第1期加更.mkv",
        "现在就出发 - S04E03 - 第1期加更.mkv",         # 同期同类型重复
        "现在就出发 - S04E07 - 第2期上.mkv",
        "现在就出发 - S04E04 - 第十期加更.mkv",
        "junk.mkv",
    ]
    inv = rc.cross_season_inventory(files)
    assert inv["keys"] == [[4, 1, "", "加更"], [4, 2, "上", "正片"],
                           [4, 10, "", "加更"]]
    assert rc.inventory_has(inv, 1, None, "加更", season=4)
    assert not rc.inventory_has(inv, 1, None, "加更", season=3)
    assert rc.inventory_has(inv, 10, None, "加更")
    assert rc.inventory_has(inv, 2, "上", "正片")
    assert not rc.inventory_has(inv, 2, "下", "正片")
    assert not rc.inventory_has(inv, 1, None, "花絮特辑")
    assert not rc.inventory_has(inv, 99, None, "加更")
    assert rc.inventory_has(None, 1, None, "加更") is False


# ---------- 插件 API（v1.11.0） ----------
sys.path.insert(0, str(ROOT / "tests" / "v3" / "varietyresourcemanager"))
from test_audit_fixes import _ctx, _make_plugin  # noqa: E402


def _stub_season(plugin, episodes, season=4):
    calls = []

    def fake(tmdb_id, sn):
        calls.append((tmdb_id, sn))
        return [TmdbEpisode(e.episode_number, e.name, season)
                for e in episodes]
    plugin._fetch_season_episodes = fake
    return calls


def _api_plugin(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    calls = _stub_season(plugin, [
        TmdbEpisode(1, "第1期上", 4), TmdbEpisode(3, "第1期加更", 4)])
    return plugin, calls


def test_api_tmdb_map_cache_and_refresh(tmp_path):
    plugin, calls = _api_plugin(tmp_path)
    r = plugin.api_tmdb_map(sub_id="35")
    assert r["success"], r
    entries = r["data"]["entries"]
    assert {"episode_number": 3, "name": "第1期加更", "period": 1,
            "part": None, "kind": "加更", "tmdb_season": 4, "season": 4} \
        in entries
    assert len(calls) == 1
    assert plugin.api_tmdb_map(sub_id="35")["success"]
    assert len(calls) == 1  # 命中 24h 缓存
    assert plugin.api_tmdb_map(sub_id="35", refresh=1)["success"]
    assert len(calls) == 2  # refresh=1 强制回源
    assert plugin.api_tmdb_map(sub_id="999")["success"] is False
    assert plugin.api_tmdb_map(sub_id="35", season="abc")["success"] is False
    # get_api 已注册新端点且 auth=bear
    paths = {a["path"]: a for a in plugin.get_api()}
    for p in ("/tmdb_map", "/reconcile/preview", "/reconcile/apply",
              "/reconcile/rollback", "/link_s0/preview", "/link_s0/apply"):
        assert p in paths and paths[p]["auth"] == "bear", p


def test_api_reconcile_preview_apply_rollback(tmp_path):
    plugin, _ = _api_plugin(tmp_path)
    season4 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 4"
    base = season4 / "现在就出发 - S04E06 - 第1期加更"
    for ext in (".mkv", ".nfo", ".jpg"):
        _touch(Path(str(base) + ext), ext)
    _touch(season4 / "现在就出发 - S04E01 - 第1期上.mkv")
    prev = plugin.api_reconcile_preview(sub_id="35")
    assert prev["success"], prev
    assert prev["data"]["summary"] == {"total": 2, "ok": 1, "rename": 1,
                                       "conflict": 0, "unknown": 0}
    assert len(prev["data"]["entries"]) == 1
    # 未确认不执行
    denied = plugin.api_reconcile_apply(payload={"sub_id": "35"})
    assert denied["success"] is False
    assert (season4 / "现在就出发 - S04E06 - 第1期加更.mkv").exists()
    done = plugin.api_reconcile_apply(
        payload={"sub_id": "35", "confirm": True})
    assert done["success"], done
    assert len(done["data"]["done"]) == 3
    new_base = season4 / "现在就出发 - S04E03 - 第1期加更"
    for ext in (".mkv", ".nfo", ".jpg"):
        assert Path(str(new_base) + ext).exists()
    manifest_id = done["data"]["manifest_id"]
    manifests = plugin._data["reconcile_manifests"]
    assert manifest_id in manifests and len(manifests[manifest_id]["actions"]) == 3
    rb = plugin.api_reconcile_rollback(payload={"manifest_id": manifest_id})
    assert rb["success"], rb
    for ext in (".mkv", ".nfo", ".jpg"):
        assert Path(str(base) + ext).exists()
    assert plugin.api_reconcile_rollback(payload={"manifest_id": "nope"})[
        "success"] is False
    # 预览在冲突时不写文件
    _touch(Path(str(new_base) + ".mkv"), "existing")
    prev2 = plugin.api_reconcile_preview(sub_id="35")
    assert prev2["data"]["entries"][0]["status"] == "conflict"
    assert plugin.api_reconcile_apply(
        payload={"sub_id": "35", "confirm": True})["data"]["done"] == []


def test_api_link_s0_preview_apply_skip(tmp_path):
    plugin, _ = _api_plugin(tmp_path)
    s0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    src = _touch(s0 / "现在就出发 - S00E138 - 第4季 第1期加更.mkv", "v")
    prev = plugin.api_link_s0_preview(sub_id="35")
    assert prev["success"], prev
    assert prev["data"]["created"] == 1 and prev["data"]["skipped"] == 0
    assert plugin.api_link_s0_apply(payload={"sub_id": "35"})["success"] is False
    res = plugin.api_link_s0_apply(payload={"sub_id": "35", "confirm": True})
    assert res["success"], res
    assert len(res["data"]["created"]) == 1 and res["data"]["failed"] == []
    dst = Path(res["data"]["created"][0]["dst"])
    assert dst == (tmp_path / "lib" / "现在就出发 (2023)" / "Season 4" /
                   "现在就出发 - S04E03 - 第1期加更.mkv")
    assert dst.exists() and src.stat().st_ino == dst.stat().st_ino  # 硬链接
    # 第二次：目标已存在 → 全部 skip，不重复创建
    res2 = plugin.api_link_s0_apply(payload={"sub_id": "35", "confirm": True})
    assert res2["data"]["created"] == [] and len(res2["data"]["skipped"]) == 1


def test_api_link_s0_apply_scrapes_created_and_repairs_skip(tmp_path):
    plugin, _ = _api_plugin(tmp_path)
    scraped = []
    plugin._scrape_and_refresh = lambda record: scraped.append(record)
    s0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    src = _touch(s0 / "现在就出发 - S00E138 - 第4季 第1期加更.mkv", "v")
    _touch(s0 / "现在就出发 - S00E138 - 第4季 第1期加更.jpg", "jpg")
    res = plugin.api_link_s0_apply(payload={"sub_id": "35", "confirm": True})
    assert res["success"], res
    assert res["data"]["scraped"] == 1
    assert res["data"]["jpg_copied"] == 1
    dst = Path(res["data"]["created"][0]["dst"])
    assert dst.with_suffix(".jpg").read_text() == "jpg"
    assert str(scraped[-1]["tmdb_id"]) == "231620"
    assert [f["dst"] for f in scraped[-1]["files"]] == [str(dst)]
    # 跳过项若缺 TMDB nfo（如只有 Emby 占位 nfo），再次 apply 自动补刮
    nfo = dst.with_suffix(".nfo")
    nfo.write_text("<episodedetails><title>占位</title></episodedetails>")
    res2 = plugin.api_link_s0_apply(payload={"sub_id": "35", "confirm": True})
    assert res2["data"]["created"] == [] and res2["data"]["scraped"] == 1
    # 已有 TMDB nfo 的跳过项不重复刮削
    nfo.write_text('<episodedetails><uniqueid type="tmdb">7430495</uniqueid></episodedetails>')
    res3 = plugin.api_link_s0_apply(payload={"sub_id": "35", "confirm": True})
    assert res3["data"]["scraped"] == 0


def test_run_once_skips_candidate_already_present_across_seasons(tmp_path):
    contexts = [_ctx("Natural High S04E07 Plus 1080p",
                     "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}", seeders=10)]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    # 媒体库 Season 0 已有同季同期同类型的加更 → 跨季去重直接跳过
    _touch(tmp_path / "lib" / "现在就出发 (2023)" / "Season 0" /
           "现在就出发 - S00E189 - 第4季 第7期加更.mkv")
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or "b" * 40
    plugin.run_once()
    assert downloads == []
    assert not any(r.get("status") == "downloading"
                   for r in (plugin._data.get("records") or {}).values())


def test_run_once_reconcile_does_not_affect_notify_keywords(tmp_path):
    """跨季去重不误伤：同名期号但不同类型（花絮特辑 vs 花絮）仍可下载。"""
    contexts = [_ctx("Natural High S04E07 Special 1080p",
                     "现在就出发 第四季 第7期 花絮特辑",
                     f"magnet:?xt=urn:btih:{'c' * 40}", seeders=10)]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    _touch(tmp_path / "lib" / "现在就出发 (2023)" / "Season 0" /
           "现在就出发 - S00E191 - 第4季 第7期花絮.mkv")
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or "d" * 40
    plugin.run_once()
    assert len(downloads) == 1
