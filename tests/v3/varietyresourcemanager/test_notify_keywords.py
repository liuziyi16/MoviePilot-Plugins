"""v1.10.0 回归：MP 风格通知 + 每剧关键字手动输入（配置表单通道）。"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

from core import (TmdbEpisode, apply_keyword_form, format_size_text,  # noqa: E402
                  kw_form_field, resource_term_from_title)
from test_audit_fixes import _ctx, _make_plugin  # noqa: E402


# ---------- A. 通知 ----------
def test_resource_term_from_title():
    assert resource_term_from_title("Natural.High.2026.2160p.WEB-DL") == "2160p"
    assert resource_term_from_title("xxx 1080P H265") == "1080p"
    assert resource_term_from_title("xxx 720p") == "720p"
    assert resource_term_from_title("xxx 8K HDR") == "8k"
    assert resource_term_from_title("无画质标记的种子") == ""
    assert resource_term_from_title(None) == ""


def test_format_size_text():
    assert format_size_text(None) == ""
    assert format_size_text("") == ""
    assert format_size_text(0) == ""
    assert format_size_text(-1) == ""
    assert format_size_text(512) == "512 B"
    assert format_size_text(1024) == "1.00 KB"
    assert format_size_text(2 * 1024 ** 3) == "2.00 GB"
    assert format_size_text(int(2.42 * 1024 ** 3)) == "2.42 GB"
    # 已是带单位文本原样返回（不重复换算）
    assert format_size_text("2.42 GB") == "2.42 GB"
    assert format_size_text("abc") == "abc"


def test_notify_download_fallback_text(tmp_path):
    """无 MP 模板（测试环境缺 app.application）时用内置文案，只发一次。"""
    _module, plugin = _make_plugin(tmp_path)
    record = {"show": "现在就出发", "year": "2023",
              "title": "Natural.High.2026.S04E09.2160p.WEB-DL",
              "site_name": "馒头", "size": 2 * 1024 ** 3, "seeders": 12,
              "collection": False, "hash": "a" * 40}
    episode = TmdbEpisode(208, "第4季 第9期花絮特辑")
    plugin._notify_download(plugin._resources[0], record, episode,
                            types.SimpleNamespace(period=9,
                                                  extra_type="花絮特辑"))
    assert len(plugin.messages) == 1
    msg = plugin.messages[0]
    assert msg["mtype"] == "资源下载"
    assert msg["title"] == ("现在就出发 (2023) S00E208 第4季 第9期花絮特辑 "
                            "开始下载")
    lines = msg["text"].split("\n")
    assert "站点：馒头" in lines
    assert "质量：2160p" in lines
    assert "大小：2.00 GB" in lines
    assert "做种数：12" in lines
    assert any(line.startswith("种子：Natural.High") for line in lines)


def test_notify_download_no_episode_uses_period(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    record = {"show": "现在就出发", "year": "2023", "title": "x",
              "site_name": "", "size": 0, "seeders": None,
              "collection": False, "hash": "b" * 40}
    plugin._notify_download(plugin._resources[0], record, None,
                            types.SimpleNamespace(period=9,
                                                  extra_type="花絮特辑"))
    msg = plugin.messages[-1]
    assert msg["title"] == "现在就出发 (2023) 第9期花絮特辑 开始下载"
    # 空值跳过：无站点/大小/做种数行
    assert "站点：" not in msg["text"]
    assert "大小：" not in msg["text"]
    assert "做种数：" not in msg["text"]


def test_notify_download_collection_size_sums_selected_files(tmp_path):
    _module, plugin = _make_plugin(tmp_path)

    class _FakeClient:
        def torrent_files(self, _hash):
            return [{"name": "a.mkv", "size": 100, "priority": 1},
                    {"name": "b.mkv", "size": 900, "priority": 0}]

    plugin._qb_client = lambda res, dl="": _FakeClient()
    record = {"show": "现在就出发", "year": "2023", "title": "pack",
              "site_name": "站A", "size": 999999, "seeders": 3,
              "collection": True, "hash": "c" * 40}
    plugin._notify_download(plugin._resources[0], record, None, None)
    assert "大小：100 B" in plugin.messages[-1]["text"]


def test_notify_download_collection_size_falls_back(tmp_path):
    _module, plugin = _make_plugin(tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("qB 挂了")

    plugin._qb_client = _boom
    record = {"show": "现在就出发", "year": "2023", "title": "pack",
              "site_name": "站A", "size": 1024 ** 2, "seeders": 3,
              "collection": True, "hash": "d" * 40}
    plugin._notify_download(plugin._resources[0], record, None, None)
    assert "大小：1.00 MB" in plugin.messages[-1]["text"]


def test_notify_organized_counts_files_and_size(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    files = []
    for i, name in enumerate(("第4季 第9期加更", "第4季 第9期花絮特辑")):
        dst = tmp_path / f"ep{i}.mkv"
        dst.write_bytes(b"x" * (1000 + i))
        files.append({"dst": str(dst), "ep_title": name, "s0_episode": 205 + i})
    record = {"show": "现在就出发", "year": "2023",
              "title": "Natural.High.2160p", "site_name": "馒头"}
    plugin._notify_organized(plugin._resources[0], record, files)
    msg = plugin.messages[-1]
    assert msg["mtype"] == "整理入库"
    assert msg["title"] == ("现在就出发 (2023) 第4季 第9期加更、"
                            "第4季 第9期花絮特辑 已入库")
    assert "类型：电视剧" in msg["text"]
    assert "质量：2160p" in msg["text"]
    assert "共2个文件" in msg["text"]
    assert "大小：" in msg["text"]
    # 目标文件取不到大小按 0 计，不抛异常
    plugin._notify_organized(None, record,
                             [{"dst": "/nope/missing.mkv",
                               "ep_title": "", "s0_episode": 208}])
    assert plugin.messages[-1]["title"].endswith("S00E208 已入库")
    assert "共1个文件" in plugin.messages[-1]["text"]


def test_notify_organized_truncates_over_three(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    entries = [{"dst": str(tmp_path / "none.mkv"),
                "ep_title": f"第4季 第{i}期加更", "s0_episode": 200 + i}
               for i in range(4)]
    plugin._notify_organized(None, {"show": "剧", "year": ""}, entries)
    msg = plugin.messages[-1]
    assert "等4个" in msg["title"]
    assert msg["title"].startswith("剧 第4季 第0期加更、第4季 第1期加更、")


def test_notify_organized_empty_entries_silent(tmp_path):
    _module, plugin = _make_plugin(tmp_path)
    plugin._notify_organized(None, {"show": "剧"}, [])
    assert plugin.messages == []


def test_download_notify_once_per_new_hash(tmp_path):
    """同一集多轮运行只发一次下载通知（hash 已存在不再发）。"""
    contexts = [_ctx("Natural High S04E07 Plus 1080p",
                     "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}")]
    _module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    plugin._download = lambda res, ctx: "f" * 40
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert len(plugin.messages) == 1
    assert plugin.messages[0]["mtype"] == "资源下载"
    assert "开始下载" in plugin.messages[0]["title"]
    plugin.run_once()
    assert len(plugin.messages) == 1


def test_download_failed_sends_no_notify(tmp_path):
    contexts = [_ctx("Natural High Plus", "现在就出发 第四季 第7期 加更",
                     f"magnet:?xt=urn:btih:{'a' * 40}")]
    _module, plugin = _make_plugin(tmp_path, search_contexts=contexts)
    plugin._download = lambda res, ctx: None
    plugin._organize_downloaded = lambda r, p: 0
    plugin.run_once()
    assert plugin.messages == []


def test_notify_never_raises_when_post_message_fails(tmp_path):
    _module, plugin = _make_plugin(tmp_path)

    def _boom(**_kwargs):
        raise RuntimeError("通知渠道挂了")

    plugin.post_message = _boom
    plugin._notify_download(plugin._resources[0],
                            {"show": "剧", "hash": "e" * 40}, None, None)
    plugin._notify_organized(None, {"show": "剧"},
                            [{"dst": "", "ep_title": "x", "s0_episode": 1}])
    # 走到这里说明异常都被吞掉，未影响主流程


# ---------- B. 每剧关键字手动输入 ----------
def test_kw_form_field_naming():
    assert kw_form_field("sub35", "include") == "kw_inc_sub35"
    assert kw_form_field("sub35", "exclude") == "kw_exc_sub35"
    assert kw_form_field("tmdb231620", "include") == "kw_inc_tmdb231620"
    # 非 ASCII/特殊字符/空 key 加摘要避免与 safe key 碰撞
    cn = kw_form_field("custom_现在就出发", "include")
    assert cn.startswith("kw_inc_custom_") and cn != "kw_inc_custom"
    assert kw_form_field("custom_符号!@#", "include") != cn
    assert kw_form_field("", "include").startswith("kw_inc_x_")
    assert kw_form_field("sub35", "include") == "kw_inc_sub35"
    # 无中文/符号的旧安全 key 保持不变
    assert kw_form_field("tmdb231620", "include") == "kw_inc_tmdb231620"


def _res(include=None, exclude=None):
    return {"key": "sub35", "title": "现在就出发",
            "include": list(include or []), "exclude": list(exclude or [])}


def test_apply_keyword_form_first_time_snapshot_none_skips():
    res = [_res(["加更"], ["纯享"])]
    config = {"kw_inc_sub35": "预告", "kw_exc_sub35": "纯享"}
    out, snapshot, changed = apply_keyword_form(res, config, None)
    assert changed is False
    assert out[0]["include"] == ["加更"]  # 首次不覆盖
    assert snapshot == {"kw_inc_sub35": "预告", "kw_exc_sub35": "纯享"}


def test_apply_keyword_form_unchanged_value_skips():
    res = [_res(["加更"], ["纯享"])]
    config = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    snapshot = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    out, new_snapshot, changed = apply_keyword_form(res, config, snapshot)
    assert changed is False
    assert out[0]["include"] == ["加更"]
    assert new_snapshot == snapshot


def test_apply_keyword_form_changed_value_applies():
    res = [_res(["加更"], ["纯享"])]
    snapshot = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    config = {"kw_inc_sub35": "加更,预告 花絮", "kw_exc_sub35": "纯享,先导片"}
    out, new_snapshot, changed = apply_keyword_form(res, config, snapshot)
    assert changed is True
    assert out[0]["include"] == ["加更", "预告", "花絮"]
    assert out[0]["exclude"] == ["纯享", "先导片"]
    assert new_snapshot["kw_inc_sub35"] == "加更,预告 花絮"


def test_apply_keyword_form_empty_string_clears():
    res = [_res(["加更"], ["纯享"])]
    snapshot = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    out, _snapshot, changed = apply_keyword_form(
        res, {"kw_inc_sub35": "", "kw_exc_sub35": "  "}, snapshot)
    assert changed is True
    assert out[0]["include"] == []
    assert out[0]["exclude"] == []


def test_apply_keyword_form_does_not_overwrite_data_page_change():
    """数据页改过关键字、而配置里还是旧快照值时，不能被旧值覆盖。"""
    res = [_res(["数据页新词"], ["纯享"])]
    snapshot = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    out, _snapshot, changed = apply_keyword_form(
        res, {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}, snapshot)
    assert changed is False
    assert out[0]["include"] == ["数据页新词"]


def test_apply_keyword_form_only_changed_field_applies():
    res = [_res(["加更"], ["纯享"])]
    snapshot = {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"}
    out, _snapshot, changed = apply_keyword_form(
        res, {"kw_inc_sub35": "加更", "kw_exc_sub35": ""}, snapshot)
    assert changed is True
    assert out[0]["include"] == ["加更"]  # 未变的字段不动
    assert out[0]["exclude"] == []


def test_init_plugin_applies_keyword_form_and_cleans_config(tmp_path):
    module, plugin = _make_plugin(tmp_path)
    plugin.save_data("kw_form_snapshot",
                     {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"})
    plugin.init_plugin({
        "enabled": True, "download_dir": str(tmp_path / "dl"),
        "library_dir": str(tmp_path / "lib"), "managed_subs": [35],
        "kw_inc_sub35": "加更,新自定义词", "kw_exc_sub35": "纯享"})
    res = plugin._resources[0]
    assert "新自定义词" in res["include"], res["include"]
    saved = plugin.get_data("managed_resources")
    assert "新自定义词" in saved[0]["include"]
    # kw_* 只做输入通道，不留在插件配置里
    assert not any(k.startswith("kw_inc_") or k.startswith("kw_exc_")
                   for k in plugin.config)


def test_init_plugin_keeps_data_page_keywords(tmp_path):
    module, plugin = _make_plugin(tmp_path)
    # 数据页已改成「数据页词」，配置里的旧展示值不该覆盖它
    plugin.save_data("managed_resources", [{
        **plugin.get_data("managed_resources")[0],
        "include": ["数据页词"]}])
    plugin.save_data("kw_form_snapshot",
                     {"kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"})
    plugin.init_plugin({
        "enabled": True, "download_dir": str(tmp_path / "dl"),
        "library_dir": str(tmp_path / "lib"), "managed_subs": [35],
        "kw_inc_sub35": "加更", "kw_exc_sub35": "纯享"})
    assert plugin._resources[0]["include"] == ["数据页词"]


def test_get_form_exposes_keyword_fields_and_snapshot(tmp_path):
    module, plugin = _make_plugin(tmp_path)
    form, defaults = plugin.get_form()
    text = str(form)
    assert "每剧关键字（手动输入）" in text
    assert defaults["kw_inc_sub35"] == "加更,还有加更,花絮"
    assert defaults["kw_exc_sub35"] == "纯享"
    assert plugin.get_data("kw_form_snapshot") == {
        "kw_inc_sub35": "加更,还有加更,花絮", "kw_exc_sub35": "纯享"}
    # 每个 model 字段都有初始值（FormRender 合并要求）
    def _walk(node):
        if isinstance(node, dict):
            yield node
            for value in node.values():
                yield from _walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from _walk(value)
    for node in _walk(form):
        model = node.get("props", {}).get("model")
        if model:
            assert model in defaults, model
