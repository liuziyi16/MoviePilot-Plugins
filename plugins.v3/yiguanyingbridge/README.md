# 易观影账号桥（YiguanyingBridge）— MoviePilot V3 插件

把 MoviePilot 的用户生命周期变化推送给易观影。需求与对端接口契约见 `docs/mp-bridge-plugin-spec.md`。

## 文件

| 文件 | 说明 |
|---|---|
| `__init__.py` | 插件类 `YiguanyingBridge`（`_PluginBase`）：配置表单、API、UserService 包装、后台发送线程 |
| `bridge.py` | 纯逻辑（无 MP 依赖）：字段白名单、事件/快照构造、HMAC 签名、状态分类、重试退避、快照 diff |
| `package.v3.entry.json` | 合并到插件仓根目录 `package.v3.json` 的条目（键为 `YiguanyingBridge`） |

单元测试：`tests/yiguanyingbridge/test_bridge.py`（标准库 unittest，9 项全部通过）。

## 集成到你的插件仓

1. 把 `plugins.v3/yiguanyingbridge/` 整个目录复制到你的 `MoviePilot-Plugins/plugins.v3/` 下（与 `varietyresourcemanager` 同级）。
2. 打开仓库根目录 `package.v3.json`，把 `package.v3.entry.json` 里的 `YiguanyingBridge` 条目合并进去（或直接改 `plugin_version` 等字段）。
3. 重新加载/安装插件，在「设置 → 插件 → 易观影账号桥」填写：
   - 启用账号桥：开
   - 易观影管理口地址：`http://<易观影地址>:38788`
   - 共享签名密钥：与易观影 `/api/internal/mp-sync/*` 配置的 `bridge_token` 一致
   - 对账周期：默认 300 秒；HTTPS 校验证书默认开；内网自签可关闭（会记 warning）
4. 在 MP 新建/修改/删除一个测试用户，观察易观影是否收到事件（易观影侧需实现 spec §4 的两个接口）。

## 插件 API（`/api/v1/plugin/YiguanyingBridge/`，auth=bear）

- `GET /status`：返回 enabled、base_url_masked、queue_len、dead_letter_len、last_success_at、last_error、last_seq、reconcile_interval_seconds、plugin_version、hooks_installed；不返回 token。
- `POST /resync`：在当前请求上下文内获取全量 MP 用户（复用宿主运行时）并排队推送快照。
- `POST /flush`：唤醒发送线程。

## 行为说明

- **事件捕获**：包装 `app.application.security.user.UserService` 的 `create/update/delete/update_otp`（与综艺插件包装 `ScrapingChain` 同思路）；任何包装异常只记 warning，不影响 MP 用户操作；`stop_service` 时按引用恢复原方法，不重复包装。
- **字段白名单**：只有 `mp_user_id/name/is_active/is_superuser/is_otp/avatar` 六个字段会离开 MP；不读取密码、哈希、OTP secret、permissions、settings。`avatar` 仅保留 http(s) URL 且长度 ≤512，MP 的 `data:image/...;base64` 大头像一律置空（实机联调发现 MP 头像常为数百 KB 的 data URI）。
- **队列**：入队即 `save_data` 持久化（`pending_events`/`seq`/`dead_letters`/`stats`/`last_snapshot`/`pending_snapshot`）；单线程 FIFO 发送；2xx 移除；4xx 进死信（最多 100 条）；网络/429/5xx 按 1,2,4,8,16,32,60,120,300 秒退避，超过 8 次进死信；重试复用同一 `event_id`。
- **签名**：`X-YGY-Timestamp` + `X-YGY-Nonce` + `X-YGY-Signature = hex(HMAC_SHA256(bridge_token, "{ts}.{nonce}.{raw_body}"))`，body 为紧凑 JSON UTF-8 字节。
- **全量快照**：`/resync` 随时可用；启用后首次用户变更（或 `init_plugin` 后的首次 hook）与每隔 `reconcile_interval_seconds` 会尝试用当前 `UserService.list()` 生成快照入队。**说明**：受 MP V3 `UserService` 为请求级实例限制，插件没有在启动时后台直连数据库，启动快照采用「首次用户操作 / 手动 resync」触发；易观影侧 2 分钟轮询仍作为最终兜底（如集成后你希望改成后台定时快照，可在宿主提供全局 UserService 后调整）。
- **状态页**：插件详情页显示启用状态、目标脱敏地址、队列/死信长度、最近成功与最近错误。

## 已验证 / 未验证

- 已验证：`bridge.py` 与 `__init__.py` 语法/编译通过；`test_bridge.py` 9 项通过（白名单、签名向量、状态分类、退避、快照 diff、脱敏）。
- 未验证（需要你在 MP 实机联调）：`UserService` 包装在真实 MP V3 请求链上的兼容性、`/resync` 对 `request.app.state.host_runtime` 的访问、Vuetify 表单渲染；这些是按 V3 源码写的，若 MP 版本细节有差异请按报错微调。
