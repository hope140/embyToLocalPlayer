# ETLP 2027.01.01-beta

2027-01-01 发布 Windows 测试版。[GitCode 下载 ZIP](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2027.01.01-beta/attach_files/etlp-remote-control-beta.zip/download) · [GitHub 发布页](https://github.com/hope140/embyToLocalPlayer/releases/tag/2027.01.01-beta) · [配套脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/2027.01.01-beta/user_script/embyToLocalPlayer.user.js)

## 本次更新

- 改进一起看时连续拖动、缓冲中暂停和切集后停播的处理。慢网校时优先渐进纠偏，减少不必要的跳转。
- 暂停起播也能建立 mpv 队列。手动重排或移除剧集后，按实际观看条目回传进度。
- CD2 只为起播、实际入队和远控选中的剧集登记临时地址，避免整季登记挤掉起播地址。修复部分直链打开失败、缓存误用和过期不及时的问题。
- 加快大量通知到达时的远控响应。使用同映时建议配套 EmbyWatchTogether v1.8.1.18，两端均需支持 V2。低帧率双倍速场景仍可能有可感知的进度差。

## 升级与验证

已使用 `2026.12.28` 版 beta 浏览器脚本的用户刷新页面即可。更新前请结束播放并备份个人 INI。详见[升级说明](../README.md#upgrade)。

两个平台的标签指向[同一程序提交](https://github.com/hope140/embyToLocalPlayer/commit/115c49e931d2f61e5360e4465215f14fa35a437a)。两边的 ZIP、校验文件与发布清单均已回读核对。ZIP 为 17,003,066 字节，SHA-256 为 `4ae0b86f857fdeb24d30712c8fc18d8248a5abe8ff25f73941e8ad39ec1114fe`。

通过 534 项 Python 测试与 13 项用户脚本测试。已验证上一版隔离升级后保留个人配置。真实 mpv 测试覆盖暂停起播、队列重排与远控选集。CD2 使用本机网关及模拟上游，实际云盘和 mpv.net 桌面应用仍需实测。

上一版见 [2026.12.31.1-beta](2026-12-31.1-beta-release.md)。
