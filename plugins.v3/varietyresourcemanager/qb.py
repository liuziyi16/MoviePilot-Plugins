"""qBittorrent Web API 直连客户端（绕开 MP 下载链/下载历史）。

只用标准库 urllib。凭据仅进程内使用，绝不记录/持久化。
transport 可注入以便单测 mock：callable(method, url, headers, body_bytes)
-> (status, headers_dict, body_bytes)。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
import urllib.parse
import urllib.request
import uuid
from typing import Callable, Iterable, Optional

Transport = Callable[[str, str, dict, Optional[bytes]],
                     tuple[int, dict, bytes]]

LOGGER = logging.getLogger(__name__)

# 明确允许判完成的 state（checkingUP 等校验态不算完成）
COMPLETE_STATES = {"uploading", "stalledUP", "queuedUP", "pausedUP",
                   "forcedUP"}


def _to_number(value, *, integer: bool = False):
    """安全数值转换：None/布尔/非数字返回 None，不抛异常。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if integer:
        try:
            return int(number)
        except (TypeError, ValueError, OverflowError):
            return None
    return number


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
    """解析 magnet xt=urn:btih（percent 编码/大小写/base32；忽略 dn 等参数）。"""
    if not isinstance(url, str) or not url.strip().lower().startswith("magnet:"):
        return None
    try:
        query = urllib.parse.urlsplit(url).query
    except ValueError:
        return None
    for part in query.split("&"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = urllib.parse.unquote(key).strip().lower()
        if key != "xt":
            continue
        value = urllib.parse.unquote(value).strip()
        m = re.fullmatch(r"(?i)urn:btih:([0-9a-f]{40}|[2-7a-z]{32})",
                         value)
        if not m:
            continue
        raw = m.group(1)
        if len(raw) == 40:
            return raw.lower()
        try:
            return base64.b32decode(raw.upper()).hex()
        except Exception:  # noqa: BLE001
            return None
    return None


_BENCODE_MAX_DEPTH = 100


def _bencode_end(data: bytes, pos: int, depth: int = 0) -> int:
    """bencode 值结束位置；深度/长度有界，恶意种子不爆栈（M6）。"""
    if depth > _BENCODE_MAX_DEPTH or pos >= len(data):
        raise ValueError("bencode 结构异常")
    token = data[pos:pos + 1]
    if token == b"i":
        end = data.find(b"e", pos + 1)
        if end < 0:
            raise ValueError("bencode 整数未闭合")
        number = data[pos + 1:end]
        if not re.fullmatch(rb"0|-?[1-9]\d*", number):
            raise ValueError("bencode 整数非法")
        return end + 1
    if token in (b"l", b"d"):
        pos += 1
        while True:
            if pos >= len(data):
                raise ValueError("bencode 未闭合")
            if data[pos:pos + 1] == b"e":
                return pos + 1
            pos = _bencode_end(data, pos, depth + 1)
    if not token.isdigit():
        raise ValueError("bencode 类型非法")
    colon = data.find(b":", pos)
    if colon < 0:
        raise ValueError("bencode 字符串长度缺失")
    raw_length = data[pos:colon]
    if not raw_length.isdigit():
        raise ValueError("bencode 字符串长度非法")
    length = int(raw_length)
    if length < 0 or colon + 1 + length > len(data):
        raise ValueError("bencode 字符串越界")
    return colon + 1 + length


def _bencode_dict_fields(data: bytes, start: int,
                         end: int) -> Optional[dict]:
    """解析 bencode 顶层 dict，返回 key -> (value_start, value_end)。"""
    if data[start:start + 1] != b"d" or data[end - 1:end] != b"e":
        return None
    fields: dict = {}
    pos = start + 1
    try:
        while pos < end - 1:
            if not data[pos:pos + 1].isdigit():
                return None
            key_end = _bencode_end(data, pos)
            colon = data.find(b":", pos)
            if colon < 0 or colon >= key_end:
                return None
            key = data[colon + 1:key_end]
            value_start = key_end
            value_end = _bencode_end(data, value_start)
            if value_end > end - 1:
                return None
            fields.setdefault(key, (value_start, value_end))
            pos = value_end
        if pos != end - 1:
            return None
        return fields
    except (ValueError, IndexError):
        return None


def _bencode_string_len(data: bytes, start: int, end: int) -> Optional[int]:
    if not data[start:start + 1].isdigit():
        return None
    colon = data.find(b":", start)
    if colon < 0 or colon >= end:
        return None
    raw_len = data[start:colon]
    if not raw_len.isdigit():
        return None
    length = int(raw_len)
    if colon + 1 + length != end:
        return None
    return length


def _bencode_int(data: bytes, start: int, end: int) -> Optional[int]:
    if data[start:start + 1] != b"i" or data[end - 1:end] != b"e":
        return None
    raw = data[start + 1:end - 1]
    if not re.fullmatch(rb"0|-?[1-9]\d*", raw):
        return None
    try:
        return int(raw)
    except ValueError:
        return None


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
    """种子文件结构校验（H6/F8）：顶层 dict，info 含 name 与 length/files，
    pieces 若存在必须是合法的字节串（兼容缺少 pieces 的简化测试样本）。"""
    span = _torrent_info_span(content or b"")
    if not span:
        return False
    start, end = span
    fields = _bencode_dict_fields(content, start, end)
    if not fields:
        return False
    name = fields.get(b"name")
    if not name:
        return False
    name_len = _bencode_string_len(content, *name)
    if not name_len or name_len <= 0:
        return False
    pieces = fields.get(b"pieces")
    if pieces is not None:
        pieces_len = _bencode_string_len(content, *pieces)
        if pieces_len is None or pieces_len % 20 != 0:
            return False
    length = fields.get(b"length")
    if length is not None:
        value = _bencode_int(content, *length)
        return value is not None and value >= 0
    files = fields.get(b"files")
    if files is None:
        return False
    vs, ve = files
    if content[vs:vs + 1] != b"l" or ve - vs <= 2:
        return False
    return True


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
        cookies = self._header_cookies(resp_headers)
        if cookies:
            jar: dict[str, str] = {}
            for part in self._cookie.split(";"):
                if "=" in part:
                    cname, cvalue = part.split("=", 1)
                    if cname.strip():
                        jar[cname.strip()] = cvalue.strip()
            for cname, cvalue in cookies:
                jar[cname] = cvalue
            self._cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
        return status, resp_body

    @staticmethod
    def _header_cookies(headers: dict) -> list[tuple[str, str]]:
        """大小写不敏感读取 Set-Cookie；支持多值/列表并累积。"""
        raw_values: list[str] = []
        for key, value in (headers or {}).items():
            if str(key).lower() != "set-cookie" or value is None:
                continue
            values = value if isinstance(value, (list, tuple)) else [value]
            for item in values:
                raw_values.extend(
                    line for line in str(item).splitlines() if line.strip())
        cookies: list[tuple[str, str]] = []
        for raw in raw_values:
            first = raw.split(";", 1)[0].strip()
            if "=" not in first:
                continue
            name, value = first.split("=", 1)
            if name.strip():
                cookies.append((name.strip(), value.strip()))
        return cookies

    def login(self) -> bool:
        if not self.username:
            return True  # 免登录（本地/白名单）
        status, body = self._request(
            "POST", "/api/v2/auth/login",
            {"username": self.username, "password": self.password})
        if status != 200:
            return False
        text = (body or b"").strip()
        if text == b"Ok.":
            return True
        # 空 body 只有确实拿到会话 cookie 才算成功
        return not text and bool(self._cookie)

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

        M5/F2：已知 hash 时加种前先查 info，已存在直接复用；收到 Fails
        或失败后按 hash 复查一次，存在视为幂等成功，只有确认不存在才失败。
        F1：POST 成功但 info 轮询持续 error 时用已知 hash 对账返回，不静默
        留孤儿；持续 missing 则尝试清理已创建任务。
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
        files = None
        if content:
            info_hash = torrent_hash(content) or ""
            files = {"torrents": ("task.torrent", content)}
        elif url:
            data["urls"] = url
            info_hash = magnet_hash(url) or ""
        else:
            return None
        if info_hash:
            pre_state, _ = self.torrent_info_result(info_hash)
            if pre_state == "ok":
                return info_hash
        status, body = self._authed_request(
            "POST", "/api/v2/torrents/add", data, files=files)
        body_text = (body or b"").strip()
        accepted = status in (200, 202) and not body_text.startswith(b"Fails")
        if not accepted:
            if info_hash:
                state, _ = self.torrent_info_result(info_hash)
                if state == "ok":
                    return info_hash
            return None
        if not info_hash:
            return ""
        # 加种成功后任务可能延迟出现在 torrents/info（实测暂停加种要等
        # 数秒才查得到）：轮询确认，区分 error / missing。
        state = "missing"
        for attempt in range(10):
            state, _ = self.torrent_info_result(info_hash)
            if state == "ok":
                return info_hash
            if attempt + 1 < 10:
                time.sleep(0.5)
        if state == "error":
            # POST 已成功且已知 hash：info 端点临时不可用，返回 hash 交由
            # 调用方后续轮询对账，避免当失败重复加种留下孤儿。
            LOGGER.warning("qB 加种后 info 轮询持续错误，按已接受 hash 返回对账")
            return info_hash
        # 持续确认任务不存在：清理 POST 可能留下的隐藏任务，避免孤儿
        if not self.delete_torrent(info_hash):
            LOGGER.warning("qB 加种未见到任务，清理尝试失败：%s", info_hash)
        return None

    def torrent_info_result(self, info_hash: str) -> tuple[str, Optional[dict]]:
        """区分 ok/missing/error（H3/F9）：请求失败不误判种子已删除。"""
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/info?hashes="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return "error", None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return "error", None
        if not isinstance(items, list):
            return "error", None
        if not items:
            return "missing", None
        if not isinstance(items[0], dict):
            return "error", None
        return "ok", items[0]

    def torrent_info(self, info_hash: str) -> Optional[dict]:
        return self.torrent_info_result(info_hash)[1]

    def find_by_tag(self, tag: str) -> Optional[list[dict]]:
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/info?tag=" + urllib.parse.quote(tag))
        if status != 200:
            return None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return None
        return items if isinstance(items, list) else None

    def list_torrents(self) -> Optional[list[dict]]:
        """列出全部种子（只读，复用 _authed_request；失败返回 None）。"""
        status, body = self._authed_request("GET", "/api/v2/torrents/info")
        if status != 200:
            return None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return None
        return items if isinstance(items, list) else None

    def torrent_files(self, info_hash: str) -> Optional[list[dict]]:
        status, body = self._authed_request(
            "GET", "/api/v2/torrents/files?hash="
            + urllib.parse.quote(info_hash))
        if status != 200:
            return None
        try:
            items = json.loads(body or b"[]")
        except ValueError:
            return None
        return items if isinstance(items, list) else None

    # ---------- 选文件（v1.9.2，参考 MP 下载链的暂停加种→设优先级→启动） ----------
    def wait_torrent_files(self, info_hash: str, retries: int = 5,
                           interval: float = 0.5) -> Optional[list[dict]]:
        """轮询文件清单；API 错误返回 None，成功但空返回 []。"""
        last_error = False
        for attempt in range(max(1, retries)):
            files = self.torrent_files(info_hash)
            if files is None:
                last_error = True
            else:
                last_error = False
                if files:
                    return files
            if attempt + 1 < retries:
                time.sleep(interval)
        return None if last_error else []

    def set_file_priority(self, info_hash: str, file_ids: Iterable[int],
                          priority: int) -> bool:
        """批量设文件优先级（0=不下载，1=正常），设置后回读校验生效。"""
        ids_list: list[int] = []
        for value in file_ids or []:
            try:
                ids_list.append(int(value))
            except (TypeError, ValueError):
                return False
        if not ids_list:
            return False
        try:
            priority_num = int(priority)
        except (TypeError, ValueError):
            return False
        if priority_num not in (0, 1):
            return False
        ids = "|".join(str(i) for i in ids_list)
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/filePrio",
            {"hash": info_hash, "id": ids, "priority": str(priority_num)})
        if status not in (200, 202):
            return False
        files = self.torrent_files(info_hash)
        if not files:
            return False
        priorities: dict[int, int] = {}
        for idx, item in enumerate(files):
            if not isinstance(item, dict):
                return False
            fid = item.get("index", item.get("id", idx))
            try:
                fid = int(fid)
            except (TypeError, ValueError):
                continue
            prio = _to_number(item.get("priority"), integer=True)
            if prio is None:
                return False
            priorities[fid] = prio
        targets = set(ids_list)
        if not targets.issubset(priorities):
            return False
        for fid in targets:
            if priorities[fid] != priority_num:
                return False
        if priority_num == 1:
            for fid, prio in priorities.items():
                if fid not in targets and prio != 0:
                    return False
        return True

    _PAUSED_STATES = {"pausedDL", "pausedUP", "stoppedDL", "stoppedUP"}

    def _torrent_state_action(self, info_hash: str, old_endpoint: str,
                              new_endpoint: str, target_paused: bool) -> bool:
        status, _ = self._authed_request(
            "POST", f"/api/v2/torrents/{old_endpoint}",
            {"hashes": info_hash})
        if status == 200:
            return True
        if status in (404, 405):
            status, _ = self._authed_request(
                "POST", f"/api/v2/torrents/{new_endpoint}",
                {"hashes": info_hash})
            if status == 200:
                return True
            if status in (400, 409):
                state, info = self.torrent_info_result(info_hash)
                if state == "ok" and info:
                    paused = str(info.get("state") or "") in self._PAUSED_STATES
                    if paused == target_paused:
                        return True
        return False

    def pause_torrent(self, info_hash: str) -> bool:
        return self._torrent_state_action(info_hash, "pause", "stop", True)

    def resume_torrent(self, info_hash: str) -> bool:
        return self._torrent_state_action(info_hash, "resume", "start", False)

    def delete_torrent(self, info_hash: str, delete_files: bool = False) -> bool:
        """移除任务；默认不删本地文件（与 MP 删除纪律一致）。"""
        status, _ = self._authed_request(
            "POST", "/api/v2/torrents/delete",
            {"hashes": info_hash,
             "deleteFiles": "true" if delete_files else "false"})
        return status == 200

    @staticmethod
    def is_complete(info: dict) -> bool:
        if not isinstance(info, dict) or not info:
            return False
        state = str(info.get("state") or "")
        if state not in COMPLETE_STATES:
            return False
        raw_progress = info.get("progress")
        progress = _to_number(raw_progress)
        if raw_progress is not None and progress is None:
            return False
        raw_left = info.get("amount_left")
        amount_left = _to_number(raw_left, integer=True)
        if raw_left is not None and amount_left is None:
            return False
        if progress is not None and progress < 1.0:
            return False
        if amount_left is not None and amount_left > 0:
            return False
        return True
