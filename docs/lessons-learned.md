# 维护经验

本文只收录已由当前 ETLP 代码、测试或可复现运行结果确认，且对后续维护具有复用
价值的经验。写入前搜索去重；发现失效时更新当前事实并保留验证依据。一次性任务
日志、未复现推测、机器拓扑和敏感信息不写入这里。

## 1. 先解析请求，再创建播放线程

- 现象：把原始 Emby payload 直接交给后台线程时，`start_play()` 可能在异步
  路径中才因缺失 `file_path` 抛出 `KeyError`。
- 结论：HTTP handler 必须先完成协议校验和数据解析，再将解析后的对象传给播放线程。
- 验证：`tests/test_http_server_security.py::test_emby_thread_uses_parsed_payload`。

## 2. 控制命令必须绑定当前播放身份

- 现象：仅凭媒体名、位置或相同的播放器设备不足以证明命令属于当前播放。
- 结论：远程控制使用由浏览器设备和 `play_session_id` 派生的控制身份；session 查找
  校验控制设备、用户和播放 session，WebSocket 命令校验 `PlaySessionId`，状态回传
  再携带当前 Item/MediaSource。校验失败时拒绝执行并只记录安全诊断标签。
- 验证：`utils/emby_session_api.py`、`utils/remote_control_client.py`，以及
  `test_playstate_session_mismatch_logs_safe_reason_and_does_not_execute`。

- 实时切集时，整季条目与 mpv 当前队列可能顺序不同。按源和路径匹配实际队列，
  等待位置、文件与暂停状态确认，避免提前切换 HTTP 和 WebSocket 身份。
  验证见 `test_remote_switch_exact_source_keeps_queue_and_confirms_loaded_state`。
- 停播暂停在读取 mpv 属性或恢复倍速期间也可能过期。执行前再查截止时间和播放身份。新邀请即便随后撤回，也会让旧暂停失效。见 `test_slow_rate_restoration_cannot_pause_after_the_deadline` 和 `test_withdrawn_replacement_invitation_cannot_revive_an_old_pause`。
- 批量通知既可能挤满 32 条播放器命令队列，也可能因每帧等待 50 毫秒而拖延后续控制。只把 `Playstate` 和 `GeneralCommand` 排入该队列，在执行时复核播放和连接身份。非空应用消息处理完心跳后继续读取，空闲和重连保留等待。`ForceKeepAlive` 不能代替对上一次 Ping 的响应。见 `test_receive_loop_drains_notifications_and_still_ticks_on_each_frame` 和 `test_force_keepalive_does_not_acknowledge_an_outstanding_ping`。

## 3. 自然播放进度不是手动 Seek

- 现象：轮询位置会因播放时间自然前进，直接比较相邻位置会误报跳转。
- 结论：按上次进度、实际倍速和经过时间预计位置，暂停和缓存停顿时冻结。回拖要求
  实测位置后退。见 `test_seek_threshold_uses_elapsed_playback_and_requires_real_reverse_motion`。
- 验证：`RemoteControlClient` 的 `seek_threshold` 逻辑和
  `test_normal_progress_does_not_look_like_a_seek`。

- V2 采样延迟时，即使没有缓冲信号，画面停住或慢速前进也会落后于预计位置。
  判断回拖还需要当前进度小于上次实测进度。验证见
  `test_delayed_sample_with_stalled_or_slow_progress_is_not_a_seek`。
- 房间版本递增也可能来自校时。连续播放中若相邻两版的成员来源、正整数操作序号和实际媒体均未改变，先检查本地未上报的输入。确认没有在途命令且位置已在落点容差内时，保留实测进度并渐进纠偏。见 `test_continuous_clock_update_confirms_real_position_and_uses_local_speed` 和 `test_clock_update_cannot_replace_unobserved_user_actions`。

- 房间正在播放且等待缓冲时，本端若仍在填充缓存，应继续报告实际状态，避免自动定位或暂停。
  恢复后要区分迟到的等待消息与服务端收到恢复报告后仍然要求等待的情况。
  验证见 `test_local_cache_wait_reports_recovery_without_seeking_or_pausing_itself`
  和 `test_recovered_player_waits_for_peer_only_after_its_recovery_echo`。

## 4. 本地 HTTP 接口保持窄边界

- 结论：默认回环监听；非回环需要至少 32 字符 token；POST 使用精确路由和
  `X-ETLP-Protocol: 1`；请求体有 1 MiB 上限。超出时脚本精简列表数据并保留条目顺序及所选媒体源。分享日志前要检查查询串、token 和敏感路径。
- 验证：`utils/http_server.py`、`utils/http_security.py` 和
  `tests/test_http_server_security.py`。
- Windows 上提前拒绝小型回环 POST 时，正文可能仍在传输。关闭未读连接有时导致客户端在读到状态前报告 10053。先发出原响应，再对长度明确且不超过 8 KiB 的普通回环请求限时丢弃一次未读数据。见 `EarlyPostResponseTests`。

## 5. 可选依赖和慢存储只能降级

- 结论：内置 WebSocket wheel 只有在系统导入不可用时才加载，并先校验 SHA-256；缺失、
  损坏或导入失败只关闭远程控制，不启动控制线程。STRM 预热在 daemon 线程中执行，
  超时或读取失败只记录日志，不改变路径决定和播放启动。
- 验证：`utils/remote_control_client.py`、`utils/tools.py`、
  `test_dependency_bootstrap.py`、`test_local_path_preheat.py` 和远程控制相关测试。

## 6. 更新必须先验证，成功后再替换

- 结论：更新器按安装包频道选择对应的固定 ZIP 和单条 SHA-256 sidecar；先访问
  GitCode Releases API，失败时回退 GitHub 并重新完整校验，再下载到 `.part`。
  哈希或下载失败时清理临时文件并保留旧
  archive，验证成功后才原子替换。ZIP 先全量检查路径、符号链接和目标边界；live
  配置不直接被更新包覆盖。
- 成品清单：根目录只保留入口、配置、许可证、`requirements.txt` 和 Windows 启动脚本；
  `utils` 只保留 Python 模块，`user_script` 只保留 JavaScript，`third_party` 只保留
  bundled wheels；Markdown、`.proto` 源文件、替代启动入口和缓存不进入 beta 或 stable
  ZIP。打包脚本、更新器和实际 ZIP 测试必须同步维护这份清单。
- 分支门禁：`package_beta.ps1` 只能从 `beta` 运行，`package_stable.ps1` 只能从
  `stable` 运行；`main` 只同步上游，不打包或发布。
- 验证：`scripts/package_release.ps1`、两个频道 wrapper、`utils/update.py`、
  `tests/test_update.py`、`tests/test_release_info.py` 和用户脚本频道测试；另有干净
  临时工作区的 beta/stable ZIP smoke test。
- 旧版 beta 更新器曾固定请求 GitHub Latest 下的 beta 同名文件。该兼容附件用于过渡，判断当前版本请查询对应频道。详见[发布与更新](README.md#releases)。

## 7. 配置比较必须使用可信基线

- 结论：使用 `ConfigParser` 语义比较 section/key/value，区分 only-local、
  only-example 和 changed；本地配置和示例配置相同只能说明这两个输入相同，不能
  证明用户没有相对上游基线的个性化改动。
- 验证：`utils/config_diff.py`、`utils/update.py`。运行比较前应明确示例配置的来源，
  必要时从可信上游 revision 提取干净基线。

- 读取一份 INI 后不会再合并下一份。模板把 `enable_host` 留空时，调用方传入的 `fallback=True` 仍会开启连播。HTTP 预取的 `prefetch_host` 留空则关闭预取。两处都有主机关键词，空值语义不同。验证见 `tests/test_default_config.py` 和 `tests/test_discard_prefetch.py`。

## 8. 自动化验证不等于真实客户端验收

- 结论：静态检查、单元测试、实际 beta/stable ZIP smoke test 和 Emby/mpv 客户端验收
  是不同证据层级。涉及播放、字幕、CloudDrive2、控制台操作或客户端显示时，不能
  用前一层结果替代后一层。
- 验证：当前测试覆盖各模块边界；README/FUNCTIONS.md 定义了实际播放器和服务端
  支持范围，发布前仍需按任务范围执行成品或客户端验证。

## 9. CD2 网关必须区分媒体与 STRM 指针

- 临时地址可以在实际 gRPC 解析前登记。排查时要看解析、回退和播放器打开文件各自的结果。
- 默认网关最多保留 500 条记录。一次登记整季会挤掉起播和后续队列的地址，520 集场景可在切集时复现 404。只为真正入队和远控选中的媒体登记。远控要把结果写回本次播放中同一条目和源，避免重访时反复登记。见 `test_only_real_mpv_window_uses_gateway_slots_even_in_long_seasons` 和 `test_remote_switch_registers_selected_deferred_source_only_once`。
- 已映射的媒体在解析失败时先检查允许的本地媒体文件，再尝试登记的网络回退地址，最后检查同名 STRM 指针。入口本身是指针时跳过云端媒体解析，优先使用登记的网络地址。
- STRM 文件的内容只能用于提取有效的绝对 HTTP 或 HTTPS URL。拒绝带内嵌账号密码的 URL，不能把指针文件当成视频直发。
- 参照 `utils/http_server.py` 中的 `_cd2_route_decision` 与 `tests/test_clouddrive2_gateway.py` 的本地、网络、指针回退和客户端绑定用例。

## 10. ETLP 启动和播放状态使用单实例约束

- `InstanceLock` 在配置、依赖和 HTTP 初始化前取得。实例锁文件残留不代表程序仍在运行。播放占用只允许一个活动播放器，重复播放返回 HTTP 409 和 `playback_busy`。
- IPC 连接失败时等待本次启动的 mpv 进程退出。启动时不按名字清理外部进程，端口冲突也不能终止未知进程。
- Windows 上实测 mpv 在列表播完后仍可能保持 `idle-active`。为托管播放传入 `--idle=once` 后，播完自动退出并释放占用，ETLP 能正常上报最后一集。
- `tests/test_instance_lock.py`、`tests/test_http_server_security.py` 和 `tests/test_process_cleanup.py` 验证锁竞争、重复播放、进程等待、异常释放及退出重启。`tests/test_players.py` 验证启动参数和 IPC 失败降级。

## 11. CD2 网关 nonce 的续连绑定要兼容本机播放器

- 现象：mpv 在重定向、Range 请求或退出阶段可能使用不同的 User-Agent 继续请求同一个
  `/cd2/` nonce；如果所有请求都要求完整的 IP+User-Agent 相同，后续请求会被网关返回
  404，即使首个请求已经成功解析并开始播放。
- 结论：nonce 首次声明后，非回环客户端仍绑定完整的 IP+规范化 User-Agent；同一回环
  IP（如 `127.0.0.1` 或 `::1`）允许 User-Agent 变化，但不同 IP 仍拒绝。缺失、过期和
  客户端绑定不匹配只记录固定的脱敏状态，不记录 nonce、User-Agent、URL、路径或 token。
- 验证：`utils/clouddrive2_gateway.py` 的 `lookup_or_claim` 和
  `tests/test_clouddrive2_gateway.py` 的回环、非回环及脱敏日志测试。

## 12. 连播章节必须随当前媒体条目传递

- 现象：播放列表请求没有显式索取 `Chapters`，旧代码又仅从浏览器缓存提取前五项
  中的片头标记，导致后端已有章节也无法传给下一集。按 ticks 的末尾零过滤还会误删
  100、200 秒等合法标记；只生成 Opening/Main 会丢失普通章节和片尾。
- 结论：在现有条目请求中索取完整 `Chapters`，按精确 ItemId 使用缓存兜底，不能
  用季集编号共享不同版本的章节。每集明确保存自己的章节列表（包括空列表），ticks
  转换为秒时保留小数。片头起止只依赖有效的 IntroStart/IntroEnd 配对。替代源展开时必须清除默认条目的章节，只能使用替代 ItemId 自身或精确缓存的章节。
- 播放器边界：mpv 使用实际加载路径匹配章节，在 `file-loaded` 后仅为空章节列表
  补入 Emby 数据，保留媒体已有章节；写入前再次核对路径，避免切集时标题滞后造成
  错配。CD2 地址是传输路径，不能作为章节内容的来源。
- 起播时保存真正传给 mpv 的路径。播放列表为当前集生成的新 CD2 nonce 不等于
  已在播放的地址；后来获取的同一 ItemId 章节还要登记到原起播路径，并立即尝试
  补入，覆盖已经错过加载事件或挂载路径变化的情况。
- 首集可能在 IPC 连接前就已起播。片头位置由脚本明确提供时，首集按连接耗时判断是否仍在起播阶段，后续切集沿用一秒窗口。已有续播进度、章节或进度明显超前时不跳转。真实 mpv 配合模拟 Emby 已复测首集和连续播放。
- 验证：`tests/test_chapters.py` 的正规化、片头和条目身份测试，以及
  `tests/test_players.py` 的章节切换、原生章节保留和路径变化测试。真实 Emby/CD2
  客户端效果仍须按本文件第 8 条单独验收。

## 13. HTTP 首尾预取只在当前播放期间运行

- `utils/prefetch.py` 只读取指定字节，未知大小先尝试 HEAD。206 必须带精确的 Content-Range。响应为 200 时只允许有限读取从零开始的前缀，不能把文件开头当成尾部。
- 预取进度、已预取条目和退出事件归属当前播放，重播同一标题时不能复用上一轮状态。预取失败不能阻断正常播放。
- `tests/test_discard_prefetch.py` 覆盖读数、短读、超时、错误范围、响应关闭、重复进度及播放结束。

## 14. 新增配置分区也必须标记存在差异

- 现象：`check_ini_diff()` 把新分区加入差异配置后直接 continue，遗漏
  `have_diff` 标记，导致只有新增分区时不会输出差异文件。
- 结论：新分区和已有分区的键值变化都必须触发差异输出；相同输入不应新建差异文件。
  此处只生成更新提示，不修改用户配置，也不承担旧差异文件清理或配置迁移。
- 验证：`tests/test_update_config_diff.py` 覆盖仅新增分区、新分区与已有变化同时出现、
  已有键变化、不输出未改项和相同输入。

## 15. 实时会话的停止事件要区分成功、失败与重播

- 普通实时回传已经成功发出 `Stopped` 时，本次播放不再补发带回退秒数的停止事件。切集结束的条目也不在播放器退出时重复结算。重播同一集会清除已结束标记。
- 停止上报失败时仍尝试普通的 `Playing` 和 `Stopped`，包括短时间观看和时长未知的场景。独立远控会话有自己的身份与关闭流程。
- 远控首次采样时可能已换集。按实际条目和源发送一次 `Playing`，失败先重试，避免对同一采样追加 `Progress`。停止时只允许同一条目和源的进度兜底。见 `test_episode_change_uses_one_playing_and_resets_progress_baseline` 和 `test_stopped_never_reuses_position_from_preceding_identity`。
- `tests/test_player_manager_progress.py` 与 `tests/test_http_server_security.py` 分别验证连播及单集路径。

## 16. 用户脚本日志和动态页面文本要使用安全快照

- 现象：直接把播放对象传给 `console.log()` 会保留可变原对象，开发者工具稍后展开时可能
  暴露认证字段；URL 查询串、userinfo 和嵌套错误文本也可能携带凭据。通知和媒体路径
  使用 `innerHTML` 拼接动态标题、路径时，特殊文本会被当成节点解析。
- 结论：日志先生成有深度和循环限制的脱敏快照，统一处理嵌套对象、数组、Error、URL、
  URL 编码键和值及认证字符串，再传给控制台；播放请求仍使用原始对象。动态标题、字幕、
  文件名和 STRM 路径使用 `textContent` 或文本节点，静态 SVG 可以保留固定 HTML。
- 验证：`tests/user_script_security.test.cjs`、Python Node 桥接测试，以及本地 Edge DOM
  检查。测试确认凭据不出现在日志，恶意标题/路径不生成元素，原节点和事件保持不变。

## 17. ETLP 关闭使用回环控制接口

- 结论：Windows 菜单和直接命令行脚本统一向 `127.0.0.1:58000/shutdown/` 发送带
  `X-ETLP-Protocol: 1` 的 JSON POST。服务端先返回固定成功 JSON，再从独立 daemon 线程
  请求 `HTTPServer.shutdown()`；`run_server()` 的 `finally` 必须调用 `server_close()`，
  由主进程的既有退出路径释放实例锁。关闭入口不负责终止外部播放器。
- 验证：`utils/http_server.py`、`utils/stop_instance.py`、
  `tests/test_http_server_security.py` 和 `tests/test_stop_instance.py`；实例锁释放路径
  继续由 `tests/test_process_cleanup.py` 覆盖。

## 18. Emby 4.10 的 STRM 源路径与 sidecar 路径必须分开

- 现象：运行日志中的 Emby `4.10.0.40` 请求把 `.strm` 内部媒体文件名放在
  `MediaSource.Path`，它可能是服务器路径而不是 HTTP URL。旧判断用该字段覆盖了
  浏览器条目的 `.strm` 路径，并且只允许 HTTP 源进入本地定位，因此读盘开关在解析后
  被降为网络模式。
- 结论：`Item.Path`/`mainEpInfo.Path` 保留为 STRM sidecar 锚点，用它判断 STRM 身份、
  标识和本地派生基名；`MediaSource.Path` 单独保留，用于读取内部媒体扩展名和生成网络
  fallback URL。主播放与播放列表必须使用相同规则，扩展名未知时继续安全回退。
- 验证：`tests/test_clouddrive2_gateway.py` 覆盖路径型 `MediaSource.Path` 的主播放、
  播放列表、CD2 本地路径登记和旧 HTTP/未知扩展名回退。真实 Emby、CloudDrive2 和
  客户端播放仍需使用测试包单独验收。
- 本地映射前缀必须匹配 STRM 的 `Item.Path`，不能根据内部 `MediaSource.Path` 更换。
  用户验证恢复匹配 sidecar 的映射后可播放；此前把该失败归因于应改用内部路径的
  诊断不成立。内部目标可以只有 pickcode，也可以附带文件名。
- 后缀派生先识别 `Film.mkv.strm` 中已有的媒体后缀，再检查源路径、旧路径式查询和
  `name`/`filename`/`file_name` 查询值，最后使用配置备用后缀。只接受已知视频后缀，
  纯 pickcode、接口后缀和任意查询值均不能作为格式依据；目录及基名始终来自 sidecar。
  `tests/test_strm_media_path.py` 覆盖这些形式、编码文件名、格式冲突和未知格式回退。

- 多版本约束：只能根据精确 ItemId/源归属使用 sidecar；不能按名称子串猜测，不能把同一个多源条目 Path 分配给所有版本。无法验证的替代路径只作筛选提示，播放走选中源的服务端地址，不登记 CD2。验证见 `tests/test_clouddrive2_gateway.py` 和 `tests/test_emby_multi_version.py`。

## 19. 多版本展开必须保护列表身份

- Emby 请求保留 `Chapters` 并增加 `AlternateMediaSources`，按响应实际缺失条目补全，不以 `CanDelete` 推断管理员身份。显式条目优先，输入不被原地改写。
- 当前源按精确媒体源 ID 固定；同季同集候选按键过滤，不能假设选中版本位于连续分组首位。显式播放列表在所选窗口内保持条目顺序和数量，不能把一次选择展开成多个版本。
- mpv 先按媒体源匹配起播项。同名文件的标题在队列内消歧。无法构造可区分提示的替代源应安全退回当前单项流播放，不能返回同 Path 的歧义候选。各项网络回退后的重定向按该项实际播放模式处理。
- 验证：`tests/test_emby_multi_version.py` 的首播、连续播放、章节、缺字段、显式列表与回退场景。

## 20. mpv 队列就绪与观看进度

- 从长列表中部续播时，mpv 最初的位置 0 指向起播项。前面的集数插入后，同一个位置可能代表未看过的另一集。应等队列变更完成后才记录位置，之前只按标题采样。
- 250 项队列从第 201 项第 21 秒续播的回环实测曾给第 200 项误报进度。修复后只收到 201、202 两组播放记录。见 `tests/test_players.py` 和 `tests/test_player_manager_progress.py`。
- 起播即暂停时，进度可能一直是 0。连续读到两个有效位置后，检查视频输出和加载状态，前后复核暂停状态和起播路径，即可建立队列。见 `test_paused_probe_needs_consecutive_finite_samples_and_rechecks_path`。
- 手动重排或删除后，原队列位置可能已经指向另一集。标题不匹配时再读 `playlist/<位置>/title`。实测移动第 2 条再观看原第 3 条时，只有第 3 条得到 97 秒进度。旧播放器缺少该属性时仍保留原位置回退。

## 21. 预解析成功后仍要核对请求和队列

- 有的直链要求打开媒体时沿用查跳转的 User-Agent。只在对应的起播文件或下一集加载命令中设置，避免影响其他媒体。等待解析时用户可能已经换片或重排，写入前应重新核对队列。见 `test_redirect_matches_lookup_user_agent_only_inside_first_file` 和 `test_late_lookup_after_stop_reorder_replacement_or_transition_does_not_write`。
- 默认只忽略 `PlaySessionId` 参数，保留其余参数的原始顺序、编码和重复值。成功解析时开始计时，后台清理间隔不决定能否复用。见 `tests/test_redirect_playback.py`。

## 不应直接沉淀的内容

- 未能由当前 ETLP 代码、测试或运行结果确认的另一项目规则。
- 单次任务的命令流水、临时 commit/hash、未决风险和本机部署拓扑。
- 另一项目的 Watch Together 房间状态机、四段版本规则、签名 trust root 或插件
  自动更新语义；这些如果未来适用，必须先做独立设计和 ADR。
