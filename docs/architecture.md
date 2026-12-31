# 当前架构

使用说明见[项目首页](../README.md)，参数与示例见[配置手册](../FUNCTIONS.md)，设计取舍见[架构决策](adr/README.md)。已发布版本的验收范围单列在[项目状态](项目当前状态与后续开发计划.md)。

## 运行时边界

ETLP 接收本机 Emby 网页的播放请求，通过 mpv IPC 管理当前播放器。媒体可走 Emby 网络流、挂载路径或 CloudDrive2 网关。进度上报与独立控制会话分别处理。

```mermaid
flowchart LR
    A["Emby 网页"] --> B["用户脚本"]
    B --> C["本地 HTTP 服务 :58000"]
    C --> D["请求与媒体解析"]
    D --> E["PlayerManager"]
    E --> F["mpv / mpv.net / mpv_embed"]
    F --> G["CloudDrive2 gateway（可选）"]
    E --> H["Emby 进度回传"]
    E -.-> I["Emby 远程控制 WebSocket（可选）"]
```

## 组件与职责

| 组件 | 主要职责 | 代码入口 |
| --- | --- | --- |
| 进程入口 | 先取得 ETLP 实例锁，再加载 bundled dependencies、业务模块和配置，启动重定向缓存清理和 HTTP 服务 | `embyToLocalPlayer.py`、`utils/instance_lock.py` |
| 本地 HTTP 服务 | 精确路由、协议头/令牌校验、请求体解析、单播放占用、播放和打开文件夹、CD2 短期媒体 URL 和回环优雅关闭 | `utils/http_server.py`、`utils/http_security.py`、`utils/stop_instance.py` |
| 数据解析 | 处理 Emby 响应、路径、STRM、版本、字幕和播放列表数据 | `utils/data_parser.py` |
| 播放管理 | 启动播放器、连续播放、预热、播放状态读取和最终进度更新 | `utils/player_manager.py`、`utils/players.py`、`utils/prefetch.py` |
| Emby 会话与远程控制 | 为当前播放建立独立控制身份，进行 HTTP/WebSocket 回传和控制命令处理 | `utils/emby_session_api.py`、`utils/remote_control_client.py`、`utils/ewt_realtime_sync.py` |
| CloudDrive2 | 为可映射的 STRM 本地媒体生成临时地址，播放器访问时才请求云端解析 | `utils/clouddrive2_client.py`、`utils/clouddrive2_gateway.py` |
| 更新与配置比较 | 按频道选取 ZIP 与校验文件，保留用户 INI，单独输出示例和差异 | `utils/update.py`、`utils/config_diff.py` |

<a id="local-http"></a>

## 本地 HTTP 接口

服务默认监听 `127.0.0.1:58000`。以下路径来自 `utils/http_server.py`。POST 允许结尾斜杠，要求回环来源、`X-ETLP-Protocol: 1`、JSON 对象与有效的 `Content-Length`。请求体上限为 1 MiB。

| 方法与路径 | 作用和边界 |
| --- | --- |
| `GET /`、`GET /favicon.ico` | 返回 `Server is running`，只表明本地 HTTP 服务在响应。 |
| `POST /embyToLocalPlayer` | 先解析播放数据并检查播放器，再创建后台播放线程。成功响应表示请求已接受。 |
| `POST /openFolder` | 使用本机映射路径打开文件或所在目录。 |
| `POST /shutdown` | 先响应再关闭监听，释放进程锁。 |
| `GET /miss_runtime_start_sec` | 查询或记录时长未知的 STRM 续播位置。非回环请求校验 Bearer 令牌。 |
| `GET /cd2/<nonce>`、`HEAD /cd2/<nonce>` | 按短期标识、客户端绑定与地址判定处理。外部客户端另验令牌。 |

播放入口用 `409 playback_busy` 表示已有播放，`422 mpv_not_configured` 表示没有可用的播放器，超出请求体限制返回 `413`。对过大的显式队列，用户脚本会精简重复数据，保留有序条目 ID 和当前媒体源相关的分集信息。

## 当前跨组件约束

1. 非回环绑定需要至少 32 个字符的随机令牌。操作接口和媒体 URL 仅供受控的播放流程使用。
2. Emby 请求必须先解析为完整播放数据，再创建后台播放线程；解析失败不能
   伪装成已成功分派。
3. 远程控制是当前播放器的可选能力。WebSocket 依赖、网络、会话和命令失败时，
   应降级为无远程控制，不破坏普通播放和退出时的最终进度回传。
4. 控制命令必须绑定当前播放 session、控制设备和用户上下文；状态回传中的 Item/
   MediaSource 要跟随当前播放项目，旧 session 的命令不能被新播放确认。
5. 本地路径等待与预热读取分别受重试时间和预热超时约束。CD2 在网关实际收到请求时才解析，登记成功不能证明已取得直链。
6. ETLP 在导入配置、HTTP 和 bundled dependency bootstrap 之前取得基于操作系统的跨进程实例锁；第二个 ETLP 进程直接退出，残留锁文件
   本身不代表活动实例。启动阶段不按进程名清理外部播放器，未知端口占用者不得被终止。
   播放路由使用进程内 playback lease 同时只接纳一个活动播放器；第二个播放请求返回
   `409 playback_busy`，mpv IPC 未连接时仍等待已启动的进程退出，再释放占用。
7. `stable` 和 `beta` 使用各自的安装包元数据。更新器先查 GitCode，再回退到 GitHub，每次都独立校验同频道的 ZIP、校验文件和可选发布清单。更新器替换本地 ZIP 前校验归档，用户 INI 单独保留。详见[更新器选包规则](README.md#updater)。
8. ETLP 的关闭入口是回环 `POST /shutdown` 或 `POST /shutdown/`，并要求
   `X-ETLP-Protocol: 1`。处理器先返回 `{"shutdown": true}`，再由独立 daemon 线程调用
   `HTTPServer.shutdown()`；`run_server()` 在服务循环退出后调用 `server_close()`，主进程
   随后释放实例锁。该入口不主动关闭外部播放器窗口。
9. Emby 的 STRM 解析以浏览器条目的 `Item.Path`/`mainEpInfo.Path` 作为 `.strm` sidecar
   锚点；`MediaSource.Path` 只作为指针内部媒体源和扩展名来源，既可能是 URL，也可能是
   服务器返回的路径型媒体文件名。读盘模式先由 sidecar 路径派生真实媒体路径，再进行
   本地映射和可选 CloudDrive2 gateway 登记；无法派生出合法媒体扩展名时必须回退，不能
   把远程 `MediaSource.Path` 当作本地可写目标。多版本 sidecar 必须属于选中源；名称提示不能当作已验证的本地路径。
10. Emby 的替代媒体源按源和 ItemId 补全；保留显式播放列表的选择和逐条章节身份，
    不能复制默认版本的章节给替代版本。
11. 仅在启用连续播放时获取列表。显式列表请求围绕当前条目选取最多 200 项。按媒体源识别起播项，以唯一标题映射进度。进度变化或确认起播视频已暂停就绪后才向 mpv 添加队列。前插和追加完成后才能用最终位置补报，位置和标题冲突时再查询该位置的实时标题。
12. 每次播放独立维护预取进度。下一集 HTTP 首尾预取只读，挂载路径预热和外部字幕缓存独立。启用 CD2 时，整季元数据保留各集原始回退地址，加入 mpv 队列或远控选中后才登记网关。起播项沿用当前播放地址，已走网关及尚未选择的候选路径不预热。支持范围的取舍见 [ADR-003](adr/003-emby-mpv-playback.md)。
13. 开启跳转预解析时，只对实际使用解析结果的 mpv 文件设置对应的 User-Agent。更新下一集前复核播放位置和队列条目。缓存区分跳转跟随策略与原请求参数，读取时按单调时间检查有效期，最多保留 256 项。

### 一起观看实时同步

ETLP 在独立远控连接上登记一次，收到 `WatchTogetherV2Invite` 的绑定邀请后才开始同步。未入房时继续原有 Emby 会话回传，EWT 不额外采样或发送周期消息。绑定后的 `Report` 同时携带当前播放事实、已收到和已确认的目标版本。客户端用单调时间校时，只有在当前绑定下才能发出用户意图和执行操作。

接收线程保存最新目标，原命令线程串行处理 mpv 操作。连续换集时，已开始的打开操作核实实际媒体后收尾，再跟随最新目标。实际播放队列按 ItemId、MediaSourceId、文件路径和标题核对，必要时追加条目。HTTP 进度按已打开的影片回传。收到暂停、定位或倍速调整后，客户端复查实际状态，避免重复下发尚未完成的操作。局部纠偏不会改变房间基础倍速。退出时只撤销由同步写入且仍由该播放持有的调速。

首个目标到达前停止，客户端撤回本次邀请的观测。长往返校时仅在没有可靠估计时使用两个独立且偏移接近的回执。收到对方停播时，在接收线程和命令执行前分别检查暂停权限。重连、播放身份变化或新邀请会取消旧暂停。已由房间执行的临时等待和调速按原有归属单独释放。

详见 [ADR-004](adr/004-realtime-target.md)。共用样例在 [v2.json](../tests/fixtures/v2.json)，测试入口为 `tests.test_ewt_realtime_sync` 和 `tests.test_remote_control_client`。

## 生命周期与数据存放

- 进程在取得实例锁后准备随包依赖、配置和 HTTP 模块。启动重定向缓存清理后，进入 `run_server()`。收到回环关闭请求后，
  服务循环退出并关闭监听 socket，实例锁释放覆盖正常退出和启动异常路径。
- 播放器、远程控制和播放列表状态主要保存在进程对象中；配置、STRM 字幕缓存、
  更新 archive 和示例配置使用现有配置路径及临时目录，不引入房间或服务端状态库。
- CD2 映射和短期路由决策留在进程内。媒体路径优先使用云端解析结果，失败时依次尝试符合要求的本地媒体、登记的网络回退地址和同名 STRM 指针。若入口本身为 STRM 指针，优先使用登记的网络地址，然后尝试指针中的有效地址。网关不把指针文本当作视频返回。
- 远控客户端成功启动后负责独立会话的实时上报。未启动时，播放管理器按 `playing_feedback_*` 检查普通实时反馈。单集和连播各自负责收尾，已经成功关闭的普通会话不再重复补报。
- [默认模板](../embyToLocalPlayer_config.ini)与运行时缺省值是两套信息。启动时按平台文件、个人文件、随包模板的顺序选第一份。读取配置时不会把后一份的值合并进前一份。

## 证据与维护

上述结论来自当前入口、HTTP、解析、播放器、远程控制、CloudDrive2、更新器实现和
对应测试：

- `tests/test_default_config.py`、`tests/test_http_server_security.py`
- `tests/test_remote_control_client.py`
- `tests/test_local_path_preheat.py`
- `tests/test_discard_prefetch.py`
- `tests/test_players.py`、`tests/test_player_manager_progress.py`、`tests/test_emby_multi_version.py`
- `tests/test_dependency_bootstrap.py`
- `tests/test_update.py`
- `tests/test_instance_lock.py`
- `tests/test_stop_instance.py`

新增跨组件约束时，应先补测试或可复现运行证据，再更新本文；只有需要解释长期
取舍的变化才创建 ADR。未验证的猜测放在任务报告的残余风险中，不写成当前架构事实。
