"""v1.9.3 回归：MP 下载配方「[base64 JSON]URL」换票（馒头 genDlToken）。"""
import base64
import json
import sys
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import parse_torrent_recipe, recipe_result
from test_audit_fixes import _make_plugin

def _bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, dict):
        out = b"d"
        for key in sorted(value):
            out += _bencode(key) + _bencode(value[key])
        return out + b"e"
    raise TypeError(type(value))


BEN = _bencode({"announce": "https://tracker.example.com/a", "info": {
    "length": 1, "name": "a.mkv", "piece length": 16384, "pieces": b""}})


class _Resp:
    def __init__(self, content: bytes):
        self._content = content

    def read(self, _n: int = -1) -> bytes:
        return self._content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _recipe(params: dict, url: str) -> str:
    raw = base64.b64encode(json.dumps(params).encode("utf-8")).decode("ascii")
    return f"[{raw}]{url}"


def _token_recipe() -> str:
    return _recipe({
        "method": "post", "cookie": False, "params": {"id": "1314058"},
        "header": {"User-Agent": "UA", "Accept": "application/json",
                   "x-api-key": "SECRET-KEY"},
        "proxy": False, "result": "data",
    }, "https://api.m-team.cc/api/torrent/genDlToken")


def _torrent(enclosure: str, **kw):
    return types.SimpleNamespace(
        enclosure=enclosure, site_ua="UA", site_cookie="c=1",
        site_name="馒头", **kw)


def _patch_opener(monkeypatch, responses, calls=None):
    def _build(handler=None):
        handlers.append(handler)

        class _Opener:
            def open(self, req, timeout=30):
                if calls is not None:
                    calls.append(req)
                return responses.pop(0)
        return _Opener()
    handlers = []
    monkeypatch.setattr(urllib.request, "build_opener", _build)
    return handlers


def test_parse_torrent_recipe_and_result():
    recipe = parse_torrent_recipe(_token_recipe())
    assert recipe["url"] == "https://api.m-team.cc/api/torrent/genDlToken"
    assert recipe["params"]["params"] == {"id": "1314058"}
    assert recipe["params"]["result"] == "data"
    assert parse_torrent_recipe("magnet:?xt=urn:btih:" + "a" * 40) is None
    assert parse_torrent_recipe("https://pt.example.com/dl?id=1") is None
    assert parse_torrent_recipe("") is None
    assert recipe_result({"code": 0, "data": "https://x/1"}, "data") == "https://x/1"
    assert recipe_result({"data": {"url": "https://x/1"}}, "data.url") == "https://x/1"
    assert recipe_result({"data": {}}, "data.url") is None
    assert recipe_result({"data": 123}, "data") is None
    assert recipe_result({"code": 1}, "") is None


def test_parse_torrent_recipe_rejects_bad_payload():
    bad = "[" + base64.b64encode(b"not-json").decode() + "]https://api.m-team.cc/x"
    try:
        parse_torrent_recipe(bad)
        assert False, "should raise"
    except ValueError as err:
        assert "配方" in str(err)
    bad2 = "[" + base64.b64encode(b'["list"]').decode() + "]https://api.m-team.cc/x"
    try:
        parse_torrent_recipe(bad2)
        assert False, "should raise"
    except ValueError:
        pass


def test_fetch_recipe_flow_post_token_then_get(tmp_path, monkeypatch):
    _module, plugin = _make_plugin(tmp_path)
    token = _token_recipe()
    calls = []
    responses = [
        _Resp(json.dumps({"code": 0, "data": "https://api.m-team.cc/api/rss/dlv2?sig=1"}).encode()),
        _Resp(BEN),
    ]
    _patch_opener(monkeypatch, responses, calls)
    assert plugin._fetch_torrent_bytes(_torrent(token)) == BEN
    assert len(calls) == 2
    first, second = calls
    assert first.get_method() == "POST"
    assert first.full_url == "https://api.m-team.cc/api/torrent/genDlToken?id=1314058"
    headers1 = {k.lower(): v for k, v in first.header_items()}
    assert headers1.get("x-api-key") == "SECRET-KEY"
    assert headers1.get("user-agent") == "UA"
    assert "cookie" not in headers1
    assert second.get_method() == "GET"
    assert second.full_url == "https://api.m-team.cc/api/rss/dlv2?sig=1"
    headers2 = {k.lower(): v for k, v in second.header_items()}
    assert "cookie" not in headers2  # 签名临时地址不带站点 cookie


def test_fetch_recipe_rejects_private_or_magnet_result(tmp_path, monkeypatch):
    _module, plugin = _make_plugin(tmp_path)
    for data, keyword in (("http://127.0.0.1/x", "换票未返回有效下载地址"),
                          ("magnet:?xt=urn:btih:" + "a" * 40, "磁力")):
        responses = [_Resp(json.dumps({"code": 0, "data": data}).encode())]
        _patch_opener(monkeypatch, responses)
        try:
            plugin._fetch_torrent_bytes(_torrent(_token_recipe()))
            assert False, "should raise"
        except ValueError as err:
            assert keyword in str(err)


def test_fetch_recipe_rejects_bad_json_and_failed_flag(tmp_path, monkeypatch):
    _module, plugin = _make_plugin(tmp_path)
    for body, keyword in ((b"<html>login</html>", "JSON"),
                          (json.dumps({"success": False, "data": None}).encode(), "拒绝")):
        responses = [_Resp(body)]
        _patch_opener(monkeypatch, responses)
        try:
            plugin._fetch_torrent_bytes(_torrent(_token_recipe()))
            assert False, "should raise"
        except ValueError as err:
            assert keyword in str(err)


def test_plain_enclosure_still_same_domain_and_cookie(tmp_path, monkeypatch):
    _module, plugin = _make_plugin(tmp_path)
    calls = []
    responses = [_Resp(BEN)]
    handlers = _patch_opener(monkeypatch, responses, calls)
    url = "https://pt.example.com/dl?id=1"
    assert plugin._fetch_torrent_bytes(_torrent(url)) == BEN
    headers = {k.lower(): v for k, v in calls[0].header_items()}
    assert headers.get("cookie") == "c=1"
    handler_cls = handlers[0]
    handler = handler_cls()
    req = urllib.request.Request(url)
    try:  # 跨域重定向仍拒绝
        handler.redirect_request(req, None, 302, "Found", {},
                                 "https://evil.com/x")
        assert False, "should raise"
    except ValueError as err:
        assert "重定向" in str(err)
    # 同域重定向放行
    redirected = handler.redirect_request(
        req, None, 302, "Found", {}, "https://pt.example.com/dl?id=2")
    assert redirected.full_url == "https://pt.example.com/dl?id=2"


def test_recipe_cross_domain_redirect_only_public(tmp_path, monkeypatch):
    _module, plugin = _make_plugin(tmp_path)
    handlers = _patch_opener(monkeypatch, [_Resp(BEN)])
    with plugin._open_torrent_url("https://api.m-team.cc/api/rss/dlv2?sig=1",
                                  {}, cross_redirect=True):
        pass
    handler = handlers[0]()
    req = urllib.request.Request("https://api.m-team.cc/api/rss/dlv2?sig=1")
    redirected = handler.redirect_request(
        req, None, 302, "Found", {}, "https://fr1.halomt.com/f?k=1")
    assert redirected.full_url == "https://fr1.halomt.com/f?k=1"
    try:
        handler.redirect_request(req, None, 302, "Found", {},
                                 "http://192.168.1.5/x")
        assert False, "should raise"
    except ValueError as err:
        assert "重定向" in str(err)
