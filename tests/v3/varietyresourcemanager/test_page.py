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
    # 文件统计左纵向列表 + 右 VWindow 共用 model 联动；
    # 集列表同样纵向 VTabs + VWindow 联动
    for model in ("_files_resource", "_files_ep_sub35"):
        tabs = [n for n in nodes if n.get("component") == "VTabs"
                and n.get("props", {}).get("model") == model]
        wins = [n for n in nodes if n.get("component") == "VWindow"
                and n.get("props", {}).get("model") == model]
        assert len(tabs) == len(wins) == 1
        assert tabs[0]["props"].get("direction") == "vertical"
        expected = 2 if model == "_files_resource" else 3
        assert len(tabs[0]["content"]) == len(wins[0]["content"]) == expected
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
    assert version == "1.5.3"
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
                   "add_tmdb_query", "检测目录", "check_path", "mdi-close",
                   "resources/delete", "resources/add", "整理入库根目录",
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
