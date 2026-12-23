# 综艺资源管理器（VarietyResourceManager）

MP 订阅只认 SxxExx 正片；本插件接管综艺衍生内容（加更/还有加更/花絮/预告/先导片等）。

## v1.18.0 更新（当前）
- **按订阅规则筛选候选**：从 MP 订阅同步 `include/exclude/quality/resolution/effect/audio_* /min_*` 与 `filter_groups` 规则快照，搜索时把 `filter_groups` 传给 `SearchChain.search_by_title`，候选阶段再按订阅的包含/排除/质量/特效/音频规则过滤（复用 MP `TorrentHelper` 语义；测试环境无宿主模块时使用本地等效兜底）。不符合规则的候选计入 `rules_skipped`，无下载原因会明确提示。
- **每资源清晰度，默认 2160p**：新增资源字段 `resolution`（`2160p`/`1080p`/`720p`/`auto`，缺省 2160p），`auto` 表示不覆盖订阅规则。候选按所选清晰度硬过滤：1080p 先出但未配 2160p 时不会提前下载，等 2160p 出现；数据页资源配置面板新增清晰度按钮，`/resources/update` 支持 `resolution`。
- **订阅规则/清晰度 UI 展示**：资源面板显示已继承的订阅规则（过滤组/包含/排除/质量/特效/订阅分辨率），左侧资源列表显示当前清晰度。

## v1.17.0 更新
- **契约集剧照缺失/占位时可后续覆盖**：契约分支不再只读 `tmdb_snapshots` 缓存中的本地图路径；当快照 `still_path` 为空、失效或对应文件不存在时，按 `tmdb_episode_id` 查询 TMDB 单集详情刷新 still 并缓存到 `contract_stills`，把远程 TMDB 剧照下载为 `<base>.jpg`（不再只复制本机文件，也不要求 MP 刮削链）。已有正式图片仍默认保护不覆盖；`image_placeholders` 中登记的占位图路径允许在拿到真图后覆盖并移除登记。
- **已入库缺图按天重试**：每轮运行在整理阶段后扫描已入库契约记录，缺图/占位图记录最多每天重试一次（`contract_image_retry` 记录上次失败时间），拿到 TMDB 图后补写并刷新 Emby；单轮最多 20 条，失败不影响主流程。

## v1.16.0 更新
- **自动搜索按 include 关键字补搜**：基础查询（`剧名 + 中文季`，为空再退
  `剧名 + 阿拉伯季`）之外，对每个非空 include 词追加
  `剧名 + 季（中文/阿拉伯变体）+ 关键字` 查询并合并候选（去重后进入原有
  匹配/择优流程）。解决单站约 100 条截断时 S0 花絮/加更不在基础查询结果里
  导致漏检；include 为空不额外查询，仍遵守搜索预算，单次查询失败只告警不中断。
- **一次性初始化已有资源 `POST /init_existing`**：默认 dry-run 只读扫描
  （返回 `importable` 数量与 `items` 清单），`confirm=true`（严格布尔）才写入
  `records`。对每个启用且带 `tmdb_id`+契约的资源，按当前 include/exclude/season
  规则取出应收 S0 集，用契约中 season=0 条目的 `rel_path` 找入库/第二链接根目录
  真实存在的文件；只读列出 qB 种子并用 `content_path` 的 `(st_dev, st_ino)`
  与目标文件 inode 对映，命中的种子提供 `title/site_name/hash/size/seeders`
  （`files[].mode=link`、`init_source=existing_qb`）；无 qB 命中但文件存在也补一条
  （`files[].mode=existing`、`init_source=existing_file`、标题「已有本地资源
  （非本插件下载）」）。记录 `status=organized`、`collection=false`，key 稳定为
  `init|S00E<集号>`；已有同 `s0_episode` 记录不覆盖，重复 confirm 幂等
  `imported=0`。不下载、不移动/改名/删除文件、不改 qB/pending/契约、不触发 Emby。

## v1.15.0 更新
- **大面积标题变更人工确认闸门**：单份契约内 TMDB 标题变化条数
  达到 `required = max(3, ceil(20% × 条目总数))`（即 **≥3 条且 ≥20%**）
  时判为 `mass` 标题变更，`drift.detected=true` / `blocked=true`，
  并在 `drift_block_reason` 写明数量/阈值（如 `4/20 条，阈值 ≥3 条且 ≥20%，
  本契约需 ≥4 条`）；`title_gate` 返回 `count/total/required/ratio/ratio_pct/
  mass/signature/acknowledged` 等。阈值以下仍只作为低风险差异预览，
  不阻断自动流程。
- **人工二选一（契约状态卡片警告 + 按钮）**：当 `title_gate.mass` 且未确认
  保留时显示警告（旧标题→新标题，最多展示前 5 条）与「保留现状」/
  「采用新标题（升契约版本并更新锁定 NFO，不重命名文件）」按钮；页面渲染
  仍不联网、不写契约、不移动文件。已确认保留时显示「已确认保留旧标题
  （时间）」，不重复警告、不再显示保留按钮（保留改用新标题入口）。
- **保留现状（keep）**：只写插件数据 `contract_title_acks[契约键]`
  （`contract_version`、当前标题变更集合的稳定 `signature`、`count`、
  `action=keep`、`decided_at`），不改契约、不改文件、不改 NFO。同一契约版本
  且签名完全相同时 `detected=false`（preview / apply / 数据页缓存漂移一致
  生效）；TMDB 标题集合再变（签名变化）或契约版本变化后自动失效并重新提示。
- **采用新标题（adopt）**：需 `confirm=true`；仅允许除 mass 标题变更外无其它
  结构性漂移。仅把 `title_changed` 条目的 `title` 更新为当前 TMDB 新标题，
  `content_key/season/episode/tmdb_episode_id/rel_path/order` 等全部保持
  不变（**不重命名、不移动任何媒体文件**）；调用
  `confirm_contract_version(confirm=True)` 升契约版本并保留 `history`；
  事务性更新 library / 第二硬链根目录中已存在的对应 NFO 标题（锁定语义不变、
  写前备份，解析失败或任一写入失败则整单中止并回滚已写 NFO）；成功后清除
  该契约 keep ack，并在 `contract_title_rollbacks` 写入 adoption manifest
  （旧契约快照、条目、变更、NFO 备份清单、时间；保留最近 20 条）。
- **新增 API**：
  - `POST /contract/title/decide`：`key` 或 `sub_id` + `action=keep|adopt`
    + `confirm=true`（严格布尔，兼容 JSON body 与 query），返回
    `success/message/data` 供 UI 自动刷新。
  - `POST /contract/title/rollback`：`manifest_id` + `confirm=true`，
    版本只增（生成新的 confirmed 版本恢复旧标题）并恢复 NFO 标题/备份，
    重复回滚幂等。
  - 两者均注册在 `get_api()`，`auth=bear`。

## v1.14.0 更新
- **活跃待确认内容意图去重**：同内容已有 `downloading` / `pending_downloaded`
  记录（特别是无 `s0_episode` 的特别篇）时，另一分辨率/另一去重键的候选
  不再重复下载；判重用 内容季+期号+上下+归一类型，兼容「加更」与
  「特别加更」字段解析差异，其余类型保持严格区分。
- **无期号 TMDB S0 集名匹配**：TMDB 集名无期号（如「第4季 特别加更」）时
  按季号+精确类型匹配；多候选/不确定返回 None 并记录告警，绝不猜测。
- **pending_downloaded 自动重匹配**：无 `s0_episode` 的待确认记录每轮重试
  TMDB S0 匹配，成功后更新 `s0_episode`/`ep_title` 并进入原整理入库流程，
  不重新下载。
- **孤儿任务清理**：qB 中 hash 已消失的 `pending_downloaded` 记录按既有
  连续 3 轮 missing 语义收敛为 `torrent_missing` 并移出 pending；存活任务
  不受影响。

## v1.13.0 更新
- **本地权威契约编排（canonical orchestrator）**：新增 `canonical.py`，以媒体库
  现有文件与同名 NFO 为准生成并冻结每部受管资源的 S0 / 当前季契约
  （`contract_version` / `confirmed_version`）。条目记录 `season`、`episode`、
  `title`、`rel_path`、`tmdb_episode_id`、`title_locked`，`content_key` 按文件名
  语义归一为（季、集、上/下、类型）。
- 新增 API：`GET /contracts`、`GET /contract?sub_id=…`、
  `POST /contract/confirm`（首次冻结为 initial freeze）、
  `GET /reconcile/preview`；契约写入走单写者闸门，未确认契约不驱动改名/入库。
- **TMDB 漂移熔断**：TMDB 集号与已确认契约不一致（数量突变或结构变化）时
  preview 报告 `drift.detected` / `blocked=true`，只报告不自动改名、不移动文件。

## v1.12.4 更新
- **全量代码审计修复**：覆盖 `core.py` / `reconcile.py` / `__init__.py` / `qb.py`
  36 项确认问题并新增回归测试。重点：标题+描述合并识别整期多视频包、
  跨季库存区分内容季号、封堵非规范数字 IP SSRF、支持百位内中文期号并
  禁止未知期号回退、硬链接同大小内容校验与非覆盖发布、`pending` 读取
  失败不覆盖、`torrent_missing` 重试清旧 hash、qB 加种幂等/超时对账/
  5.x 端点回退/临时 API 错误不删任务/删除失败告警、`confirm` 严格布尔、
  reconcile 路径白名单与数据锁、统计口径及长文件名边界修复。

## v1.12.3 更新
- **整期多视频包解析与跨季库存去重**：一个种子内含同一期多个视频
  （如「第9期 上/下/加更/还有加更（4个视频）」，文件名 `S04E09a..d`）
  时，不再把整包猜成单个 part/type 候选；按文件名语义或描述枚举逐组件
  映射为（期号、上下、类型）逐个去重。库里已有全部组件的整包直接跳过；
  只缺部分组件时只下载缺失组件（已有组件文件优先级 0）；无法可靠映射
  到组件或与描述数量不符时安全跳过，不整包/不重复下载。单文件
  花絮/特别加更等正常匹配逻辑保留。

## v1.12.2 更新
- **分钟级轮询间隔**：`cron` 字段新增 `interval:99`（也支持 `every 99m`）
  写法，用 APScheduler `IntervalTrigger` 实现任意 N 分钟固定间隔
  （5 段 Cron 无法表达 99 分钟这类非整点周期）；普通 Cron 表达式保持原逻辑。

## v1.12.1 更新
- **跨季硬链后精确刮削**：`POST /link_s0/apply` 新建的 Season N 硬链文件
  接着调用 MP 内核刮削写 TMDB nfo/jpg 并刷新 Emby；已存在但缺 TMDB nfo
  且 inode 同源（确为本插件硬链）的跳过项也会补刮，避免只剩 Emby 生成的
  占位 nfo（无 TMDB 标题/集号映射、缺 jpg）。当 TMDB 当前季缺 still 时，
  用同集 Season 0 源的 `.jpg` 兜底补齐（只补缺失、不覆盖已有图片）。
  原有 TMDB nfo 不覆盖。

## v1.12.0 更新
- **S0 候选关键字勾选**：配置页每个受管资源的「包含关键字」旁新增
  「S0 候选关键字（勾选）」多选框，候选项从 TMDB Season 0 单集标题自动
  提取衍生类型尾部（如 加更 / 还有加更 / 花絮特辑 / 先导片 / 特别加更 /
  纯享 / 预告 等；去掉 `第X季`/`第N期` 前缀与仅「上/下」单字并去重），
  复用 24h S0 缓存避免打开配置页卡顿；拉取失败/无 S0 时回退预置词。
  保留手动输入框，保存时合并「勾选项 + 手动输入（逗号/空格/顿号分隔）」去重
  写入 `managed_resources`，旧配置/旧字段兼容。
- **界面移除未匹配记录展示**：数据页不再显示「未匹配记录」卡片及
  「待确认」计数；后台数据字段与 API（`/pending/map` 等）保留兼容，
  不销毁旧数据。

## v1.11.0 更新
- **TMDB 集号校对（默认只读预览）**：按当前季 TMDB 真实集号（稀疏集号、中文
  数字期号 `第十期` 都识别）核对媒体库文件名。`GET /reconcile/preview` 返回
  diff/conflict 汇总，`POST /reconcile/apply`（需 `confirm=true`）才执行改名。
- **安全改名**：同一 base 的 `.mkv` + `.nfo` + `.jpg` + `.strm` 等捆绑文件一起
  改名；两阶段改名支持互换链（E01↔E03）；目标已存在记为 `conflict` 绝不覆盖；
  每次改名写回滚清单到插件数据 `reconcile_manifests`，
  `POST /reconcile/rollback` 可一键还原。
- **Season 0 → 当前季跨季硬链接**：`GET /link_s0/preview` /
  `POST /link_s0/apply`（`confirm=true`）把 Season 0 里能解析的加更/花絮
  按 期号+上下+类型 映射到当前季官方集号（如 `S00E138 第4季 第1期加更` →
  `S04E03 第1期加更`），只创建不覆盖，已存在跳过。
- **下载前跨季去重**：已有同季同期同类型内容（记录里已入库或媒体库 S0/SN
  实际文件）时，同一期号+上下+类型的候选直接跳过，不再重复下载。
- **API**：`GET /tmdb_map?sub_id=`（TMDB 当前季集号映射，24h 缓存，
  `refresh=1` 强制回源）、`/reconcile/*`、`/link_s0/*`；均沿用 `auth: bear`。
- **默认识别词补充**：`特别加更`、`先导`、`花絮特辑` 加入默认包含；支持
  中文数字期号（第十期上/下）。

## v1.10.0 更新
- **通知对齐 MP**：下载（`downloadAdded`）与入库（`organizeSuccess`）两类通知
  复用 MP「设置 → 通知」里已配置的通知模板，传入与 MP 同名的模板变量
  （`title_year`/`season_episode`/`type`/`site_name`/`resource_term`/`size`/
  `torrent_title`/`seeders`/`file_count`/`total_size`）；未配置模板或渲染失败时
  回退内置默认文案，渲染异常不影响下载/入库主流程。
  下载通知只在「本次真正新加种成功」时发一次，不会每轮重复；整包按 qB 文件
  清单里实际选中（priority>0）的文件汇总大小。
- **每剧关键字支持手动输入**：配置页新增「每剧关键字（手动输入）」区，为每个
  管理资源生成「包含关键字 / 排除关键字」两个文本框（逗号或空格分隔，留空 =
  包含全收 / 排除不排除）；保存后同步写入 `managed_resources`，且不会被数据页
  的改动或旧配置快照覆盖。数据页的关键字按钮同时显示预设与自定义词（自定义词
  也能一键点掉）。

## v1.9.6 修复
- 同季同期整包跨站去重：同一期整包（如馒头/彩虹岛都含第9期花絮特辑）
  已有下载中/待整理/已入库记录时，其余站点的同季同期整包跳过不重复下载。

## v1.9.5 修复
- 修复整包选文件「设文件优先级失败」：qB Web API `torrents/filePrio` 多文件
  id 必须用 `|` 分隔（原来用逗号，qB 返回 404），导致整包选集被删任务重试。

## v1.9.4 修复
- 修复 qB 暂停加种后任务延迟出现在 `torrents/info` 被误判「加种被拒绝」：
  改为最多轮询 10×0.5s 确认任务可见再返回 hash，不再留孤儿暂停任务。

## v1.9.3 修复
- **支持 MP 下载配方 `[base64]URL`**（馒头 M-Team `genDlToken` 等换票接口）：
  此前「种子链接校验失败（协议/域名/内网地址）」是把配方串当 http 链接校验。
  现按 MP 下载链语义先 POST 换票取临时下载地址（签名 URL，不携带站点 cookie）、
  再拉取种子；换票后的 302 跳转（如 api.m-team.cc → 站点 CDN）仅要求公网
  http/https，普通 enclosure 仍要求同域重定向；种子内容照旧 10MB 上限 +
  bencode 校验。配方内含站点 API Key，只在内存使用，不落盘、不进日志。

## v1.9.2 修复
- **整包只下目标文件**：参考 MP 下载链选集机制（暂停加种 → 读文件清单 →
  只给命中 include 规则且能匹配 TMDB S0 的文件设优先级 1、其余 0 → 恢复任务），
  不再整包下载。包内无目标文件时移除任务并记 `no_target`，不下载整包。
- 搜索词「第N季」改用中文数字（`第四季`，实测站点对 `第4季` 返回 0 条），
  空了再回退阿拉伯数字；规则定了默认季时过滤掉别季候选。
- 文件名只有 `SxxEyy` 没有「第N期」时，用集号当默认季期号；多集 `SxxEyy`
  或 `E01-E10` 区间包识别为整包（collection）。
- 整理时按 qB 文件优先级只处理选中的文件；整包父记录不再写死包级集号，
  「已入库」统计不重复计父记录。

## v1.9.1 修复
- 修复数据页所有 POST 按钮（关键字、启停、默认季、添加、移除、页签切换、选中资源）点击报
  「请求参数不正确」：散参数被 FastAPI 当 query，而 MP 前端 PageRender 的 `events.click.params`
  以 JSON body 发送导致 422。现统一用 `payload: dict = Body(...)` 接收并兼容旧调用。

## v1.9.0 框架分层
- **设置页（配置）**：只留全局基础设置——启用、定时 Cron、搜索预算、插件下载目录、
  整理入库根目录、第二硬链接目录、qB 下载器（复用 MP 配置）、标签/分类、
  S0 不可用时是否下载、入库后精准刮削与 Emby 刷新、季目录格式。不含任何资源/规则字段。
- **查看数据页（数据统计）** 总览条下方用页签切换两块内容：
  1. **资源配置规则页签**：顶部下拉框展示所有订阅电视剧（已纳入的标注禁用），
     选中后点「添加」提交；下方左侧为资源名列表，右侧显示所选资源的规则卡片
     （启停、默认季 ±、包含/排除关键字预设切换、移除），点击即调 API 保存生效。
  2. **TMDB 资源 · 每集下载与入库情况页签**：按规则到 TMDB Season 0 查对应资源，
     按包含/排除关键字与默认季过滤出「应获取」集列表，逐集展示下载与入库状态、
     源种子/站点/Hash、下载与媒体库文件路径。
- 页签 / 下拉选中 / 左侧资源选中由 `ui_state` 插件数据记忆（PageRender 无 model
  回传通道，点击按钮先存状态再由宿主刷新渲染）；仅统计页签会查 TMDB。
- 搜索词默认用剧名；下载/入库目录为全局项，每剧在其下自动建「剧名 (年)/Season 0」子目录。
- 资源权威数据是插件数据 `managed_resources`，由数据页 API 维护；老表单字段升级时迁移一次后清除。

## 流程
1. 在「查看数据」页的资源配置规则页签，用下拉框选择订阅电视剧并点「添加」；配置页设置全局下载目录与整理入库根目录（可选第二硬链接目录）。
   每个资源的默认季、include/exclude 关键字在左列表选中后在右侧点击切换，无需写 JSON。
2. 定时按「剧名 第X季 关键字」搜站（关默认过滤规则），在种子副标题（description）里
   匹配衍生词与「第NN期」。
3. 按 TMDB Season 0（Specials）集名「第X季 第NN期<类型>」匹配稀疏集号（绝不顺序猜号）；
   未匹配进待确认列表，可经 API 手动映射。
4. 直连 qBittorrent Web API 下载（绕开 MP 下载链/下载历史），到插件自有目录
   `<下载目录>/<剧名>`（必须在 MP 监控整理目录之外，避免被整理管线误刮削）。
   配置页可选 MP 已配置的 qB 下载器（复用其连接凭据，不落插件配置）或手动填写
   qB 地址/端口/账号/密码；可开关标签（默认 VarietyResourceManager）与分类
   （默认关，分类名默认「综艺衍生」）。站点 cookie 仅进程内拉种子用，不保存。
5. 按 infohash 轮询 qB 完成状态（progress/state），完成后按种子文件列表硬链接入库：
   `<库>/<剧名> (<年>)/Season 0/<剧名> - S00E189 - 第4季 第7期加更.mkv`
   跨文件系统自动回退复制；可选第二目录双链。v1.5.4 起入库后自动精准刮削（见下）。

## 详情页
记录表：剧名/类型/期/S00 集号/TMDB 标题/状态/站点/源种子。

## API
- GET  /api/v1/plugin/VarietyResourceManager/records
- POST /api/v1/plugin/VarietyResourceManager/pending/map?key=&s0_episode=&ep_title=
- POST /api/v1/plugin/VarietyResourceManager/run
- POST /api/v1/plugin/VarietyResourceManager/resources/add_selected（添加下拉框选中订阅）
- POST /api/v1/plugin/VarietyResourceManager/ui/state（页签/选中资源/待添加订阅）

## v1.2.0 配置界面
配置页分「基础配置 / 资源管理」两个页签：
- 资源管理：从当前电视剧订阅中勾选纳入（可搜索筛选）；也可填 TMDB
  搜索关键词保存时搜索添加，或直接填剧名/TMDB ID/年份/默认季添加未订阅资源。
- 每个纳入资源一张卡片：启用开关、默认 TMDB 季（搜索与期号映射）、搜索词、
  包含/排除关键字 chips（预设 + 可输入添加，如花絮/纯享）、下载/入库目录覆盖、
  移除管理开关。无需写 JSON；旧版 managed_subs + 规则 JSON 首次加载自动迁移。
- API 新增：GET /resources、POST /resources/add|update|delete、GET /search_media。

## v1.3.0 文件统计与订阅活动
详情页三页签（对齐 MP 原生订阅文件/订阅活动）：
- 文件统计：每资源卡片（季/年份/状态 chips、下载 x/y 与入库 x/y 进度条，
  y 为 TMDB Season 0 中符合关键字规则的应入库总数，首次运行后确认），
  下挂 S00E 文件卡片：TMDB 标题、类型、状态徽标（已入库/下载中 %/待确认/失败）、
  源种子/站点/Hash、下载文件与媒体库文件路径、第二链接路径。
- 订阅活动：事件时间线按日期分组，类型页签过滤（全部/搜索/下载/入库/待确认/错误）；
  每轮搜索记录候选/相关/符合条件/新下载统计，无下载时给出「为什么没有下载」说明；
  下载提交/完成、硬链接入库、待确认、已存在跳过、错误均有事件（保留最近 500 条）。
- API 新增：GET /stats、GET /events?type=&resource=&limit=。

## v1.4.0 审计修复
全量代码审计（8 High + 关键 Medium）修复：
- 失败状态（下载失败/种子删除/已存在）退避重试（上限 5 次），去重键含
  infohash/enclosure 摘要；手动映射无 hash 时下一轮重新搜索下载。
- 整理逐条异常隔离，run_once 并发锁 + finally 落盘；硬链接仅 EXDEV
  回退原子复制，目标已存在校验内容。
- qB 会话过期 403 自动重登录；请求失败与种子不存在区分，连续 3 轮
  不存在才判种子已删除；加种校验 Fails. 并查 info 确认；整理按记录
  存的下载器取连接（client 缓存）。
- 种子文件拉取安全校验：仅 http/https、拒内网地址、站点域名同后缀、
  重定向不跨域、10MB 上限、bencode 结构校验。
- 合集/多类型副标题：主类型按与期号邻近度判定，多文件种子逐文件
  解析期号/类型分别入库，拆不开进待确认；第X期上/下区分。
- 匹配收紧：无期号不自动匹配、类型精确（花絮≠花絮特辑）、集名无季
  标记时仅认第1季/未知季；include 可清空（空=全收）。
- 路径穿越防护（年份/季目录格式/文件名/qB 文件路径）；page_url 不落盘。
- TMDB Season 0 增加 TmdbApi 兜底；S0 不可用时默认只记录不下载
  （配置页可放行）；同集多候选按做种/分辨率/体积择优；每资源搜索
  合并为一次并带预算（默认 180 秒）。

## v1.5.0 资源管理左右分栏
资源管理页签仿站点刷流布局：顶部订阅搜索栏（选中即定位）+ TMDB
搜索添加；左侧资源列表（全部当前订阅 + 手动资源，状态点/季/关键字
摘要），右侧选中资源的配置面板（纳入管理/启用/默认季/搜索词/
包含排除关键字 chips/目录覆盖），点击左侧即联动切换右侧。
修复旧版勾选订阅后下方配置卡片不联动（须保存才出现）的问题：
现在每个订阅都有现成面板，打开「纳入管理」开关保存即生效。
查看数据页同步重做：顶部总览条（管理中/已入库/下载中/待确认/
失败/活动事件）；文件统计与纳入管理均为左资源列表 + 右详情联动
（统计小卡、下载/入库进度条、S00E 文件卡片网格；规则关键字
chips、目录与待确认清单）；订阅活动分类页签带计数，按日分组
时间线卡片。手机端左右栏上下堆叠。

## v1.5.1 排布优化与文件统计选集
- 配置页窄框加宽、长标签缩短并把说明移入 hint（Cron、年份、默认季、
  搜索词、标签名、管理中计数等不再截断）；左侧资源列表只保留
  状态点 + 剧名 + 季，规则细节全部在右栏。
- 数据页去掉「纳入管理」页签，只留文件统计 / 订阅活动。
- 文件统计改三级选择：左选资源 → 集列表 → 集详情。集列表按资源
  包含/排除关键字与默认季从 TMDB Season 0 过滤（与应入库总数
  同口径），未获取的集也列出并标「未获取」；选中集显示状态、
  播出日期、源种子/站点、Hash、下载/入库/第二链接路径。
  S0 集列表持久缓存 24 小时，TMDB 不可用时用缓存兜底并提示，
  无缓存时只显示已发现/未匹配记录。

## v1.5.2 版本号/页签固定/资源管理双搜索框
- 版本号：`plugin_version`、`package.v3.json`、`package.v3-entry.json`
  全处同步；history 改降序（最新在前，与插件市场其他插件一致，
  此前升序可能导致市场/界面读到旧版本）。
- 配置页页签头（基础配置/资源管理）sticky 固定，滚动只滚内容；
  内容区加顶部内边距，修复基础配置右上角 Cron 框被遮挡。
- 基础配置去掉手动 qB 地址/端口/用户名/密码/HTTPS 填写，
  只保留 MP 下载器下拉（旧 `__manual__` 配置后端仍兼容读取）。
- 资源管理顶部一行两个搜索框：左「从订阅添加」下拉展示未纳入的
  当前订阅，右「TMDB 搜索添加」输入剧名或 TMDB ID；选中/输入后
  保存即加入左下资源列表。MP 表单为静态 schema、无异步搜索事件，
  TMDB 框不能边输入边出下拉结果，保存时搜索添加首个结果
  （纯数字按 ID 添加）。左下列表只放管理中资源（剧名+季），
  每项旁「移除管理」开关（保存生效），不展示规则关键字；
  右侧为选中资源配置（启用/默认季/搜索词/关键字/目录覆盖）。

## v1.5.3 检测/添加按钮、入库目录下沉、× 移除
- 基础配置「插件下载目录」旁加「检测目录」按钮：调插件 API
  `POST /check_path` 校验路径可达/可写（不存在时看父目录，
  提示运行时自动创建）；表单下方同时显示当前下载目录检测
  结果，按钮事件不被渲染器支持时保存后也能看到。
- 「整理入库根目录」从基础配置移到每个资源的配置面板
  （不同资源可不同根目录）；旧全局值首次加载一次性迁移
  填入各资源（只填空缺），之后以每资源为准。
- 资源管理：订阅下拉与 TMDB 搜索框右侧各加「添加」按钮，
  点击调 API 立即加入左下资源列表；不点添加直接保存
  也会添加。静态表单无法即时刷新列表，保存或重开配置页
  后列表更新。
- 资源列表每项改右侧 × 按钮移除（带确认弹窗），去掉
  「移除管理」开关；名字自适应截断，× 不挡名字。
- 文件统计：选资源 → 集列表 → 每集详情明确「下载：…/
  入库：…」状态与路径。数据页去掉「订阅活动」页签
  （事件仍记录，API /events 保留）。


## v1.5.4 入库后精准刮削 + 刷新 Emby
- 新增「入库后精准刮削」开关（默认开）：每集硬链接入库成功后，用 MP 内核
  `/api/v1/media/scrape/local` 按记录的 TMDB ID 写**精确 TMDB nfo**
  （带原名/剧情/首播/季集，overwrite 前自动备份为 .bak_scrape_*）。
- 幂等：已写过或 nfo 已含 `type="tmdb"` 的集直接跳过，不覆盖手工精修；
  签名记录在 `scraped_sigs`，重装/升级不重复刮。
- 可选 Emby 刷新：在配置页「刷新用 Emby 服务器」下拉里选一个 MP 已配置的 Emby
  （v1.5.5 起，复用 MP 自己的连接，不用手填地址/Key；凭据不落插件配置），刮削成功
  即按文件路径反查条目，把同剧（SeriesId）同季同集的**全部版本（本地 mkv + 115 strm）
  一起 Refresh**；留空则只刮削不刷新。
- 全程防御式：刮削/刷新异常只记日志，绝不影响入库主流程与通知。

## v1.5.5 Emby 服务器选择器
- 配置页新增「刷新用 Emby 服务器」下拉，选项来自 `MediaServerHelper().get_configs()`
  里 type=emby 且启用的服务器（名称+「MP 配置」标注），与 MP 自己用的是同一连接。
- 选中后按服务器名取 host/apikey 刷新；旧的手填 `emby_url`/`emby_api_key` 降级为可选
  覆盖（兼容旧配置），新配置无需填写。
- 解析容错：Helper 不可用时回退 `ServiceConfigHelper.get_mediaserver_configs()`，
  字段兼容 host/url/base_url 与 apikey/api_key/token。

## v1.7.0 资源管理搬到查看数据页

资源管理搬到「查看数据」页点击即生效（查 MP 前端 PageRender 源码：节点 events.click={api,method,params} 调插件 API 后宿主自动刷新页面）：从订阅添加、× 移除、启用/停用、默认季 ±、包含/排除关键字预设切换均点击即生效无需保存；配置页只留基础配置（自由文本 TMDB 搜索添加、每资源搜索词/目录因 PageRender 无 model 通道仍留配置页）；文件统计保留。

## v1.6.0 按钮与联动修复
- 查 MP 前端 FormRender/PageRender 源码定位三处问题：按钮标签放
  `props.text` 会被渲染器生成的空默认插槽盖掉（只剩空框），
  对象型 `onclick {method, params}` 被渲染器直接丢弃（点击无反应），
  数据页 PageRender 不做 `props.model` 绑定（VTabs/VWindow 不联动）。
- 配置页按钮改节点 `text` 标签 + 字符串 `onclick` 函数改 model：
  「检测目录」「添加」正常显示，点击给待保存反馈，保存时执行；
  资源列表 × 按钮恢复，点击即时隐藏该项，保存后真正移除。
- 查看数据页改折叠面板：点资源展开文件统计与集列表，点集展开
  下载/入库详情（折叠面板内部维护展开状态，数据页可靠交互）。
- 新增联动回归测试：表单 VTabs/VWindow model/value 配对、所有
  model 字段有默认值、按钮 schema 完整、× 存在、数据页无
  model 联动残留。
