# 2026.12.31-beta 发布记录

2026-12-31 发布 Windows 测试版。[GitCode 下载 ZIP](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2026.12.31-beta/attach_files/etlp-remote-control-beta.zip/download) · [GitHub 发布页](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.31-beta) · [配套脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/2026.12.31-beta/user_script/embyToLocalPlayer.user.js)

## 本次更新

- 一起看改用 V2 房间目标。两位观看者都需要使用支持 V2 的播放端，配套 Watch Together v1.8.1.17。个人播放继续使用原有 Emby 回传。
- 连续选集时跟随最后选择，实际加载确认后再更新播放身份。缓冲端保留本机缓存，恢复后重新对齐。修正临时调速影响共同播放倍速的问题。
- 已安装 2026.12.28 测试版浏览器脚本的用户可继续沿用，更新程序后刷新网页。
- 已完成自动化回归与离线跨端联测。实际弱网、mpv 与 mpv.net 播放仍需实测。

## 验证记录

- 两个平台标签指向[同一程序提交](https://github.com/hope140/embyToLocalPlayer/commit/c8b9917ad02942908dc2b4398b248415252ffc1b)。ZIP 共 16,996,606 字节，SHA-256 为 `ad8817e000672a5968babaa6a608e298f592dfa8b1e6101df0852ded2021388b`。双平台 ZIP、校验文件和发布清单均已回读。
- 全量 Python 测试 396 项通过，包内 Python 3.9 x86 导入及登记消息验证通过。已用 2026.12.29.1-beta 的程序文件进行隔离升级，验证保留个人配置。更新前请结束播放并备份 INI。详见[升级说明](../README.md#upgrade)。

上一版见 [2026.12.29.1-beta](2026-12-29.1-beta-release.md)。
