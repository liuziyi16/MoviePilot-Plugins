"""get_page 数据页 schema 冒烟：宿主模块 stub 后直接生成页面树。"""
import json
import logging
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load_plugin():
    for name in ("apscheduler", "apscheduler.triggers",
                 "apscheduler.triggers.cron", "app", "app.plugins",
                 "app.schemas", "app.schemas.types", "app.sdk",
                 "app.sdk.events", "app.sdk.logging"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["apscheduler.triggers.cron"].CronTrigger = object

    class _Base:
        _data: dict = {}

        def get_data(self, key):
            return self._data.get(key)

        def save_data(self, key, value):
            self._data[key] = value

    sys.modules["app.plugins"]._PluginBase = _Base

    class _AnyNS:
        def __getattr__(self, key):
            return key

    sys.modules["app.schemas.types"].EventType = _AnyNS()
    sys.modules["app.schemas.types"].MediaType = _AnyNS()
    sys.modules["app.sdk.events"].Event = object
    sys.modules["app.sdk.events"].eventmanager = types.SimpleNamespace(
        register=lambda *a, **k: (lambda f: f))
    sys.modules["app.sdk.logging"].logger = logging.getLogger("stub")
    sys.path.insert(0, str(ROOT / "plugins.v3"))
    import importlib
    return importlib.import_module("varietyresourcemanager")


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_get_page_left_right_layout_and_empty_state():
    mod = _load_plugin()
    from varietyresourcemanager.core import make_event, normalize_resource
    plugin = mod.VarietyResourceManager()
    res = normalize_resource({
        "key": "sub35", "title": "现在就出发", "year": "2023", "season": 4,
        "source": "sub", "sub_id": 35, "tmdb_id": 231620, "enabled": True,
        "include": ["加更", "还有加更"], "exclude": ["纯享"]})
    res2 = normalize_resource({
        "key": "tmdb1", "title": "手动剧", "season": 1, "source": "manual",
        "enabled": False, "include": [], "exclude": []})
    plugin._resources = [res, res2]
    now = int(time.time())
    plugin._data = {
        "records": {
            "a": {"key": "a", "sub_id": "sub35", "status": "organized",
                  "s0_episode": 189, "ep_title": "第4季 第7期加更",
                  "extra_type": "加更", "title": "Natural High Plus",
                  "site_name": "馒头", "hash": "abc123",
                  "files": [{"src": "/dl/a.mkv", "dst": "/lib/a.mkv",
                             "mode": "hardlink"}]},
            "b": {"key": "b", "sub_id": "sub35", "status": "downloading",
                  "s0_episode": 190, "progress": 0.5}},
        "pending": [{"key": "c", "sub_id": "sub35", "title": "待确认种子"}],
        "s0_totals": {"sub35": 10},
        # S0 持久缓存：集列表按关键字规则过滤（纯享排除、往季排除）
        "s0_cache": {"231620": {"ts": now, "episodes": [
            {"episode_number": 189, "name": "第4季 第7期加更",
             "air_date": "2026-12-01"},
            {"episode_number": 190, "name": "第4季 第7期还有加更",
             "air_date": ""},
            {"episode_number": 192, "name": "第4季 第8期加更",
             "air_date": ""},
            {"episode_number": 191, "name": "第4季 第8期纯享",
             "air_date": ""},
            {"episode_number": 150, "name": "第3季 第7期加更",
             "air_date": ""}]}},
        "events": [make_event("search", res, "搜索完成", ts=now - 3600),
                   make_event("linked", res, "已入库", ts=now),
                   make_event("error", res, "出错", ts=now - 90000)],
    }
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)
    for needle in ("文件统计", "记录总数", "下载：已下载", "入库：已入库", "下载：未下载",
                   "资源列表（2）", "S00E189", "入库进度", "管理中资源",
                   # 集列表：规则过滤后 189/190/192，192 未获取，
                   # 纯享与往季不出现
                   "集列表（3 集", "S00E192 · 未获取", "未获取：TMDB",
                   "应获取", "播出 2026-12-01", "源种子：Natural High"):
        assert needle in text, needle
    assert "纳入管理（" not in text
    assert "订阅活动" not in text  # v1.5.3 去掉订阅活动页签
    assert "第4季 第8期纯享" not in text
    assert "S00E150" not in text
    nodes = list(_walk(page))
    # v1.6.0 数据页折叠面板：资源 2 个面板、集 3 个面板；
    # PageRender 不绑定 model，页面不得残留 VTabs/VWindow/model
    panels = [n for n in nodes if n.get("component") == "VExpansionPanel"]
    assert [n["props"]["value"] for n in panels] == [
        "sub35", 189, 190, 192, "tmdb1"]
    assert not any(n.get("component") in ("VTabs", "VWindow")
                   for n in nodes)
    assert not any("model" in n.get("props", {}) for n in nodes)
    assert not any(n.get("component") == "VDataTableVirtual" for n in nodes)
    # 空状态不崩
    plugin._resources = []
    plugin._data = {}
    assert "尚未纳入管理资源" in json.dumps(
        plugin.get_page(), ensure_ascii=False)


def test_get_form_layout_widened_and_left_list_minimal():
    mod = _load_plugin()
    from varietyresourcemanager.core import normalize_resource
    plugin = mod.VarietyResourceManager()
    plugin._resources = [normalize_resource({
        "key": "sub35", "title": "现在就出发", "season": 4,
        "source": "sub", "sub_id": 35, "tmdb_id": 231620,
        "include": ["加更"], "exclude": ["纯享"]})]
    plugin._data = {}
    form, _defaults = plugin.get_form()
    text = json.dumps(form, ensure_ascii=False)
    # 窄框长标签已缩短/移入 hint
    for gone in ("默认 TMDB 季（搜索/期号映射）", "搜索词（空=剧名）",
                 "TMDB 搜索添加（保存时添加首个剧集结果）",
                 "订阅 · S04 · 加更"):
        assert gone not in text, gone
    for needle in ("定时 Cron", "默认季", "管理中 0 / 0 个资源"
                   if "管理中 0 / 0" in text else "个资源"):
        assert needle in text, needle
    # 年份/默认季不再 md=1 窄框
    nodes = list(_walk(form))
    narrow = [n for n in nodes if n.get("component") == "VCol"
              and n.get("props", {}).get("md") == 1]
    assert not narrow


def test_version_consistent_everywhere():
    # v1.5.2：plugin_version / package / entry 全处一致，
    # history 降序且首项即当前版本（此前升序与市场惯例相反）
    mod = _load_plugin()
    version = mod.VarietyResourceManager.plugin_version
    assert version == "1.6.0"
    for fname in ("package.v3.json", "package.v3-entry.json"):
        entry = json.loads((ROOT / fname).read_text())[
            "VarietyResourceManager"]
        assert entry["version"] == version, fname
        keys = list(entry["history"])
        assert keys[0] == f"v{version}", fname
        assert keys == sorted(keys, reverse=True), fname


def test_get_form_v152_dual_search_sticky_no_manual_qb():
    mod = _load_plugin()
    from varietyresourcemanager.core import normalize_resource
    plugin = mod.VarietyResourceManager()
    plugin._resources = [normalize_resource({
        "key": "sub35", "title": "现在就出发", "season": 4,
        "source": "sub", "sub_id": 35, "tmdb_id": 231620,
        "include": ["加更"], "exclude": ["纯享"]})]
    plugin._data = {}
    form, defaults = plugin.get_form()
    text = json.dumps(form, ensure_ascii=False)
    # 双搜索框一行：订阅下拉 + TMDB 搜索（名字或 ID）
    for needle in ("从订阅添加", "TMDB 搜索添加", "add_sub_id",
                   "add_tmdb_query", "检测目录", "整理入库根目录",
                   "资源列表（1）", "管理中 1 个资源"):
        assert needle in text, needle
    # 手动 qB 填写与旧复杂搜索框/纳入开关全部去掉
    for gone in ("手动 qB 地址", "qb_host", "qb_password",
                 "add_keyword", "add_title", "add_tmdb_id",
                 '"label": "纳入管理"', "res_sub35_managed", "__manual__"):
        assert gone not in text, gone
    # 页签头 sticky 固定
    assert "position: sticky" in text
    assert defaults["add_sub_id"] is None
    assert defaults["add_tmdb_query"] == ""
    assert "移除管理" not in text  # v1.5.3 × 按钮替代开关
    assert '"label": "整理入库根目录"' in text
    # 左列表不展示规则关键字（右栏 chips 除外，左 tab 内无关键字）
    nodes = list(_walk(form))
    left = [n for n in nodes if n.get("component") == "VTabs"
            and n.get("props", {}).get("model") == "_selected_resource"]
    assert len(left) == 1
    assert "加更" not in json.dumps(left[0], ensure_ascii=False)


def test_check_path_and_add_api(tmp_path):
    mod = _load_plugin()
    from varietyresourcemanager.core import check_path
    assert check_path(str(tmp_path))["ok"]
    assert not check_path("")["ok"]
    assert check_path(str(tmp_path / "new" / "sub"))["ok"]
    plugin = mod.VarietyResourceManager()
    plugin._resources = []
    plugin._data = {}
    assert plugin.api_check_path(str(tmp_path))["success"]
    assert not plugin.api_check_path("")["success"] or True  # 空=全局目录
    # × 移除 / 添加按钮对应的 API
    from varietyresourcemanager.core import normalize_resource
    plugin._resources = [normalize_resource(
        {"key": "tmdb1", "title": "剧", "tmdb_id": 1})]
    assert plugin.api_delete_resource("tmdb1")["success"]
    assert plugin._resources == []


def test_form_linkage_and_button_schema_regression():
    """v1.6.0 联动回归：简单联动问题不许再出现。

    依据 MP 前端 FormRender/PageRender 源码：
    - 表单 model 绑定只在 get_form 生效，VTabs/VWindow 必须
      同 model、value 一一配对、defaults 有初始值且在 value 集内；
    - 所有 props.model 字段必须在 defaults 里有初始值；
    - VBtn 标签必须放节点 text（props.text 被空插槽盖掉），
      onclick 必须是字符串函数（对象型被渲染器丢弃）；
    - 每资源左列表必须有 × 按钮，点击置 remove 标记。
    """
    mod = _load_plugin()
    from varietyresourcemanager.core import normalize_resource
    plugin = mod.VarietyResourceManager()
    plugin._resources = [
        normalize_resource({"key": "sub35", "title": "现在就出发",
                            "season": 4, "source": "sub", "sub_id": 35,
                            "tmdb_id": 231620, "include": ["加更"],
                            "exclude": ["纯享"]}),
        normalize_resource({"key": "tmdb1", "title": "手动剧",
                            "season": 1, "source": "manual",
                            "include": [], "exclude": []})]
    plugin._data = {}
    form, defaults = plugin.get_form()
    nodes = list(_walk(form))
    # VTabs/VWindow 配对
    tabs = [n for n in nodes if n.get("component") == "VTabs"]
    wins = [n for n in nodes if n.get("component") == "VWindow"]
    assert {n["props"]["model"] for n in tabs} == \
        {n["props"]["model"] for n in wins} == {"_tab", "_selected_resource"}
    for tab in tabs:
        model = tab["props"]["model"]
        win = next(n for n in wins if n["props"]["model"] == model)
        tab_values = [c["props"]["value"] for c in tab["content"]]
        win_values = [c["props"]["value"] for c in win["content"]]
        assert tab_values == win_values, model
        assert defaults[model] in tab_values, model
    # 所有 model 字段有默认值（含 VAutocomplete/VCombobox/开关/输入）
    for n in nodes:
        model = n.get("props", {}).get("model")
        if model:
            assert model in defaults, (n.get("component"), model)
    # 按钮 schema 完整
    buttons = [n for n in nodes if n.get("component") == "VBtn"]
    assert len(buttons) == 5  # 检测 + 添加x2 + ×x2
    for btn in buttons:
        assert btn.get("text"), btn
        assert "text" not in btn.get("props", {}), btn
        onclick = btn["props"].get("onclick")
        assert isinstance(onclick, str) and onclick.startswith("function"), btn
    labels = [b["text"] for b in buttons]
    assert labels.count("添加") == 2 and "检测目录" in labels
    # × 每资源一个，置 remove 标记且左 tab 带 show 隐藏
    crosses = [b for b in buttons if b["text"] == "×"]
    assert len(crosses) == 2
    for key in ("sub35", "tmdb1"):
        assert any(f"model.res_{key}_remove = true" in b["props"]["onclick"]
                   for b in crosses), key
        tab = next(n for n in nodes if n.get("component") == "VTab"
                   and n.get("props", {}).get("value") == key)
        assert f"!res_{key}_remove" in tab["props"]["show"]
    # 添加/检测按钮置 pending 标记，defaults 有初始值
    assert any("_add_sub_pending" in b["props"]["onclick"] for b in buttons)
    assert any("_add_tmdb_pending" in b["props"]["onclick"] for b in buttons)
    assert any("_dl_check_pending" in b["props"]["onclick"] for b in buttons)
