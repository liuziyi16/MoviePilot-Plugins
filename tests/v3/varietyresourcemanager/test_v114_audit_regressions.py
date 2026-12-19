"""v1.12.x 审计回归：VRM-01 ~ VRM-14（core.py / reconcile.py）。

覆盖：整包解析（title-only/混合标注）、中文数字与未知期号、跨季内容季去重、
SSRF 非规范数字/域名解析、硬链内容校验与并发不覆盖、改名失败/回滚、
UTF-8 字节预算文件名、S0 嵌套根目录、reconcile 有效季覆盖、悬空 symlink
占用、partial unresolved 合集统计口径、关键词表单字段防碰撞。
"""
import errno
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
sys.path.insert(0, str(PLUGIN_DIR))

import core  # noqa: E402
import reconcile as rc  # noqa: E402
from core import (TmdbEpisode, build_target_path, check_torrent_url,
                  fit_filename, hardlink, pack_components_all_present,
                  parse_description_components, parse_extra,
                  resolve_pack_components, resource_stats, safe_name,
                  select_pack_files, _inventory_has)  # noqa: E402


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _s4_map():
    eps = [TmdbEpisode(1, "第1期上", 4), TmdbEpisode(2, "第1期下", 4),
           TmdbEpisode(3, "第1期加更", 4), TmdbEpisode(5, "第9期加更", 4)]
    return rc.build_tmdb_episode_map(eps, season=4)


# ---------- VRM-01 title-only / 混合标注 ----------
def test_vrm01_title_only_collection_and_no_mixed_single_candidate():
    info = parse_extra("现在就出发 第四季 第9期 上/下/加更/还有加更（4个视频）", "")
    assert info.collection is True
    assert info.season == 4 and info.period == 9
    assert info.part is None and info.extra_type is None
    # title-only 缺期号：不能猜成单一组件，ambiguous 保守处理
    bad = parse_extra("现在就出发 第四季 上/下/加更/还有加更", "")
    assert bad.collection is True and bad.ambiguous is True
    assert bad.part is None and bad.extra_type is None
    # 正常单组件仍可精确解析
    ok = parse_extra("", "第四季 第1期上 加更")
    assert ok.part == "上" and ok.extra_type == "加更"
    assert not ok.collection


# ---------- VRM-02 内容季库存 ----------
def test_vrm02_content_season_parse_and_s0_cross_season():
    lf = rc.parse_local_filename("现在就出发 - S00E138 - 第4季 第1期加更.mkv")
    assert lf["season"] == 0 and lf["content_season"] == 4
    lf_old = rc.parse_local_filename("现在就出发 - S00E138 - 第3季 第1期加更.mkv")
    assert lf_old["content_season"] == 3
    # S0 不含「第N季」→ 内容季未知（不能把 0 当内容季）
    lf_unknown = rc.parse_local_filename("现在就出发 - S00E138 - 第1期加更.mkv")
    assert lf_unknown["season"] == 0 and lf_unknown["content_season"] is None
    # 主季文件无季标记时用 Sxx 非 0 季号
    lf_main = rc.parse_local_filename("现在就出发 - S04E03 - 第1期加更.mkv")
    assert lf_main["content_season"] == 4

    files = [
        "现在就出发 - S00E138 - 第3季 第1期加更.mkv",
        "现在就出发 - S00E139 - 第4季 第1期加更.mkv",
    ]
    inv = rc.cross_season_inventory(files)
    assert inv["keys"] == [[3, 1, "", "加更"], [4, 1, "", "加更"]]
    # 往季 S0 不能让当前季永久 skipped
    assert rc.inventory_has(inv, 1, None, "加更", season=3)
    assert rc.inventory_has(inv, 1, None, "加更", season=4)
    assert not rc.inventory_has(inv, 1, None, "加更", season=5)
    # 兼容旧调用（不传 season）仍命中
    assert rc.inventory_has(inv, 1, None, "加更")
    # core 侧同口径
    assert _inventory_has(inv, 1, None, "加更", season=3)
    assert not _inventory_has(inv, 1, None, "加更", season=5)


def test_vrm02_unknown_content_season_is_conservative_and_pack_present():
    inv = rc.cross_season_inventory(
        ["现在就出发 - S00E138 - 第1期加更.mkv"])
    # 无法判断内容季：按季查询保守不命中，避免把往季当当前季
    assert not rc.inventory_has(inv, 1, None, "加更", season=4)
    assert not rc.inventory_has(inv, 1, None, "加更", season=3)
    # 不传季的旧语义仍可匹配
    assert rc.inventory_has(inv, 1, None, "加更")

    inv4 = rc.cross_season_inventory(
        ["现在就出发 - S00E138 - 第4季 第1期加更.mkv"])
    desc = "第4季 第1期 加更"
    assert pack_components_all_present(desc, ["加更"], [], inv4, season=4)
    assert not pack_components_all_present(desc, ["加更"], [], inv4, season=3)


def test_vrm02_select_pack_files_uses_content_season():
    specials = [TmdbEpisode(3, "第4季 第9期加更", 0)]
    files = [(0, "现在就出发 - S04E09 - 第9期加更.mkv")]
    inv3 = rc.cross_season_inventory(
        ["现在就出发 - S00E200 - 第3季 第9期加更.mkv"])
    inv4 = rc.cross_season_inventory(
        ["现在就出发 - S00E201 - 第4季 第9期加更.mkv"])
    wanted3, _ = select_pack_files(files, ["加更"], [], specials, 4,
                                   inventory=inv3)
    assert wanted3 == [0]
    wanted4, _ = select_pack_files(files, ["加更"], [], specials, 4,
                                   inventory=inv4)
    assert wanted4 == []


# ---------- VRM-03 SSRF ----------
def test_vrm03_ssrf_noncanonical_numeric_and_localhost():
    for url in (
        "http://127.0.0.1/x", "http://127.1/x", "http://2130706433/x",
        "http://0x7f000001/x", "http://0177.0.0.1/x",
        "http://017700000001/x", "http://127.0.0.1./x",
        "http://localhost/x", "http://localhost./x", "http://sub.localhost/x",
        "http://0.0.0.0/x", "http://10.1/x", "http://192.168.1.1/x",
        "http://169.254.169.254/x", "http://[::1]/x",
        "http://[::ffff:127.0.0.1]/x", "http://0/x", "http://999999999/x",
    ):
        assert not check_torrent_url(url), url
        assert not check_torrent_url(url, "example.com"), url
    assert check_torrent_url("http://8.8.8.8/dl", "8.8.8.8")
    assert check_torrent_url("https://pt.example.com/dl?id=1", "example.com")


def test_vrm03_domain_resolution_rejects_private(monkeypatch):
    def fake_private(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("10.0.0.9", 0))]
    monkeypatch.setattr(core.socket, "getaddrinfo", fake_private)
    assert not check_torrent_url("https://cdn.example.com/x")

    def fake_mixed(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("93.184.216.34", 0)),
                (10, 1, 6, "", ("::ffff:192.168.1.5", 0, 0, 0))]
    monkeypatch.setattr(core.socket, "getaddrinfo", fake_mixed)
    assert not check_torrent_url("https://cdn.example.com/x")

    def fake_public(host, port, *args, **kwargs):
        return [(2, 1, 6, "", ("93.184.216.34", 0))]
    monkeypatch.setattr(core.socket, "getaddrinfo", fake_public)
    assert check_torrent_url("https://cdn.example.com/x")


# ---------- VRM-04 中文数字 / 未知期号 ----------
def test_vrm04_chinese_numbers_and_unknown_tokens():
    info = parse_extra("", "第四季 第十三期加更")
    assert info.period == 13 and info.season == 4
    info = parse_extra("", "第二十季 第二十期加更")
    assert info.period == 20 and info.season == 20
    info = parse_extra("", "第一百零二季 第一百零一期加更")
    assert info.period == 101 and info.season == 102

    unknown = parse_extra("现在就出发 S04E05 第X期加更", "")
    assert unknown.period is None and unknown.period_unknown is True
    assert unknown.ambiguous is True
    lf = rc.parse_local_filename("现在就出发 - S04E05 - 第X期加更.mkv")
    assert lf["period"] is None and lf["period_unknown"] is True
    desc = parse_description_components("第四季 第X期 上/下 加更")
    assert desc["period"] is None and desc["period_unknown"] is True
    resolved = resolve_pack_components(
        [(0, "a.mkv"), (1, "b.mkv")], title="现在就出发 S04E05 第X期加更",
        description="第四季 第X期 上/下 加更", season=4)
    assert resolved["ambiguous"] is True


# ---------- VRM-05 混合 explicit/plain 与数量冲突 ----------
def test_vrm05_mixed_explicit_plain_is_ambiguous():
    files = [(0, "[现在就出发 第四季 加更篇].S04E09.2160p.mp4"),
             (1, "mystery_file.mp4")]
    desc = "第四季 第9期【含加更+还有加更】"
    resolved = resolve_pack_components(files, title="", description=desc,
                                       season=4)
    assert resolved["ambiguous"] is True
    assert 1 in resolved["unmapped"]


def test_vrm05_duplicate_and_count_conflict_ambiguous():
    dup = [(0, "[现在就出发 第四季 加更篇].S04E09.a.mp4"),
           (1, "[现在就出发 第四季 加更篇].S04E09.b.mp4")]
    assert resolve_pack_components(
        dup, "", "第四季 第9期 加更", 4)["ambiguous"] is True
    one = [(0, "[现在就出发 第四季 加更篇].S04E09.a.mp4")]
    assert resolve_pack_components(
        one, "", "第四季 第9期 加更（2个视频）", 4)["ambiguous"] is True


# ---------- VRM-06 关键词字段防碰撞 ----------
def test_vrm06_kw_form_field_collision_free_and_snapshot_sync():
    keys = ["sub35", "tmdb231620", "custom_现在就出发",
            "custom_符号!@#", "", "a b"]
    fields = [core.kw_form_field(k, "include") for k in keys]
    assert len(set(fields)) == len(keys)
    assert core.kw_form_field("sub35", "include") == "kw_inc_sub35"
    assert core.kw_form_field("tmdb231620", "include") == "kw_inc_tmdb231620"
    for field in fields:
        assert re.fullmatch(r"kw_inc_[0-9A-Za-z_]+", field), field
    # 确定性：同 key 每次生成同名
    assert core.kw_form_field("custom_现在就出发", "include") == fields[2]

    res = [
        {"key": "custom_中文", "include": [], "exclude": []},
        {"key": "custom_符号!", "include": [], "exclude": []},
    ]
    a = core.kw_form_field(res[0]["key"], "include")
    b = core.kw_form_field(res[1]["key"], "include")
    assert a != b
    config = {a: "加更", b: "预告"}
    out, snapshot, changed = core.apply_keyword_form(res, config, None)
    assert changed is False  # 首次只记录快照
    assert snapshot[a] == "加更" and snapshot[b] == "预告"
    out, _, changed = core.apply_keyword_form(
        out, {a: "加更,花絮", b: "预告,先导"}, snapshot)
    assert changed is True
    assert out[0]["include"] == ["加更", "花絮"]
    assert out[1]["include"] == ["预告", "先导"]


# ---------- VRM-07 EXDEV 回退非覆盖/清理 ----------
def test_vrm07_hardlink_exdev_copy_no_overwrite_and_cleanup(tmp_path,
                                                             monkeypatch):
    src = _touch(tmp_path / "src.mkv", "content")
    dst = tmp_path / "lib" / "dst.mkv"
    real_link = core.os.link
    calls = {"n": 0}

    def fake_link(a, b, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(a, b, *args, **kwargs)

    monkeypatch.setattr(core.os, "link", fake_link)
    assert hardlink(src, dst) == "copy"
    assert dst.read_text() == "content"
    assert [p.name for p in dst.parent.iterdir()] == ["dst.mkv"]


def test_vrm07_hardlink_exdev_race_target_not_overwritten(tmp_path,
                                                           monkeypatch):
    src = _touch(tmp_path / "src.mkv", "new")
    dst = tmp_path / "lib" / "dst.mkv"
    real_link = core.os.link
    calls = {"n": 0}

    def fake_link(a, b, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(a, b, *args, **kwargs)

    real_copy2 = core.shutil.copy2

    def racing_copy2(a, b, *args, **kwargs):
        real_copy2(a, b, *args, **kwargs)
        if not dst.exists():
            _touch(dst, "existing")

    monkeypatch.setattr(core.os, "link", fake_link)
    monkeypatch.setattr(core.shutil, "copy2", racing_copy2)
    try:
        hardlink(src, dst)
        raise AssertionError("目标后出现应失败不覆盖")
    except FileExistsError:
        pass
    assert dst.read_text() == "existing"
    assert [p.name for p in dst.parent.iterdir()] == ["dst.mkv"]


# ---------- VRM-08 硬链同大小内容校验 ----------
def test_vrm08_hardlink_same_content_diff_inode_and_conflict(tmp_path):
    src = _touch(tmp_path / "src.mkv", "abcd")
    dst = _touch(tmp_path / "dst.mkv", "abcd")
    assert src.stat().st_ino != dst.stat().st_ino
    assert hardlink(src, dst) == "exists"
    assert dst.read_text() == "abcd"

    other = _touch(tmp_path / "other.mkv", "abce")
    try:
        hardlink(other, dst)
        raise AssertionError("同大小不同内容应抛 FileExistsError")
    except FileExistsError:
        pass
    assert dst.read_text() == "abcd"

    dangling = tmp_path / "dangling.mkv"
    dangling.symlink_to(tmp_path / "missing")
    try:
        hardlink(src, dangling)
        raise AssertionError("悬空 symlink 应视为占用")
    except FileExistsError:
        pass
    assert dangling.is_symlink()


# ---------- VRM-09 apply_rename_plan 失败保留 ----------
def test_vrm09_apply_rename_failure_keeps_failed_actions(tmp_path, monkeypatch):
    a = _touch(tmp_path / "a.mkv", "A")
    b = _touch(tmp_path / "b.mkv", "B")
    plan = [{"status": "rename", "actions": [
        {"src": str(a), "dst": str(tmp_path / "a2.mkv")},
        {"src": str(b), "dst": str(tmp_path / "b2.mkv")},
    ]}]
    real_rename = rc.os.rename
    calls = {"n": 0}

    def flaky_rename(s, d):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("boom")
        return real_rename(s, d)

    monkeypatch.setattr(rc.os, "rename", flaky_rename)
    res = rc.apply_rename_plan(plan)
    assert res["done"] == []
    assert len(res["failed"]) == 2
    assert {f["action"]["src"] for f in res["failed"]} == {str(a), str(b)}
    assert a.read_text() == "A" and b.read_text() == "B"


# ---------- VRM-10 UTF-8 字节文件名 ----------
def test_vrm10_long_chinese_title_bytes_under_name_max(tmp_path):
    title = "这是一个非常非常长的中文综艺节目标题用于测试文件名长度限制" * 12
    p = build_target_path(str(tmp_path), title, "2024", 4, 1,
                          title + "加更", ".mkv")
    for part in p.parts[1:]:
        assert len(part.encode("utf-8")) <= 255, part
    assert p.name.endswith(".mkv")
    long_name = safe_name("长中文标题" * 80 + ".mkv")
    assert len(long_name.encode("utf-8")) <= 255
    assert fit_filename(long_name, ".mkv").endswith(".mkv")


# ---------- VRM-11 S0 嵌套目录根 ----------
def test_vrm11_plan_s0_nested_uses_show_root(tmp_path):
    show = tmp_path / "现在就出发 (2023)"
    nested = show / "Season 0" / "子目录" / "深层"
    ep = _touch(nested / "现在就出发 - S00E138 - 第4季 第1期加更.mkv", "v")
    plan = rc.plan_s0_to_sn_links([ep], _s4_map(), 4, show="现在就出发")
    assert plan[0]["status"] == "ok"
    dst = Path(plan[0]["dst"])
    assert dst == show / "Season 4" / "现在就出发 - S04E03 - 第1期加更.mkv"
    assert str(dst).startswith(str(show))
    # 显式 show_root 优先
    plan2 = rc.plan_s0_to_sn_links([ep], _s4_map(), 4, show="现在就出发",
                                   show_root=str(show))
    assert Path(plan2[0]["dst"]) == dst


# ---------- VRM-12 reconcile 有效季统一 ----------
def test_vrm12_reconcile_override_season_unified(tmp_path):
    show = tmp_path / "show"
    src = _touch(show / "现在就出发 - S00E02 - 第4季 第1期加更.mkv", "v")
    tmdb_map = rc.build_tmdb_episode_map(
        [TmdbEpisode(3, "第1期加更", 4)], season=4)
    plan = rc.reconcile_plan([src], tmdb_map, season=4)
    assert plan[0]["status"] == "rename"
    assert "S04E03" in plan[0]["suggested_base"]
    assert "S04" in plan[0]["reason"]
    assert "S04E03" in plan[0]["actions"][0]["dst"]
    # 覆盖季参与冲突检测：目标已存在应 conflict
    _touch(show / "现在就出发 - S04E03 - 第1期加更.mkv", "existing")
    plan2 = rc.reconcile_plan([src], tmdb_map, season=4)
    assert plan2[0]["status"] == "conflict"


# ---------- VRM-13 悬空 symlink 占用 ----------
def test_vrm13_dangling_symlink_blocks_conflict_and_apply(tmp_path):
    show = tmp_path / "show"
    src = _touch(show / "现在就出发 - S04E06 - 第1期加更.mkv", "A")
    dst = show / "现在就出发 - S04E03 - 第1期加更.mkv"
    dst.symlink_to(show / "missing-target")
    plan = rc.reconcile_plan([src], _s4_map(), season=4)
    assert plan[0]["status"] == "conflict"

    # 即使直接喂 apply 手工 rename 计划，也不能覆盖悬空 symlink
    manual = [{"status": "rename", "actions": [
        {"src": str(src), "dst": str(dst)}]}]
    res = rc.apply_rename_plan(manual)
    assert res["done"] == [] and len(res["failed"]) == 1
    assert dst.is_symlink() and src.read_text() == "A"

    # rollback 目标为悬空 symlink 时跳过，不覆盖
    src2 = _touch(show / "src2.mkv", "B")
    rb = rc.rollback_manifest({"rollback": [
        {"src": str(src2), "dst": str(dst)}]})
    assert rb["restored"] == [] and len(rb["skipped"]) == 1
    assert dst.is_symlink() and src2.read_text() == "B"

    # plan_s0 目标悬空 symlink → skip
    s0 = show / "Season 0" / "现在就出发 - S00E138 - 第4季 第1期加更.mkv"
    _touch(s0, "s0")
    dst4 = show / "Season 4" / "现在就出发 - S04E03 - 第1期加更.mkv"
    dst4.parent.mkdir(parents=True, exist_ok=True)
    dst4.symlink_to(show / "missing-season4")
    p = rc.plan_s0_to_sn_links([s0], _s4_map(), 4, show="现在就出发")
    assert p[0]["status"] == "skip"


# ---------- VRM-14 合集父记录统计口径 ----------
def test_vrm14_partial_unresolved_collection_stats():
    res = {"key": "k", "title": "x"}
    recs = [
        {"sub_id": "k", "collection": True, "status": "pending_downloaded",
         "s0_episode": None},
        {"sub_id": "k", "status": "organized", "s0_episode": 1},
        {"sub_id": "k", "status": "organized", "s0_episode": 2},
    ]
    st = resource_stats(res, recs, s0_total=4)
    assert st["organized"] == 2
    assert st["pending"] == 0
    assert st["downloaded"] == 2  # 父 pending_downloaded 不重复计入
