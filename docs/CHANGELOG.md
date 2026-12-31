# 更新日志

## [2026.12.31.1-beta](2026-12-31.1-beta-release.md)

- 修复一起看时因进度采样延迟、画面停住或缓慢前进而误报回拖的问题。双方手动快进和回拖继续同步。
- 继续沿用 `2026.12.28` 版 beta 浏览器脚本。

## [2026.12.31-beta](2026-12-31-beta-release.md)

- 与 EWT、PC 客户端共同切换到 V2 实时同步。单人观看时只登记连接，双端绑定后才开始同步采样与报告。
- 连续切集保留最后一个目标。慢定位等待 mpv 确认，临时纠偏与房间倍速分别管理。ETLP 继续使用独立 Emby 会话上报实际播放进度。
- 浏览器脚本沿用 `2026.12.28`。跨端实播验收待完成。

## 2026.12.29.1-beta

- 修复 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether) 实时同步在 mpv 连续两次拖动进度时，第一次拖动回执提前解除第二次拖动保护窗口导致进度回跳的问题：改为按最新待确认的 `eventId` 精确匹配 `WatchTogetherSyncAck` 与 `Pong.State.EventId` 后再解除保护。
- 修复心跳线程与常规上报线程并发采样快照及发送事件的乱序问题：引入单调快照序号（`_snapshot_seq`）与采样序号（`_sample_seq`），串行化实时事件发送并淘汰已过期操作，统一串行化播放器控制命令并在每次实际执行倍速/跳转/暂停前二次核对最新操作序号与当前媒体身份。
- 修复 mpv 自动切集进入下一集或切集过渡期间 `media_title` 暂时为空时，旧心跳误发上一集跳转以及旧影片远程 `State` 指令错控新影片的问题：将媒体身份校验统一覆盖至本地快照、心跳纠偏、远程 `State` 执行与回执确认全链路。
- 浏览器脚本继续沿用 `2026.12.28`，已安装该版 beta 脚本的用户只需更新程序。

## 2026.12.29-beta

- 修复 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether) 实时同步在 mpv 连续拖动进度条时被心跳漂移纠偏反向拉回的问题：在收到 `Pong` 时先识别未上报的本地跳转或暂停并立即上报，同时在本地操作待服务端确认期间忽略在途旧版本心跳的漂移纠偏，并清理真实本地操作后的残余回声抑制窗口。
- 调整状态上报顺序：先通过 WebSocket 发出本地实时同步事件，再执行同步 HTTP `report_progress` 回传，减少公网延迟对实时同步的拖慢并收窄竞态窗口。
- 浏览器脚本继续沿用 `2026.12.28`，已安装该版 beta 脚本的用户只需更新程序。

## 2026.12.28.1-beta

- 支持 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether) 实时同步。两名成员在同一房间播放同一视频时，双方均可暂停、继续和拖动进度，主控可切集。需要服务端和两端都支持实时同步，普通播放仍可独立使用。
- 切集时保留起播位置和暂停状态，按指定媒体版本选择文件，等 mpv 确认加载后再切换回传的播放信息。断线时保留单人观看的自选倍速。
- 浏览器脚本继续使用 `2026.12.28`。已安装该版 beta 脚本的用户只需更新程序。真实双端、远程高码率媒体和 CloudDrive2 联机播放仍待实测。

- 通用 INI 默认查找 mpv，保留连播、远控和进度回传。挂载目录、CD2 映射和版本偏好改为注释示例，使用 CD2 时请按[配置手册](../FUNCTIONS.md#strm-and-cd2)启用。
- [项目首页](../README.md)集中提供安装、升级和常见问题。[维护文档](README.md)汇总测试、发布流程和历史记录。此次模板调整不改变旧安装的个人配置或已发布的安装包。

## 2026.12.28-beta

- 播放入口集中到 Emby 与 mpv、mpv.net、mpv_embed。旧播放器配置会尝试已配置的可用 mpv，找不到时在网页提示。
- 修复长列表中段起播、同名文件串集、前插条目误报进度、普通实时反馈重复停止和 IPC 失败后的倍速恢复。mpv 完成列表后自动退出。
- 用户脚本 `2026.12.28` 同步请求章节和多版本字段，超大播放请求精简重复信息。片头位置支持 mpv 脚本按季设置。首集会考虑连接 IPC 的耗时，保留原有续播进度和章节。
- 移除下载管理、后台轮询继续观看、Telegram 通知和相关依赖。保留挂载预热、字幕缓存、CD2 与下一集 HTTP 预取。旧下载文件由用户保管。

## 2026.12.12.1-beta

- ETLP 查询播放信息时显式请求非播放模式，避免 Emby 4.11.0.21 把查询当成开始播放并返回 500。
- 隔离环境用同版本 Emby 对照验证，普通视频和 STRM 都能取到媒体来源。无需更改 Emby、反代或 CD2 配置。
- 油猴脚本版本为 2026.12.12.1；更新脚本后刷新 Emby 网页再试。

## 2026.12.12-beta

- 为 Emby 播放信息请求补充当前登录用户。此版只补用户信息，实机确认 Emby 4.11.0.21 仍会返回 500。
- 脚本自己的查询不会重复触发播放或网页按钮更新；Jellyfin、网页播放器模式与 CD2 处理保持不变。
- 油猴脚本版本更新为 2026.12.12。已装旧脚本的用户，需先更新油猴脚本并刷新 Emby 网页。

## 2026.11.22-beta

移除旧 qBittorrent 播放接口及其专用媒体转发。见[发布记录](2026-11-22-beta-release.md)。

## 2026.11.12-beta

修复多版本 STRM 选择、缓存预热失败处理和实例锁顺序，适配非管理员的替代媒体源。见[发布记录](2026-11-12-beta-release.md)。

## 更早版本

早期条目记录的是发布时的行为。现行默认配置与功能以[配置手册](../FUNCTIONS.md)为准。稳定版和 9 月测试版的验证情况见[历史维护记录](2026-12-28-maintenance-history.md)。

## 2026.08.14-release-channels

### 分支与发布频道整理

- `stable` 作为默认稳定分支，`beta` 作为测试分支，`main` 只用于同步上游。
- 新增统一的频道打包入口：只能从对应分支生成 `etlp-remote-control-stable.zip` 或
  `etlp-remote-control-beta.zip`，并同时生成 `.sha256` sidecar。
- Windows 频道包现在同时携带 Python 3.9 x86 embedded runtime 与 `third_party/*.whl`；
  用户不需要单独安装 Python，首次启动只从包内本地准备依赖，不会联网下载依赖。
- 更新器按安装包内的频道查询 GitHub Releases API，只下载同频道且同时存在 ZIP 与
  sidecar 的 Release 资产；旧版或源码安装继续按 beta 兼容。
- 为兼容旧版 beta 更新器，stable Latest Release 暂时额外保留旧路径所需的 beta ZIP 和
  `.sha256` 兼容资产；新更新器仍按频道 API 选择资产。
- 油猴脚本保留同一脚本身份，update/download/homepage/support URL按频道指向对应
  分支；同一安装不应同时启用 beta 和 stable 两套脚本。
- 历史 beta tag 保留用于回滚，历史说明不因频道整理而改写。

## 2026.08.06-clouddrive2-beta

> 当前 beta 分支包含 CloudDrive2 STRM 支持、本地网关播放、远程轮询稳定性
> 以及 mpv 起播窗口时序优化；同时保留本分支已有的 Emby 控制台遥控能力。

### 新增：Emby 控制台远程控制（mpv/IINA）

- 独立的 `[remote_control] enable = yes`（默认开启）控制通道：当前 mpv/IINA
  播放会以独立 Emby 会话身份建立控制 WebSocket，声明 Pause/Unpause/
  PlayPause/Seek/Stop/DisplayMessage 能力。
- Emby 网页控制台可对当前播放暂停、继续、seek、发送消息；命令会转给本地
  mpv/IINA，并立即回传播放状态（Playing/Progress/Stopped、暂停/恢复/倍速事件）。
- 断线自动重连（指数退避）、心跳保活、暂停状态确认后才回执；所有失败都
  只降级为“无遥控”，绝不影响普通本地播放。
- `websocket-client==1.8.0` 以内置 wheel 形式随包提供（校验 SHA256 后使用），
  无需用户安装 Python 依赖。

### 移除：同步观看房间

- 本版本**不含** watch-together 房间同步（coordinator/store/房间 HTTP 端点/
  油猴同步界面/`[watch_together]` 配置段全部移除）。
- 油猴脚本为无同步功能的版本，元数据和更新地址固定指向本仓库 beta 分支。

### 其他

- 更新器安全化：zip 成员校验（防 zip-slip、符号链接、越界路径）、
  配置文件保护、GitHub 分支归档前缀自动展平；更新源指向本仓库 `beta` 分支。
- 播放进度上报的 `EventName` 修正为服务端协议大小写（`TimeUpdate`）。
- 新增 `scripts/package_beta.ps1` 打包脚本，产出可运行 zip。
- 遥控代码统一更名（remote_control_client / RemoteControlClient），日志
  前缀为 `remote-control`，不再出现 watch-together 字样。
