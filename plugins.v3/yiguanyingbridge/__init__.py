# -*- coding: utf-8 -*-
"""易观影账号桥（YiguanyingBridge）——MoviePilot V3 插件。

把 MoviePilot 的用户生命周期变化（创建/更新/删除）通过 HMAC 签名接口推送给易观影。
密码/哈希/OTP secret/权限不离开 MoviePilot；播放密码由易观影本地维护。

接口与验收见 docs/mp-bridge-plugin-spec.md。
兼容策略：包装 UserService 的 async 方法（异常隔离、停用/重载恢复），事件队列持久化在插件数据中，
后台线程顺序发送；全量快照对账通过 API /resync 或用户变更时的周期触发完成，易观影侧轮询兜底。
"""
from __future__ import annotations

import importlib
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Request

from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .bridge import (
    EVENT_CREATED,
    EVENT_DELETED,
    EVENT_UPDATED,
    BridgeClient,
    BridgeNetworkError,
    build_snapshot,
    classify_status,
    make_event,
    mask_base_url,
    retry_delay,
    snapshot_map,
    utc_now_iso,
)

MAX_PENDING = 1000
MAX_DEAD = 100
MAX_RETRIES = 8


class YiguanyingBridge(_PluginBase):
    """MoviePilot -> 易观影 用户事件推送插件。"""

    plugin_name = "易观影账号桥"
    plugin_desc = "把 MoviePilot 用户创建/更新/删除实时推送给易观影（不传密码/哈希）；支持全量对账与签名校验。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.1"
    plugin_label = "工具"
    plugin_author = "Jackie"
    plugin_config_prefix = "ygybridge_"
    plugin_order = 50
    auth_level = 1

    # 配置
    _enabled: bool = False
    _ygy_base_url: str = "http://127.0.0.1:38788"
    _bridge_token: str = ""
    _reconcile_interval_seconds: int = 300
    _timeout_seconds: int = 5
    _verify_tls: bool = True
    _debug_log: bool = False

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._worker: Optional[threading.Thread] = None

        # 持久化状态（内存副本）
        self._pending: List[Dict[str, Any]] = []
        self._dead: List[Dict[str, Any]] = []
        self._last_snapshot: Dict[str, Dict[str, Any]] = {}
        self._pending_snapshot: Optional[Dict[str, Any]] = None
        self._stats: Dict[str, Any] = {}
        self._instance_id: str = ""
        self._seq: int = 0

        # 钩子与快照节流
        self._hooks: List[Tuple[type, str, Any, Any]] = []
        self._last_snapshot_monotonic: float = 0.0
        self._pending_resync: bool = False
        self._snapshot_attempts: int = 0
        self._snapshot_next_try: float = 0.0

    # ------------------------------------------------------------------ 生命周期
    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        # 释放上一轮资源（恢复被包装方法、停止后台线程），再按新配置初始化
        self.stop_service()
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._ygy_base_url = str(config.get("ygy_base_url") or "http://127.0.0.1:38788").rstrip("/")
        self._bridge_token = str(config.get("bridge_token") or "")
        self._reconcile_interval_seconds = max(60, self._to_int(config.get("reconcile_interval_seconds"), 300))
        self._timeout_seconds = max(1, self._to_int(config.get("timeout_seconds"), 5))
        self._verify_tls = bool(config.get("verify_tls", True))
        self._debug_log = bool(config.get("debug_log", False))

        with self._lock:
            self._pending = list(self.get_data("pending_events") or [])
            self._dead = list(self.get_data("dead_letters") or [])
            self._last_snapshot = dict(self.get_data("last_snapshot") or {})
            self._pending_snapshot = self.get_data("pending_snapshot") or None
            self._stats = dict(self.get_data("stats") or {})
            self._seq = self._to_int(self.get_data("seq"), 0)
            self._instance_id = str(self.get_data("instance_id") or "")
            if not self._instance_id:
                self._instance_id = f"mp-{self._random_hex()}"
                self._safe_save("instance_id", self._instance_id)

        if not self._enabled:
            return
        if not self._bridge_token:
            logger.warning("易观影账号桥：已启用但未配置 bridge_token，事件将只入队不发送")

        self._last_snapshot_monotonic = 0.0
        self._pending_resync = True
        self._install_hooks()
        if self._bridge_token:
            self._stop_event.clear()
            self._wake.clear()
            self._worker = threading.Thread(
                target=self._worker_loop, name="ygy-bridge", daemon=True
            )
            self._worker.start()

    def stop_service(self) -> None:
        self._stop_event.set()
        self._wake.set()
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        self._worker = None
        self._restore_hooks()

    def close(self) -> None:
        try:
            self.stop_service()
        except Exception:
            pass

    def get_state(self) -> bool:
        return bool(self._enabled)

    # ------------------------------------------------------------------ 配置表单/页面/API
    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "enabled", "label": "启用账号桥"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "verify_tls", "label": "校验 HTTPS 证书"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "debug_log", "label": "调试日志（不含敏感字段）"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "timeout_seconds", "label": "HTTP 超时（秒）", "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "ygy_base_url", "label": "易观影管理口地址",
                                    "placeholder": "http://127.0.0.1:38788"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "reconcile_interval_seconds", "label": "对账周期（秒，最小 60）",
                                    "type": "number"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VTextField", "props": {
                                    "model": "bridge_token", "label": "共享签名密钥（bridge_token，只写）",
                                    "type": "password", "autocomplete": "new-password"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VBtn", "props": {"color": "primary", "type": "submit"}, "text": "保存"}]},
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "ygy_base_url": "http://127.0.0.1:38788",
            "bridge_token": "",
            "reconcile_interval_seconds": 300,
            "timeout_seconds": 5,
            "verify_tls": True,
            "debug_log": False,
        }

    def get_page(self) -> Optional[List[dict]]:
        status = self._status_dict()
        text = (
            f"状态：{'启用' if status['enabled'] else '停用'} ｜ "
            f"目标：{status['base_url_masked'] or '未配置'} ｜ "
            f"待发送：{status['queue_len']} ｜ 死信：{status['dead_letter_len']} ｜ "
            f"最近成功：{status['last_success_at'] or '无'} ｜ "
            f"最近错误：{status['last_error'] or '无'}"
        )
        return [{"component": "VAlert", "props": {"type": "info", "variant": "tonal", "text": text}}]

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/status", "endpoint": self.api_status, "methods": ["GET"],
             "auth": "bear", "summary": "账号桥状态（不含密钥）"},
            {"path": "/resync", "endpoint": self.api_resync, "methods": ["POST"],
             "auth": "bear", "summary": "立即执行一次全量快照对账"},
            {"path": "/flush", "endpoint": self.api_flush, "methods": ["POST"],
             "auth": "bear", "summary": "唤醒发送队列"},
        ]

    def api_status(self) -> Dict[str, Any]:
        return self._status_dict()

    async def api_resync(self, request: Request) -> Dict[str, Any]:
        users = await self._load_users_from_request(request)
        if users is None:
            return {"success": False, "message": "无法获取 MoviePilot 用户列表（宿主运行时不可用或版本不兼容）"}
        snapshot = build_snapshot(users, self._instance_id or "mp-unknown")
        with self._lock:
            self._last_snapshot = snapshot_map(users)
            self._pending_snapshot = snapshot
            self._snapshot_attempts = 0
            self._snapshot_next_try = 0.0
            self._last_snapshot_monotonic = time.monotonic()
            self._pending_resync = False
            self._persist_locked()
        self._wake.set()
        return {"success": True, "message": f"已排队全量快照（{len(users)} 个用户）"}

    def api_flush(self) -> Dict[str, Any]:
        self._wake.set()
        return {"success": True, "message": "已唤醒发送队列"}

    # ------------------------------------------------------------------ 用户事件捕获（包装 UserService）
    def _install_hooks(self) -> None:
        try:
            user_mod = importlib.import_module("app.application.security.user")
            cls = getattr(user_mod, "UserService", None)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"易观影账号桥：无法导入 UserService，账号事件推送不可用（由易观影轮询兜底）：{err}")
            return
        if cls is None:
            logger.warning("易观影账号桥：未找到 UserService 类，账号事件推送不可用")
            return

        self._register_async_hook(cls, "create", self._wrap_create)
        self._register_async_hook(cls, "update", self._wrap_update)
        self._register_async_hook(cls, "delete", self._wrap_delete)
        self._register_async_hook(cls, "update_otp", self._wrap_update_otp)
        if self._debug_log:
            logger.info(f"易观影账号桥：已包装 UserService 方法 {len(self._hooks)} 个")

    def _register_async_hook(self, cls: type, name: str, maker) -> None:
        original = getattr(cls, name, None)
        if original is None or not callable(original):
            log = logger.warning if name != "update_otp" else logger.debug
            log(f"易观影账号桥：UserService.{name} 不存在，跳过包装")
            return
        if getattr(original, "_ygy_bridge_wrapped", False):
            logger.info(f"易观影账号桥：UserService.{name} 已被包装，跳过重复包装")
            return
        wrapper = maker(original)
        setattr(wrapper, "_ygy_bridge_wrapped", True)
        setattr(wrapper, "_ygy_bridge_original", original)
        setattr(cls, name, wrapper)
        self._hooks.append((cls, name, wrapper, original))

    def _restore_hooks(self) -> None:
        for cls, name, wrapper, original in self._hooks:
            try:
                if getattr(cls, name, None) is wrapper:
                    setattr(cls, name, original)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：恢复 UserService.{name} 失败：{err}")
        self._hooks = []

    def _wrap_create(self, original):
        plugin = self

        async def wrapper(service_self, *args, **kwargs):
            result = await original(service_self, *args, **kwargs)
            try:
                if result is not None:
                    plugin._emit(EVENT_CREATED, result)
                await plugin._maybe_snapshot_with_service(service_self)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：创建事件处理异常（不影响用户操作）：{err}")
            return result

        return wrapper

    def _wrap_update(self, original):
        plugin = self

        async def wrapper(service_self, *args, **kwargs):
            result = await original(service_self, *args, **kwargs)
            try:
                if result is not None:
                    plugin._emit(EVENT_UPDATED, result)
                await plugin._maybe_snapshot_with_service(service_self)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：更新事件处理异常（不影响用户操作）：{err}")
            return result

        return wrapper

    def _wrap_delete(self, original):
        plugin = self

        async def wrapper(service_self, *args, **kwargs):
            before = None
            try:
                user_id = args[0] if args else kwargs.get("user_id")
                if user_id is not None:
                    before = await service_self.get_by_id(int(user_id))
            except Exception:  # noqa: BLE001
                before = None
            result = await original(service_self, *args, **kwargs)
            try:
                if before is None:
                    user_id = args[0] if args else kwargs.get("user_id")
                    before = {"id": user_id, "name": ""}
                plugin._emit(EVENT_DELETED, before)
                await plugin._maybe_snapshot_with_service(service_self)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：删除事件处理异常（不影响用户操作）：{err}")
            return result

        return wrapper

    def _wrap_update_otp(self, original):
        plugin = self

        async def wrapper(service_self, *args, **kwargs):
            result = await original(service_self, *args, **kwargs)
            try:
                name = args[0] if args else kwargs.get("name")
                if name:
                    snap = await service_self.get_by_name(str(name))
                    if snap is not None:
                        plugin._emit(EVENT_UPDATED, snap)
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：OTP 更新事件处理异常（不影响用户操作）：{err}")
            return result

        return wrapper

    # ------------------------------------------------------------------ 事件入队与快照
    def _emit(self, event_type: str, user_obj: Any) -> None:
        if not self._enabled:
            return
        with self._lock:
            self._seq += 1
            event = make_event(event_type, user_obj, self._instance_id, self._seq)
            self._pending.append({"event": event, "attempts": 0, "next_try_at": 0.0})
            if len(self._pending) > MAX_PENDING:
                dropped = self._pending[: len(self._pending) - MAX_PENDING]
                self._pending = self._pending[-MAX_PENDING:]
                logger.warning(f"易观影账号桥：待发送队列超过 {MAX_PENDING}，丢弃最早 {len(dropped)} 条")
            self._persist_locked()
        self._wake.set()
        if self._debug_log:
            logger.info(f"易观影账号桥：入队 {event_type} id={event['event_id']} user={event['user']['mp_user_id']} seq={event['seq']}")

    async def _maybe_snapshot_with_service(self, service_self: Any) -> None:
        if not self._enabled:
            return
        now = time.monotonic()
        with self._lock:
            due = self._pending_resync or (now - self._last_snapshot_monotonic) >= self._reconcile_interval_seconds
            if not due:
                return
            self._last_snapshot_monotonic = now
            self._pending_resync = False
        try:
            users = await service_self.list()
            snapshot = build_snapshot(users, self._instance_id)
            with self._lock:
                self._last_snapshot = snapshot_map(users)
                self._pending_snapshot = snapshot
                self._snapshot_attempts = 0
                self._snapshot_next_try = 0.0
                self._persist_locked()
            self._wake.set()
            if self._debug_log:
                logger.info(f"易观影账号桥：已生成全量快照（{len(users)} 个用户）")
        except Exception as err:  # noqa: BLE001
            logger.warning(f"易观影账号桥：生成全量快照失败（由易观影轮询兜底）：{err}")

    async def _load_users_from_request(self, request: Request) -> Optional[List[Any]]:
        """在 /resync 请求上下文内复用宿主运行时组装 UserService 获取全量用户。"""
        try:
            state = getattr(getattr(request, "app", None), "state", None)
            runtime = getattr(state, "host_runtime", None)
            if runtime is None:
                return None
            from app.application.security.user import UserService
            from app.application.security.userconfig import get_configured_user_configuration

            async for db in runtime.persistence.async_session():
                repo = runtime.authentication.user_repository(db)
                service = UserService(
                    repository=repo,
                    unit_of_work=runtime.persistence.async_transaction(db),
                    configuration=get_configured_user_configuration(),
                )
                return list(await service.list())
        except Exception as err:  # noqa: BLE001
            logger.warning(f"易观影账号桥：通过请求上下文获取用户列表失败：{err}")
        return None

    # ------------------------------------------------------------------ 后台发送线程
    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            did_work = False
            try:
                if self._enabled and self._bridge_token:
                    did_work = self._send_next_event()
                    if not did_work:
                        did_work = self._maybe_send_snapshot()
            except Exception as err:  # noqa: BLE001
                logger.warning(f"易观影账号桥：后台发送异常：{err}")
                self._stop_event.wait(1.0)
                continue
            if not did_work:
                wait_s = self._next_wait_seconds()
                self._wake.wait(timeout=wait_s)
                self._wake.clear()

    def _client(self) -> BridgeClient:
        return BridgeClient(
            self._ygy_base_url, self._bridge_token,
            timeout=self._timeout_seconds, verify_tls=self._verify_tls,
        )

    def _send_next_event(self) -> bool:
        with self._lock:
            if not self._pending:
                return False
            rec = self._pending[0]
            now = time.time()
            if float(rec.get("next_try_at") or 0) > now:
                return False
        event = rec.get("event") or {}
        status: Optional[int] = None
        err_text = ""
        try:
            status, body = self._client().post_event(event)
        except BridgeNetworkError as err:
            err_text = str(err)
        except Exception as err:  # noqa: BLE001
            err_text = repr(err)

        if status is not None:
            verdict = classify_status(status)
            if verdict == "ok":
                with self._lock:
                    self._pending.pop(0)
                    self._mark_success_locked(event)
                    self._persist_locked()
                if self._debug_log:
                    logger.info(f"易观影账号桥：已推送 {event.get('event_type')} id={event.get('event_id')}")
                return True
            err_text = f"HTTP {status}: {body[:200]}"
            if verdict == "permanent":
                self._dead_letter(event, err_text)
                return True
        # 可重试失败（网络或 retry 类状态）
        with self._lock:
            attempts = int(rec.get("attempts") or 0) + 1
            rec["attempts"] = attempts
            self._stats["last_error"] = err_text[:500]
            self._stats["last_error_at"] = utc_now_iso()
            if attempts > MAX_RETRIES:
                dropped = self._pending.pop(0)
                self._push_dead_locked(dropped.get("event") or event, err_text)
            else:
                rec["next_try_at"] = time.time() + retry_delay(attempts - 1)
            self._persist_locked()
        logger.warning(f"易观影账号桥：事件推送失败（第 {attempts} 次，稍后重试）：{err_text[:200]}")
        return True

    def _maybe_send_snapshot(self) -> bool:
        with self._lock:
            snapshot = self._pending_snapshot
            if not snapshot:
                return False
            now = time.time()
            if self._snapshot_next_try > now:
                return False
        status: Optional[int] = None
        err_text = ""
        try:
            status, body = self._client().post_snapshot(snapshot)
        except BridgeNetworkError as err:
            err_text = str(err)
        except Exception as err:  # noqa: BLE001
            err_text = repr(err)
        if status is not None:
            if classify_status(status) == "ok":
                with self._lock:
                    self._pending_snapshot = None
                    self._snapshot_attempts = 0
                    self._snapshot_next_try = 0.0
                    self._stats["last_snapshot_at"] = utc_now_iso()
                    self._mark_success_locked(None)
                    self._persist_locked()
                if self._debug_log:
                    logger.info(f"易观影账号桥：全量快照已推送（{len(snapshot.get('users') or [])} 个用户）")
                return True
            err_text = f"HTTP {status}: {body[:200]}"
            if classify_status(status) == "permanent":
                with self._lock:
                    self._pending_snapshot = None
                    self._stats["last_error"] = err_text[:500]
                    self._stats["last_error_at"] = utc_now_iso()
                    self._persist_locked()
                logger.warning(f"易观影账号桥：全量快照被拒绝（不重试）：{err_text[:200]}")
                return True
        with self._lock:
            self._snapshot_attempts += 1
            self._stats["last_error"] = err_text[:500]
            self._stats["last_error_at"] = utc_now_iso()
            if self._snapshot_attempts > MAX_RETRIES:
                self._pending_snapshot = None
                logger.warning("易观影账号桥：全量快照重试耗尽，等待下一次周期/手动对账")
            else:
                self._snapshot_next_try = time.time() + retry_delay(self._snapshot_attempts - 1)
            self._persist_locked()
        return True

    def _dead_letter(self, event: Dict[str, Any], error: str) -> None:
        with self._lock:
            if self._pending and (self._pending[0].get("event") or {}).get("event_id") == event.get("event_id"):
                self._pending.pop(0)
            self._push_dead_locked(event, error)
            self._stats["last_error"] = error[:500]
            self._stats["last_error_at"] = utc_now_iso()
            self._persist_locked()
        logger.warning(f"易观影账号桥：事件进入死信 id={event.get('event_id')} error={error[:200]}")

    def _push_dead_locked(self, event: Dict[str, Any], error: str) -> None:
        self._dead.append({"event": event, "error": error[:300], "at": utc_now_iso()})
        if len(self._dead) > MAX_DEAD:
            self._dead = self._dead[-MAX_DEAD:]

    def _mark_success_locked(self, event: Optional[Dict[str, Any]]) -> None:
        self._stats["last_success_at"] = utc_now_iso()
        self._stats["last_error"] = ""
        if event:
            self._stats["last_seq"] = int(event.get("seq") or 0)

    def _next_wait_seconds(self) -> float:
        wait_s = 1.0
        with self._lock:
            if self._pending:
                rec = self._pending[0]
                due = float(rec.get("next_try_at") or 0) - time.time()
                if due > 0:
                    wait_s = min(wait_s, max(0.05, due))
            if self._pending_snapshot:
                due = self._snapshot_next_try - time.time()
                if due > 0:
                    wait_s = min(wait_s, max(0.05, due))
        return wait_s

    # ------------------------------------------------------------------ 工具
    def _persist_locked(self) -> None:
        self._safe_save("pending_events", self._pending)
        self._safe_save("seq", self._seq)
        self._safe_save("dead_letters", self._dead)
        self._safe_save("last_snapshot", self._last_snapshot)
        self._safe_save("pending_snapshot", self._pending_snapshot)
        self._safe_save("stats", self._stats)

    def _safe_save(self, key: str, value: Any) -> None:
        try:
            self.save_data(key, value)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"易观影账号桥：保存插件数据 {key} 失败：{err}")

    def _status_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._enabled),
                "base_url_masked": mask_base_url(self._ygy_base_url),
                "queue_len": len(self._pending),
                "dead_letter_len": len(self._dead),
                "last_success_at": self._stats.get("last_success_at") or "",
                "last_error": self._stats.get("last_error") or "",
                "last_error_at": self._stats.get("last_error_at") or "",
                "last_snapshot_at": self._stats.get("last_snapshot_at") or "",
                "last_seq": self._seq,
                "reconcile_interval_seconds": self._reconcile_interval_seconds,
                "plugin_version": self.plugin_version,
                "hooks_installed": bool(self._hooks),
            }

    @staticmethod
    def _to_int(value: Any, default: int) -> int:
        try:
            if value is None or value == "":
                return default
            return int(float(value))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _random_hex() -> str:
        import uuid
        return uuid.uuid4().hex[:8]
