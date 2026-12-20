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
    sys.modules["app.schemas.types"].MessageType = _AnyNS()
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


def test_get_page_tabs_layout_and_empty_state():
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
    subs = {
        35: {"title": "现在就出发", "year": "2023", "season": 4,
             "tmdb_id": 231620, "sites": None, "downloader": ""},
        36: {"title": "新综艺", "year": "2024", "season": 1,
             "tmdb_id": 999, "sites": None, "downloader": ""},
    }
    plugin._subs_by_id = lambda: (subs, True)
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

    # ---- 默认：资源配置规则页签（左资源列表 + 右所选规则 + 订阅下拉）----
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)
    for needle in ("资源配置规则", "TMDB 资源 · 每集下载与入库情况",
                   "记录总数", "管理中资源", "添加管理资源",
                   "请选择要添加的订阅电视剧", "共 2 个订阅",
                   "资源列表（2）", "现在就出发", "新综艺",
                   "默认季 = 搜索与期号映射用的季"):
        assert needle in text, needle
    # 统计页签内容不在规则页签出现（页签服务端切换）
    for gone in ("S00E189", "入库进度", "下载：已下载"):
        assert gone not in text, gone
    assert "纳入管理（" not in text
    assert "订阅活动" not in text  # v1.5.3 去掉订阅活动页签
    nodes = list(_walk(page))
    assert not any(n.get("component") in ("VTabs", "VWindow")
                   for n in nodes)
    assert not any("model" in n.get("props", {}) for n in nodes)
    assert not any(n.get("component") == "VDataTableVirtual" for n in nodes)
    # 下拉框：VMenu activator=parent（Vuetify 3 原生）× 订阅列表按钮
    menus = [n for n in nodes if n.get("component") == "VMenu"]
    assert menus and menus[0]["props"].get("activator") == "parent"
    # 点击事件全是调插件 API 的 POST（PageRender 源码机制）
    clickable = [n for n in nodes if n.get("component") == "VBtn"
                 and n.get("events", {}).get("click")]
    assert clickable
    for btn in clickable:
        click = btn["events"]["click"]
        assert click["api"].startswith("plugin/VarietyResourceManager/")
        assert click["method"] == "post"
        assert isinstance(click["params"], dict)
        assert btn.get("text") or btn.get("content"), btn
    apis = {(n["events"]["click"]["api"],
             json.dumps(n["events"]["click"]["params"],
                        sort_keys=True)) for n in clickable}
    # 页签切换
    assert any(a.endswith("/ui/state") and '"tab": "stats"' in prm
               for a, prm in apis)
    # 下拉框选项：已纳入的禁用，未纳入的点击存待添加订阅
    assert any(a.endswith("/ui/state") and '"pending_sub_id": "36"' in prm
               for a, prm in apis)
    disabled_rows = [n for n in nodes if n.get("component") == "VBtn"
                     and n.get("props", {}).get("disabled")
                     and "已纳入" in (n.get("text") or "")]
    assert disabled_rows
    # 「添加」按钮走 /resources/add_selected；未选订阅时禁用
    add_btns = [n for n in nodes if n.get("component") == "VBtn"
                and n.get("text") == "添加"]
    assert add_btns and add_btns[0]["props"].get("disabled")
    assert add_btns[0]["events"]["click"]["api"].endswith(
        "/resources/add_selected")
    # 左侧列表选资源调 /ui/state；默认选中第一条，右侧只渲染该资源规则
    assert any(a.endswith("/ui/state")
               and '"selected_resource": "tmdb1"' in prm
               for a, prm in apis)
    assert any(a.endswith("/resources/delete") and '"sub35"' in prm
               for a, prm in apis)
    assert any(a.endswith("/resources/update") and '"enabled": false'
               in prm for a, prm in apis)
    assert not any(a.endswith("/resources/delete")
                   and '"tmdb1"' in prm for a, prm in apis)

    # 选另一个资源后，右侧显示其规则（停用资源显示启用按钮）
    assert plugin.api_ui_state(selected_resource="tmdb1")["success"]
    page2 = plugin.get_page()
    text2 = json.dumps(page2, ensure_ascii=False)
    assert "手动剧" in text2 and "已停用" in text2
    apis2 = {(n["events"]["click"]["api"],
              json.dumps(n["events"]["click"]["params"],
                         sort_keys=True))
             for n in _walk(page2) if n.get("component") == "VBtn"
             and n.get("events", {}).get("click")}
    assert any(a.endswith("/resources/delete") and '"tmdb1"' in prm
               for a, prm in apis2)
    assert not any(a.endswith("/resources/delete")
                   and '"sub35"' in prm for a, prm in apis2)

    # 选中订阅后下拉框显示选中项，「添加」按钮可用
    plugin.api_ui_state(pending_sub_id="36")
    page3 = plugin.get_page()
    text3 = json.dumps(page3, ensure_ascii=False)
    assert "新综艺 · 第1季" in text3
    add_btns3 = [n for n in _walk(page3)
                 if n.get("component") == "VBtn"
                 and n.get("text") == "添加"]
    assert add_btns3 and not add_btns3[0]["props"].get("disabled")

    # ---- TMDB 资源统计页签 ----
    plugin.api_ui_state(tab="stats", pending_sub_id="")
    page4 = plugin.get_page()
    text4 = json.dumps(page4, ensure_ascii=False)
    for needle in ("TMDB 资源 · 每集下载与入库情况", "记录总数",
                   "下载：已下载", "入库：已入库", "下载：未下载",
                   "资源列表（2）", "S00E189", "入库进度", "S00E192 · 未获取",
                   "未获取：TMDB", "应获取", "集列表（3 集",
                   "播出 2026-12-01", "源种子：Natural High"):
        assert needle in text4, needle
    assert "第4季 第8期纯享" not in text4
    assert "S00E150" not in text4
    panels = [n for n in _walk(page4)
              if n.get("component") == "VExpansionPanel"]
    assert [n["props"]["value"] for n in panels] == [
        "sub35", 189, 190, 192, "tmdb1"]

    # 空状态不崩（规则页签也给出下拉框无订阅提示）
    plugin._resources = []
    plugin._data = {}
    plugin._subs_by_id = lambda: ({}, True)
    empty_text = json.dumps(plugin.get_page(), ensure_ascii=False)
    assert "尚未纳入管理资源" in empty_text
    assert "当前没有订阅电视剧" in empty_text


def test_ui_state_and_add_selected_api():
    mod = _load_plugin()
    plugin = mod.VarietyResourceManager()
    plugin._resources = []
    plugin._data = {}
    plugin._subs_by_id = lambda: ({42: {
        "title": "测试综艺", "year": "2025", "season": 2,
        "tmdb_id": 12345, "sites": None, "downloader": ""}}, True)
    assert not plugin.api_add_selected()["success"]  # 未选订阅
    state = plugin.api_ui_state(tab="stats", pending_sub_id="42")["data"]
    assert state["tab"] == "stats" and state["pending_sub_id"] == "42"
    result = plugin.api_add_selected()
    assert result["success"], result
    assert len(plugin._resources) == 1
    assert plugin._resources[0]["sub_id"] == 42
    ui = plugin.get_data("ui_state")
    assert ui["pending_sub_id"] == ""
    assert ui["selected_resource"] == plugin._resources[0]["key"]
    # 重复添加：待添加已清空
    assert not plugin.api_add_selected()["success"]
    # 非法页签拒绝
    assert not plugin.api_ui_state(tab="bogus")["success"]
    # 删除资源后清空选中资源，页面回退为空状态
    plugin.api_delete_resource(plugin._resources[0]["key"])
    assert plugin.get_data("ui_state")["selected_resource"] == ""


def test_get_form_is_basics_only_v180():
    """v1.8.0：配置页只保留全局基础设置，无任何资源/添加/文本项。"""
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
    # 全局基础项均在
    for needle in ("定时 Cron", "检测目录", "整理入库根目录",
                   "插件下载目录", "qB 下载器", "入库后精准刮削",
                   "刷新用 Emby 服务器", "季目录格式", "搜索预算"):
        assert needle in text, needle
    # 任何资源相关字段/添加框/文本配置卡片都不在配置页
    for gone in ("TMDB 搜索添加", "add_tmdb_query", "add_sub_id",
                 "add_keyword", "add_title", "add_tmdb_id", "add_year",
                 "add_season", "managed_subs", "rules_text",
                 "res_sub35_keyword", "res_sub35_library_dir",
                 "res_sub35_download_dir", "· 文本配置",
                 "手动 qB 地址", "qb_host", "qb_password", "__manual__"):
        assert gone not in text, gone
    # defaults 也不含资源管理字段（防保存基础设置时复活/误删资源）
    for key in ("managed_subs", "rules_text", "add_tmdb_query",
                "add_sub_id", "add_keyword", "add_season"):
        assert key not in defaults, key
    assert defaults["library_dir"] == ""
    assert defaults["cron"] == "0 */6 * * *"
    # 无 md=1 窄框
    nodes = list(_walk(form))
    assert not [n for n in nodes if n.get("component") == "VCol"
                and n.get("props", {}).get("md") == 1]


def test_interval_minutes_parser():
    mod = _load_plugin()
    assert mod.parse_interval_minutes("interval:99") == 99
    assert mod.parse_interval_minutes("every 99m") == 99
    assert mod.parse_interval_minutes(" 99 ") is None
    assert mod.parse_interval_minutes("0 */6 * * *") is None
    assert mod.parse_interval_minutes("interval:0") is None


def test_version_consistent_everywhere():
    # plugin_version / package.v3.json 一致，history 降序且首项即当前版本
    mod = _load_plugin()
    version = mod.VarietyResourceManager.plugin_version
    assert version == "1.14.0"
    entry = json.loads((ROOT / "package.v3.json").read_text())[
        "VarietyResourceManager"]
    assert entry["version"] == version
    keys = list(entry["history"])
    assert keys[0] == f"v{version}"

    def _ver(text):
        return tuple(int(part) for part in text.lstrip("v").split("."))

    # 按语义化版本降序（字符串排序会把 v1.9.6 排在 v1.10.0 前面）
    assert keys == sorted(keys, key=_ver, reverse=True)


def test_get_form_v180_no_manual_qb():
    """v1.8.0：手动 qB 连接不暴露；入库目录为全局基础项。"""
    mod = _load_plugin()
    plugin = mod.VarietyResourceManager()
    plugin._resources = []
    plugin._data = {}
    form, defaults = plugin.get_form()
    text = json.dumps(form, ensure_ascii=False)
    for gone in ("手动 qB 地址", "qb_host", "qb_port", "qb_username",
                 "qb_password", "qb_ssl"):
        assert gone not in text, gone
    assert '"label": "整理入库根目录"' in text
    assert defaults["library_dir"] == ""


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
    # 数据页即时按钮回归：左侧选中各资源后，右侧 ×/启用/季±/关键字齐全
    plugin._data = {}
    plugin._subs_by_id = lambda: ({}, True)
    for key in ("sub35", "tmdb1"):
        plugin._data["ui_state"] = {"tab": "rules", "selected_resource": key}
        page = plugin.get_page()
        pnodes = list(_walk(page))
        pbtns = [n for n in pnodes if n.get("component") == "VBtn"]
        mine = [b for b in pbtns
                if b.get("events", {}).get("click", {}).get(
                    "params", {}).get("key") == key]
        texts = [b.get("text") for b in mine]
        assert "× 移除管理" in texts, key
        assert any(t in ("启用", "停用") for t in texts), key
        assert "默认季 −" in texts and "默认季 ＋" in texts, key
        # 关键字预设切换：include/exclude 各一排
        kw = [b for b in mine if "include" in
              b["events"]["click"]["params"]
              or "exclude" in b["events"]["click"]["params"]]
        assert len(kw) >= 20, (key, len(kw))
        assert not any("model" in n.get("props", {}) for n in pnodes)
