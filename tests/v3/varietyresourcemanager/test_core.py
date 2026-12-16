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
