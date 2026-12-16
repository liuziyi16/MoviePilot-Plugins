"""qBittorrent Web API 直连客户端（绕开 MP 下载链/下载历史）。

只用标准库 urllib。凭据仅进程内使用，绝不记录/持久化。
transport 可注入以便单测 mock：callable(method, url, headers, body_bytes)
-> (status, headers_dict, body_bytes)。
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import urllib.request
import uuid
from typing import Callable, Optional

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


def magnet_hash(url: str) -> Optional[str]:
    m = re.search(r"xt=urn:btih:([0-9a-fA-F]{40}|[2-7a-zA-Z]{32})", url or "")
    if not m:
        return None
    value = m.group(1)
    if len(value) == 32:  # base32
        import base64
        return base64.b32decode(value.upper()).hex()
    return value.lower()


def torrent_hash(content: bytes) -> Optional[str]:
    """解析 .torrent bencode 中 info 字典的原始字节算 SHA1。"""
    try:
        idx = content.index(b"4:info") + len(b"4:info")
        end = _bencode_end(content, idx)
        return hashlib.sha1(content[idx:end]).hexdigest()
    except (ValueError, IndexError):
        return None


def _bencode_end(data: bytes, pos: int) -> int:
    token = data[pos:pos + 1]
    if token == b"i":
        return data.index(b"e", pos) + 1
    if token in (b"l", b"d"):
        pos += 1
        while data[pos:pos + 1] != b"e":
            pos = _bencode_end(data, pos)
        return pos + 1
    colon = data.index(b":", pos)
    length = int(data[pos:colon])
    return colon + 1 + length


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

    # ---------- 种子 ----------
    def add_torrent(self, *, url: str = "", content: bytes = b"",
                    save_path: str = "", category: str = "",
                    tags: str = "") -> Optional[str]:
        """加种，返回 infohash（解析不出返回空串，失败返回 None）。"""
        if not self._ensure_login():
            return None
        data = {"savepath": save_path, "autoTMM": "false"}
        if category:
            data["category"] = category
        if tags:
            data["tags"] = tags
        if content:
            status, _ = self._request(
                "POST", "/api/v2/torrents/add", data,
                files={"torrents": ("task.torrent", content)})
            info_hash = torrent_hash(content) or ""
        elif url:
            data["urls"] = url
            status, _ = self._request("POST", "/api/v2/torrents/add", data)
            info_hash = magnet_hash(url) or ""
        else:
            return None
        if status not in (200, 202):
            return None
        return info_hash

    def torrent_info(self, info_hash: str) -> Optional[dict]:
        if not self._ensure_login():
            return None
        status, body = self._request(
            "GET", "/api/v2/torrents/info?hashes="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return None
        return items[0] if items else None

    def find_by_tag(self, tag: str) -> list[dict]:
        if not self._ensure_login():
            return []
        status, body = self._request(
            "GET", "/api/v2/torrents/info?tag=" + urllib.parse.quote(tag))
        if status != 200:
            return []
        try:
            return json.loads(body or b"[]")
        except ValueError:
            return []

    def torrent_files(self, info_hash: str) -> list[dict]:
        if not self._ensure_login():
            return []
        status, body = self._request(
            "GET", "/api/v2/torrents/files?hash="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return []
        try:
            return json.loads(body or b"[]")
        except ValueError:
            return []

    @staticmethod
    def is_complete(info: dict) -> bool:
        if not info:
            return False
        if float(info.get("progress") or 0) >= 1.0:
            return True
        return (info.get("state") in COMPLETE_STATES
                and int(info.get("amount_left") or 0) == 0)
