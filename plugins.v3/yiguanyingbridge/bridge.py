# -*- coding: utf-8 -*-
"""易观影账号桥：纯逻辑模块（不依赖 MoviePilot 宿主，可独立单测）。

职责：
- 用户快照白名单裁剪（绝不携带密码/哈希/OTP secret/权限）；
- 事件与全量快照构造；
- HMAC-SHA256 请求签名（与 docs/mp-bridge-plugin-spec.md §4.1 一致）；
- 重试分类、退避、快照 diff、URL 脱敏。

本模块只使用 Python 标准库。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

SCHEMA_VERSION = 1
EVENT_CREATED = "user.created"
EVENT_UPDATED = "user.updated"
EVENT_DELETED = "user.deleted"
EVENT_TYPES = (EVENT_CREATED, EVENT_UPDATED, EVENT_DELETED)

# 只允许这六个字段离开 MoviePilot（白名单；新增字段必须在 spec 中先修订）
USER_FIELDS = ("mp_user_id", "name", "is_active", "is_superuser", "is_otp", "avatar")
AVATAR_MAX_LEN = 512

RETRY_DELAYS = (1, 2, 4, 8, 16, 32, 60, 120, 300)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def sanitize_user(obj: Any) -> Dict[str, Any]:
    """把 MP 的 UserSnapshot / dict 裁剪成允许发送的最小字段集合。

    注意：绝不读取 password / hashed_password / otp_secret / permissions / settings。
    """
    if obj is None:
        return {
            "mp_user_id": 0, "name": "", "is_active": False,
            "is_superuser": False, "is_otp": False, "avatar": None,
        }
    raw_id = _get(obj, "mp_user_id", _get(obj, "id", _get(obj, "user_id", 0)))
    try:
        mp_user_id = int(raw_id)
    except (TypeError, ValueError):
        mp_user_id = 0
    avatar = _get(obj, "avatar", None)
    # MP 的 avatar 常常是 data:image/...;base64 大字符串（可达数百 KB），绝不能进事件/快照。
    # 只保留 http(s) URL 且长度 <= 512，其余一律置空。
    avatar_url = None
    if isinstance(avatar, str):
        s = avatar.strip()
        if (s.startswith("http://") or s.startswith("https://")) and len(s) <= AVATAR_MAX_LEN:
            avatar_url = s
    return {
        "mp_user_id": mp_user_id,
        "name": str(_get(obj, "name", "") or ""),
        "is_active": bool(_get(obj, "is_active", False)),
        "is_superuser": bool(_get(obj, "is_superuser", False)),
        "is_otp": bool(_get(obj, "is_otp", False)),
        "avatar": avatar_url,
    }


def make_event(
    event_type: str,
    user: Any,
    instance_id: str,
    seq: int,
    occurred_at: Optional[str] = None,
    event_id: Optional[str] = None,
) -> Dict[str, Any]:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event_type: {event_type}")
    return {
        "schema_version": SCHEMA_VERSION,
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": event_type,
        "occurred_at": occurred_at or utc_now_iso(),
        "instance_id": str(instance_id),
        "seq": int(seq),
        "user": sanitize_user(user),
    }


def build_snapshot(
    users: Iterable[Any],
    instance_id: str,
    generated_at: Optional[str] = None,
) -> Dict[str, Any]:
    items = [sanitize_user(u) for u in users]
    items.sort(key=lambda x: x["mp_user_id"])
    return {
        "schema_version": SCHEMA_VERSION,
        "instance_id": str(instance_id),
        "generated_at": generated_at or utc_now_iso(),
        "users": items,
    }


def snapshot_map(users: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """把快照列表转为 {str(mp_user_id): user}，便于 JSON 持久化与比较。"""
    out: Dict[str, Dict[str, Any]] = {}
    for u in users:
        clean = sanitize_user(u)
        if clean["mp_user_id"] <= 0:
            continue
        out[str(clean["mp_user_id"])] = clean
    return out


def diff_users(
    previous: Mapping[str, Mapping[str, Any]],
    current: Iterable[Any],
) -> Tuple[List[Dict[str, Any]], List[int]]:
    """对比上次快照与当前全量用户：返回 (新增或变化的用户列表, 消失的用户 id 列表)。"""
    cur = snapshot_map(current)
    changed: List[Dict[str, Any]] = []
    for key, user in cur.items():
        old = previous.get(key)
        if old != user:
            changed.append(user)
    deleted: List[int] = []
    for key in previous.keys():
        if key not in cur:
            try:
                deleted.append(int(key))
            except (TypeError, ValueError):
                continue
    changed.sort(key=lambda x: x["mp_user_id"])
    deleted.sort()
    return changed, deleted


def canonical_json(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sign_headers(
    token: str,
    body: bytes,
    timestamp: Optional[str] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    """生成 X-YGY-* 签名头；msg = "{timestamp}.{nonce}.{raw_body}"。"""
    ts = str(timestamp if timestamp is not None else int(time.time()))
    nc = str(nonce or uuid.uuid4())
    msg = f"{ts}.{nc}.".encode("utf-8") + body
    sig = hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-YGY-Timestamp": ts,
        "X-YGY-Nonce": nc,
        "X-YGY-Signature": sig,
    }


def classify_status(status: int) -> str:
    """ok / retry / permanent。网络异常由调用方按 retry 处理。"""
    if 200 <= status < 300:
        return "ok"
    if status in (408, 425, 429) or status >= 500:
        return "retry"
    return "permanent"


def retry_delay(attempt: int) -> int:
    """attempt 从 0 开始，返回下一次重试前等待秒数。"""
    if attempt < 0:
        attempt = 0
    return RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]


def mask_base_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url or "")
        if not p.scheme or not p.netloc:
            return ""
        return f"{p.scheme}://{p.netloc}"
    except Exception:
        return ""


class BridgeNetworkError(Exception):
    """网络不可达/超时：可重试。"""


class BridgeClient:
    """最小 HTTP 客户端：只负责签名并 POST JSON，返回 (status, text)。"""

    def __init__(self, base_url: str, token: str, timeout: float = 5.0,
                 verify_tls: bool = True) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout = max(0.5, float(timeout or 5.0))
        self.verify_tls = bool(verify_tls)

    def _post(self, path: str, payload: Any) -> Tuple[int, str]:
        if not self.base_url or not self.token:
            raise BridgeNetworkError("base_url 或 bridge_token 未配置")
        body = canonical_json(payload)
        headers = sign_headers(self.token, body)
        req = urllib.request.Request(
            self.base_url + path, data=body, headers=headers, method="POST"
        )
        ctx = ssl.create_default_context()
        if not self.verify_tls:
            ctx = ssl._create_unverified_context()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=ctx) as resp:
                return resp.status, resp.read(65536).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                text = exc.read(65536).decode("utf-8", "replace")
            except Exception:
                text = ""
            return exc.code, text
        except Exception as exc:  # noqa: BLE001 - 网络错误统一按可重试抛出
            raise BridgeNetworkError(repr(exc)) from exc

    def post_event(self, event: Mapping[str, Any]) -> Tuple[int, str]:
        return self._post("/api/internal/mp-sync/users", dict(event))

    def post_snapshot(self, snapshot: Mapping[str, Any]) -> Tuple[int, str]:
        return self._post("/api/internal/mp-sync/users/snapshot", dict(snapshot))
