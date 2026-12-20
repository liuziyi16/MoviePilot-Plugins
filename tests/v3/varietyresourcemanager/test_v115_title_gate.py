"""v1.15.0：大面积标题变更人工确认闸门。

覆盖阈值边界、mass 触发与原因、keep ack（签名/版本失效）、小面积不阻断、
adopt（仅改 title/升版/历史/NFO 备份/不重命名/清 ack/结构漂移拒绝/NFO
失败回滚）、rollback（恢复标题与 NFO）、API 严格 confirm 与 UI 二选一入口。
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

from core import TmdbEpisode  # noqa: E402
from test_audit_fixes import _make_plugin  # noqa: E402
from test_page import _load_plugin, _walk  # noqa: E402

cn = _load_plugin().canonical


def _entries(n: int = 20):
    entries = []
    for i in range(1, n + 1):
        title = f"第{i}期"
        entries.append({
            "content_key": [4, i, "", "正片"],
            "season": 4, "episode": i, "title": title,
            "tmdb_episode_id": 1000 + i,
            "rel_path": cn.rel_path_for("现在就出发", "2023", 4, i, title),
            "title_locked": True,
            "overview": f"简介{i}", "still_path": f"/still{i}.jpg",
        })
    return entries


def _contract(n: int = 20, version: int = 1, now: int = 1766000000):
    return cn.new_contract(
        "sub35", _entries(n), sub_id=35, tmdb_id=231620, season=4,
        show="现在就出发", year="2023", version=version, now=now)


def _episodes(n: int, changed: dict):
    eps = []
    for i in range(1, n + 1):
        eps.append(TmdbEpisode(
            episode_number=i,
            name=changed.get(i, f"第{i}期"),
            season_number=4, air_date="",
            tmdb_episode_id=1000 + i,
            overview=f"简介{i}", still_path=f"/still{i}.jpg"))
    return eps


def _snap(eps, n_season: int = 4):
    return cn.build_tmdb_snapshot(231620, n_season, eps, now=1766000100)


def _setup(tmp_path, *, changed_count: int = 4, n: int = 20,
           changed=None, second_root: bool = False):
    _module, plugin = _make_plugin(tmp_path, search_contexts=[])
    contract = _contract(n)
    plugin._data["canonical_contracts"] = {"sub35": contract}
    if second_root:
        plugin._second_link_dir = str(tmp_path / "second")
    titles = changed if changed is not None else {
        i: f"第{i}期新标题" for i in range(1, changed_count + 1)}
    state = {"eps": _episodes(n, titles)}

    def fake_fetch(tmdb_id, season):
        return list(state["eps"]) if int(season) == 4 else []

    plugin._fetch_season_episodes = fake_fetch
    return plugin, contract, state


def _write_media(root: Path, entry: dict, *, video: bool = True,
                 nfo: bool = True, nfo_text: str = None):
    base = root / entry["rel_path"]
    base.parent.mkdir(parents=True, exist_ok=True)
    if video:
        base.write_bytes(b"video-bytes")
    if nfo:
        p = base.with_suffix(".nfo")
        if nfo_text is None:
            nfo_text = (
                '<?xml version="1.0" encoding="utf-8"?>'
                "<episodedetails>"
                f"<title>{entry['title']}</title>"
                "<plot>保留剧情</plot>"
                "<lockdata>true</lockdata>"
                "</episodedetails>")
        p.write_text(nfo_text, encoding="utf-8")
        return base, p
    return base, None


# ---------- 阈值 / 纯逻辑 ----------
def test_title_mass_threshold_boundaries():
    assert cn.TITLE_MASS_CHANGE_MIN == 3
    assert cn.TITLE_MASS_CHANGE_RATIO == 0.20
    contract = _contract(20)
    # 20 条 required=max(3, ceil(4))=4；3 条不阻断，4 条阻断
    eps3 = _episodes(20, {i: f"新第{i}期" for i in range(1, 4)})
    d3 = cn.detect_drift(contract, [_snap(eps3)])
    assert d3["detected"] is False
    assert d3["title_gate"]["count"] == 3
    assert d3["title_gate"]["required"] == 4
    assert d3["title_gate"]["mass"] is False
    assert not any(x["kind"] == "mass_title_change"
                   for x in d3["structural"])
    assert len([x for x in d3["low_risk"]
                if x["kind"] == "title_changed"]) == 3

    eps4 = _episodes(20, {i: f"新第{i}期" for i in range(1, 5)})
    d4 = cn.detect_drift(contract, [_snap(eps4)])
    gate = d4["title_gate"]
    assert gate["count"] == 4 and gate["required"] == 4
    assert gate["mass"] is True and gate["total"] == 20
    assert gate["ratio_pct"] == 20.0
    assert d4["detected"] is True
    mass = [x for x in d4["structural"]
            if x["kind"] == "mass_title_change"]
    assert len(mass) == 1
    assert mass[0]["count"] == 4 and mass[0]["required"] == 4
    reason = cn.drift_block_reason(d4)
    assert "4/20" in reason and "≥3 条且 ≥20%" in reason
    assert "需 ≥4 条" in reason

    # 绝对下限 3：10 条契约 required=max(3,2)=3
    c10 = _contract(10)
    d10_2 = cn.detect_drift(
        c10, [_snap(_episodes(10, {1: "a", 2: "b"}))])
    assert d10_2["title_gate"]["required"] == 3
    assert d10_2["title_gate"]["mass"] is False
    assert d10_2["detected"] is False
    d10_3 = cn.detect_drift(
        c10, [_snap(_episodes(10, {1: "a", 2: "b", 3: "c"}))])
    assert d10_3["title_gate"]["mass"] is True
    assert d10_3["detected"] is True

    # 比例下限 20%：100 条契约 required=20，19 不阻断 20 阻断
    c100 = _contract(100)
    d19 = cn.detect_drift(
        c100, [_snap(_episodes(100, {i: f"n{i}" for i in range(1, 20)}))])
    assert d19["title_gate"]["required"] == 20
    assert d19["detected"] is False
    d20 = cn.detect_drift(
        c100, [_snap(_episodes(100, {i: f"n{i}" for i in range(1, 21)}))])
    assert d20["title_gate"]["required"] == 20
    assert d20["detected"] is True


def test_title_ack_requires_version_and_signature_and_small_not_blocked():
    contract = _contract(20)
    eps = _episodes(20, {i: f"新{i}" for i in range(1, 5)})
    snap = _snap(eps)
    d = cn.detect_drift(contract, [snap])
    gate = d["title_gate"]
    ack = {"contract_key": "sub35", "contract_version": 1,
           "signature": gate["signature"], "action": "keep",
           "count": 4, "decided_at": 1766000200}
    d_ack = cn.detect_drift(contract, [snap], title_ack=ack)
    assert d_ack["detected"] is False
    assert d_ack["structural"] == []
    assert d_ack["title_gate"]["mass"] is True
    assert d_ack["title_gate"]["acknowledged"] is True
    assert d_ack["title_gate"]["ack"]["decided_at"] == 1766000200
    # 低风险列表保留 title_changed 供预览
    assert len([x for x in d_ack["low_risk"]
                if x["kind"] == "title_changed"]) == 4

    # 签名变化（标题集合改变）→ ack 失效，重新阻断
    eps2 = _episodes(20, {i: f"再改{i}" for i in range(1, 5)})
    d_sig = cn.detect_drift(contract, [_snap(eps2)], title_ack=ack)
    assert d_sig["detected"] is True
    assert d_sig["title_gate"]["acknowledged"] is False
    assert d_sig["title_gate"]["ack_stale"] is True

    # 契约版本变化 → ack 失效
    d_ver = cn.detect_drift(contract, [snap],
                            title_ack={**ack, "contract_version": 2})
    assert d_ver["detected"] is True
    assert d_ver["title_gate"]["acknowledged"] is False

    # 小面积 title 变更仍不阻断（即使没有 ack）
    small = cn.detect_drift(
        contract, [_snap(_episodes(20, {1: "小改名"}))])
    assert small["detected"] is False
    assert small["title_gate"]["mass"] is False
    assert small["title_gate"]["acknowledged"] is False
    assert [x["kind"] for x in small["low_risk"]] == ["title_changed"]


# ---------- keep ack 全入口一致 ----------
def test_plugin_keep_ack_consistency_and_invalidation(tmp_path):
    plugin, contract, state = _setup(tmp_path, changed_count=4)
    prev = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev["success"] and prev["data"]["blocked"] is True
    reason = prev["data"]["block_reason"]
    assert "4/20" in reason and "≥3 条且 ≥20%" in reason
    assert prev["data"]["drift"]["title_gate"]["mass"] is True

    blocked_apply = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": True})
    assert blocked_apply["success"] is False
    assert blocked_apply["blocked"] is True
    assert "大面积标题变更" in blocked_apply["message"]

    # 严格 confirm / 非法 action / 非 mass 都明确拒绝
    assert plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep",
                 "confirm": "false"})["success"] is False
    assert plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep"})["success"] is False
    bad_action = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "other", "confirm": True})
    assert bad_action["success"] is False
    assert "action" in bad_action["message"]
    assert plugin._data.get("contract_title_acks") in (None, {})

    keep = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep", "confirm": True})
    assert keep["success"], keep
    assert keep["data"]["acknowledged"] is True
    ack = plugin._data["contract_title_acks"]["sub35"]
    assert ack["contract_version"] == 1
    assert ack["signature"] == prev["data"]["drift"]["title_gate"]["signature"]
    assert ack["count"] == 4 and ack["action"] == "keep"
    assert ack["decided_at"] > 0
    # keep 不改契约/NFO
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1
    assert plugin._data["canonical_contracts"]["sub35"][
        "entries"][0]["title"] == "第1期"

    # 幂等：重复 keep 不改 decided_at
    keep2 = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep", "confirm": True})
    assert keep2["success"] and "幂等" in keep2["message"]
    assert plugin._data["contract_title_acks"]["sub35"][
        "decided_at"] == ack["decided_at"]

    # preview/apply 一致认可 ack
    prev2 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev2["data"]["blocked"] is False
    assert prev2["data"]["drift"]["detected"] is False
    assert prev2["data"]["drift"]["title_gate"]["acknowledged"] is True
    apply2 = plugin.api_reconcile_apply(
        payload={"sub_id": "sub35", "confirm": True})
    assert apply2["success"] is True and not apply2.get("blocked")

    # 非 mass 场景（小面积）keep 拒绝
    state["eps"] = _episodes(20, {1: "小改"})
    small = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep", "confirm": True})
    assert small["success"] is False
    assert "不属于大面积" in small["message"]

    # 恢复 mass，但标题集合改变 → 重新阻断
    state["eps"] = _episodes(20, {i: f"另一批{i}" for i in range(1, 5)})
    prev3 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev3["data"]["blocked"] is True
    assert prev3["data"]["drift"]["title_gate"]["acknowledged"] is False
    assert prev3["data"]["drift"]["title_gate"]["ack_stale"] is True

    # 签名回到 ack 匹配 → 恢复不阻断
    state["eps"] = _episodes(20, {i: f"第{i}期新标题"
                                  for i in range(1, 5)})
    prev4 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev4["data"]["blocked"] is False

    # 契约版本变化 → ack 失效，重新阻断
    plugin._data["canonical_contracts"]["sub35"]["contract_version"] = 2
    plugin._data["canonical_contracts"]["sub35"]["confirmed_version"] = 2
    prev5 = plugin.api_reconcile_preview(sub_id="sub35")
    assert prev5["data"]["blocked"] is True
    assert prev5["data"]["drift"]["title_gate"]["acknowledged"] is False


# ---------- adopt / NFO / 备份 / 不重命名 / 清 ack ----------
def test_adopt_updates_only_titles_nfo_and_clears_ack(tmp_path):
    plugin, contract, state = _setup(
        tmp_path, changed_count=5, second_root=True)
    entries = contract["entries"]
    lib = tmp_path / "lib"
    second = tmp_path / "second"
    for entry in entries[:3]:
        _write_media(lib, entry)
    _, sec_nfo = _write_media(second, entries[0])
    # 先保留现状，再改用新标题
    keep = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep", "confirm": True})
    assert keep["success"]
    assert "sub35" in plugin._data["contract_title_acks"]

    before_entries = json.loads(json.dumps(entries))
    before_videos = sorted(str(p.relative_to(tmp_path))
                           for p in tmp_path.rglob("*.mkv"))
    old_nfo_path = (lib / entries[0]["rel_path"]).with_suffix(".nfo")
    old_nfo_text = old_nfo_path.read_text(encoding="utf-8")

    adopted = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "adopt", "confirm": True})
    assert adopted["success"], adopted
    data = adopted["data"]
    assert data["previous_version"] == 1
    assert data["contract_version"] == 2
    assert data["confirmed_version"] == 2
    assert data["changed_count"] == 5
    assert data["nfo_written"] == 4  # 3 lib + 1 second root
    manifest_id = data["manifest_id"]

    stored = plugin._data["canonical_contracts"]["sub35"]
    assert stored["contract_version"] == 2
    assert len(stored["history"]) == 1
    assert stored["history"][0]["contract_version"] == 1
    assert stored["history"][0]["entries"] == before_entries
    after_entries = stored["entries"]
    assert [e["tmdb_episode_id"] for e in after_entries] == [
        e["tmdb_episode_id"] for e in before_entries]
    for i, (old, new) in enumerate(zip(before_entries, after_entries)):
        expected_title = (f"第{i + 1}期新标题" if i < 5
                          else old["title"])
        assert new["title"] == expected_title
        for field in ("content_key", "season", "episode",
                      "tmdb_episode_id", "rel_path", "title_locked",
                      "overview", "still_path"):
            assert new[field] == old[field], (i, field)
        assert new["contract_version"] == 2

    # ack 已清掉
    assert "sub35" not in (plugin._data.get("contract_title_acks") or {})

    # NFO 标题更新 + 保留 plot + lockdata + 备份存在且含旧标题
    new_nfo_text = old_nfo_path.read_text(encoding="utf-8")
    assert "<title>第1期新标题</title>" in new_nfo_text
    assert "<plot>保留剧情</plot>" in new_nfo_text
    assert "<lockdata>true</lockdata>" in new_nfo_text
    backups = list(old_nfo_path.parent.glob("*.bak_contract_*"))
    assert backups
    assert any("<title>第1期</title>" in b.read_text(
        encoding="utf-8") for b in backups)
    assert "<title>第1期新标题</title>" in sec_nfo.read_text(
        encoding="utf-8")
    # entries[3], entries[4] 无 NFO 文件，不新建
    assert not (lib / entries[3]["rel_path"]).with_suffix(".nfo").exists()

    # 不重命名/不移动媒体文件
    after_videos = sorted(str(p.relative_to(tmp_path))
                          for p in tmp_path.rglob("*.mkv"))
    assert after_videos == before_videos
    for rel in before_videos:
        assert (tmp_path / rel).read_bytes() == b"video-bytes"

    # manifest 包含旧契约快照 / 旧条目 / 新版本 / NFO 备份清单 / 时间
    manifests = plugin._data["contract_title_rollbacks"]
    manifest = manifests[manifest_id]
    assert manifest["old_contract_version"] == 1
    assert manifest["new_contract_version"] == 2
    assert manifest["old_contract"]["entries"][0]["title"] == "第1期"
    assert len(manifest["changes"]) == 5
    assert manifest["created_at"] > 0
    assert len(manifest["nfo"]) == 4
    assert any(r["backup"] for r in manifest["nfo"])

    # 重复 adopt 不重复升版（非 mass 明确错误）
    again = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "adopt", "confirm": True})
    assert again["success"] is False
    assert "不属于大面积" in again["message"]
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 2
    assert len(plugin._data["contract_title_rollbacks"]) == 1

    # 回滚：严格 confirm、升新版本、恢复标题/NFO
    assert plugin.api_contract_title_rollback(
        payload={"manifest_id": manifest_id,
                 "confirm": "false"})["success"] is False
    assert plugin.api_contract_title_rollback(
        payload={"manifest_id": manifest_id})["success"] is False
    assert plugin.api_contract_title_rollback(
        payload={"manifest_id": "missing",
                 "confirm": True})["success"] is False
    rolled = plugin.api_contract_title_rollback(
        payload={"manifest_id": manifest_id, "confirm": True})
    assert rolled["success"], rolled
    assert rolled["data"]["previous_version"] == 2
    assert rolled["data"]["contract_version"] == 3
    restored = plugin._data["canonical_contracts"]["sub35"]
    assert restored["contract_version"] == 3
    assert restored["confirmed_version"] == 3
    assert len(restored["history"]) == 2
    for i, old in enumerate(before_entries):
        assert restored["entries"][i]["title"] == old["title"]
        assert restored["entries"][i]["rel_path"] == old["rel_path"]
    assert "<title>第1期</title>" in old_nfo_path.read_text(encoding="utf-8")
    assert "<plot>保留剧情</plot>" in old_nfo_path.read_text(
        encoding="utf-8")
    assert "<title>第1期</title>" in sec_nfo.read_text(encoding="utf-8")
    assert plugin._data["contract_title_rollbacks"][manifest_id][
        "rolled_back_at"] > 0
    # 回滚幂等
    rolled2 = plugin.api_contract_title_rollback(
        payload={"manifest_id": manifest_id, "confirm": True})
    assert rolled2["success"] and rolled2["data"].get("idempotent")
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 3


# ---------- adopt 拒绝与失败回滚 ----------
def test_adopt_rejects_other_structural_and_nfo_failures_rollback(tmp_path):
    plugin, contract, state = _setup(tmp_path, changed_count=4)
    entries = contract["entries"]
    lib = tmp_path / "lib"
    _, nfo1 = _write_media(lib, entries[0])
    old_nfo1 = nfo1.read_text(encoding="utf-8")

    # 1) 其它结构性漂移（集数突变 20→21）时拒绝 adopt
    state["eps"] = _episodes(21, {i: f"第{i}期新标题"
                                  for i in range(1, 5)})
    res = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "adopt", "confirm": True})
    assert res["success"] is False and res.get("blocked") is True
    assert "其它结构性漂移" in res["message"]
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1
    assert nfo1.read_text(encoding="utf-8") == old_nfo1
    assert not plugin._data.get("contract_title_rollbacks")
    assert not plugin._data.get("contract_title_acks")

    # 2) NFO 解析失败：整单中止（另一份有效 NFO 也不得被改）
    state["eps"] = _episodes(20, {i: f"第{i}期新标题"
                                  for i in range(1, 5)})
    _, broken = _write_media(
        lib, entries[1], nfo_text="<episodedetails><title>坏")
    broken_old = broken.read_text(encoding="utf-8")
    res2 = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "adopt", "confirm": True})
    assert res2["success"] is False
    assert "解析失败" in res2["message"]
    assert nfo1.read_text(encoding="utf-8") == old_nfo1
    assert broken.read_text(encoding="utf-8") == broken_old
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1
    assert not plugin._data.get("contract_title_rollbacks")

    # 3) 第二个 NFO 写入失败：已写的第一个 NFO 回滚，契约不变
    broken.write_text(old_nfo1.replace("第1期", "第2期"),
                      encoding="utf-8")
    calls = {"n": 0}
    pcn = plugin._write_title_nfo_targets.__func__.__globals__["canonical"]
    orig = pcn.write_locked_nfo

    def flaky(path, entry, meta=None, now=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟磁盘写失败")
        return orig(path, entry, meta=meta, now=now)

    pcn.write_locked_nfo = flaky
    try:
        res3 = plugin.api_contract_title_decide(
            payload={"key": "sub35", "action": "adopt", "confirm": True})
    finally:
        pcn.write_locked_nfo = orig
    assert calls["n"] == 2, res3
    assert res3["success"] is False
    assert "已回滚" in res3["message"]
    assert nfo1.read_text(encoding="utf-8") == old_nfo1
    assert "第2期" in broken.read_text(encoding="utf-8")
    assert plugin._data["canonical_contracts"]["sub35"][
        "contract_version"] == 1
    assert not plugin._data.get("contract_title_rollbacks")


# ---------- UI / API 注册 ----------
def _page_text(plugin):
    return json.dumps(plugin.get_page(), ensure_ascii=False)


def test_ui_title_decision_buttons_and_ack_state(tmp_path):
    plugin, contract, state = _setup(tmp_path, changed_count=4)
    # 先生成缓存快照（正常预览路径）
    assert plugin.api_reconcile_preview(sub_id="sub35")["success"]

    # 之后 get_page 不得联网/写数据
    orig_season = plugin._tmdb_season_episodes
    orig_fetch = plugin._fetch_season_episodes
    orig_specials = plugin._tmdb_specials

    def _no_network(*_a, **_k):
        raise AssertionError("get_page 不应触发网络请求")

    plugin._tmdb_season_episodes = _no_network
    plugin._fetch_season_episodes = _no_network
    plugin._tmdb_specials = _no_network
    plugin._specials_cache[231620] = [TmdbEpisode(999, "花絮", 0, "")]
    saved = []
    original_save = plugin.save_data

    def spy_save(key, value):
        saved.append(key)
        original_save(key, value)

    plugin.save_data = spy_save
    plugin._data["ui_state"] = {"tab": "stats"}
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)
    assert "大面积标题变更：4/20" in text
    assert "≥3 条且 ≥20%" in text and "需 ≥4 条" in text
    assert "第1期 → 第1期新标题" in text
    assert "保留现状" in text
    assert "采用新标题" in text and "不重命名文件" in text
    decide_btns = [
        n for n in _walk(page)
        if n.get("component") == "VBtn"
        and n.get("events", {}).get("click", {}).get("api", "").endswith(
            "/contract/title/decide")]
    assert len(decide_btns) == 2
    params = {b["events"]["click"]["params"]["action"]:
              b["events"]["click"]["params"] for b in decide_btns}
    assert params["keep"] == {"key": "sub35", "action": "keep",
                              "confirm": True}
    assert params["adopt"] == {"key": "sub35", "action": "adopt",
                               "confirm": True}
    for btn in decide_btns:
        assert btn["events"]["click"]["method"] == "post"
    assert not [k for k in saved
                if k in ("canonical_contracts", "tmdb_snapshots",
                         "staging", "contract_title_acks")]

    plugin._tmdb_season_episodes = orig_season
    plugin._fetch_season_episodes = orig_fetch
    plugin._tmdb_specials = orig_specials
    # 已确认保留：显示状态、无 keep 按钮、不再警告
    keep = plugin.api_contract_title_decide(
        payload={"key": "sub35", "action": "keep", "confirm": True})
    assert keep["success"]
    page2 = plugin.get_page()
    text2 = json.dumps(page2, ensure_ascii=False)
    assert "已确认保留旧标题" in text2
    assert "请人工二选一" not in text2
    keep_btns = [
        n for n in _walk(page2)
        if n.get("component") == "VBtn"
        and n.get("events", {}).get("click", {}).get("params", {}).get(
            "action") == "keep"]
    assert keep_btns == []
    adopt_btns = [
        n for n in _walk(page2)
        if n.get("component") == "VBtn"
        and n.get("events", {}).get("click", {}).get("params", {}).get(
            "action") == "adopt"]
    assert len(adopt_btns) == 1

    # 阈值以下仅低风险计数，不出现决定按钮
    state["eps"] = _episodes(20, {1: "仅一条改名"})
    # 恢复网络方法以刷新快照
    plugin._tmdb_season_episodes = type(plugin)._tmdb_season_episodes.__get__(
        plugin, type(plugin))
    plugin._fetch_season_episodes = lambda tmdb_id, season: (
        list(state["eps"]) if int(season) == 4 else [])
    assert plugin.api_reconcile_preview(sub_id="sub35")["success"]
    plugin._data["contract_title_acks"] = {}
    page3 = plugin.get_page()
    text3 = json.dumps(page3, ensure_ascii=False)
    assert "大面积标题变更：" not in text3
    assert "低风险差异 1 条" in text3
    assert not [n for n in _walk(page3)
                if n.get("component") == "VBtn"
                and "/contract/title/decide" in n.get(
                    "events", {}).get("click", {}).get("api", "")]


def test_api_routes_registered_with_bear_auth(tmp_path):
    plugin, _contract_, _state = _setup(tmp_path)
    routes = {a["path"]: a for a in plugin.get_api()}
    for path in ("/contract/title/decide", "/contract/title/rollback"):
        assert path in routes, path
        assert routes[path]["auth"] == "bear"
        assert routes[path]["methods"] == ["POST"]
        assert routes[path]["summary"]
