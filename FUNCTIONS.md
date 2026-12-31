# ETLP 功能与配置手册

[安装与升级](README.md) · [默认 INI](embyToLocalPlayer_config.ini) · [常见问题](README.md#faq) · [维护与测试](docs/README.md)

本文按仓库的通用模板说明。正在使用 `2026.12.28-beta` 的用户请先看实际 INI。该版本的 ZIP 早于这次模板整理，保留了当时的示例路径、主机关键词和版本偏好。

## 找到生效的配置

ETLP 每次只选一个 INI。按下表从上到下找，遇到第一个存在的文件就停止。各文件之间不会合并。

| 顺序 | 程序目录下的文件 | 用途 |
| --- | --- | --- |
| 1 | `embyToLocalPlayer-Windows.ini`、`embyToLocalPlayer-Darwin.ini` 或 `embyToLocalPlayer-Linux.ini` | 当前平台专用配置 |
| 2 | `embyToLocalPlayer.ini` | 自己维护的通用配置 |
| 3 | `embyToLocalPlayer_config.ini` | 随包模板，也是首次解压后的默认配置 |

要单独维护个人配置，可复制完整模板为 `embyToLocalPlayer.ini` 后修改。先检查有没有优先级更高的平台文件。用 UTF-8 保存，修改后重启服务，在启动日志中核对 `ini path`。

更新器会另外写出 `embyToLocalPlayer_example.ini`。新模板增加了配置项，或某个值与本地不同，更新器会把对应的示例值写进 `embyToLocalPlayer_diff.ini`。差异文件可能来自上一次更新，请看修改时间。这里的值不会自动套用。仅本地存在的键不会列出。极老版本的字幕和 STRM 字段会在启动时触发独立的备份与迁移。

如需双向比较，在程序目录运行下列命令，将第一个文件名换成实际生效的文件。**输出含原始配置值**，仅供本机查看。

```powershell
.\python_embed\python.exe .\utils\config_diff.py .\embyToLocalPlayer_config.ini .\embyToLocalPlayer_example.ini
```

## 播放器

`[exe]` 左边是别名，右边是可执行文件的路径或系统能找到的命令。`[emby] player` 填别名。选用下表示例时修改对应行，避免在同一分区重复写键。

| 使用方式 | `[exe]` 示例 | `[emby] player` |
| --- | --- | --- |
| 已加入 PATH 的 mpv | `mpv = mpv` | `mpv` |
| Windows mpv | `mpv = C:\Apps\mpv\mpv.exe` | `mpv` |
| Windows mpv.net | `mpve = C:\Apps\mpv.net\mpvnet.exe` | `mpve` |
| macOS mpv.app | `mpvm = /Applications/mpv.app/Contents/MacOS/mpv` | `mpvm` |
| Linux Flatpak | `flat_mpv = /var/lib/flatpak/exports/bin/io.mpv.Mpv` | `flat_mpv` |

- **便携目录**。把 mpv 及其运行文件放在程序目录下，入口为 `mpv_embed/mpv.exe`。新放入的便携版优先于常规默认项。这个选择只在运行时生效。
- **按路径选择**。`[dev] player_by_path` 先于默认项。按分号划分规则，逗号划分同一规则中的匹配词，忽略大小写，先匹配的规则优先。示例值 `mpve: anime, concert ; mpv: \.iso$, __bdmv`。路径关键词支持正则表达式。填写时请留意 `.` 等特殊字符。
- **找不到时**。ETLP 会在可识别的 mpv 别名中继续查找。若程序都不可用，网页会提示 `422 mpv_not_configured`。只把目录起名为 mpv 不能让其他播放器获得 IPC 支持。
- **启动方式**。`[emby] fullscreen = yes` 请求全屏。mpv.net 通过 IPC 的 `sub-add` 加载外挂字幕，并用 `--auto-load-folder=no` 避免重复添加邻近文件。标准 mpv 使用 `--autocreate-playlist=no`。`[dev] mpv_input_ipc_server` 通常留空。

<a id="paths"></a>

## 路径映射

只有本机能直接打开媒体时，才需要在脚本菜单开启“读取硬盘模式”。如果服务端与本机看到的文件路径相同，`[src]` 和 `[dst]` 可以都留空。

假设 Emby 显示 `/srv/media/shows/示例剧/S01E01.mkv`，本机可以打开 `M:\Shows\示例剧\S01E01.mkv`，就在已有分区中填入同名键。

```ini
[src]
shows = /srv/media/shows/

[dst]
shows = M:\Shows\
```

`shows` 可以换成别的名字，两侧必须相同。ETLP 按配置顺序匹配路径开头，区分大小写。建议更具体的前缀写在前面，两侧的目录前缀都保留末尾分隔符，以免 `/shows` 也匹配 `/shows-old`。

| `[dev]` 选项 | 模板值 | 使用说明 |
| --- | --- | --- |
| `path_check` | `no` | 改为 `yes` 后检查转换目标是否存在，并尝试 Unicode NFC/NFD 文件名。慢挂载可能增加等待。 |
| `force_disk_mode_path` | 空 | 对指定的服务端路径前缀强制读盘。通常保留空值，使用浏览器开关。 |
| `strm_direct_host` | 空 | 指定可直连 STRM 内部地址的 Emby 主机关键词。播放器须能访问目标。 |

<a id="strm-and-cd2"></a>

## STRM 与 CloudDrive2

**先确认两次转换。** 仍用上面的 `shows` 映射。Emby 条目为 `/srv/media/shows/示例剧/S01E01.strm`，媒体源能确定后缀为 `.mkv`，就会尝试本地 `M:\Shows\示例剧\S01E01.mkv`。如果 CD2 里对应文件为 `/Library/Shows/示例剧/S01E01.mkv`，再填写以下分区。

```ini
[clouddrive2]
enable = yes
origin = http://127.0.0.1:19798
api_token =
path_map = M:\Shows=>/Library/Shows
request_timeout_seconds = 2
refresh_parent_levels = 3
```

通用模板默认关闭 CD2。需要时设为 `yes`，并让启动 ETLP 的进程能读到 `ETLP_CLOUDDRIVE2_TOKEN`，或只在本机 INI 中填写 `api_token`。环境变量优先。`origin` 填 CD2 API 地址。`path_map` 填一对本地前缀与云端前缀，Windows 盘符和 UNC 路径均须明确映射。

`request_timeout_seconds` 是单次请求的超时秒数。查找失败时可从直接父目录向上刷新。`refresh_parent_levels` 默认 3，非整数回到 3，整数限制在 1 到 8 之间。

**如何确认走了 CD2。** 看到 `/cd2/` 说明播放器正在访问本地网关。日志中的 `cd2 gateway resolve kind=media status=success` 才表示媒体地址解析成功。若解析失败，网关会依次尝试可读的挂载媒体、已登记的网络地址、同名 STRM 指针里的有效 HTTP 地址。只看到成功起播，无法判断走的是哪条路径。

### STRM 本地选项

| `[dev]` 选项 | 模板值 | 作用 |
| --- | --- | --- |
| `strm_local_by_file_path` | `yes` | 读盘时按选中版本的 STRM 路径找同名媒体。 |
| `strm_local_fallback_ext` | 空 | 当原文件名、内部路径和受支持的查询参数都不能确定媒体后缀时使用。只有确定媒体类型时才填写，例如 `mkv`。无法推导时回退网络播放。 |
| `strm_local_path_retry_seconds` | `8` | 等待本地媒体路径就绪的秒数。设为 0 不重试。 |
| `strm_local_path_preheat` | `yes` | 打开已就绪的挂载文件，读取开头一小段。 |
| `strm_local_path_preheat_bytes` | `65536` | 单文件预热读取上限，单位为字节。 |
| `strm_local_path_preheat_timeout_seconds` | `3` | 预热最多等待的秒数。超时后继续原播放流程。 |
| `strm_local_subtitle_cache` | `yes` | 缓存本地 STRM 使用的 Emby 外挂字幕，失败时沿用字幕 URL。 |
| `strm_local_subtitle_cache_days` | `30` | 字幕缓存保留天数，0 关闭按时间清理。 |
| `strm_local_subtitle_cache_max_mb` | `200` | 缓存总量上限，单位 MiB，0 关闭按大小清理。 |

字幕放在 `.tmp/subtitles`，每次启动后首次使用该缓存时执行清理。字幕缓存、挂载文件预热和 HTTP 预取互相独立。

<a id="playlist"></a>

## 连播与预取

`[playlist] enable_host` 留空时所有服务器均可使用连播。若只想对部分服务器启用，可填 `media.example.org, 192.168.1.10:8096`。这里按文本片段匹配，单个点会匹配很多域名和 IP 地址。

**查询条数和播放器条数分开计算。** 显式长列表每次围绕起播项查询最多 200 项，保持列表顺序。`item_limit = -1` 使用 mpv 默认值 10。支持前插的 mpv 最多加入前 10 项，向后取的 10 项包含当前项。设为 `0` 时只播放当前项，仍可能查询列表。起播项无法可靠匹配时保留当前视频。

CD2 按实际加入 mpv 队列的条目登记临时地址。远控跳到队列外的其他集时，再为选中的那一集登记。网关默认保留 500 条记录，自定义超长队列或连续选集超过容量时，较早的地址可能失效。

以下示例只在指定服务器上，当前媒体路径含 `/shows/` 且进度超过 90% 时预取下一集。

```ini
[playlist]
prefetch_host = media.example.org
prefetch_path = /shows/
prefetch_percent = 90
```

模板中 `prefetch_percent = 100`，`prefetch_host` 留空，两者任一条件都足以关闭预取。`prefetch_path` 留空则不限制路径。启用后会尝试读取下一集前 8% 和最后 2% 的数据。读取结果直接丢弃，仍会消耗流量。从挂载盘读取的本地媒体可使用单独的路径预热设置。

<a id="media-options"></a>

## 版本、字幕与章节

- `[dev] version_prefer` 默认留空，未手选时使用第一个媒体源。需要偏好时可填 `remux, x265, web-dl`。首播按关键词顺序匹配。`[playlist] version_filter` 使用正则表达式区分剧集版本。
- `[dev] version_prefer_for_playlist = yes` 允许在同版匹配失败时按偏好补齐，连播时会把偏好词作为正则表达式。显式播放列表保留用户选定的条目，避免自动展开其他版本。
- `[dev] subtitle_priority` 根据字幕显示名筛选，按逗号顺序尝试，英文用小写。未手选且没有外挂字幕时也会尝试内封字幕。`sub_extract_priority` 可从其他版本选取字幕，默认留空。
- `[dev] pretty_title = yes` 尝试生成剧名、季集号和文件名。mpv 已有内嵌章节时优先保留，否则按实际加载路径补入对应条目的 Emby 章节。
- 可在 mpv 控制台发送 `script-message intro-start-sec 75.5` 记住片头结束位置，单位为秒。发送 `script-message intro-start-sec 0` 清除。记录按服务器、用户、剧集和季区分，重启 ETLP 后消失。已有续播位置或章节时优先使用原信息。

<a id="progress"></a>

## 远控与进度

| 设置 | 模板值 | 控制范围 |
| --- | --- | --- |
| `[remote_control] enable` | `yes` | 为当前播放建立独立的 Emby 会话，接收暂停、继续、定位、停止及显示消息命令。 |
| `[dev] playing_feedback_enable` | `yes` | 独立远控客户端未启动时的普通实时反馈。网络 STRM 等部分场景会跳过该通道。 |
| `[dev] playing_feedback_interval` | `30` | 普通实时反馈的间隔秒数，最小 10 秒。暂停状态变化时可提前上报。 |
| `[dev] playing_feedback_host` | 空 | 普通实时反馈的服务器关键词，留空不限制。 |
| `[emby] update_progress` | `yes` | 退出时的普通最终回传。实时会话另有自己的结束事件。 |

只想保留历史进度时，将远控和普通实时反馈都设为 `no`，保留 `update_progress = yes`。普通实时通道成功发送停止事件后不会重复补报。停止上报失败时，普通回传按设置兜底。短时间观看、时长未知或某些媒体类型可能没有最终记录。

## 网络与日志

这些键都在 `[dev]`。常规本机播放可以保持模板值。

| 配置项 | 使用说明 |
| --- | --- |
| `use_system_proxy`、`script_proxy`、`player_proxy` | 默认优先读取系统 HTTP 代理。需要手动指定时把第一项设为 `no`，分别填写 Python 请求和播放器 HTTP 代理。这里不支持 SOCKS 格式。 |
| `redirect_check_host`、`redirect_expire_minute` | 按服务器关键词预查重定向。可按主机关键词或明确路径设置缓存分钟数，例如 `media:30; video:600`。从解析成功开始计时，每次取用检查，设为 0 则该规则不复用。修改后重启生效。 |
| `update_cdn_url` | 留空走 GitCode 优先、GitHub 备用的更新流程。自定义时使用仅含一个 `{url}` 的 HTTPS 模板，例如 `https://cdn.example.org/{url}`。 |
| `listen_on_localhost`、`http_server_token` | 默认监听 `127.0.0.1:58000`。非回环监听要求至少 32 个字符的随机令牌，播放、打开文件夹和关闭服务仍仅允许回环 POST。 |
| `skip_certificate_verify` | 保持 `no`，使用 HTTPS 证书校验。 |
| `log_level`、`log_file`、`mix_log` | 默认 `INFO`，日志为 `./log.txt`。文件在启动时超过约 10 MB 会重写。`log_file` 留空只输出到控制台。`mix_log` 只遮盖部分内容。 |
| `mpv_ipc_playlist_data` | 默认 `no`。设为 `yes` 时，通过 IPC 向 mpv 脚本发送筛选后的播放列表信息。 |

浏览器的脚本启用状态、读取硬盘模式和继续观看设置由浏览器端保存。更新或替换 INI 不会重置这些设置。

---

[返回首页](README.md) · [架构和接口](docs/architecture.md) · [维护经验](docs/lessons-learned.md) · [更新日志](docs/CHANGELOG.md)

项目基于 [kjtsune/embyToLocalPlayer](https://github.com/kjtsune/embyToLocalPlayer) 独立维护。许可与归属见 [LICENSE](LICENSE) 和 [项目说明](README.md#license)。
