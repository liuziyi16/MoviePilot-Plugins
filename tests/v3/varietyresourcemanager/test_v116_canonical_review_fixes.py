"""v1.13.x 复核回归：NFO 保留原字段 / 稀疏 S0 不假漂移 /
contract confirm 不过度生成 / TransferIntercept 忽略扩展名 / 热重载事件去重。"""
import sys
import types
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

import canonical as cn  # noqa: E402
from core import TmdbEpisode  # noqa: E402
from test_audit_fixes import _make_plugin  # noqa: E402


def _ep(i: int, *, name=None, season: int = 4, eid=None):
    return TmdbEpisode(
        episode_number=i,
        name=name if name is not None else f"第{i}期",
        season_number=season,
        tmdb_episode_id=eid if eid is not None else 1000 + i)


def _s4_entries(n: int = 20):
    entries = []
    for i in range(1, n + 1):
        title = f"第{i}期"
        entries.append({
            "content_key": [4, i, "", "正片"],
            "season": 4, "episode": i, "title": title,
            "tmdb_episode_id": 1000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 4, i, title),
            "title_locked": True, "contract_version": 1,
        })
    return entries


def _s0_entries(n: int = 31):
    entries = []
    for i in range(1, n + 1):
        title = f"第4季 第{i}期加更"
        ep_num = 180 + i
        entries.append({
            "content_key": [4, i, "", "加更"],
            "season": 0, "episode": ep_num, "title": title,
            "tmdb_episode_id": 5000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 0, ep_num,
                                        title),
            "title_locked": True, "contract_version": 1,
        })
    return entries


def _s0_tmdb(n: int = 217):
    out = []
    for i in range(1, n + 1):
        name = (f"第4季 第{i}期加更" if i <= 31 else f"额外花絮{i}")
        out.append(TmdbEpisode(
            episode_number=180 + i, name=name, season_number=0,
            tmdb_episode_id=5000 + i))
    return out


def _combined_contract():
    return cn.new_contract(
        "sub35", _s4_entries(20) + _s0_entries(31), sub_id=35,
        tmdb_id=231620, season=4, show="现在就出发", year="2023", version=1)


def _event(data):
    return types.SimpleNamespace(event_data=data)


# ---------- A. NFO 保留原字段 / 锁定契约字段 ----------
def test_existing_nfo_preserved_and_only_contract_fields_locked(tmp_path):
    nfo = tmp_path / "ep.nfo"
    original = """<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<episodedetails>
  <title>旧标题</title>
  <plot>原有剧情简介</plot>
  <aired>2023-01-07</aired>
  <tmdbid>231620</tmdbid>
  <poster>https://image.example/poster.jpg</poster>
  <uniqueid type="imdb">tt1234567</uniqueid>
  <season>3</season>
  <episode>99</episode>
  <lockdata>false</lockdata>
</episodedetails>
"""
    nfo.write_text(original, encoding="utf-8")
    entry = {
        "content_key": [4, 7, "", "正片"],
        "season": 4, "episode": 7, "title": "契约锁定标题",
        "tmdb_episode_id": 1007, "title_locked": True,
        "rel_path": "现在就出发 (2023)/Season 4/"
                    "现在就出发 - S04E07 - 第7期.mkv",
    }
    result = cn.write_locked_nfo(nfo, entry, meta={"plot": "不允许覆盖"})
    assert result["status"] == "written", result
    text = nfo.read_text(encoding="utf-8")
    root = ET.fromstring(text)
    assert root.findtext("title") == "契约锁定标题"
    assert root.findtext("plot") == "原有剧情简介"
    assert root.findtext("aired") == "2023-01-07"
    assert root.findtext("tmdbid") == "231620"
    assert root.findtext("poster") == "https://image.example/poster.jpg"
    assert root.findtext("season") == "4"
    assert root.findtext("episode") == "7"
    assert root.findtext("lockdata") == "true"
    imdb = [u for u in root.findall("uniqueid")
            if u.get("type") == "imdb"]
    tmdb = [u for u in root.findall("uniqueid")
            if u.get("type") == "tmdb"]
    assert imdb and imdb[0].text == "tt1234567"
    assert tmdb and tmdb[0].text == "1007"
    assert tmdb[0].get("default") == "true"
    # 原文其他元素顺序未被重排
    assert text.index("<plot>") < text.index("<aired>") \
        < text.index("<tmdbid>") < text.index("<poster>")
    backups = list(tmp_path.glob("*.bak_contract_*"))
    assert len(backups) == 1 and "旧标题" in backups[0].read_text(
        encoding="utf-8")

    # 幂等：再次写入同契约不再重写/不新增备份
    again = cn.write_locked_nfo(nfo, entry, meta={"plot": "不允许覆盖"})
    assert again["status"] == "unchanged"
    assert nfo.read_text(encoding="utf-8") == text
    assert len(list(tmp_path.glob("*.bak_contract_*"))) == 1


def test_unparseable_nfo_skipped_with_backup_and_untouched(tmp_path):
    nfo = tmp_path / "broken.nfo"
    broken = "<episodedetails><title>坏文件<plot></episodedetails>"
    nfo.write_text(broken, encoding="utf-8")
    result = cn.write_locked_nfo(nfo, {
        "season": 4, "episode": 7, "title": "新标题",
        "tmdb_episode_id": 1007})
    assert result["status"] in ("skipped", "error")
    assert result["error"]
    assert nfo.read_text(encoding="utf-8") == broken
    assert result["backup"]
    backup = Path(result["backup"])
    assert backup.exists()
    assert backup.read_text(encoding="utf-8") == broken


def test_build_nfo_xml_lockdata_follows_title_locked():
    base = {"season": 0, "episode": 1, "title": "t",
            "tmdb_episode_id": 9}
    locked = cn.build_nfo_xml({**base, "title_locked": True})
    assert "<lockdata>true</lockdata>" in locked
    unlocked = cn.build_nfo_xml({**base, "title_locked": False})
    assert "<lockdata>false</lockdata>" in unlocked


# ---------- B. 稀疏 S0 不做整季数量比较 ----------
def test_sparse_s0_no_false_count_drift_but_deleted_id_detected():
    contract = _combined_contract()
    snap4 = cn.build_tmdb_snapshot(231620, 4, [_ep(i) for i in range(1, 21)])
    snap0 = cn.build_tmdb_snapshot(231620, 0, _s0_tmdb(217))
    drift = cn.detect_drift(contract, [snap4, snap0])
    assert drift["detected"] is False, drift["structural"]
    assert drift["structural"] == []

    # S0 已登记 episode_id 被删除 → 必须报 episode_deleted
    s0_without = [e for e in _s0_tmdb(217)
                  if e.tmdb_episode_id != 5005]
    snap0_del = cn.build_tmdb_snapshot(231620, 0, s0_without)
    drift_del = cn.detect_drift(contract, [snap4, snap0_del])
    assert drift_del["detected"] is True
    deleted = [x for x in drift_del["structural"]
               if x["kind"] == "episode_deleted"
               and x.get("tmdb_episode_id") == 5005]
    assert deleted and deleted[0]["season"] == 0
    assert not any(x["kind"] == "episode_count_changed"
                   and x.get("season") == 0
                   for x in drift_del["structural"])

    # 主季 S4 20→51 仍然结构性熔断
    snap4_51 = cn.build_tmdb_snapshot(
        231620, 4, [_ep(i) for i in range(1, 52)])
    drift4 = cn.detect_drift(contract, [snap4_51, snap0])
    counts = [x for x in drift4["structural"]
              if x["kind"] == "episode_count_changed"
              and x["season"] == 4]
    assert counts and counts[0]["contract_count"] == 20
    assert counts[0]["tmdb_count"] == 51


# ---------- C. contract confirm 不自动生成/吸收未管条目 ----------
def test_contract_confirm_new_contract_requires_explicit_entries(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    denied = plugin.api_contract_confirm(payload={
        "sub_id": "sub35", "confirm": True, "reason": "尝试自动生成"})
    assert denied["success"] is False
    assert "entries" in denied["message"]
    assert not plugin._data.get("canonical_contracts")

    created = plugin.api_contract_confirm(payload={
        "sub_id": "sub35", "confirm": True,
        "entries": _s4_entries(2), "reason": "显式新建"})
    assert created["success"], created
    assert created["data"]["contract_version"] == 1
    assert created["data"]["entry_count"] == 2
    stored = plugin._data["canonical_contracts"]["sub35"]
    assert len(stored["entries"]) == 2


def test_contract_confirm_existing_without_entries_keeps_old_keys(tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    contract = _combined_contract()
    plugin._data["canonical_contracts"] = {"sub35": contract}
    main_eps = [_ep(i) for i in range(1, 21)]
    s0_eps = _s0_tmdb(217)

    def fake_fetch(tmdb_id, season):
        if int(season) == 4:
            return list(main_eps)
        if int(season) == 0:
            return list(s0_eps)
        return []

    plugin._fetch_season_episodes = fake_fetch
    confirmed = plugin.api_contract_confirm(payload={
        "sub_id": "sub35", "confirm": True, "reason": "只复核已有条目"})
    assert confirmed["success"], confirmed
    stored = plugin._data["canonical_contracts"]["sub35"]
    entries = stored["entries"]
    assert stored["contract_version"] == 2
    # 20 S4 + 31 旧 S0，绝不会吸收 TMDB S0 其余 186 条
    assert len(entries) == 51
    assert sum(1 for e in entries if e["season"] == 0) == 31
    old_keys = {tuple(e["content_key"])
                for e in contract["entries"]}
    assert {tuple(e["content_key"]) for e in entries} == old_keys


# ---------- D. TransferIntercept 忽略扩展名 ----------
def test_transfer_intercept_ignores_extension_but_cancels_real_mismatch(
        tmp_path):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    contract = cn.new_contract(
        "sub35", [{
            "content_key": [4, 7, "", "正片"], "season": 4, "episode": 7,
            "title": "第7期", "tmdb_episode_id": 1007,
            "rel_path": "现在就出发 (2023)/Season 4/"
                         "现在就出发 - S04E07 - 第7期.mkv",
        }], sub_id=35, tmdb_id=231620, season=4, show="现在就出发",
        year="2023", version=1)
    plugin._data["canonical_contracts"] = {"sub35": contract}

    # 契约 .mkv，实际转码 .mp4，文件名主体一致 → 不熔断
    transcoded = {
        "mediainfo": {"title": "现在就出发"},
        "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
        "target_path": "/lib/现在就出发 (2023)/Season 4/"
                       "现在就出发 - S04E07 - 第7期.mp4",
    }
    plugin._on_transfer_intercept(_event(transcoded))
    assert not transcoded.get("cancel")
    assert not transcoded.get("source")

    # 真正的集号不符（即使扩展名也变成 .mp4）→ 仍熔断
    wrong_ep = {
        "mediainfo": {"title": "现在就出发"},
        "source_path": "/dl/现在就出发 - S04E07 - 第7期.mkv",
        "target_path": "/lib/现在就出发 (2023)/Season 4/"
                       "现在就出发 - S04E51 - 第7期.mp4",
    }
    plugin._on_transfer_intercept(_event(wrong_ep))
    assert wrong_ep["cancel"] is True
    assert wrong_ep["source"] == "VarietyResourceManager"
    assert "熔断" in wrong_ep["reason"]


# ---------- E. 热重载事件注册去重 ----------
class _FakeEventManager:
    def __init__(self):
        self.handlers = {}

    def register(self, etype):
        def decorator(fn):
            self.handlers.setdefault(etype, []).append(fn)
            return fn
        return decorator

    def remove_event_listener(self, etype, handler):
        cls = type(handler.__self__)

        def ident(fn):
            owner = type(fn.__self__)
            return (owner.__module__, owner.__qualname__, fn.__name__)

        want = (cls.__module__, cls.__qualname__, handler.__name__)
        self.handlers[etype] = [
            h for h in self.handlers.get(etype, []) if ident(h) != want]


def test_hot_reload_chain_event_handlers_not_accumulated(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    fake = _FakeEventManager()
    module.eventmanager = fake
    module._CHAIN_EVENT_OWNER = None
    plugin._events_registered = False
    plugin._register_chain_events()
    assert sum(len(v) for v in fake.handlers.values()) == 3
    assert all(len(v) == 1 for v in fake.handlers.values())

    # 同一实例重复注册保护
    plugin._register_chain_events()
    assert sum(len(v) for v in fake.handlers.values()) == 3

    # stop 后摘除；再次 init 可重新注册
    plugin.stop_service()
    assert sum(len(v) for v in fake.handlers.values()) == 0
    plugin._register_chain_events()
    assert sum(len(v) for v in fake.handlers.values()) == 3

    # 热重载新实例：替换旧 handler，不累积成 6 个
    plugin2 = module.VarietyResourceManager()
    plugin2._data = {}
    plugin2._enabled = True
    plugin2._register_chain_events()
    assert sum(len(v) for v in fake.handlers.values()) == 3
    assert all(len(v) == 1 for v in fake.handlers.values())
    # 旧实例晚到的 stop 不得误摘新实例 handler
    plugin.stop_service()
    assert sum(len(v) for v in fake.handlers.values()) == 3
