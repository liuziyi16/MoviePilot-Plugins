"""v1.12.0：TMDB Season 0 候选关键字 + 移除未匹配记录展示。"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (KEYWORD_PRESETS, apply_keyword_picks,  # noqa: E402
                  extract_s0_keyword_candidates, kw_pick_field,
                  s0_keyword_candidates)
from test_audit_fixes import _make_plugin  # noqa: E402


def test_extract_s0_keyword_candidates_normalizes_and_dedupes():
    titles = [
        "第4季 第7期加更",
        "第4季 第7期还有加更",
        "第4季 第9期花絮特辑",
        "第4季 第1期先导片（上）",
        "第4季 第1期先导片（下）",
        "第4季 第7期特别加更",
        "第4季 第8期纯享",
        "第4季 第1期预告",
        "第四季 第十期 加更",
        "第4季 第7期上",
        "第4季 第7期下",
        "第4季 第1期上加更",
        "第4季 第1期下加更",
        "第4季 第1期先导片上",
        "第4季 第1期先导片下",
    ]
    cands = extract_s0_keyword_candidates(titles)
    assert cands == ["加更", "还有加更", "花絮特辑", "先导片",
                     "特别加更", "纯享", "预告"]
    assert "上" not in cands and "下" not in cands
    assert len(cands) == len(set(cands))


def test_s0_keyword_candidates_fallback_to_presets():
    assert s0_keyword_candidates([]) == list(KEYWORD_PRESETS)
    assert s0_keyword_candidates(["第4季 第7期上", "第4季 第7期下"]) \
        == list(KEYWORD_PRESETS)
    assert s0_keyword_candidates(["第4季 第7期加更"]) == ["加更"]


def test_apply_keyword_picks_merges_selected_and_manual_dedupes():
    res = [{"key": "sub35", "include": ["加更"], "exclude": ["纯享"]}]
    config = {"kw_inc_sub35": "加更,手动词", "kw_exc_sub35": "纯享",
              "kw_pick_sub35": ["花絮特辑", "先导片", "加更"]}
    snapshot = {"kw_pick_sub35": "加更"}
    out, new_snap, changed = apply_keyword_picks(res, config, snapshot)
    assert changed is True
    assert out[0]["include"] == ["花絮特辑", "先导片", "加更", "手动词"]
    assert new_snap["kw_pick_sub35"] == "花絮特辑,先导片,加更"
    # 未变化不覆盖
    out2, _s2, changed2 = apply_keyword_picks(
        [{"key": "sub35", "include": ["数据页词"], "exclude": []}],
        {"kw_pick_sub35": ["加更"], "kw_inc_sub35": "旧词"},
        {"kw_pick_sub35": "加更"})
    assert changed2 is False
    assert out2[0]["include"] == ["数据页词"]


def test_get_form_has_s0_candidate_picker_and_manual_input(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    form, defaults = plugin.get_form()
    nodes = []

    def _walk(node):
        if isinstance(node, dict):
            nodes.append(node)
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for value in node:
                _walk(value)

    _walk(form)
    pick_name = kw_pick_field("sub35")
    assert pick_name == "kw_pick_sub35"
    picks = [n for n in nodes if n.get("component") == "VSelect"
             and n.get("props", {}).get("model") == pick_name]
    assert len(picks) == 1
    props = picks[0]["props"]
    assert props.get("multiple") is True
    values = [it["value"] for it in props["items"]]
    assert "加更" in values and "还有加更" in values
    assert "花絮特辑" in values
    # 保留 v1.10.0 手动输入框，与候选勾选共存
    manual = [n for n in nodes if n.get("component") == "VTextField"
              and n.get("props", {}).get("model") == "kw_inc_sub35"]
    assert len(manual) == 1
    exc = [n for n in nodes if n.get("component") == "VTextField"
           and n.get("props", {}).get("model") == "kw_exc_sub35"]
    assert len(exc) == 1
    assert defaults["kw_pick_sub35"] == ["加更", "还有加更", "花絮"]
    assert defaults["kw_inc_sub35"] == "加更,还有加更,花絮"
    assert plugin.get_data("kw_pick_snapshot") == {
        "kw_pick_sub35": "加更,还有加更,花絮"}
    for node in nodes:
        model = node.get("props", {}).get("model")
        if model:
            assert model in defaults, model


def test_init_plugin_applies_s0_picks_merged_with_manual(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    plugin.save_data("kw_form_snapshot", {
        "kw_inc_sub35": "加更,还有加更,花絮", "kw_exc_sub35": "纯享"})
    plugin.save_data("kw_pick_snapshot", {
        "kw_pick_sub35": "加更,还有加更,花絮"})
    plugin.init_plugin({
        "enabled": True, "download_dir": str(tmp_path / "dl"),
        "library_dir": str(tmp_path / "lib"), "managed_subs": [35],
        "kw_inc_sub35": "手动词,还有加更", "kw_exc_sub35": "纯享",
        "kw_pick_sub35": ["花絮特辑", "先导片", "还有加更"]})
    res = plugin._resources[0]
    assert res["include"] == ["花絮特辑", "先导片", "还有加更", "手动词"]
    assert res["exclude"] == ["纯享"]
    saved = plugin.get_data("managed_resources")
    assert saved[0]["include"] == res["include"]
    assert not any(k.startswith("kw_pick_") or k.startswith("kw_inc_")
                   or k.startswith("kw_exc_") for k in plugin.config)


def test_get_page_no_unmatched_records_display():
    from test_page import _load_plugin
    mod = _load_plugin()
    from varietyresourcemanager.core import normalize_resource
    plugin = mod.VarietyResourceManager()
    res = normalize_resource({
        "key": "sub35", "title": "现在就出发", "year": "2023", "season": 4,
        "source": "sub", "sub_id": 35, "tmdb_id": 231620, "enabled": True,
        "include": ["加更"], "exclude": ["纯享"]})
    plugin._resources = [res]
    plugin._subs_by_id = lambda: ({}, True)
    now = int(time.time())
    plugin._data = {
        "records": {
            "u1": {"key": "u1", "sub_id": "sub35",
                   "status": "pending_downloaded",
                   "title": "未匹配种子", "ep_title": ""},
        },
        "pending": [{"key": "p1", "sub_id": "sub35", "title": "待确认种子"}],
        "s0_cache": {"231620": {"ts": now, "episodes": [
            {"episode_number": 189, "name": "第4季 第7期加更",
             "air_date": ""}]}},
        "ui_state": {"tab": "stats"},
    }
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)
    assert "未匹配记录" not in text
    assert "待确认" not in text
    assert "未匹配种子" not in text
    assert "待确认种子" not in text
    assert "S00E??" not in text
    # 集列表仍正常展示
    assert "S00E189" in text
    # 旧数据字段与 pending 数据保留不销毁
    assert plugin.get_data("pending")
    assert plugin.get_data("records")["u1"]["status"] == "pending_downloaded"
