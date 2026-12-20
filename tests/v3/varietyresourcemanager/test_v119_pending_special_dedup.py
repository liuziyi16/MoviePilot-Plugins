"""v1.14.0 回归：无期号特别篇匹配、活跃待确认内容去重、自动重匹配与孤儿收敛。

覆盖：
- 内容意图键兼容「加更」vs「特别加更」，保留「还有加更」等严格区分；
- TMDB S0 集名无期号（如「第4季 特别加更」）时按季号+类型唯一匹配，
  多候选/不确定返回 None 并记录可观测告警；
- 同内容已有 pending_downloaded/downloading 记录时，另一分辨率/另一 key
  的候选不再重复下载；
- pending_downloaded 无 s0_episode 每轮自动重匹配，成功后更新集号并入库，
  不重新下载；
- 已删除任务（qB hash 消失）的孤儿 pending_downloaded 按 3 轮 missing
  语义收敛为 torrent_missing，存活任务（非 complete）不受影响。
"""
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (ExtraInfo, TmdbEpisode, content_intent_key,  # noqa: E402
                  match_tmdb_special, parse_extra)
from test_audit_fixes import _ctx, _make_plugin  # noqa: E402
from test_v115_audit_orchestrator import _OrgClient, _magnet  # noqa: E402

S0_NO_PERIOD = [
    TmdbEpisode(900, "第4季 特别加更"),
    TmdbEpisode(189, "第4季 第21期加更"),
]


class _LiveQb:
    """按 hash 返回指定状态的假 qB 客户端。"""

    def __init__(self, states):
        self.states = states

    def torrent_info_result(self, h):
        return self.states.get(h, ("missing", None))

    def torrent_files(self, h):
        return []


# ---------- 内容意图键 ----------
def test_content_intent_key_aliases_special_plus():
    assert content_intent_key(4, 21, None, "特别加更") == \
        content_intent_key(4, 21, None, "加更")
    assert content_intent_key(4, 21, None, "加更") != \
        content_intent_key(4, 21, None, "还有加更")
    assert content_intent_key(4, 21, "上", "加更") != \
        content_intent_key(4, 21, "下", "加更")
    assert content_intent_key(4, 21, None, "特别加更") != \
        content_intent_key(5, 21, None, "特别加更")


# ---------- 无期号 TMDB S0 匹配 ----------
def test_no_period_special_unique_season_type_match():
    info = parse_extra(
        "现在就出发.加更.Natural.High.S04E21.Plus.2026.2160p-TX",
        "现在就出发 第四季 第21期 特别加更")
    # 标题因「加更」+Plus 只解析出加更，描述主类型为特别加更
    assert info.season == 4 and info.period == 21
    assert info.extra_type == "特别加更"
    ep = match_tmdb_special(S0_NO_PERIOD, info)
    assert ep is not None and ep.episode_number == 900
    assert ep.name == "第4季 特别加更"


def test_no_period_special_multiple_candidates_none_and_logged(caplog):
    specials = [TmdbEpisode(900, "第4季 特别加更"),
                TmdbEpisode(901, "第四季 特别加更")]
    info = ExtraInfo(season=4, period=21, extra_type="特别加更")
    with caplog.at_level(logging.WARNING, logger="core"):
        assert match_tmdb_special(specials, info) is None
    assert any("拒绝猜测" in rec.getMessage() for rec in caplog.records)


def test_no_period_special_requires_exact_season_type_and_no_part():
    info = ExtraInfo(season=4, period=21, extra_type="特别加更")
    assert match_tmdb_special(
        [TmdbEpisode(900, "第3季 特别加更")], info) is None
    assert match_tmdb_special(
        [TmdbEpisode(900, "第4季 加更")], info) is None
    assert match_tmdb_special(
        [TmdbEpisode(900, "第4季 特别加更")],
        ExtraInfo(season=4, period=21, part="上", extra_type="加更")) is None
    # 有期号集名仍按原期号匹配，不能被无期号回退混淆
    assert match_tmdb_special(
        [TmdbEpisode(189, "第4季 第21期加更")],
        ExtraInfo(season=4, period=21, extra_type="加更")).episode_number == 189


# ---------- 活跃记录内容意图去重 ----------
def _pending_record(key="观众|enc:deadbeef", hash_="f" * 40,
                    extra_type="特别加更"):
    return {
        "key": key, "sub_id": "sub35", "show": "现在就出发",
        "year": "2023", "title": "t", "site_name": "s",
        "season": 4, "period": 21, "part": None, "collection": False,
        "extra_type": extra_type, "s0_episode": None, "ep_title": None,
        "status": "pending_downloaded", "hash": hash_, "files": [],
        "downloader": "__manual__",
    }


def test_pending_downloaded_blocks_other_resolution_candidate(tmp_path):
    contexts = [
        _ctx("现在就出发.加更.S04E21.Plus.2160p.TX", "现在就出发 第四季 第21期 加更",
             _magnet("a" * 40), seeders=10),
        _ctx("现在就出发.加更.S04E21.Plus.1080p.TX", "现在就出发 第四季 第21期 加更",
             _magnet("b" * 40), seeders=20),
    ]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts,
                                  specials=S0_NO_PERIOD)
    rec = _pending_record()
    plugin._data["records"] = {rec["key"]: rec}
    plugin._data["pending"] = [rec]
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or "c" * 40
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert downloads == []
    assert plugin._data["records"][rec["key"]]["status"] == "pending_downloaded"
    assert len(plugin._data["records"]) == 1


def test_different_type_or_period_not_blocked_by_pending(tmp_path):
    contexts = [
        _ctx("Natural High S04E21 Plus 1080p", "现在就出发 第四季 第21期 花絮",
             _magnet("b" * 40)),
    ]
    module, plugin = _make_plugin(tmp_path, search_contexts=contexts,
                                  specials=S0_NO_PERIOD)
    rec = _pending_record()
    plugin._data["records"] = {rec["key"]: rec}
    plugin._data["pending"] = [rec]
    downloads = []
    plugin._download = lambda res, ctx: downloads.append(ctx) or "c" * 40
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert len(downloads) == 1


def test_handle_candidate_guard_skips_active_intent(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[],
                                  specials=S0_NO_PERIOD)
    rec = _pending_record()
    records = {rec["key"]: rec}
    pending = [rec]
    info = parse_extra("Natural High S04E21 Plus 1080p",
                       "现在就出发 第四季 第21期 加更")
    ctx = _ctx("Natural High S04E21 Plus 1080p",
               "现在就出发 第四季 第21期 加更", _magnet("d" * 40))
    downloads = []
    plugin._download = lambda res, c: downloads.append(c) or "e" * 40
    outcome = plugin._handle_candidate(
        plugin._resources[0], ctx, info,
        "站A|Natural High S04E21 Plus 1080p|1000", records, pending)
    assert outcome == "exists"
    assert downloads == []


# ---------- pending_downloaded 自动重匹配 ----------
def test_pending_downloaded_auto_rematch_and_organize_no_redownload(tmp_path):
    module, plugin = _make_plugin(
        tmp_path, search_contexts=[],
        specials=[TmdbEpisode(900, "第4季 特别加更")])
    save = tmp_path / "dl" / "现在就出发"
    save.mkdir(parents=True)
    fname = ("现在就出发.加更.Natural.High.S04E21.Plus.2026.2160p."
             "TX.WEB-DL.H265.DDP2.0-ADWeb.mkv")
    video = save / fname
    video.write_bytes(b"video")
    info = {"state": "stalledUP", "progress": 1.0, "amount_left": 0,
            "save_path": str(save), "content_path": str(video),
            "name": fname}
    plugin._qb_client = lambda res=None, downloader="": _OrgClient(
        info, [{"name": fname, "priority": 1}])
    rec = _pending_record(hash_="d" * 40)
    rec["title"] = "Natural High S04E21 Plus 2160p"
    rec["description"] = "现在就出发 第四季 第21期 特别加更"
    records = {rec["key"]: rec}
    pending = [rec]
    calls = []
    plugin._download = lambda res, ctx: calls.append(ctx) or "boom"
    count = plugin._organize_downloaded(records, pending)
    assert count == 1
    assert rec["s0_episode"] == 900
    assert rec["ep_title"] == "第4季 特别加更"
    assert rec["status"] == "organized"
    assert rec["files"] and rec["files"][0]["s0_episode"] == 900
    assert Path(rec["files"][0]["dst"]).exists()
    assert pending == []
    assert calls == []  # 自动重匹配不重新下载


# ---------- 孤儿 pending_downloaded 收敛 ----------
def test_orphan_pending_downloaded_converges_without_hurting_live(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[], specials=[])
    dead = _pending_record(key="观众|enc:dead", hash_="9" * 40)
    alive = _pending_record(key="观众|enc:alive", hash_="dd0fd1" + "0" * 34)
    records = {dead["key"]: dead, alive["key"]: alive}
    pending = [dead, alive]
    client = _LiveQb({
        dead["hash"]: ("missing", None),
        alive["hash"]: ("ok", {"state": "downloading", "progress": 0.4,
                               "amount_left": 100, "save_path": str(tmp_path),
                               "content_path": "", "name": "x"}),
    })
    plugin._qb_client = lambda res=None, downloader="": client
    plugin._organize_downloaded(records, pending)
    assert dead["status"] == "pending_downloaded"
    assert dead["missing_rounds"] == 1
    plugin._organize_downloaded(records, pending)
    assert dead["missing_rounds"] == 2
    plugin._organize_downloaded(records, pending)
    assert dead["status"] == "torrent_missing"
    assert dead["retry_count"] == 1 and dead["last_attempt"] > 0
    assert all(p.get("key") != dead["key"] for p in pending)
    # 存活任务不受影响：仍是 pending_downloaded、未被判 missing/删除
    assert alive["status"] == "pending_downloaded"
    assert alive["hash"] == "dd0fd1" + "0" * 34
    assert alive["missing_rounds"] == 0
    assert any(p.get("key") == alive["key"] for p in pending)
