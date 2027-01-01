# ETLP 维护文档

安装、升级和常见问题见[项目首页](../README.md)。修改 INI 时先看[配置手册](../FUNCTIONS.md)和[默认模板](../embyToLocalPlayer_config.ini)。

## 从哪里开始

| 想查的内容 | 对应文档 |
| --- | --- |
| 线上版本、测试证据、待验收项和后续计划 | [项目当前状态与后续开发计划](项目当前状态与后续开发计划.md) |
| 浏览器、HTTP、mpv、CloudDrive2 和远控如何协作 | [当前架构](architecture.md) |
| 现场问题、复现条件和回归用例 | [维护经验](lessons-learned.md) |
| 发布频道、更新源和播放范围的取舍 | [架构决策索引](adr/README.md) |
| 代码变更、评审与复盘流程 | [协作规则](../AGENTS.md) · [PR Stack 流程](pr-stack-workflow.md) · [复盘模板](knowledge-review-template.md) |
| 过往功能变动 | [更新日志](CHANGELOG.md) · [历史维护记录](2026-12-28-maintenance-history.md) · [跨项目参考](cross-project-knowledge.md) |

## 修改与验证

先确认当前分支、工作区已有改动及测试需要的环境。下表中的文件都相对仓库根目录。

| 改动 | 主要入口 | 适合先跑的测试 |
| --- | --- | --- |
| 默认值、旧配置及路径映射 | `embyToLocalPlayer_config.ini`、`utils/configs.py`、`utils/tools.py` | `test_default_config`、`test_local_path_preheat`、`test_update_config_diff` |
| 浏览器接管、脚本更新、页面提示 | `user_script/embyToLocalPlayer.user.js` | `test_user_script_channel`、`user_script_security.test.cjs` |
| 多版本、STRM、字幕与章节 | `utils/data_parser.py`、`utils/net_tools.py`、`utils/players.py` | `test_emby_multi_version`、`test_strm_media_path`、`test_chapters`、`test_subtitle_cache` |
| 连播、预取和进度 | `utils/player_manager.py`、`utils/players.py`、`utils/prefetch.py` | `test_players`、`test_player_manager_progress`、`test_discard_prefetch` |
| CD2 云路径与本地回退 | `utils/clouddrive2_client.py`、`utils/clouddrive2_gateway.py`、`utils/http_server.py` | `test_clouddrive2_client`、`test_clouddrive2_gateway` |
| 控制会话与实时同步 | `utils/emby_session_api.py`、`utils/remote_control_client.py`、`utils/ewt_realtime_sync.py` | `test_remote_control_client`、`test_ewt_realtime_sync` |
| 实例、路由和安全退出 | `embyToLocalPlayer.py`、`utils/instance_lock.py`、`utils/http_server.py`、`utils/http_security.py` | `test_process_cleanup`、`test_http_server_security`、`test_stop_instance` |
| 离线依赖、打包和升级 | `third_party/`、`scripts/`、`utils/update.py`、`utils/dependency_bootstrap.py` | `test_dependency_bootstrap`、`test_package_beta`、`test_update`、`test_release_prepare`、`test_release_publish` |

### 本地测试

在仓库根目录使用已准备好的 Python 环境。只改默认模板时可先运行第一行，涉及网页或发布时再跑相应的测试。

```powershell
python -B -m unittest -v tests.test_default_config tests.test_local_path_preheat tests.test_update_config_diff
node --test tests/user_script_security.test.cjs
python -B -m unittest discover -v
```

- Windows 发布检查还需要 Git、PowerShell、Node 和可用的本机回环端口。发布准备和发布预览的成功用例依赖干净的 `beta` 检出。其他分支可能跳过部分测试，记录实际通过、失败和跳过数。
- `test_update.py` 的历史兼容测试会读取 `23a107c:utils/update.py`。可用 `git cat-file -t 23a107c:utils/update.py` 检查对象是否存在，预期为 `blob`。缺少时使用有该历史对象的测试副本。
- 用实际成品检查配置读取顺序、管理菜单、重复启动、关闭和重启。真实 Emby、CD2 和播放器联机验收单列，参照[当前验收清单](项目当前状态与后续开发计划.md)。

<a id="releases"></a>

## 发布与更新

| 分支 | 用途 | 程序包 |
| --- | --- | --- |
| `beta` | 测试版，标签以 `-beta` 结尾，两平台标记为预发布 | `etlp-remote-control-beta.zip` |
| `stable` | 默认分支与稳定版，GitHub 上标为 Latest | `etlp-remote-control-stable.zip` |
| `main` | 跟踪上游 | 不从此分支打包 |

### 准备和预览

从已经审核且干净的对应频道分支运行。按提示输入版本号和运行时目录。仓库根目录已有可用的 `python_embed/` 时可省略 `-PythonEmbedDirectory`。

```powershell
$version = Read-Host '本次发布版本'
$runtime = Read-Host 'Windows Python 3.9 x86 嵌入式运行时目录'
$output = Join-Path 'publish' $version
pwsh -File .\scripts\release_prepare.ps1 -Version $version -PythonEmbedDirectory $runtime -OutputDirectory $output
pwsh -File .\scripts\release_publish.ps1 -PlanPath (Join-Path $output 'release-plan.json')
```

第一条脚本生成频道 ZIP、同名 `.sha256`、`release-plan.json` 和 `release-notes.md`。核对说明中的变更与升级步骤。第二条脚本默认只做预览，检查包内元数据、当前分支、提交、文件大小与校验值。

Windows 包含 Python 3.9 x86 嵌入式运行时。随包依赖及校验方式见 [third_party](../third_party/README.md)。检查源码中的 `utils/release_info.py` 占位值和包内实际值时要分开，打包脚本只在暂存目录写入版本、提交和频道。

### 发布前后

1. 核对两个平台的标签指向同一个已审核提交。分支推送、标签创建、镜像同步和正式发布按当次授权执行。拉取镜像可能移除仅存在于镜像端的分支，操作前先比较两端引用。
2. 发布脚本使用已登录的 `gh` 和 `gitcode`。GitCode 也可由运行环境提供 `GC_TOKEN` 或 `GITCODE_TOKEN`。凭据只留在受控环境。脚本不创建标签，也不覆盖已有 Release。
3. 取得发布授权并确认预览后才为发布脚本传入 `-Execute`。脚本在 GitHub 和 GitCode 上传同一组 ZIP、校验文件与清单。若第二个平台失败，检查本次创建的 Release 的清理结果及保留的标签。
4. 从两个公开下载源分别回读三份附件，与本地逐件比对。核对用户脚本的版本、频道及 `@supportURL`。用上一个版本的隔离副本验证升级和个人配置保留，再更新发布记录。

<a id="updater"></a>

### 用户更新器如何选包

- `utils/release_info.py` 给出安装频道。源码或缺少合法频道信息的旧安装按 beta 兼容。源码开发目录应走版本控制流程，菜单 `6` 用于解压后的发布目录。
- 更新器先查 GitCode，失败后用 GitHub 同频道重新选择并完整校验。自定义 `update_cdn_url` 也作用于发行列表、清单、校验文件与 ZIP。浏览器脚本仍按所在频道使用 GitHub raw 地址更新。
- 两个来源都需要 ZIP 和对应的单条 SHA-256 校验记录。有 `release-plan.json` 时还要验证格式、频道、标签、分支、文件名、摘要和大小。检查合格后替换本地压缩包，展开时保护用户配置。展开过程仍有文件占用或写入中断的风险。
- GitHub 稳定版页面上额外保留的 beta 附件供旧更新器过渡使用。新安装应按频道和标签选择，不能从这个兼容附件判断最新 beta。

## 版本与维护记录

| 日期 | 记录 |
| --- | --- |
| 2027-01-01 | [一起看校时、远控响应与长列表连播](2027-01-01-beta-release.md) |
| 2027-01-01 | [修复一起看卡顿时误报进度调整](2026-12-31.1-beta-release.md) |
| 2026-12-31 | [一起看 V2 房间目标与缓冲协调](2026-12-31-beta-release.md) |
| 2026-12-29 | [实时同步连续拖动、并发顺序与切集身份加固](2026-12-29.1-beta-release.md) |
| 2026-12-29 | [实时同步本地拖拽竞态修复](2026-12-29-beta-release.md) |
| 2026-12-28 | [一起观看实时同步与通用配置模板](2026-12-28.1-beta-release.md) |
| 2026-12-28 | [Emby 与 mpv 系列、播放和回传修复](2026-12-28-beta-release.md) |
| 2026-12-12 | [Emby 4.11 元数据查询修正](2026-12-12.1-beta-release.md) · [早期修复](2026-12-12-beta-release.md) |
| 2026-11-22 | [旧播放接口清理](2026-11-22-beta-release.md) |
| 2026-11-12 | [多版本与启动维护](2026-11-12-beta-release.md) |
| 2026-10-31 | [播放维护与上游适配](2026-10-31-maintenance-stack.md) |
| 2026-09-12 | [近期提交审查修复计划](2026-09-12-review-fix-plan.md) |
