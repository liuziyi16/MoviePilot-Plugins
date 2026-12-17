"""v1.9.1 回归：POST API 通过 payload（前端 JSON body）传参必须生效。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tests" / "v3" / "varietyresourcemanager"))
from test_audit_fixes import _make_plugin  # noqa: E402


def test_update_by_payload():
    module, plugin = _make_plugin(Path("/tmp"))
    r = plugin.api_update_resource(payload={"key": "sub35", "include": "加更,预告,花絮"})
    assert r["success"], r
    res = [x for x in plugin._resources if x["key"] == "sub35"][0]
    assert res["include"] == ["加更", "预告", "花絮"], res["include"]
    assert plugin.api_update_resource("sub35", include="")["success"]  # 直接调用兼容


def test_update_enabled_season_by_payload():
    module, plugin = _make_plugin(Path("/tmp"))
    assert plugin.api_update_resource(payload={"key": "sub35", "enabled": False})["data"]["enabled"] is False
    assert plugin.api_update_resource(payload={"key": "sub35", "season": 7})["data"]["season"] == 7


def test_delete_by_payload():
    module, plugin = _make_plugin(Path("/tmp"))
    assert plugin.api_delete_resource(payload={"key": "sub35"})["success"]
    assert not any(r["key"] == "sub35" for r in plugin._resources)


def test_check_path_by_payload():
    module, plugin = _make_plugin(Path("/tmp"))
    assert plugin.api_check_path(payload={"path": "/tmp"})["success"]


def test_ui_state_by_payload():
    module, plugin = _make_plugin(Path("/tmp"))
    r = plugin.api_ui_state(payload={"tab": "stats", "selected_resource": "sub35"})
    assert r["success"] and r["data"]["tab"] == "stats" and r["data"]["selected_resource"] == "sub35"
    assert plugin.api_ui_state(tab="bogus")["success"] is False  # 直接调用兼容
