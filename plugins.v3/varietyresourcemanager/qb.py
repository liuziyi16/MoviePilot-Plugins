"""qBittorrent Web API 直连客户端（绕开 MP 下载链/下载历史）。

只用标准库 urllib。凭据仅进程内使用，绝不记录/持久化。
transport 可注入以便单测 mock：callable(method, url, headers, body_bytes)
-> (status, headers_dict, body_bytes)。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse
import urllib.request
import uuid
from typing import Callable, Iterable, Optional

Transport = Callable[[str, str, dict, Optional[bytes]],
                     tuple[int, dict, bytes]]

COMPLETE_STATES = {"uploading", "stalledUP", "queuedUP", "pausedUP",
                   "forcedUP", "checkingUP"}


def _urllib_transport(method: str, url: str, headers: dict,
                      body: Optional[bytes]) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers or {}), err.read()
    except (urllib.error.URLError, OSError):
        # H3：网络抖动返回 status=0 表示「请求失败」，与 404/不存在区分
        return 0, {}, b""


def magnet_hash(url: str) -> Optional[str]:
    m = re.search(r"xt=urn:btih:([0-9a-fA-F]{40}|[2-7a-zA-Z]{32})", url or "")
    if not m:
        return None
    value = m.group(1)
    if len(value) == 32:  # base32
        import base64
        return base64.b32decode(value.upper()).hex()
    return value.lower()


_BENCODE_MAX_DEPTH = 100


def _bencode_end(data: bytes, pos: int, depth: int = 0) -> int:
    """bencode 值结束位置；深度/长度有界，恶意种子不爆栈（M6）。"""
    if depth > _BENCODE_MAX_DEPTH or pos >= len(data):
        raise ValueError("bencode 结构异常")
    token = data[pos:pos + 1]
    if token == b"i":
        return data.index(b"e", pos) + 1
    if token in (b"l", b"d"):
        pos += 1
        while data[pos:pos + 1] != b"e":
            if pos >= len(data):
                raise ValueError("bencode 未闭合")
            pos = _bencode_end(data, pos, depth + 1)
        return pos + 1
    colon = data.index(b":", pos)
    length = int(data[pos:colon])
    if length < 0 or colon + 1 + length > len(data):
        raise ValueError("bencode 字符串越界")
    return colon + 1 + length


def _torrent_info_span(content: bytes) -> Optional[tuple[int, int]]:
    """正经解析顶层 dict 取 info 原始字节区间（M6）。

    不再找首个 b"4:info" 字面量（announce URL 里可能先出现）。
    """
    try:
        if not content.startswith(b"d"):
            return None
        pos = 1
        while content[pos:pos + 1] != b"e":
            key_end = _bencode_end(content, pos)
            colon = content.index(b":", pos)
            key = content[colon + 1:key_end]
            value_end = _bencode_end(content, key_end)
            if key == b"info":
                if content[key_end:key_end + 1] != b"d":
                    return None
                return key_end, value_end
            pos = value_end
        return None
    except (ValueError, IndexError, RecursionError):
        return None


def validate_torrent_bytes(content: bytes) -> bool:
    """种子文件结构校验（H6）：顶层 dict 且含 info dict。"""
    return _torrent_info_span(content or b"") is not None


def torrent_hash(content: bytes) -> Optional[str]:
    """解析 .torrent bencode 中 info 字典的原始字节算 SHA1。"""
    span = _torrent_info_span(content or b"")
    if not span:
        return None
    return hashlib.sha1(content[span[0]:span[1]]).hexdigest()


class QbClient:
    def __init__(self, base_url: str, username: str = "", password: str = "",
                 transport: Optional[Transport] = None):
        self.base = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.transport = transport or _urllib_transport
        self._cookie = ""

    # ---------- 基础 ----------
    def _request(self, method: str, path: str, data: Optional[dict] = None,
                 files: Optional[dict] = None) -> tuple[int, bytes]:
        headers = {"Referer": self.base}
        if self._cookie:
            headers["Cookie"] = self._cookie
        body = None
        if files is not None:
            boundary = uuid.uuid4().hex
            chunks = []
            for key, value in (data or {}).items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{key}"\r\n\r\n{value}\r\n'.encode())
            for key, (filename, content) in files.items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; "
                    f'name="{key}"; filename="{filename}"\r\n'
                    "Content-Type: application/x-bittorrent\r\n\r\n".encode()
                    + content + b"\r\n")
            chunks.append(f"--{boundary}--\r\n".encode())
            body = b"".join(chunks)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        status, resp_headers, resp_body = self.transport(
            method, f"{self.base}{path}", headers, body)
        set_cookie = resp_headers.get("Set-Cookie") or resp_headers.get("set-cookie")
        if set_cookie:
            self._cookie = set_cookie.split(";")[0]
        return status, resp_body

    def login(self) -> bool:
        if not self.username:
            return True  # 免登录（本地/白名单）
        status, body = self._request(
            "POST", "/api/v2/auth/login",
            {"username": self.username, "password": self.password})
        return status == 200 and body.strip() in (b"Ok.", b"")

    def _ensure_login(self) -> bool:
        return bool(self._cookie) or self.login()

    def _authed_request(self, method: str, path: str,
                        data: Optional[dict] = None,
                        files: Optional[dict] = None) -> tuple[int, bytes]:
        """带会话的请求（H3）：403 视为 cookie 过期，清掉重登录重试一次。"""
        if not self._ensure_login():
            return 0, b""
        status, body = self._request(method, path, data, files)
        if status == 403 and self.username:
            self._cookie = ""
            if self.login():
                status, body = self._request(method, path, data, files)
        return status, body

    # ---------- 种子 ----------
    def add_torrent(self, *, url: str = "", content: bytes = b"",
                    save_path: str = "", category: str = "",
                    tags: str = "", paused: bool = False) -> Optional[str]:
        """加种，返回 infohash（解析不出返回空串，失败返回 None）。

        M5：qB 200 + "Fails." 也是失败；已知 hash 时加种后查 info
        确认任务存在（查不到且非请求错误 → 视为加种失败，可重试）。
        v1.9.2：paused=True 以暂停状态加种，便于先选文件再启动（同 MP）。
        """
        data = {"savepath": save_path, "autoTMM": "false"}
        if category:
            data["category"] = category
        if tags:
            data["tags"] = tags
        if paused:
            # 同时发新旧字段：qB 4.x 认 paused，5.x 改叫 stopped
            data["paused"] = "true"
            data["stopped"] = "true"
        if content:
            status, body = self._authed_request(
                "POST", "/api/v2/torrents/add", data,
                files={"torrents": ("task.torrent", content)})
            info_hash = torrent_hash(content) or ""
        elif url:
            data["urls"] = url
            status, body = self._authed_request(
                "POST", "/api/v2/torrents/add", data)
            info_hash = magnet_hash(url) or ""
        else:
            return None
        if status not in (200, 202) or body.strip().startswith(b"Fails"):
            return None
        if info_hash:
            # 加种成功后任务可能延迟出现在 torrents/info（实测暂停加种要等
            # 数秒才查得到）：轮询确认，避免把已加进去的任务当失败又留孤儿
            state = "missing"
            for _ in range(10):
                state, _ = self.torrent_info_result(info_hash)
                if state != "missing":
                    break
                time.sleep(0.5)
            if state != "ok":
                return None
        return info_hash

    def torrent_info_result(self, info_hash: str) -> tuple[str, Optional[dict]]:
        """区分 ok/missing/error（H3）：请求失败不再误判种子已删除。"""
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/info?hashes="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return "error", None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return "error", None
        if not items:
            return "missing", None
        return "ok", items[0]

    def torrent_info(self, info_hash: str) -> Optional[dict]:
        return self.torrent_info_result(info_hash)[1]

    def find_by_tag(self, tag: str) -> list[dict]:
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/info?tag=" + urllib.parse.quote(tag))
        if status != 200:
            return []
        try:
            return json.loads(body or b"[]")
        except ValueError:
            return []

    def torrent_files(self, info_hash: str) -> list[dict]:
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/files?hash="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return []
        try:
            return json.loads(body or b"[]")
        except ValueError:
            return []

    # ---------- 选文件（v1.9.2，参考 MP 下载链的暂停加种→设优先级→启动） ----------
    def wait_torrent_files(self, info_hash: str, retries: int = 5,
                           interval: float = 0.5) -> list[dict]:
        """加种后文件清单可能延迟生成：轮询直到非空或次数用尽。"""
        for attempt in range(max(1, retries)):
            files = self.torrent_files(info_hash)
            if files:
                return files
            if attempt + 1 < retries:
                time.sleep(interval)
        return []

    def set_file_priority(self, info_hash: str, file_ids: Iterable[int],
                          priority: int) -> bool:
        """批量设文件优先级（0=不下载，1=正常）。qB 要求多 id 用 | 分隔。"""
        ids = "|".join(str(i) for i in file_ids)
        if not ids:
            return True
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/filePrio",
            {"hash": info_hash, "id": ids, "priority": str(priority)})
        return status == 200

    def pause_torrent(self, info_hash: str) -> bool:
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/pause", {"hashes": info_hash})
        return status == 200

    def resume_torrent(self, info_hash: str) -> bool:
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/resume", {"hashes": info_hash})
        return status == 200

    def delete_torrent(self, info_hash: str, delete_files: bool = False) -> bool:
        """移除任务；默认不删本地文件（与 MP 删除纪律一致）。"""
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/delete",
            {"hashes": info_hash,
             "deleteFiles": "true" if delete_files else "false"})
        return status == 200

    @staticmethod
    def is_complete(info: dict) -> bool:
        if not info:
            return False
        if float(info.get("progress") or 0) >= 1.0:
            return True
        return (info.get("state") in COMPLETE_STATES
                and int(info.get("amount_left") or 0) == 0)
