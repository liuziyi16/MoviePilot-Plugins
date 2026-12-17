"""v1.8.1 回归：POST API 通过 payload（前端 JSON body）传参必须生效。

根因：MP 前端 events.click={method:post, params:{...}} 以 JSON body 发送，
FastAPI 把散参数当 query → key 缺失 → 422「请求参数不正确」。
修复：endpoint 增加 payload=Body(default=None)，内部优先取 payload。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests" / "v3" / "varietyresourcemanager"))
from test_audit_fixes import _make_plugin  # noqa: E402


def test_update_by_payload_include(tmp_path):
    """关键字按钮：{key, include} 走 body 必须生效。"""
    module, plugin = _make_plugin(tmp_path)
    result = plugin.api_update_resource(payload={
        "key": "sub35", "include": "加更,预告,花絮"})
    assert result["success"], result
    res = [r for r in plugin._resources if r["key"] == "sub35"][0]
    assert res["include"] == ["加更", "预告", "花絮"], res["include"]
    # 直接调用（旧路径）仍兼容
    r2 = plugin.api_update_resource("sub35", include="")
    assert r2["success"]
    res = [r for r in plugin._resources if r["key"] == "sub35"][0]
    assert res["include"] == []


def test_update_by_payload_enabled_season(tmp_path):
    """停用 / 默认季按钮：{key, enabled|season} 走 body。"""
    module, plugin = _make_plugin(tmp_path)
    r = plugin.api_update_resource(payload={"key": "sub35", "enabled": False})
    assert r["success"] and r["data"]["enabled"] is False
    r = plugin.api_update_resource(payload={"key": "sub35", "season": 7})
    assert r["success"] and r["data"]["season"] == 7


def test_delete_by_payload(tmp_path):
    """移除按钮：{key} 走 body。"""
    module, plugin = _make_plugin(tmp_path)
    assert plugin.api_delete_resource(payload={"key": "sub35"})["success"]
    assert not any(r["key"] == "sub35" for r in plugin._resources)


def test_add_by_payload(tmp_path):
    """添加按钮：{sub_id} 走 body。"""
    module, plugin = _make_plugin(tmp_path)
    plugin._resources = []
    plugin._data["managed_resources"] = []
    result = plugin.api_add_resource(payload={"sub_id": 35})
    assert result["success"], result
    assert any(r.get("sub_id") == 35 for r in plugin._resources)


def test_map_pending_by_payload(tmp_path):
    """手动映射：{key, s0_episode, ep_title} 走 body。"""
    module, plugin = _make_plugin(tmp_path)
    plugin._data["records"] = {"rec1": {
        "key": "rec1", "sub_id": 35, "show": "现在就出发",
        "hash": "a" * 40, "status": "pending", "s0_episode": None}}
    plugin._data["pending"] = []
    result = plugin.api_map_pending(payload={
        "key": "rec1", "s0_episode": 190, "ep_title": "第4季 第7期还有加更"})
    assert result["success"], result
    assert plugin._data["records"]["rec1"]["s0_episode"] == 190


def test_check_path_by_payload(tmp_path):
    """检测目录：{path} 走 body。"""
    module, plugin = _make_plugin(tmp_path)
    assert plugin.api_check_path(payload={"path": str(tmp_path)})["success"]
