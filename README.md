# ETLP · embyToLocalPlayer

在 Emby 网页点播放，ETLP 会在这台电脑上打开 mpv 或 mpv.net。你可以从上次的位置继续看，连续播放剧集，也可以在 Emby 控制台暂停、定位和停止播放。

**当前测试版为 [2026.12.28.1-beta](docs/2026-12-28.1-beta-release.md)**，新增 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether) 实时同步。服务端和两端都支持时，两人加入同一房间并打开同一视频，就能互相暂停、继续和拖动进度，主控可以切集。已安装 `2026.12.28` 版 beta 浏览器脚本的用户只需更新程序并刷新 Emby。

[安装](#install) · [升级](#upgrade) · [配置](#configuration) · [常见问题](#faq) · [更新日志](docs/CHANGELOG.md) · [维护文档](docs/README.md)

## 下载

| 频道 | Windows 程序 | 浏览器脚本 |
| --- | --- | --- |
| **beta** · 2026.12.28.1-beta | [GitCode 下载 ZIP](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2026.12.28.1-beta/attach_files/etlp-remote-control-beta.zip/download) · [校验文件](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2026.12.28.1-beta/attach_files/etlp-remote-control-beta.zip.sha256/download) · [GitHub 备用](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.28.1-beta) | [安装 beta 脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/beta/user_script/embyToLocalPlayer.user.js) |
| stable · 2026.09.11 | [GitCode 发布页](https://gitcode.com/h0pe14o/embyToLocalPlayer/releases/tag/2026.09.11) · [GitHub 发布页](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.09.11) | [安装 stable 脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/stable/user_script/embyToLocalPlayer.user.js) |

程序和脚本选同一行，浏览器里只启用一份。测试版下载 `etlp-remote-control-beta.zip`，稳定版下载 `etlp-remote-control-stable.zip`。两者都自带 Windows Python 运行时，播放器需另行准备。页面上的源码压缩包适合[从源码运行](#source)。

> 从旧版升级前请确认使用范围。当前 beta 支持 Emby 与 mpv 系列。依赖 Jellyfin、Plex、其他播放器、下载管理或 Telegram 通知时，请先保留可用的旧版目录和对应脚本。参见[2026.12.12.1-beta](docs/2026-12-12.1-beta-release.md)。

<a id="install"></a>

## 安装

1. **准备程序。** 在下载目录打开 PowerShell，运行 `Get-FileHash .\etlp-remote-control-beta.zip -Algorithm SHA256`，与同名 `.sha256` 文件中的摘要比对。稳定版请换成对应文件名。匹配后解压到单独的可写目录。
2. **指定播放器。** 可以把 mpv 放到程序目录的 `mpv_embed\mpv.exe`，也可以打开 `embyToLocalPlayer_config.ini`，按下面的例子修改已有的两项。路径换成自己的，保留其他设置。
3. **启动服务。** 双击 `embyToLocalPlayer_debug.bat`，选 `1`。保留这个窗口，打开 [本机服务检查页](http://127.0.0.1:58000/)，看到 `Server is running` 就可以继续。
4. **安装脚本。** 在装有 Tampermonkey 或 Violentmonkey 的浏览器中打开上表的脚本链接。确认安装或更新，刷新 Emby 网页。在脚本菜单中确认当前服务器已启用 ETLP，第一次先关闭“读取硬盘模式”。
5. **试播。** 在 Emby 点开一部普通影片。确认 mpv 已经起播，播放一段时间后关闭播放器，回到 Emby 刷新页面，检查“继续观看”中的进度。

```ini
[exe]
mpv = C:\Apps\mpv\mpv.exe

[emby]
player = mpv
```

使用 mpv.net 时，把 `[exe] mpve` 改为 `mpvnet.exe` 的实际路径，再把 `[emby] player` 改为 `mpve`。菜单 `2` 可添加开机启动并在后台运行，建议先用 `1` 完成试播。

<a id="upgrade"></a>

## 升级

1. 备份正在使用的 INI，播放结束后在启动菜单选 `7` 关闭旧服务。
2. 重新打开启动菜单选 `6`，更新当前频道。更新器先查 GitCode，失败时再查 GitHub。校验通过后保留用户 INI，把新模板写入 `embyToLocalPlayer_example.ini`。有差异时可对照 `embyToLocalPlayer_diff.ini` 手动合并。
3. 用菜单 `1` 启动，核对日志中的 `ETLP release=` 和 `ini path`。再到浏览器脚本管理器检查脚本版本并刷新 Emby 页面。更新程序包不会替浏览器安装脚本。

切换频道或恢复旧版时，建议解压到新目录，核对配置后再切换脚本。只运行一个 ETLP 实例。需要恢复 `2026.12.12.1-beta` 时可使用[旧程序](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.12.1-beta)和[对应脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/2026.12.12.1-beta/user_script/embyToLocalPlayer.user.js)。

<a id="configuration"></a>

## 配置

[仓库默认模板](embyToLocalPlayer_config.ini)使用系统能找到的 mpv，默认允许所有服务器连播，开启远控和进度回传。盘符、云端映射和版本偏好按需填写。`2026.12.28.1-beta` 随包提供此模板。从上一版升级时继续使用原配置，请核对旧的示例路径和版本偏好。

| 想做什么 | 从哪里设置 |
| --- | --- |
| 直接播放 Emby 网络流 | 保持“读取硬盘模式”关闭。需要回到网页播放时，在脚本菜单禁用当前服务器的 ETLP。 |
| 用本地文件或 NAS 挂载盘 | 先确认本机能打开文件，再按[路径映射示例](FUNCTIONS.md#paths)填写 `[src]` 和 `[dst]`，打开“读取硬盘模式”。 |
| 用 STRM 和 CloudDrive2 | 按[STRM 与 CloudDrive2](FUNCTIONS.md#strm-and-cd2)核对本地媒体路径、云端映射和令牌。 |
| 连播、字幕和片头 | 查看[连播与预取](FUNCTIONS.md#playlist)及[版本、字幕与章节](FUNCTIONS.md#media-options)。 |
| 调整 Emby 控制台和进度 | 查看[远控与进度](FUNCTIONS.md#progress)。 |

## FAQ

| 现象 | 先检查什么 |
| --- | --- |
| 本机检查页打不开 | 选菜单 `1` 看启动日志。确认端口 `58000` 上是否已有服务，检查 `ini path` 是否指向预期文件。 |
| 点播放仍留在网页 | 核对浏览器脚本已启用、当前服务器未禁用 ETLP、脚本与程序频道一致。更新后刷新页面。 |
| 提示找不到 mpv，或收到 `422` | 检查实际生效的 `[exe]` 和 `[emby] player`。路径指向可执行文件，路径两侧不加引号。 |
| 提示已有播放，或收到 `409` | 先结束上一个播放器会话。菜单 `7` 只关闭 ETLP 服务，已打开的播放器窗口需要单独关闭。 |
| 大列表提示 `413` | 从单集详情页起播。脚本会先精简过大的列表数据，本地服务的请求体上限为 1 MiB。 |
| 网络播放正常，读盘失败 | 检查路径前缀、对应键名和挂载状态。菜单 `4` 可帮助推导映射。 |
| 两人播放时没有同步 | 确认已开启 `[remote_control] enable = yes`，服务端启用了支持实时同步的 EmbyWatchTogether，两端都已加入同一房间并打开同一视频。 |
| 能播放但控制台没有按钮 | 检查 `[remote_control] enable`、mpv IPC、WebSocket 连接和 Emby 会话识别。成功起播不代表远控已连通。 |

反馈问题时请提供程序版本、脚本版本、播放模式和复现步骤。日志或截图请先遮盖令牌、Cookie、完整媒体地址和私人路径。

<a id="source"></a>

## 从源码运行

在仓库根目录使用 Python 3。Windows 源码回归使用过 Python 3.12。先按 [requirements.txt](requirements.txt) 准备依赖，再运行 `python embyToLocalPlayer.py`。macOS 或 Linux 可用 `python3 embyToLocalPlayer.py`。关闭服务用 `python utils/stop_instance.py`，按本机环境替换 Python 命令。独立源代码环境要使用 CD2 时，还需安装匹配平台的 gRPC 和 Protobuf 依赖。

<a id="license"></a>

## 许可与致谢

[hope140/embyToLocalPlayer](https://github.com/hope140/embyToLocalPlayer) 基于 [kjtsune/embyToLocalPlayer](https://github.com/kjtsune/embyToLocalPlayer) 独立维护。感谢上游作者 kjtsune 及所有贡献者。仓库根目录提供 [Apache License 2.0](LICENSE)。再分发时请保留许可证、版权和归属声明，标注修改内容，并留意各文件及[第三方依赖](third_party/README.md)的许可说明。
