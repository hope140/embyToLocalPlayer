# 2026.12.12-beta 发布记录

已发布 Windows 测试版。[GitCode](https://gitcode.com/h0pe14o/embyToLocalPlayer/releases/tag/2026.12.12-beta) · [GitHub](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.12-beta)。稳定频道未改动。

- 为 ETLP 请求补充当前登录用户，保留原生网页播放、Jellyfin 和 CD2 路径。后续实机确认仅补用户信息不足以解决 Emby 4.11.0.21 的 500，需显式请求非播放模式。
- ETLP 自己的 Emby 查询不带 `IsPlayback`，不应经过网页播放拦截；原生请求仍按现有逻辑处理。用户标识不打入日志。
- 发布源码 `9cdc5f3dd7c45022d98b43676953bfe522103e31`，源码树 `8d12fabccd09e3ec08da66dab62d1dc253751b0e`。包内用户脚本版本 `2026.12.12`，需在油猴更新脚本后刷新 Emby 网页。
- Windows 上 332 项 Python 回归通过，Node 语法检查和 10 项脚本测试通过。已在独立解压目录使用包内 Python 3.9 x86 验证本地服务启动、关闭、再次启动。该验证不代替真实 Emby 播放。
- ZIP `etlp-remote-control-beta.zip`（13329420 bytes），SHA-256 `ea445e536c164d09a5986cec8af47b8e29213ac63f888f81d6ed8e201a5b1620`。双平台 ZIP、校验文件及发布清单回下载逐件匹配；GitHub beta 和 tag 的用户脚本链接已核验。

上一版见 [2026.11.22-beta 发布记录](2026-11-22-beta-release.md)。
