"""v1.18.0：资源清晰度（默认 2160p）与 MP 订阅规则筛选。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (TmdbEpisode, build_subscription_filter_params,
                  extract_subscription_rules, normalize_resolution,
                  normalize_resource, subscription_rules_pass, why_none)
from test_audit_fixes import _ctx, _make_plugin


def test_resolution_default_and_normalization():
    assert normalize_resource({"title": "x"})["resolution"] == "2160p"
    assert normalize_resolution("4k") == "2160p"
    assert normalize_resolution("1080P") == "1080p"
    assert normalize_resolution("720p") == "720p"
    assert normalize_resolution("auto") == "auto"
    assert normalize_resolution("自动") == "auto"


def test_extract_subscription_rules_snapshot():
    sub = SimpleNamespace(
        include="花絮|加更", exclude="试看", quality="WEB-DL",
        resolution="4k", effect="HDR", audio_quality=None,
        audio_format=None, min_bitrate=None, min_bit_depth=None,
        min_sample_rate=None, filter_groups='["4K优先", "避开低码"]')
    rules = extract_subscription_rules(sub)
    assert rules["include"] == "花絮|加更"
    assert rules["exclude"] == "试看"
    assert rules["quality"] == "WEB-DL"
    assert rules["resolution"] == "4k"
    assert rules["effect"] == "HDR"
    assert rules["filter_groups"] == ["4K优先", "避开低码"]
    assert "audio_quality" not in rules


def test_build_filter_params_prefers_resource_resolution():
    res = normalize_resource({
        "title": "现在就出发", "resolution": "2160p",
        "sub_rules": {"include": "加更", "quality": "WEB-DL",
                      "resolution": "1080p", "filter_groups": ["优先4K"]}})
    params = build_subscription_filter_params(res)
    assert params["resolution"] == r"4K|2160p|x2160"
    assert params["include"] == "加更"
    assert params["quality"] == "WEB-DL"
    assert "filter_groups" not in params
    # 自动模式才跟随订阅自身的清晰度规则
    res["resolution"] = "auto"
    assert build_subscription_filter_params(res)["resolution"] == "1080p"


def test_subscription_rules_pass_rejects_early_1080p_and_keeps_2160p():
    params = {"resolution": r"4K|2160p|x2160"}
    t1080 = SimpleNamespace(
        title="Natural High S04E22 Plus 1080p TX WEB-DL H265 AAC-ADWeb",
        description="现在就出发 第四季 第22期 特别加更", labels=[],
        volume_factor="50%")
    t2160 = SimpleNamespace(
        title="Natural High S04E22 Plus 2160p TX WEB-DL H265 DDP2.0-ADWeb",
        description="现在就出发 第四季 第22期 特别加更", labels=[],
        volume_factor="50%")
    assert subscription_rules_pass(t1080, params) is False
    assert subscription_rules_pass(t2160, params) is True
    # 订阅的包含/排除规则同样生效
    assert subscription_rules_pass(t2160, {**params, "include": "花絮"}) is False
    assert subscription_rules_pass(t2160, {**params, "exclude": "加更"}) is False


def test_why_none_reports_subscription_rule_skip():
    text = why_none({"candidates": 2, "related": 2, "matched": 0,
                     "rules_skipped": 2})
    assert "订阅筛选规则" in text and "跳过 2 项" in text


def test_process_resource_skips_early_1080p_waits_for_2160p(tmp_path):
    c1080 = _ctx("Natural High S04E22 Plus 1080p", "现在就出发 第四季 第22期 特别加更",
                 "https://pt.example.com/dl?id=1080", seeders=50)
    c2160 = _ctx("Natural High S04E22 Plus 2160p", "现在就出发 第四季 第22期 特别加更",
                 "https://pt.example.com/dl?id=2160", seeders=5)
    module, plugin = _make_plugin(
        tmp_path, search_contexts=[c1080, c2160],
        specials=[TmdbEpisode(218, "第4季 第22期 特别加更")])
    plugin._resources[0]["resolution"] = "2160p"
    chosen = []

    def fake_handle(res, ctx, info, key, records, pending, episode):
        chosen.append(ctx.torrent_info.title)
        return "downloading"

    plugin._handle_candidate = fake_handle
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert stats["rules_skipped"] == 1
    assert stats["downloaded_new"] == 1
    assert chosen == ["Natural High S04E22 Plus 2160p"]


def test_process_resource_does_not_download_1080p_only(tmp_path):
    c1080 = _ctx("Natural High S04E22 Plus 1080p", "现在就出发 第四季 第22期 特别加更",
                 "https://pt.example.com/dl?id=1080", seeders=50)
    module, plugin = _make_plugin(
        tmp_path, search_contexts=[c1080],
        specials=[TmdbEpisode(218, "第4季 第22期 特别加更")])
    plugin._resources[0]["resolution"] = "2160p"
    called = []
    plugin._handle_candidate = lambda *a, **k: called.append(1) or "download_failed"
    stats = plugin._process_resource(plugin._resources[0], {}, [])
    assert stats["rules_skipped"] == 1
    assert stats["downloaded_new"] == 0
    assert called == []


def test_resource_resolution_api_and_page(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=[])
    plugin._resources[0]["resolution"] = "2160p"
    result = plugin.api_update_resource(payload={"key": "sub35", "resolution": "1080p"})
    assert result["success"] is True
    assert result["data"]["resolution"] == "1080p"
    assert plugin._data["managed_resources"][0]["resolution"] == "1080p"
    plugin.api_update_resource(payload={"key": "sub35", "resolution": "auto"})
    assert plugin._resources[0]["resolution"] == "auto"
    text = json.dumps(plugin.get_page(), ensure_ascii=False)
    assert "清晰度" in text and '"resolution": "2160p"' in text
