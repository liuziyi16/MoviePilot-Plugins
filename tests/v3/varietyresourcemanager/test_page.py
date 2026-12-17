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
        "events": [make_event("search", res, "搜索完成", ts=now - 3600),
                   make_event("linked", res, "已入库", ts=now),
                   make_event("error", res, "出错", ts=now - 90000)],
    }
    page = plugin.get_page()
    text = json.dumps(page, ensure_ascii=False)
    for needle in ("文件统计", "订阅活动（3）", "纳入管理（2）",
                   "资源列表（2）", "S00E189", "入库进度", "全部（3）",
                   "错误（1）", "管理中资源", "使用全局配置"):
        assert needle in text, needle
    nodes = list(_walk(page))
    # 文件统计/纳入管理均为左纵向列表 + 右 VWindow 共用 model 联动
    for model in ("_files_resource", "_manage_resource"):
        tabs = [n for n in nodes if n.get("component") == "VTabs"
                and n.get("props", {}).get("model") == model]
        wins = [n for n in nodes if n.get("component") == "VWindow"
                and n.get("props", {}).get("model") == model]
        assert len(tabs) == len(wins) == 1
        assert tabs[0]["props"].get("direction") == "vertical"
        assert len(tabs[0]["content"]) == len(wins[0]["content"]) == 2
    assert not any(n.get("component") == "VDataTableVirtual" for n in nodes)
    # 空状态不崩
    plugin._resources = []
    plugin._data = {}
    assert "尚未纳入管理资源" in json.dumps(
        plugin.get_page(), ensure_ascii=False)
