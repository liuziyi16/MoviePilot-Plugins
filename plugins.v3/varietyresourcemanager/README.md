# 综艺资源管理器（VarietyResourceManager）

MP 订阅只认 SxxExx 正片；本插件接管综艺衍生内容（加更/还有加更/花絮/预告/先导片等）。

## 流程
1. 配置页选择纳入管理的电视剧订阅，设置插件下载目录、整理入库根目录、可选第二硬链接目录；
   每剧可用 JSON 配 include/exclude 关键字与搜索词。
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
   跨文件系统自动回退复制；可选第二目录双链。刮削不碰。

## 详情页
记录表：剧名/类型/期/S00 集号/TMDB 标题/状态/站点/源种子。

## API
- GET  /api/v1/plugin/VarietyResourceManager/records
- POST /api/v1/plugin/VarietyResourceManager/pending/map?key=&s0_episode=&ep_title=
- POST /api/v1/plugin/VarietyResourceManager/run
