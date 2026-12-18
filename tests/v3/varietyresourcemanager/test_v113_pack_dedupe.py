"""v1.12.3 回归：整期多视频包解析（逐组件映射）与跨季库存去重。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (TmdbEpisode, component_label, match_tmdb_special,
                  parse_description_components, parse_extra,
                  resolve_pack_components, select_pack_files)
from reconcile import cross_season_inventory
from test_audit_fixes import _ctx, _make_plugin  # noqa: E402

HASH = "c" * 40

# 彩虹岛：第9期 上/下/加更/还有加更 四个视频（sparse S0 编号）
S0_RAINBOW = [
    TmdbEpisode(201, "第4季 第9期上"),
    TmdbEpisode(202, "第4季 第9期下"),
    TmdbEpisode(203, "第4季 第9期加更"),
    TmdbEpisode(204, "第4季 第9期还有加更"),
    TmdbEpisode(205, "第4季 第9期特别加更"),
]

RAINBOW_TITLE = (
    "Natural High S04E09 2026 2160p TX WEB-DL H.265 AAC2.0-COLAWEB")
RAINBOW_DESC = (
    "现在就出发 第四季/Natural High | 第9期 上/下/加更/还有加更"
    "（4个视频）| 2160p TX WEB-DL")
RAINBOW_FILES = [
    (0, "Natural.High.S04E09a.2026.2160p.TX.WEB-DL.H265.AAC2.0-COLAWEB.mkv"),
    (1, "Natural.High.S04E09b.2026.2160p.TX.WEB-DL.H265.AAC2.0-COLAWEB.mkv"),
    (2, "Natural.High.S04E09c.2026.2160p.TX.WEB-DL.H265.AAC2.0-COLAWEB.mkv"),
    (3, "Natural.High.S04E09d.2026.2160p.TX.WEB-DL.H265.AAC2.0-COLAWEB.mkv"),
]


def _write_inventory(tmp_path, names):
    """把已有文件写进媒体库 Season 0 并返回运行后插件。"""
    season0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    season0.mkdir(parents=True, exist_ok=True)
    for name in names:
        (season0 / name).write_bytes(b"x")
    return cross_season_inventory([str(season0 / n) for n in names])


def _rainbow_lib_names():
    return [f"现在就出发 - S00E{num} - {title}.mkv" for num, title in (
        (201, "第4季 第9期上"), (202, "第4季 第9期下"),
        (203, "第4季 第9期加更"), (204, "第4季 第9期还有加更"))]


class _FakePackClient:
    def __init__(self, files):
        self.files = files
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


def test_rainbow_pack_parse_not_mixed_single_candidate():
    info = parse_extra(RAINBOW_TITLE, RAINBOW_DESC)
    assert info.collection is True
    assert info.season == 4 and info.period == 9
    # 不能把整包误判成 part=上 / extra_type=加更 的单个混合候选
    assert info.part is None and info.extra_type is None
    parsed = parse_description_components(RAINBOW_DESC)
    assert parsed["period"] == 9 and parsed["season"] == 4
    assert parsed["count"] == 4
    assert [(c["part"], c["extra_type"]) for c in parsed["components"]] == [
        ("上", None), ("下", None), (None, "加更"), (None, "还有加更")]
    assert component_label(9, "上", None) == "第9期上正片"


def test_rainbow_pack_all_components_in_inventory_skips_download(tmp_path):
    inv = _write_inventory(tmp_path, _rainbow_lib_names())
    wanted, items = select_pack_files(
        RAINBOW_FILES, ["加更", "还有加更"], [], S0_RAINBOW, 4,
        inventory=inv, title=RAINBOW_TITLE, description=RAINBOW_DESC)
    assert wanted == [] and items == []
    wanted, _ = select_pack_files(
        RAINBOW_FILES, [], [], S0_RAINBOW, 4, inventory=inv,
        title=RAINBOW_TITLE, description=RAINBOW_DESC)
    assert wanted == []  # 四种组件全在库里，整包不下载

    ctx = _ctx(RAINBOW_TITLE, RAINBOW_DESC,
               "https://pt.example.com/dl?id=9")
    module, plugin = _make_plugin(tmp_path, search_contexts=[ctx],
                                  specials=S0_RAINBOW)
    downloads = []
    plugin._download = lambda res, c: downloads.append(c) or HASH
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert downloads == []
    assert stats["downloaded_new"] == 0 and stats["exists"] >= 1


def test_rainbow_pack_only_selects_missing_component(tmp_path):
    # 库存缺「还有加更」，其余三种组件已有
    inv = _write_inventory(tmp_path, _rainbow_lib_names()[:3])
    wanted, items = select_pack_files(
        RAINBOW_FILES, ["加更", "还有加更"], [], S0_RAINBOW, 4,
        inventory=inv, title=RAINBOW_TITLE, description=RAINBOW_DESC)
    assert wanted == [3]
    assert items[0]["extra_type"] == "还有加更"
    assert items[0]["s0_episode"] == 204

    # 缺「特别加更」的合成夹具：五组件只选缺失的特别加更
    inv2 = _write_inventory(tmp_path, _rainbow_lib_names())
    desc5 = ("现在就出发 第四季/Natural High | 第9期 上/下/加更/"
             "还有加更/特别加更（5个视频）| 2160p")
    files5 = RAINBOW_FILES + [
        (4, "Natural.High.S04E09e.2026.2160p.TX.WEB-DL.H265.AAC2.0-COLAWEB.mkv")]
    wanted5, items5 = select_pack_files(
        files5, ["加更", "还有加更", "特别加更"], [], S0_RAINBOW, 4,
        inventory=inv2, title=RAINBOW_TITLE, description=desc5)
    assert wanted5 == [4]
    assert items5[0]["extra_type"] == "特别加更"


def test_rainbow_download_prioritizes_only_missing_file(tmp_path):
    ctx = _ctx(RAINBOW_TITLE, RAINBOW_DESC,
               "https://pt.example.com/dl?id=9")
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_RAINBOW)
    plugin._resources[0]["include"] = ["加更", "还有加更"]
    season0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    season0.mkdir(parents=True, exist_ok=True)
    for name in _rainbow_lib_names()[:3]:
        (season0 / name).write_bytes(b"x")
    fake = _FakePackClient([{"id": fid, "name": name, "priority": 1}
                            for fid, name in RAINBOW_FILES])
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], ctx) == HASH
    assert fake.added["paused"] is True
    # 已存在的 a/b/c 设 0，仅缺失的 d（还有加更）设 1
    assert fake.prio == [((0, 1, 2), 0), ((3,), 1)]
    assert fake.resumed == 1 and fake.deleted == 0


MANT_CODE = "m" * 40
S0_MANTOU = [
    TmdbEpisode(205, "第4季 第9期加更"),
    TmdbEpisode(207, "第4季 第9期还有加更"),
    TmdbEpisode(208, "第4季 第9期花絮特辑"),
]
MANTOU_TITLE = (
    "Natural High 2026 S04E09 2160p 60fps WEB-DL HEVC 10bit FLAC 3Audios-QHstudIo")
MANTOU_DESC = "第09期【含还有加更+加更+花絮特辑】"
MANTOU_FILES = [
    (0, "[现在就出发 第四季 加更篇].Natural.High.2026.S04E09."
        "Extra.Version.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (1, "[现在就出发 第四季 花絮特辑].Natural.High.2026.S04E09."
        "Behind.The.Scenes.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (2, "[现在就出发 第四季 还有加更].Natural.High.2026.S04E09."
        "Extra2.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (3, "[现在就出发 第四季].Natural.High.2026.S04E09.Part1."
        "2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (4, "[现在就出发 第四季].Natural.High.2026.S04E09.Part2."
        "2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
    (5, "[现在就出发 第四季 预告].Natural.High.2026.S04E09."
        "Preview.2160p.WEB-DL.H265.AAC-UBWEB.mp4"),
]


def test_mantou_pack_skips_existing_extras_via_inventory(tmp_path):
    inv = _write_inventory(tmp_path, [
        "现在就出发 - S00E205 - 第4季 第9期加更.mkv",
        "现在就出发 - S00E207 - 第4季 第9期还有加更.mkv",
    ])
    wanted, items = select_pack_files(
        MANTOU_FILES, ["加更", "还有加更"], [], S0_MANTOU, 4,
        inventory=inv, title=MANTOU_TITLE, description=MANTOU_DESC)
    assert wanted == [] and items == []

    # 两者都缺失时仍能正确选中加更/还有加更
    wanted2, items2 = select_pack_files(
        MANTOU_FILES, ["加更", "还有加更"], [], S0_MANTOU, 4,
        inventory=None, title=MANTOU_TITLE, description=MANTOU_DESC)
    assert wanted2 == [0, 2]
    assert [it["extra_type"] for it in items2] == ["加更", "还有加更"]

    # 仅缺还有加更时只选 id=2
    inv3 = _write_inventory(tmp_path, [
        "现在就出发 - S00E205 - 第4季 第9期加更.mkv"])
    wanted3, _ = select_pack_files(
        MANTOU_FILES, ["加更", "还有加更"], [], S0_MANTOU, 4,
        inventory=inv3, title=MANTOU_TITLE, description=MANTOU_DESC)
    assert wanted3 == [2]


def test_mantou_download_skips_when_all_targets_exist(tmp_path):
    ctx = _ctx(MANTOU_TITLE, MANTOU_DESC,
               "magnet:?xt=urn:btih:" + "a" * 40)
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_MANTOU)
    plugin._resources[0]["include"] = ["加更", "还有加更"]
    season0 = tmp_path / "lib" / "现在就出发 (2023)" / "Season 0"
    season0.mkdir(parents=True, exist_ok=True)
    for name in ("现在就出发 - S00E205 - 第4季 第9期加更.mkv",
                 "现在就出发 - S00E207 - 第4季 第9期还有加更.mkv"):
        (season0 / name).write_bytes(b"x")
    fake = _FakePackClient([{"id": fid, "name": name, "priority": 1}
                            for fid, name in MANTOU_FILES])
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], ctx) == ""
    assert fake.deleted == 1 and fake.resumed == 0 and fake.prio == []


def test_single_derived_file_matching_regression():
    info = parse_extra("", "第四季 第10期 特别加更")
    assert info.extra_type == "特别加更" and not info.collection
    assert info.part is None and info.period == 10
    eps = [TmdbEpisode(301, "第4季 第10期特别加更"),
           TmdbEpisode(302, "第4季 第10期花絮")]
    assert match_tmdb_special(eps, info).episode_number == 301
    inv = cross_season_inventory([
        "现在就出发 - S00E301 - 第4季 第10期特别加更.mkv"])
    assert not select_pack_files(
        [], ["特别加更"], [], eps, 4, inventory=inv)[0]
    # 单文件非整包仍走精确库存判定：缺花絮特辑不被已存在的加更误伤
    single = parse_extra("", "第四季 第10期 花絮特辑")
    assert single.extra_type == "花絮特辑" and not single.collection
    assert match_tmdb_special(eps, single) is None


def test_ambiguous_pack_does_not_download_whole_pack(tmp_path):
    # 描述称 3 个视频但文件有 4 个，无法判断映射 → 不选任何文件
    desc = ("现在就出发 第四季/Natural High | 第9期 上/下/加更"
            "（3个视频）| 2160p")
    res = resolve_pack_components(
        RAINBOW_FILES, RAINBOW_TITLE, desc, 4)
    assert res["ambiguous"] is True
    wanted, items = select_pack_files(
        RAINBOW_FILES, ["加更"], [], S0_RAINBOW, 4,
        title=RAINBOW_TITLE, description=desc)
    assert wanted == [] and items == []

    ctx = _ctx(RAINBOW_TITLE, desc, "https://pt.example.com/dl?id=9")
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_RAINBOW)
    fake = _FakePackClient([{"id": fid, "name": name, "priority": 1}
                            for fid, name in RAINBOW_FILES])
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], ctx) == ""
    assert fake.deleted == 1 and fake.prio == [] and fake.resumed == 0
