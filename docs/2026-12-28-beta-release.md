# 2026.12.28-beta 发布记录

2026-12-28 已发布 Windows 测试版。[GitCode 下载 ZIP](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2026.12.28-beta/attach_files/etlp-remote-control-beta.zip/download) · [GitHub 发布页](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.28-beta) · [配套脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/2026.12.28-beta/user_script/embyToLocalPlayer.user.js)。两端均标记为预发布，稳定版仍为 `2026.09.11`。

## 变更与升级

- 统一为 Emby 与 mpv、mpv.net、mpv_embed。修复长列表、同名文件、前插误报、重复停止和首集片头记忆时序，详见[更新日志](CHANGELOG.md)。
- 移除下载管理、后台继续观看轮询和 Telegram 通知。挂载预热、下一集 HTTP 预取、字幕缓存、CD2 与远控保留。
- 升级后请核对 `[exe]` 和 `[emby] player`，将浏览器脚本更新到 `2026.12.28` 并刷新 Emby。使用上一版的实际在线更新器在隔离目录升级成功，原 INI 保持不变。

## 发布核验

- 源码提交 `308f620cf4d11f00f3bac5ca57e10f3ed76aa899`，源码树 `4cedea7de8386ad83c6d8c57a7b14b672a9d0d78`。两端测试标签指向同一提交。
- `etlp-remote-control-beta.zip` 共 12,779,108 字节，SHA-256 为 `0c3dcbefe71afee06e3a31021e9ed84b62d1ccc41dc0597551b906a10f2c7bb6`。从两端公开下载 ZIP、校验文件和 `release-plan.json`，均与本地成品一致。
- Windows Python 3.12.13 和 3.9.13 x86 各通过 333 项测试，Node 通过 13 项。包内运行时与上个测试版及官方嵌入式运行时逐文件一致。隔离解压验证了启动、单实例、已移除接口、旧配置和关闭。
- 真实 mpv 配合本机模拟 Emby 接口验证了同名连播、片头记忆和退出。250 项队列从第 201 项第 21 秒起播，只回传第 201、202 项。真实 Emby 联机、CD2 直链和 mpv.net 窗口尚待用户实测。

上一版见 [2026.12.12.1-beta 发布记录](2026-12-12.1-beta-release.md)。
