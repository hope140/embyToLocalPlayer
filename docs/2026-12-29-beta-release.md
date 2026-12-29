# 2026.12.29-beta 发布记录

2026-12-29 已发布 Windows 测试版。[GitCode 下载 ZIP](https://api.gitcode.com/api/v5/repos/h0pe14o/embyToLocalPlayer/releases/2026.12.29-beta/attach_files/etlp-remote-control-beta.zip/download) · [GitHub 发布页](https://github.com/hope140/embyToLocalPlayer/releases/tag/2026.12.29-beta) · [配套脚本](https://raw.githubusercontent.com/hope140/embyToLocalPlayer/2026.12.29-beta/user_script/embyToLocalPlayer.user.js)。两端均标记为预发布，稳定版仍为 `2026.09.11`。

## 变更与升级

- 修复 [EmbyWatchTogether](https://github.com/hope140/EmbyWatchTogether) 实时同步在 mpv 连续拖动进度条时被心跳漂移纠偏反向拉回的问题：收到 `Pong` 时先识别未上报的本地跳转或暂停并立即上报；本地操作待服务端确认期间忽略在途旧版本心跳的漂移纠偏；清理真实本地操作后的残余回声抑制窗口。
- 调整状态上报顺序：先通过 WebSocket 发出本地实时同步事件，再发送同步 HTTP `report_progress`，降低公网延迟对实时同步的影响。
- 浏览器脚本继续沿用 beta `2026.12.28`。上一版用户可先结束播放，备份 INI，在启动菜单选 `7` 关闭旧服务，再选 `6` 更新。详见[升级说明](../README.md#upgrade)。

## 发布核验

- 两端标签指向同一[源码提交](https://github.com/hope140/embyToLocalPlayer/commit/4275cd701db8b8a9801a611e6685c9206f161271) `4275cd701db8b8a9801a611e6685c9206f161271`，源码树为 `de2c35e37489c77c816cb1024323b8ff2834129a`。
- `etlp-remote-control-beta.zip` 共 12,789,895 字节，SHA-256 为 `be2883ce52ca73f9757fe800b9b2a4b876c28bd122d42c6929dd634402f16d31`。GitHub 和 GitCode 的 ZIP、校验文件（`b3c9f6da...`）与发布清单（`1ee73e7e...`）均已公开回读，逐件与本地成品一致。
- Windows Python 3.13 通过实时同步/远控/播放器/配置/发布准备与发布校验测试，Node 通过 13 项测试；Windows 包内 Python 3.9.13 x86 已验证实时同步与远控回归测试。
- 真实双端连续拖拽、远程高码率资源、CloudDrive2 联机与 mpv.net 窗口体验仍待进一步实测。

上一版见 [2026.12.28.1-beta 发布记录](2026-12-28.1-beta-release.md)。
