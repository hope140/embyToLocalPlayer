# ETLP 历史维护记录

本页保留截至 2026-12-28 已归档的维护证据、旧版成品信息和阶段性复盘。下文的功能、测试文件、分支和验收记录都以对应日期为准。当前版本与接下来的工作请看[项目状态](项目当前状态与后续开发计划.md)。

## 发布经过

此前截至 `7042678` 的修复曾完成实际验收，并整理为 `2026.09.11` stable 正式版；
这份历史验收不覆盖其后的单实例、关闭入口及 STRM 改动。

beta 随后增加了 S46 单实例与单活动播放、S47 优雅关闭、S48 STRM 路径兼容及后缀修复，
已发布 `2026.09.12.2-beta`。随后完成 S52 mpv 播放列表启动时序修复，并发布
`2026.09.12.3-beta`。2026-10-31 已完成 S49–S51 的本地修复，处理多版本 STRM 错路径、缓存预热失败和锁前业务初始化问题；随后适配上游非管理员多版本数据补全，并移植日志、请求标识及启动器系统 PATH 补丁。

已将此前验收的 beta 发布为 `2026.11.12-beta`。2026-11-12 维护者确认此前已验收、仅未发版，不重复要求使用验收。新构建包另已完成 Python 3.9.13 x86 与 3.12 各 332 项测试及隔离成品启动检查；GitCode 标签正常镜像同步后，已完成双平台发布与公开资产回读。此前验收包的精确哈希和逐平台清单未留在现有记录中，不据此扩大为全平台验收；见 [发布记录](2026-11-12-beta-release.md)。

`2026.11.22-beta` 通过 [PR #9](https://github.com/hope140/embyToLocalPlayer/pull/9) 移除旧 qBittorrent 播放及专用媒体转发，清理相关旧代码、油猴权限和示例配置。Windows Python 3.12 与官方 3.9.13 x86 各通过 332 项回归，隔离解压包通过启动、关闭及已移除路由验证。本次没有进行真实客户端联机播放。见 [该版发布记录](2026-11-22-beta-release.md)。

`2026.12.12.1-beta` 在查询 Emby 4.11.0.21 的播放信息时明确使用非播放模式。普通视频和 STRM 均在隔离服务上验证能取得播放信息，Windows 回归及包启动、关闭已验证。已有用户需更新浏览器油猴脚本；已验证此前失败条目可在实际 Windows 客户端起播。见 [该版发布记录](2026-12-12.1-beta-release.md)。

此前 stable 验收和发布覆盖了以下内容：

- 连续播放时逐集获取和传递章节，按实际媒体路径向 mpv/mpv.net 补入章节，并保留媒体原生章节。
- 不落盘 HTTP 预取独立于持久缓存下载器，失败时不阻断播放，也不创建缓存任务和锁文件。
- 更新配置只有新增分区时也能生成差异提示。
- 持久缓存 Range 下载先验证响应，再写入文件；错误响应不会覆盖已有缓存，短读可以从下一个字节继续。
- 用户脚本日志生成脱敏快照，动态标题、字幕、文件名和 STRM 路径使用文本节点。

## 版本与验证记录

| 工作 | 当前状态 | 证据 |
| --- | --- | --- |
| 逐集章节和播放器注入 | 已完成 | `tests/test_chapters.py`、`tests/test_players.py`；用户实际连续播放验收通过 |
| 不落盘 HTTP 预取 | 已完成 | `tests/test_discard_prefetch.py`；首尾 Range、HEAD、短读和错误响应测试通过 |
| 配置差异新增分区 | 已完成 | `tests/test_update_config_diff.py` |
| 持久缓存 Range 保护 | 已完成 | `tests/test_downloader_range.py`；本地 HTTP 服务验证 200、403、错误范围、206 和短读 |
| 用户脚本日志和 DOM 安全 | 已完成 | `tests/user_script_security.test.cjs`、Python Node 桥接测试、本地 Edge DOM 检查 |
| 2026.12.28-beta 自动化回归 | 各 333 项通过 | 2026-12-28，Windows Python 3.12.13 和 3.9.13 x86 完整回归，另验证 Node 13 项及打包、升级、关闭 |
| 历史基线自动化回归 | 332 项通过 | 2026-11-22，Windows Python 3.12 / 3.9.13 x86 各运行完整 unittest 测试集，包含用户脚本及打包 dry-run 测试 |
| mpv 播放列表启动时序 | 已实现；整体验收说明见发布记录 | `65bcdd9`；等待 `time-pos` 有效变化后才添加前后集，覆盖等待、超时和 IPC 关闭测试 |
| ETLP 单实例和单活动播放窗口 | 已补齐锁前初始化修复 | `3119fd5`；真实子进程验证锁竞争、自动恢复、端口冲突和关闭后重启 |
| 优雅关闭入口 | 已实现 | `d5cf121`；HTTP 关闭、脚本协议、socket 关闭和锁释放测试通过 |
| STRM 路径及后缀兼容 | 已补齐选中版本一致性 | `1fc8e95`；缺映射时保持选中源服务端流，后缀行为保留 |
| 缓存失败调用方 | 已修复 | `9ad0ac7`；预热失败不派发缓存，恢复失败保留任务 |
| 旧版 Windows 包与实际播放 | 历史验收通过 | 此前 Python 3.9.13 x86 包内检查及用户 Emby/CD2 反馈；不代表本轮修复后的成品验收 |
| 历史 beta 发布 | `2026.11.22-beta` | 双平台公开 ZIP、sidecar、发布清单回读一致，详见发布记录 |
| stable 发布 | `2026.09.11` | API 已复核 tag；资产哈希与旧 beta 兼容副本沿用此前发布记录，本次未重新验包 |

2026.11.22-beta 历史包信息：

- ZIP：`etlp-remote-control-beta.zip`
- 大小：13,329,260 bytes。
- SHA-256：`c826db170a80cff6e793d20f7258de3bbdd3d1107876297de11ff02abb30f444`。
- GitHub：[下载 ZIP](https://github.com/hope140/embyToLocalPlayer/releases/download/2026.11.22-beta/etlp-remote-control-beta.zip)
- GitCode：[下载 ZIP](https://gitcode.com/h0pe14o/embyToLocalPlayer/releases/download/2026.11.22-beta/etlp-remote-control-beta.zip)
- 两个平台的 ZIP、sidecar 和 `release-plan.json` 下载回读哈希一致。

stable 包信息（大小、哈希与兼容资产为此前发布验收记录）：

- ZIP：`etlp-remote-control-stable.zip`
- 大小：17,529,520 bytes
- SHA-256：`06cb7dba6e5c10a0bbb1d0d0de770137aaa43d220888f4215d591c5564aa7e1b`
- GitHub：[下载 ZIP](https://github.com/hope140/embyToLocalPlayer/releases/download/2026.09.11/etlp-remote-control-stable.zip)
- GitCode：[下载 ZIP](https://gitcode.com/h0pe14o/embyToLocalPlayer/releases/download/2026.09.11/etlp-remote-control-stable.zip)
- GitHub stable Release 另外保留了 `2026.09.08-beta` 的 ZIP 和 sidecar，兼容旧 beta 更新器。

## 阶段 A 维护记录

已按独立 Stack 串行完成本地实现与审核，详细边界、文件所有权、测试命令和回滚方式见
[修复计划](2026-09-12-review-fix-plan.md)。

| Stack | 结果 | 验收重点 |
| --- | --- | --- |
| S49 | STRM 本地路径跟随选中版本 | A/B 手动选择、自动偏好、缺失映射、HTTP/路径型源、首次播放与连播 |
| S50 | 预热结果传递到缓存播放和恢复下载调用方 | 首段/尾段失败、短读、有限重试、实际分派地址、暂停/取消/只读 |
| S51 | 实例锁先于服务与后台任务初始化 | GUI 自动恢复、真实入口子进程、第二实例退出、导入失败、端口冲突、关闭重启 |

阶段出口已满足：三个复现均进入正式测试并通过，主线程已审核完整 diff，集成全量回归通过。
修复不与新功能、运行时迁移或配置格式调整混在同一批交付。

缓存问题也存在于本地 `origin/stable@e98e2c3` 代码基线：该提交包含 `7042678`，
修复前下载器与 S50 基础相同。2026-10-31 已核对 stable 的下载器及下载回归文件 blob 均与 S50 基础一致，具备独立回移条件；本次未改 stable。回移时仍须复核最新基线、执行稳定线测试与成品验收，再决定发布。

## 历史复盘

2026-09-12 的历史整理根据 `65bcdd9`、此前 stable 验收、290 项回归（4 项跳过）、模拟复现及
两平台发布回读记录形成。2026-10-31 已根据当前实现、332 项完整回归和真实入口子进程结果
更新本地状态；本次未执行真实媒体客户端组合或实际 Python 3.9 x86 成品验收，也未重验发布资产。

Knowledge Findings：选中版本必须绑定对应 sidecar；缓存预热失败必须传递到调用方；
实例锁需要覆盖有副作用的模块初始化；mpv 播放列表变更必须等待首集进度推进，并在超时或
IPC 关闭时安全放弃追加。这些约束的证据与实施门槛已记录在修复计划和对应测试中。
搜索既有经验条目后，已更新单实例、章节、缓存和 STRM 约束，新增多版本列表身份条目。
当前维护恢复既有约束，无需新增 ADR；详细证据见本次维护记录及对应测试。
