"""v1.12.x 审计确认回归：qb.py 幂等 / 错误处理 / 安全解析。"""
import base64
import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
sys.path.insert(0, str(TESTS_DIR))

import qb as qbmod  # noqa: E402
from qb import QbClient, magnet_hash, validate_torrent_bytes  # noqa: E402
from test_audit_fixes import _make_plugin  # noqa: E402
from test_pack_select import (S0_S4, _FakePackClient, _pack_ctx)  # noqa: E402


HASH = "a" * 40
MAGNET = f"magnet:?xt=urn:btih:{HASH}"


def _magnet(h: str) -> str:
    return f"magnet:?xt=urn:btih:{h}"


class _Logs:
    def __init__(self):
        self.entries = []

    def _add(self, level, *args):
        self.entries.append((level, " ".join(str(a) for a in args)))

    def info(self, *args):
        self._add("info", *args)

    def warning(self, *args):
        self._add("warning", *args)

    def error(self, *args):
        self._add("error", *args)


def _info(name=b"test", value=b"i123e", pieces=None) -> bytes:
    out = b"d4:name" + str(len(name)).encode() + b":" + name
    out += b"6:length" + value
    if pieces is not None:
        out += b"6:pieces" + str(len(pieces)).encode() + b":" + pieces
    return out + b"e"


def _torrent(info: bytes) -> bytes:
    return b"d8:announce3:url4:info" + info + b"e"


# ---------- QB-F1：POST 成功但 info 持续 error ----------
def test_qb_f1_add_post_ok_info_errors_returns_hash(monkeypatch):
    monkeypatch.setattr(qbmod.time, "sleep", lambda _s: None)
    calls = []

    def transport(method, url, headers, body):
        calls.append(url)
        if url.endswith("/torrents/add"):
            return 200, {}, b"Ok."
        if "/torrents/info" in url:
            return 500, {}, b"info down"
        if "/torrents/delete" in url:
            return 200, {}, b""
        return 404, {}, b""

    client = QbClient("http://qb:8080", transport=transport)
    assert client.add_torrent(url=MAGNET) == HASH
    assert len([u for u in calls if u.endswith("/torrents/add")]) == 1
    assert not any(u.endswith("/torrents/delete") for u in calls)
    assert len([u for u in calls if "/torrents/info" in u]) >= 2


# ---------- QB-F2：Fails/已有任务幂等复用 ----------
def test_qb_f2_existing_precheck_and_fails_reconcile_idempotent():
    state = {"adds": 0, "info": 0, "present": True}

    def transport(method, url, headers, body):
        if url.endswith("/torrents/add"):
            state["adds"] += 1
            return 200, {}, b"Ok."
        if "/torrents/info" in url:
            state["info"] += 1
            if state["present"]:
                return 200, {}, json.dumps([{"hash": HASH}]).encode()
            return 200, {}, b"[]"
        return 404, {}, b""

    client = QbClient("http://qb:8080", transport=transport)
    # 加种前已存在：直接复用，不再 POST add
    assert client.add_torrent(url=MAGNET) == HASH
    assert state["adds"] == 0

    # POST 返回 Fails 但任务其实已创建：复查存在视为幂等成功
    state.update({"adds": 0, "info": 0, "present": False,
                  "post_add_present": True})

    def transport2(method, url, headers, body):
        if url.endswith("/torrents/add"):
            state["adds"] += 1
            state["present"] = True
            return 200, {}, b"Fails."
        if "/torrents/info" in url:
            state["info"] += 1
            return (200, {}, json.dumps([{"hash": HASH}]).encode()) \
                if state["present"] else (200, {}, b"[]")
        return 404, {}, b""

    client2 = QbClient("http://qb:8080", transport=transport2)
    assert client2.add_torrent(url=MAGNET) == HASH
    assert state["adds"] == 1 and state["info"] >= 2

    # Fails 且确认不存在才失败
    def transport3(method, url, headers, body):
        if url.endswith("/torrents/add"):
            return 200, {}, b"Fails."
        if "/torrents/info" in url:
            return 200, {}, b"[]"
        return 404, {}, b""

    assert QbClient("http://qb:8080", transport=transport3).add_torrent(
        url=MAGNET) is None


# ---------- QB-F3：错误与合法空列表区分，不删任务 ----------
def test_qb_f3_errors_return_none_and_empty_stays_list(monkeypatch):
    monkeypatch.setattr(qbmod.time, "sleep", lambda _s: None)
    mode = {"files": 500, "tag": 500, "info": 500}

    def transport(method, url, headers, body):
        if "/torrents/files" in url:
            if mode["files"] == 500:
                return 500, {}, b"err"
            return 200, {}, b"[]" if mode["files"] == 0 else json.dumps(
                [{"name": "a.mkv"}]).encode()
        if "tag=" in url:
            if mode["tag"] == 500:
                return 500, {}, b"err"
            return 200, {}, b"[]"
        return 404, {}, b""

    client = QbClient("http://qb:8080", transport=transport)
    assert client.torrent_files(HASH) is None
    assert client.find_by_tag("t") is None
    assert client.wait_torrent_files(HASH, retries=2, interval=0) is None
    mode.update({"files": 0, "tag": 0})
    assert client.torrent_files(HASH) == []
    assert client.wait_torrent_files(HASH, retries=2, interval=0) == []
    assert client.find_by_tag("t") == []


class _NoneFilesClient(_FakePackClient):
    def wait_torrent_files(self, info_hash, retries=5, interval=0.5):
        return None


def test_qb_f3_select_files_error_preserves_task(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_S4)
    plugin._resources[0]["include"] = ["花絮"]
    fake = _NoneFilesClient()
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], _pack_ctx()) is None
    assert fake.deleted == 0


# ---------- QB-F4：pause/resume 新旧端点回退 ----------
def test_qb_f4_pause_resume_fallback_to_stop_start():
    calls = []

    def transport(method, url, headers, body):
        calls.append(url)
        if url.endswith("/torrents/pause"):
            return 404, {}, b""
        if url.endswith("/torrents/resume"):
            return 405, {}, b""
        if url.endswith("/torrents/stop") or url.endswith("/torrents/start"):
            return 200, {}, b""
        return 404, {}, b""

    client = QbClient("http://qb:8080", transport=transport)
    client._cookie = "SID=1"
    assert client.pause_torrent(HASH) is True
    assert client.resume_torrent(HASH) is True
    assert any(u.endswith("/torrents/pause") for u in calls)
    assert any(u.endswith("/torrents/stop") for u in calls)
    assert any(u.endswith("/torrents/resume") for u in calls)
    assert any(u.endswith("/torrents/start") for u in calls)


def test_qb_f4_already_target_state_on_new_endpoint():
    for action, info_state, expected in (("pause", "stoppedUP", True),
                                          ("resume", "downloading", True)):
        calls = []

        def transport(method, url, headers, body):
            calls.append(url)
            if url.endswith("/torrents/pause") or url.endswith("/torrents/resume"):
                return 404, {}, b""
            if url.endswith("/torrents/stop") or url.endswith("/torrents/start"):
                return 400, {}, b"already"
            if "/torrents/info" in url:
                return 200, {}, json.dumps([{"hash": HASH,
                                             "state": info_state}]).encode()
            return 404, {}, b""

        client = QbClient("http://qb:8080", transport=transport)
        client._cookie = "SID=1"
        assert getattr(client, f"{action}_torrent")(HASH) is expected
        assert any("/torrents/info" in u for u in calls)


# ---------- QB-F6：delete 失败不得宣称已移除 ----------
def test_qb_f6_delete_failure_returns_none_and_logs_error(tmp_path):
    module, plugin = _make_plugin(tmp_path, search_contexts=None,
                                  specials=S0_S4)
    plugin._resources[0]["include"] = ["预告"]
    logs = _Logs()
    module.logger = logs

    class _DeleteFail(_FakePackClient):
        def delete_torrent(self, info_hash, delete_files=False):
            self.deleted += 1
            return False

    fake = _DeleteFail()
    plugin._qb_client = lambda res=None, downloader="": fake
    plugin._fetch_torrent_bytes = lambda torrent: b"torrent-bytes"
    assert plugin._download(plugin._resources[0], _pack_ctx()) is None
    assert fake.deleted == 1
    assert any(level == "error" and "删除 qB 任务失败" in msg
               for level, msg in logs.entries)


# ---------- QB-F7：magnet_hash 解析 ----------
def test_qb_f7_magnet_hash_percent_upper_base32_and_fake_dn():
    up = HASH.upper()
    assert magnet_hash(f"magnet:?xt=urn:btih:{up}") == HASH
    encoded = urllib.parse.quote(f"urn:btih:{up}", safe="")
    assert magnet_hash(f"magnet:?dn=1&xt={encoded}") == HASH
    b32 = base64.b32encode(bytes.fromhex(HASH)).decode()
    assert magnet_hash(f"magnet:?xt=URN:BTIH:{b32}") == HASH
    # dn 里的伪 xt 不得抢先命中
    tricky = (f"magnet:?dn={urllib.parse.quote('xt=urn:btih:' + 'b' * 40)}"
              f"&xt=urn:btih:{HASH}")
    assert magnet_hash(tricky) == HASH
    assert magnet_hash(f"magnet:?xt=urn:btih:{'g' * 40}") is None
    assert magnet_hash(f"magnet:?xt=urn:btih:{'1' * 32}") is None


# ---------- QB-F8：bencode 严格校验 ----------
def test_qb_f8_bencode_strict_integer_and_info_fields():
    assert validate_torrent_bytes(_torrent(
        _info(pieces=b"x" * 20))) is True
    assert validate_torrent_bytes(_torrent(_info(pieces=b"abc"))) is False
    assert validate_torrent_bytes(_torrent(_info(value=b"i01e"))) is False
    assert validate_torrent_bytes(_torrent(_info(value=b"i--1e"))) is False
    assert validate_torrent_bytes(_torrent(_info(value=b"i-1e"))) is False
    assert validate_torrent_bytes(_torrent(_info(name=b""))) is False
    # 缺少 length/files / name
    assert validate_torrent_bytes(_torrent(b"d4:name4:teste")) is False
    assert validate_torrent_bytes(_torrent(b"d6:lengthi1ee")) is False
    # 兼容旧测试样本（无 pieces）
    assert validate_torrent_bytes(
        b"d8:announce3:url4:infod4:name4:test6:lengthi123eee") is True


# ---------- QB-F9：info 返回非 list ----------
def test_qb_f9_torrent_info_non_list_is_error():
    body = {"raw": b"[]"}

    def transport(method, url, headers, body_bytes):
        return 200, {}, body["raw"]

    client = QbClient("http://qb:8080", transport=transport)
    client._cookie = "SID=1"
    for raw, expected in ((b"[]", "missing"), (b"{}", "error"),
                          (b"null", "error"),
                          (b'[{"hash": "x"}]', "ok"),
                          (b'[1]', "error")):
        body["raw"] = raw
        state, _ = client.torrent_info_result(HASH)
        assert state == expected, raw


# ---------- QB-F10：login cookie 大小写/多值 ----------
def test_qb_f10_login_cookie_parsing_and_validation():
    def transport(method, url, headers, body_bytes):
        if url.endswith("/auth/login"):
            return 200, {"set-cookie": ["A=1; path=/", "B=2; path=/"],
                         "SET-COOKIE": "C=3; path=/"}, b"Ok."
        return 200, {}, b""

    client = QbClient("http://qb:8080", "u", "p", transport=transport)
    assert client.login() is True
    assert "A=1" in client._cookie and "B=2" in client._cookie
    assert "C=3" in client._cookie

    def empty_no_cookie(method, url, headers, body_bytes):
        return 200, {}, b""

    assert QbClient("http://qb:8080", "u", "p",
                    transport=empty_no_cookie).login() is False

    def empty_with_cookie(method, url, headers, body_bytes):
        return 200, {"Set-Cookie": "SID=9; path=/"}, b""

    c3 = QbClient("http://qb:8080", "u", "p", transport=empty_with_cookie)
    assert c3.login() is True and "SID=9" in c3._cookie

    def fails_body(method, url, headers, body_bytes):
        return 200, {"Set-Cookie": "SID=9; path=/"}, b"Fails."

    assert QbClient("http://qb:8080", "u", "p",
                    transport=fails_body).login() is False
    assert QbClient("http://qb:8080", "u", "p",
                    transport=lambda *a: (200, {}, b"Ok.")).login() is True


# ---------- QB-F11：set_file_priority 空 ids / 回读校验 ----------
def test_qb_f11_set_file_priority_validates_readback():
    state = {"files": [{"id": 0, "name": "a.mkv", "priority": 1},
                       {"id": 1, "name": "b.mkv", "priority": 1}],
             "apply": True, "post_status": 200, "posts": 0}

    def transport(method, url, headers, body_bytes):
        if "/torrents/filePrio" in url:
            state["posts"] += 1
            params = urllib.parse.parse_qs((body_bytes or b"").decode())
            if state["apply"]:
                for fid in (params.get("id") or [""])[0].split("|"):
                    if fid:
                        for f in state["files"]:
                            if str(f["id"]) == fid:
                                f["priority"] = int(params["priority"][0])
            return state["post_status"], {}, b""
        if "/torrents/files" in url:
            return 200, {}, json.dumps(state["files"]).encode()
        return 404, {}, b""

    client = QbClient("http://qb:8080", transport=transport)
    client._cookie = "SID=1"
    assert client.set_file_priority(HASH, [], 1) is False
    assert state["posts"] == 0
    assert client.set_file_priority(HASH, [0], 0) is True
    assert client.set_file_priority(HASH, [1], 1) is True
    assert state["files"][1]["priority"] == 1
    assert state["files"][0]["priority"] == 0
    # 回读仍为旧值 -> 失败
    state["apply"] = False
    state["files"][0]["priority"] = 0
    state["files"][1]["priority"] = 0
    assert client.set_file_priority(HASH, [1], 1) is False
    # 非目标优先级异常 -> 失败
    state["apply"] = True
    state["files"] = [{"id": 0, "name": "a.mkv", "priority": 1},
                      {"id": 1, "name": "b.mkv", "priority": 1}]
    state["post_status"] = 500
    assert client.set_file_priority(HASH, [1], 1) is False
    state["post_status"] = 200
    assert client.set_file_priority(HASH, [1], 2) is False


# ---------- QB-F12：is_complete 状态与数值安全 ----------
def test_qb_f12_is_complete_states_and_numeric_safety():
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": 1.0, "amount_left": 0}) is True
    assert QbClient.is_complete({"state": "pausedUP"}) is True
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": 1, "amount_left": None}) is True
    assert QbClient.is_complete(
        {"state": "checkingDL", "progress": 1, "amount_left": 0}) is False
    assert QbClient.is_complete(
        {"state": "moving", "progress": 1, "amount_left": 0}) is False
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": "abc", "amount_left": 0}) is False
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": 1, "amount_left": "abc"}) is False
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": 0.5, "amount_left": 0}) is False
    assert QbClient.is_complete(
        {"state": "stalledUP", "progress": 1, "amount_left": 5}) is False
    assert QbClient.is_complete(None) is False
