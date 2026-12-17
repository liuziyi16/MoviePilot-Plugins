import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] /
"plugins.v3" / "varietyresourcemanager"))
from core import (TmdbEpisode, append_events, group_events_by_date,
make_event, resource_stats, s0_episode_rows, s0_target_total,
status_label, why_none)

S0 = [TmdbEpisode(189, "第4季 第7期加更"),
TmdbEpisode(190, "第4季 第7期还有加更"),
TmdbEpisode(191, "第4季 第8期纯享"),
TmdbEpisode(150, "第3季 第7期加更")]
RES = {"key": "sub35", "title": "现在就出发"}
RECS = [
{"sub_id": "sub35", "status": "organized", "s0_episode": 189},
{"sub_id": "sub35", "status": "downloading", "s0_episode": 190,
"progress": 0.42},
{"sub_id": "sub35", "status": "pending_downloaded"},
{"sub_id": "sub35", "status": "download_failed"},
{"sub_id": "other", "status": "organized", "s0_episode": 1},
]


def test_s0_target_total_season_and_keywords():
    assert s0_target_total(S0, ["加更", "还有加更"], ["纯享"], 4) == 2
    assert s0_target_total(S0, ["加更"], [], None) == 3


def test_resource_stats_progress():
    st = resource_stats(RES, RECS, s0_total=2)
    assert st["organized"] == 1 and st["downloaded"] == 2
    assert st["downloading"] == 1 and st["pending"] == 1
    assert st["failed"] == 1 and st["discovered"] == 4
    assert st["organized_pct"] == 50 and st["download_pct"] == 100
    assert resource_stats(RES, RECS)["total"] == 2  # 无总数时用已发现集数


def test_status_label_progress():
    assert status_label(RECS[1]) == "下载中 42%"
    assert status_label(RECS[0]) == "已入库"


def test_events_append_cap_and_group():
    evts = [make_event("search", RES, "a", ts=1797400000),
    make_event("linked", RES, "b", ts=1797486400)]
    merged = append_events(evts[:1], evts[1:], cap=1)
    assert len(merged) == 1 and merged[0]["type"] == "linked"
    groups = group_events_by_date(evts)
    assert [g["date"] for g in groups] == sorted(
    [g["date"] for g in groups], reverse=True)
    assert groups[0]["events"][0]["type_label"] == "硬链接入库"


def test_why_none():
    assert "没有返回任何候选" in why_none({"candidates": 0})
    assert "不符合关键字" in why_none(
    {"candidates": 5, "related": 2, "matched": 0})
    assert why_none({"downloaded_new": 1}) == ""


def test_s0_episode_rows_missing_and_status():
    rows = s0_episode_rows(S0, ["加更", "还有加更", "花絮"], ["纯享"], 4,
                           RECS)
    assert [r["episode_number"] for r in rows] == [189, 190]
    assert rows[0]["status"] == "organized"
    assert rows[1]["status"] == "downloading"
    # 无记录的集 = 未获取；纯享被排除、往季被季过滤
    rows2 = s0_episode_rows(S0, ["加更", "还有加更"], ["纯享"], 4, [])
    assert all(r["status"] == "missing" for r in rows2)
    assert s0_episode_rows(S0, ["花絮"], [], 4, RECS) == []
