import hashlib
import json
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] /
"plugins.v3" / "varietyresourcemanager"))
from qb import QbClient, magnet_hash, torrent_hash

INFO = b"d4:name4:test6:lengthi123ee"
TORRENT = b"d8:announce3:url4:info" + INFO + b"e"
HASH = hashlib.sha1(INFO).hexdigest()


class FakeQb:
    def __init__(self):
        self.calls = []
        self.added = False

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if url.endswith("/api/v2/auth/login"):
            return 200, {"Set-Cookie": "SID=abc; path=/"}, b"Ok."
        if url.endswith("/api/v2/torrents/add"):
            self.added = True
            return 200, {}, b"Ok."
        if "/api/v2/torrents/info?hashes=" in url:
            if not self.added:
                return 200, {}, b"[]"
            return 200, {}, json.dumps([{
                "hash": HASH, "progress": 1.0, "state": "stalledUP",
                "amount_left": 0, "save_path": "/dl/现在就出发",
                "content_path": "/dl/现在就出发/a.mkv", "name": "a.mkv"}]).encode()
        if "/api/v2/torrents/files" in url:
            return 200, {}, json.dumps(
                [{"name": "a.mkv"}, {"name": "readme.txt"}]).encode()
        return 404, {}, b""


def test_magnet_and_torrent_hash():
    assert magnet_hash(f"magnet:?xt=urn:btih:{HASH.upper()}") == HASH
    assert torrent_hash(TORRENT) == HASH
    assert torrent_hash(b"not a torrent") is None


def test_add_magnet_with_tag_category():
    fake = FakeQb()
    client = QbClient("http://qb:8080", "u", "p", transport=fake)
    result = client.add_torrent(url=f"magnet:?xt=urn:btih:{HASH}",
                                save_path="/dl/现在就出发",
                                category="综艺衍生", tags="VarietyResourceManager")
    assert result == HASH
    add = [c for c in fake.calls if c[1].endswith("/torrents/add")][0]
    params = urllib.parse.parse_qs(add[3].decode())
    assert params["savepath"] == ["/dl/现在就出发"]
    assert params["category"] == ["综艺衍生"]
    assert params["tags"] == ["VarietyResourceManager"]
    assert add[2]["Cookie"] == "SID=abc"


def test_add_torrent_bytes_no_tag():
    fake = FakeQb()
    client = QbClient("http://qb:8080", transport=fake)  # 免登录
    assert client.add_torrent(content=TORRENT, save_path="/dl") == HASH
    add = [c for c in fake.calls if c[1].endswith("/torrents/add")][0]
    assert b"multipart/form-data" in add[2]["Content-Type"].encode()
    assert TORRENT in add[3]
    assert b"tags" not in add[3]


def test_add_torrent_waits_for_info_visibility(monkeypatch):
    """暂停加种后任务延迟可见：轮询到出现再返回 hash，不误报加种失败。"""
    import qb as qbmod
    monkeypatch.setattr(qbmod.time, "sleep", lambda _s: None)
    calls = []

    def fake(method, url, headers, body):
        calls.append((method, url, headers, body))
        if url.endswith("/api/v2/auth/login"):
            return 200, {"Set-Cookie": "SID=abc; path=/"}, b"Ok."
        if url.endswith("/api/v2/torrents/add"):
            return 200, {}, b"Ok."
        if "/api/v2/torrents/info?hashes=" in url:
            seen = len([c for c in calls if "/torrents/info?hashes=" in c[1]])
            if seen < 3:
                return 200, {}, b"[]"
            return 200, {}, json.dumps([{"hash": HASH, "state": "pausedDL"}]).encode()
        return 404, {}, b""

    client = QbClient("http://qb:8080", "u", "p", transport=fake)
    assert client.add_torrent(content=TORRENT, save_path="/dl",
                              paused=True) == HASH
    assert len([c for c in calls if "/torrents/info?hashes=" in c[1]]) == 3
    add = [c for c in calls if c[1].endswith("/torrents/add")][0]
    assert b'name="paused"' in add[3] and b'name="stopped"' in add[3]


def test_add_torrent_gives_up_when_never_visible(monkeypatch):
    import qb as qbmod
    monkeypatch.setattr(qbmod.time, "sleep", lambda _s: None)

    def fake(method, url, headers, body):
        if url.endswith("/api/v2/auth/login"):
            return 200, {"Set-Cookie": "SID=abc; path=/"}, b"Ok."
        if url.endswith("/api/v2/torrents/add"):
            return 200, {}, b"Ok."
        if "/api/v2/torrents/info?hashes=" in url:
            return 200, {}, b"[]"
        return 404, {}, b""

    client = QbClient("http://qb:8080", "u", "p", transport=fake)
    assert client.add_torrent(content=TORRENT, save_path="/dl") is None


def test_poll_complete_and_files():
    fake = FakeQb()
    fake.added = True
    client = QbClient("http://qb:8080", "u", "p", transport=fake)
    info = client.torrent_info(HASH)
    assert QbClient.is_complete(info)
    assert not QbClient.is_complete({"progress": 0.5, "state": "downloading",
                                     "amount_left": 10})
    assert [f["name"] for f in client.torrent_files(HASH)] == ["a.mkv", "readme.txt"]
