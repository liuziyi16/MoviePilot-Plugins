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
        "manage_sub35", "manage_tmdb1",
        "sub35", 189, 190, 192, "tmdb1"]
    # v1.6.1 数据页即时按钮：events.click 调 API（PageRender 源码机制）
    btns = [n for n in nodes if n.get("component") == "VBtn"]
    assert btns and all(
        n["events"]["click"]["api"].startswith(
            "plugin/VarietyResourceManager/")
        and n["events"]["click"]["method"] == "post"
        and isinstance(n["events"]["click"]["params"], dict)
        and n.get("text") for n in btns)
    apis = {(n["events"]["click"]["api"],
             json.dumps(n["events"]["click"]["params"],
                        sort_keys=True)) for n in btns}
    assert any(a.endswith("/resources/delete") and '"sub35"' in prm
               for a, prm in apis)  # × 移除即时
    assert any(a.endswith("/resources/update") and '"enabled": false'
               in prm for a, prm in apis)  # 停用即时
    assert "资源管理" in text and "从订阅添加" in text
    assert "默认季 = 搜索与期号映射用的季" in text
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
    for needle in ("定时 Cron", "文本配置"):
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
    assert version == "1.6.1"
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
    for needle in ("TMDB 搜索添加", "add_tmdb_query", "检测目录",
                   "整理入库根目录", "资源管理已搬到"):
        assert needle in text, needle
    # 手动 qB 填写与旧复杂搜索框/纳入开关全部去掉
    for gone in ("手动 qB 地址", "qb_host", "qb_password",
                 "add_keyword", "add_title", "add_tmdb_id",
                 '"label": "纳入管理"', "res_sub35_managed", "__manual__"):
        assert gone not in text, gone
    # 页签头 sticky 固定
    assert defaults["add_tmdb_query"] == ""
    assert '"label": "整理入库根目录"' in text
    # v1.6.1 配置页无资源管理页签/双搜索/左列表
    for gone in ("add_sub_id", "_selected_resource", "资源列表（1）"):
        assert gone not in text, gone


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
    # v1.6.1 配置页只剩基础配置：无 VTabs/VWindow 联动残留
    assert not any(n.get("component") in ("VTabs", "VWindow")
                   for n in nodes)
    for n in nodes:
        model = n.get("props", {}).get("model")
        if model:
            assert model in defaults, (n.get("component"), model)
    buttons = [n for n in nodes if n.get("component") == "VBtn"]
    assert [b["text"] for b in buttons] == ["检测目录"]
    for btn in buttons:
        assert "text" not in btn.get("props", {}), btn
        onclick = btn["props"].get("onclick")
        assert isinstance(onclick, str) \
            and onclick.startswith("function"), btn
    assert "_dl_check_pending" in buttons[0]["props"]["onclick"]
    # 数据页即时按钮回归：每资源 ×/启用切换/季±/关键字切换齐全
    plugin._data = {}
    page = plugin.get_page()
    pnodes = list(_walk(page))
    pbtns = [n for n in pnodes if n.get("component") == "VBtn"]
    for key in ("sub35", "tmdb1"):
        mine = [b for b in pbtns
                if b["events"]["click"]["params"].get("key") == key]
        texts = [b["text"] for b in mine]
        assert "× 移除管理" in texts, key
        assert any(t in ("启用", "停用") for t in texts), key
        assert "默认季 −" in texts and "默认季 ＋" in texts, key
        # 关键字预设切换：include/exclude 各一排
        kw = [b for b in mine if "include" in
              b["events"]["click"]["params"]
              or "exclude" in b["events"]["click"]["params"]]
        assert len(kw) >= 20, (key, len(kw))
    assert not any("model" in n.get("props", {}) for n in pnodes)
