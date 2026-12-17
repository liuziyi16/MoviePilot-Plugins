import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] /
"plugins.v3" / "varietyresourcemanager"))
from core import (TmdbEpisode, build_target_path, hardlink,
match_include_exclude, match_tmdb_special, parse_extra)

S0 = [TmdbEpisode(189, "第4季 第7期加更"), TmdbEpisode(190, "第4季 第7期还有加更"),
TmdbEpisode(191, "第4季 第7期花絮"), TmdbEpisode(150, "第3季 第7期加更")]


def test_parse_description_first():
    info = parse_extra("Natural High S04E09 Plus 2160p",
    "现在就出发 第四季 第07期 含还有加更 加更 花絮特辑")
    assert info.season == 4 and info.period == 7
    assert "还有加更" in info.types_found and "花絮特辑" in info.types_found


def test_match_special_exact():
    info = parse_extra("", "现在就出发 第四季 第7期 加更")
    ep = match_tmdb_special(S0, info)
    assert ep and ep.episode_number == 189


def test_match_haiyou_not_plain():
    info = parse_extra("", "第四季 第7期 还有加更")
    ep = match_tmdb_special(S0, info)
    assert ep and ep.episode_number == 190


def test_match_wrong_season_none():
    info = parse_extra("", "第五季 第7期 加更")
    assert match_tmdb_special(S0, info) is None


def test_include_exclude():
    assert match_include_exclude("x 加更", ["加更"], ["纯享"])
    assert not match_include_exclude("x 加更 纯享", ["加更"], ["纯享"])
    assert not match_include_exclude("x 正片", ["加更"], [])


def test_target_path():
    p = build_target_path("/video/mpv2links/tv/综艺", "现在就出发", "2023",
    0, 189, "第4季 第7期加更", ".mkv")
    assert str(p) == ("/video/mpv2links/tv/综艺/现在就出发 (2023)/Season 0/"
    "现在就出发 - S00E189 - 第4季 第7期加更.mkv")


def test_hardlink(tmp_path):
    src = tmp_path / "a.mkv"; src.write_bytes(b"x")
    dst = tmp_path / "lib" / "b.mkv"
    assert hardlink(src, dst) == "link"
    assert hardlink(src, dst) == "exists"
    assert dst.read_bytes() == b"x"


from core import (apply_form_values, migrate_legacy, normalize_resource,
resource_key)


def test_migrate_legacy_rules():
    subs = {35: {"title": "现在就出发", "year": "2023", "season": 4,
    "tmdb_id": 231620}}
    res = migrate_legacy([35], '{"35": {"include": ["花絮", "纯享"], "exclude": []}}', subs)
    assert res[0]["key"] == "sub35" and res[0]["season"] == 4
    assert res[0]["include"] == ["花絮", "纯享"] and res[0]["exclude"] == []


def test_migrate_legacy_empty_means_all():
    subs = {1: {"title": "A"}, 2: {"title": "B"}}
    assert len(migrate_legacy([], None, subs)) == 2


def test_normalize_defaults():
    r = normalize_resource({"title": "某综艺", "tmdb_id": "123", "season": "2"})
    assert r["key"] == "tmdb123" and r["season"] == 2
    assert "加更" in r["include"] and r["enabled"] is True
    assert resource_key(title="某 综艺") == "custom_某_综艺"


def test_apply_form_values():
    res = [normalize_resource({"sub_id": 35, "title": "现在就出发"}),
    normalize_resource({"tmdb_id": 9, "title": "B"})]
    config = {"res_sub35_include": ["花絮", "纯享", "花絮"],
    "res_sub35_season": "5", "res_sub35_enabled": False,
    "res_tmdb9_delete": True}
    out = apply_form_values(res, config)
    assert len(out) == 1 and out[0]["include"] == ["花絮", "纯享"]
    assert out[0]["season"] == 5 and out[0]["enabled"] is False


from core import sync_managed_form

SUBS = {35: {"title": "现在就出发", "year": "2023", "season": 4,
             "tmdb_id": 231620},
        36: {"title": "哈哈哈哈哈", "year": "2026", "season": 1,
             "tmdb_id": 999}}


def test_sync_managed_form_toggle_on_new_sub():
    # 勾选此前未纳入的订阅：用其面板字段直接建资源（联动修复核心）
    config = {"res_sub35_managed": True, "res_sub36_managed": True,
              "res_sub36_include": ["花絮", "纯享"],
              "res_sub36_season": "2", "res_sub36_enabled": True}
    out = sync_managed_form([], SUBS, config)
    assert [r["key"] for r in out] == ["sub35", "sub36"]
    assert out[1]["include"] == ["花絮", "纯享"]
    assert out[1]["season"] == 2


def test_sync_managed_form_toggle_off_removes():
    existing = [normalize_resource({"sub_id": 35, "title": "现在就出发"}),
                normalize_resource({"tmdb_id": 9, "title": "手动"})]
    config = {"res_sub35_managed": False}
    out = sync_managed_form(existing, SUBS, config)
    assert [r["key"] for r in out] == ["tmdb9"]


def test_sync_managed_form_legacy_none():
    assert sync_managed_form([], SUBS, {"managed_subs": [35]}) is None


def test_apply_manage_form_remove_switch():
    from core import apply_manage_form
    existing = [normalize_resource({"sub_id": 35, "title": "现在就出发"}),
                normalize_resource({"tmdb_id": 9, "title": "手动"})]
    out = apply_manage_form(existing, {"res_sub35_remove": True,
                                       "add_sub_id": None,
                                       "add_tmdb_query": ""})
    assert [r["key"] for r in out] == ["tmdb9"]
