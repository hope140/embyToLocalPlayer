# etlp - embyToLocalPlayer

> **当前定位**：这是 [hope140/embyToLocalPlayer](https://github.com/hope140/embyToLocalPlayer) 的独立维护版本，面向 Emby 网页与 mpv 系列播放器，支持路径转换、STRM 和播放进度回传。它基于并跟踪上游 [kjtsune/embyToLocalPlayer](https://github.com/kjtsune/embyToLocalPlayer)，但不是上游默认能力的完整镜像；本文只描述仓库当前代码和配置实际提供的能力。

## 分支与发布频道

| 分支 | 角色 | 打包与 Release | 油猴脚本入口 |
| --- | --- | --- | --- |
| `stable`（默认） | 稳定版 | `scripts/package_stable.ps1`；资产为 `etlp-remote-control-stable.zip` 和对应 `.sha256` | [stable 用户脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/stable/user_script/embyToLocalPlayer.user.js) |
| `beta` | 测试版 | `scripts/package_beta.ps1`；tag 以 `-beta` 结尾；资产为 `etlp-remote-control-beta.zip` 和对应 `.sha256` | [beta 用户脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/beta/user_script/embyToLocalPlayer.user.js) |
| `main` | 上游同步 | 只用于同步上游，不从此分支打包或发布 | 不作为安装入口 |

beta 和 stable 保留相同的 Tampermonkey 脚本身份，安装时只选择一个频道，不要同时安装两份。更新器读取安装包内的频道元数据，只查找对应频道的 Release 资产，不使用跨频道的 `Latest` 下载地址。Release 查询默认使用 GitCode；GitCode API、附件下载或校验失败时，才回退 GitHub。

GitHub 页面上，stable Release 作为 `Latest` 展示，beta Release 标记为 `Prerelease`；这只影响网页展示，不改变更新器按频道查询资产的规则。

为兼容尚未升级的旧 beta 安装，当前 GitHub stable 的 Latest Release 暂时额外保留旧版更新器请求的
`etlp-remote-control-beta.zip` 和对应 `.sha256` 兼容资产。这两个文件内容仍是 beta 包；新更新器不会跨频道使用它们。

### 下载源与校验

更新器按 `GitCode -> GitHub` 的顺序查询对应频道的 Release。GitCode 使用公开 Release API
和附件下载地址；GitHub 是明确的失败回退源。两个来源都必须提供频道对应的 ZIP 和
`.sha256`，若有 `release-plan.json` 还必须通过频道、版本、分支、SHA-256 和包大小校验。
下载的 ZIP 仍会在替换前执行 SHA-256、清单和安全解压校验；GitCode 的附件下载、sidecar、
manifest、ZIP 大小或 SHA-256 校验失败时，会重新选择 GitHub 同频道 Release 并完整重复校验。
两个来源都不可用或校验失败时保持原安装不变并报告失败。

用户脚本继续使用经过实测的 GitHub branch raw 地址。GitCode 内容 API 返回的
`download_url` 包含不可预测的 blob SHA，常见的 branch raw 地址会返回网页内容，当前不作为
Tampermonkey 的 `@updateURL` 或 `@downloadURL`。

### 维护者本地准备 Release

在 `beta` 或 `stable` 分支的干净工作区中运行：

```powershell
pwsh -File .\scripts\release_prepare.ps1 -Version <版本>
```

将 `<版本>` 替换为实际版本号；beta 版本以 `-beta` 结尾，stable 版本不带该后缀。
脚本会根据当前分支自动确定频道，并校验版本后缀、分支和工作区状态；成功后在默认的
`publish/` 目录生成对应 ZIP、SHA-256 sidecar、`release-plan.json` 和中文
`release-notes.md`。Windows 发布包会把 `python_embed` 运行时和 `third_party/*.whl`
一起打进 ZIP，用户不需要另行安装 Python，运行时也不会联网下载依赖。维护者在本机
没有仓库根目录 `python_embed/` 时，应显式传入 Python 3.9 x86 embedded runtime 目录：

```powershell
pwsh -File .\scripts\release_prepare.ps1 -Version <版本> `
  -PythonEmbedDirectory <Python-3.9-x86-embedded目录>
```

该命令只准备本地发布材料，不会 push、创建 tag 或创建 GitHub Release。

确认材料后先运行发布预览：

```powershell
pwsh -File .\scripts\release_publish.ps1 -PlanPath .\publish\release-plan.json
```

预览会重新校验 ZIP、sidecar、包内频道元数据、当前分支和 commit；只有在两个平台的 tag
均已存在、并且明确获得远端发布授权后，才使用 `-Execute` 创建 GitHub Release 并同步
GitCode Release。GitCode 认证使用已登录的 `gitcode` CLI，或由 `GC_TOKEN`/
`GITCODE_TOKEN` 环境变量注入；凭据不会写入源码、配置或日志。该入口不会自动创建 tag
或 push 分支，也不会覆盖同名 Release。若第二个平台创建或上传失败，脚本会只清理本次
已经成功创建的 Release，保留 tag，并报告清理结果；预存 Release 不会被删除。

## 开源许可与致谢

本项目遵循 [Apache License, Version 2.0](LICENSE)。本仓库基于并跟踪上游 [kjtsune/embyToLocalPlayer](https://github.com/kjtsune/embyToLocalPlayer)，在保留原有许可和归属信息的前提下进行独立维护与扩展。感谢上游作者 **kjtsune** 及所有贡献者的开源工作。

再分发或发布修改版本时，请按 Apache License, Version 2.0 要求保留许可证、版权和归属声明，并明确标注已修改的文件或内容。

## 与上游及其他分支的差异

| 范围 | 当前代码 | 说明 |
| --- | --- | --- |
| CloudDrive2 STRM | 支持可选的本地 CloudDrive2 gRPC 解析，并通过 ETLP 本地短期 gateway URL 播放 | 需要本机可访问的 CloudDrive2 API、有效 token 和明确的 `path_map`；这是本分支的实验扩展，不应当当作上游默认能力。 |
| Emby 控制台远程控制 | 内置当前机器播放器的独立控制通道，面向 mpv 系列 | `[remote_control] enable = yes` 默认开启；控制当前播放器的暂停、继续、seek、停止和消息显示，不建立房间、不让多台设备互相跟随。 |
| 实时进度回传 | mpv 系列 可在播放中回传进度和暂停状态 | 由 `[dev] playing_feedback_*` 控制；普通进度回传在实时通道不可用时兜底。 |
| 同步观看房间 | **不包含** | 本分支不提供房间、参与者、同步播放或跟随观看能力；该能力请使用独立项目 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether)。 |
| 旁线功能 | **不作为本分支能力提供** | 不承诺豆瓣/Bangumi、Simkl/Trakt、聚合搜索等能力；不要把上游 README 或其他实验分支的旧文案复制到这里。 |

## 主要能力

- 从 Emby 网页启动 mpv、mpv.net 或目录内的 mpv_embed。可在脚本菜单切换回网页播放器。
- 支持网络播放、读取硬盘模式、服务端路径到本地/挂载路径的转换，以及 `.strm` 直连或本地定位。
- 支持单集和播放列表连续播放；可按版本关键词选择视频并尝试保持下一集版本。
- 支持外挂字幕、字幕缓存、日志和播放器按路径选择等配置化能力。
- 显式播放列表按当前条目取相邻最多 200 项。不同目录的同名视频按媒体源区分，切集后分别回传。
- 可选用 mpv 脚本发送 `script-message intro-start-sec 75.5`，让 ETLP 在本次服务运行期间记住同一服务器、用户、剧集和季的片头位置。发送 `0` 清除。已有续播位置或章节时优先使用原信息。

## 安装与启动

### 1. 安装浏览器脚本

1. 安装 Tampermonkey 或 Violentmonkey。
2. 按需安装一个频道的 [stable 用户脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/stable/user_script/embyToLocalPlayer.user.js) 或 [beta 用户脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/beta/user_script/embyToLocalPlayer.user.js)，刷新 Emby 页面。两者不要同时安装。
3. 从 [GitCode Releases](https://gitcode.com/h0pe14o/embyToLocalPlayer/releases) 选择对应频道的 Release，下载 `etlp-remote-control-stable.zip` 或 `etlp-remote-control-beta.zip` 及其 `.sha256`，解压到英文路径；GitCode 不可用时可从 [GitHub Releases](https://github.com/hope140/embyToLocalPlayer/releases) 获取。发布包包含 `python_embed` 的 Windows Python 3.9 x86 运行时、`third_party/*.whl` 依赖、`embyToLocalPlayer_config.ini` 和 Windows 启动脚本；首次启动只会从包内本地准备依赖，不会联网下载。

### 2. Windows

发布包根目录的 `embyToLocalPlayer_debug.bat` 提供以下入口：

- `1`：在当前窗口启动 `embyToLocalPlayer.py`，便于查看日志。
- `2`：写入 Windows 启动文件夹并后台启动。
- `3`：打开启动文件夹。
- `4`：打开路径转换辅助工具。
- `5`：复制当前启动命令到剪贴板。
- `6`：运行当前安装包频道的更新程序；源码分支和包内频道元数据必须一致。
- `7`：通过本机 HTTP 接口请求 ETLP 优雅退出。

源码检出时，启动脚本位于 `utils/others/embyToLocalPlayer_debug.bat`；也可以直接运行：

```powershell
python embyToLocalPlayer.py
```

也可以直接运行 `python utils/stop_instance.py`，或在 Windows 菜单选择 `7` 关闭
正在运行的 ETLP。关闭命令只访问 `http://127.0.0.1:58000/shutdown/`，服务端仅接受
回环客户端并要求 `X-ETLP-Protocol: 1`。成功请求后 ETLP 会退出本地 HTTP 服务并由主进程
释放实例锁；已经启动的外部播放器窗口不会被强制终止。

看到日志中的 `serving at 127.0.0.1:58000` 后，再回到网页点击原有播放按钮测试。关闭控制台会停止本地服务。

### 3. macOS / Linux

在仓库根目录运行：

```bash
python3 embyToLocalPlayer.py
```

源码中的 `utils/others/etlp_run.command` 可作为 macOS/Linux 的简单启动入口；macOS 需要先赋予执行权限。开机启动请使用系统自己的登录项或桌面会话配置，先确认手动启动和播放正常。

## 基础模式与配置

配置示例为 `embyToLocalPlayer_config.ini`。如果目录中有平台专用 INI 或 `embyToLocalPlayer.ini`，先查看启动日志中的实际配置文件。修改后重启本地服务。

### 选择播放器与升级

1. 在 `[exe]` 将 `mpv` 或 `mpve` 指向可用的 mpv 或 mpv.net，再把 `[emby] player` 设为对应别名。示例默认选 `mpv`。播放器需要单独准备。
2. 也可以将 mpv 放在程序目录的 `mpv_embed/mpv.exe`。ETLP 自动识别新放入的程序，选择结果只在运行时生效。路径规则 `[dev] player_by_path` 仍可指向其他 mpv 别名。
3. 升级时保留原有 INI。若旧选择不可用，ETLP 尝试已配置的 mpv 系列程序，全部不可用时网页提示检查路径。历史下载任务不会恢复，原有媒体、下载目录及旧配置由用户保管。
4. 使用 [2026.12.28-beta](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.28-beta) 时请同时更新 [beta 用户脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/beta/user_script/embyToLocalPlayer.user.js) 到 `2026.12.28`，再刷新 Emby 网页。

按需设置 `[playlist] prefetch_host` 和 `prefetch_percent`。默认值 `100` 关闭 HTTP 预取。匹配服务器且播放进度超过设置的百分比时，ETLP 读取下一集开头 8% 和末尾 2% 后丢弃数据。此功能会消耗流量，挂载盘预热和 STRM 字幕缓存各用自己的开关。

### 读取硬盘模式与路径转换

- 浏览器脚本的 `mountDiskEnable` 控制是否把媒体交给本地/挂载文件；`webPlayerEnable` 可保留网页播放器。
- `[src]` 与 `[dst]` 使用同名键成对配置：把 Emby 显示的服务端前缀替换为客户端本地前缀。客户端必须确实能访问目标文件或挂载点。
- `force_disk_mode_path` 可按服务端路径前缀强制读取硬盘模式；`path_check` 控制路径转换时是否额外检查文件存在。

### CloudDrive2 STRM 前置条件

`[clouddrive2]` 默认配置为：

```ini
[clouddrive2]
enable = yes
origin = http://127.0.0.1:19798
api_token =
path_map = X:\115=>/115open/115
request_timeout_seconds = 2
refresh_parent_levels = 3
```

使用前必须满足：

1. 本机 CloudDrive2 的 gRPC API 可从 `origin` 访问；该地址不是 Emby 登录地址。
2. 提供 CloudDrive2 API token。优先设置环境变量 `ETLP_CLOUDDRIVE2_TOKEN`，否则填写 `api_token`；不要把真实 token 提交到仓库。
3. 为 Windows 盘符或 UNC 路径配置明确的 `path_map`，格式为 `本地前缀=>云端前缀`。它必须和 `[src]/[dst]` 产出的本地挂载路径一致。
4. ETLP 会把可解析的本地 `.strm` 路径登记到本地短期 `/cd2/<nonce>` gateway，再按需解析 CloudDrive2 URL；解析失败会回退原挂载盘文件，不应把 gateway 当成公网媒体服务。

`refresh_parent_levels` 控制文件未找到时从直接父目录向上探测的最大祖先层数，默认值为 `3`。直接父目录算第 1 层，因此可覆盖常见的“分类→剧名→Season→文件”目录；可配置范围为 `1`–`8`，非法值回退为 `3`。层数越大，冷目录缺失时可能产生更多刷新请求。

没有 token、`path_map` 或可用 gRPC 依赖时，CloudDrive2 gateway 不会接管播放；这不等同于 CloudDrive2 已经配置成功。

### 进度回传与 Emby 控制台

```ini
[emby]
update_progress = yes

[dev]
playing_feedback_enable = yes
playing_feedback_interval = 30
playing_feedback_host =

[remote_control]
enable = yes
```

- `playing_feedback_enable` 控制 mpv 系列 的实时进度和暂停状态回传；`playing_feedback_interval` 最低为 10 秒；`playing_feedback_host` 可限制生效的服务器域名关键字。
- `[emby] update_progress` 控制普通最终回传。普通实时通道已成功上报停止时直接结束，失败时尝试完整回传。远控会话按独立的播放身份收尾。
- `[remote_control] enable` 控制当前 mpv 系列 的 Emby 控制台通道。服务端需要识别到对应活动会话和能力声明，网页控制台按钮才会出现；关闭它不会关闭普通播放或最终进度回传。

更多配置、模块导航、支持矩阵和边界约束见 [FUNCTIONS.md](FUNCTIONS.md)。

## 不在当前应用范围内

以下内容不属于当前应用的交付承诺：

- 同步观看房间、参与者管理、跨设备跟随播放；该能力请使用独立项目 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether)。
- 豆瓣/Bangumi、Simkl/Trakt 和聚合搜索等旁线集成。当前 beta 分支已移除旧 qBittorrent 播放接口及其专用文件转发入口。
- 把 CloudDrive2 gateway 直接暴露到公网，或把本地服务当成通用媒体服务器。

如果需要比较上游实现，请直接查看 [上游仓库](https://github.com/kjtsune/embyToLocalPlayer)；上游文档中的功能、配置和 FAQ 不自动适用于本分支。
