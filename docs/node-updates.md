# 节点更新与发布

日常发布从已初始化的管理节点上传到 [VPS 统一更新中心](central-updates.md)。手机从设置页检查更新；各节点由更新代理在空闲时自行升级。发布授权及验证约定见 [AGENTS.md](../AGENTS.md)。

## 管理节点 CLI

### 将普通节点设为管理节点

管理节点就是具备完整发布能力的节点，不需要再指定一台固定的“主节点”。当前初始化支持 macOS，在已安装节点的 Python 环境执行：

```sh
python -m rivo_relay setup-manager --source-node macmini --workspace /原节点/workspace
```

`--source-node` 是首次导入签名和缺少的工具时使用的已授权 SSH 节点，后续发布不依赖它。命令自动准备独立 Python 依赖、所需 Android SDK/JDK、已有发布签名和发布源码；从节点原有配置读取 VPS 地址及证书指纹，不复制手机配对令牌、数据库或原生运行时。默认签名另存，其他项目的 `~/.android/debug.keystore` 不变。重复执行复用已安装工具。

默认源码下载到 `~/.local/share/rivo-release-manager/repository`；已有仓库可加 `--repository /源码目录`。VPS SSH 可用 `--gateway-host <SSH别名>`，必要时加 `--gateway-identity /已有私钥`。管理权限来自已有管理员 SSH 凭据，普通节点接入凭证不提供发布权限。ASR 在本机时自动识别，否则使用 `e2-mac-mini`，可通过 `--asr-host` 指定。

初始化后使用输出的 `rivo-release`，也可运行 `python3 scripts/release.py`。排查环境时可运行 `rivo-release doctor --online`。配置位于仓库的 `workspace/release-config.json`，工具与签名保存在 `~/.local/share/rivo-release-manager/`。

### 准备、执行与恢复

发布前先核对[运行中的网关与更新清单](central-updates.md#日常发布)。`prepare` 获取最新 `origin/main`，锁定提交并创建独立发布工作区。在输出的工作区内编辑生成的 `docs/releases/<版本>.md`，填写版本摘要与实际设备验证范围，删除模板中的 TODO，再执行 `run`。

| 变更范围 | 准备命令 | 发布内容 |
| --- | --- | --- |
| 涉及 Android 客户端 | `rivo-release prepare --android-test dev.rivo.relay.SessionControllerTest` | 构建并验签新 APK，发布 APK 与节点包。按改动指定 Android 和服务端测试。 |
| 纯服务端 | `rivo-release prepare --node-only --server-test test_api` | 只递增节点版本。验证并复用已发布的客户端版本与 APK。 |

示例中的测试类或模块按实际改动替换。测试参数可重复；复用既有检查时用 `--checks-note` 记录依据。可通过 `--version` 指定更高版本，`--notes` 指定仓库里的说明文件，`--device-scope` 记录设备验证范围。

```sh
# 用 prepare 输出的实际版本替换 x.y.z。
VERSION=x.y.z
rivo-release run "$VERSION" --commit
rivo-release status "$VERSION"

# 遇到可恢复的失败时，修复原因后继续原计划。
rivo-release resume "$VERSION" --commit
```

`--commit` 允许 CLI 提交发布说明和版本文件。恢复时沿用原工作区、提交和已验证产物；发布提交已完成时可以省略 `--commit`。后台任务可跨终端断开继续，`status` 的 `phase=complete` 表示 VPS HTTP 验收完成。状态与日志位于发布工作区下的 `workspace/artifacts/release-<版本>/`。

管理节点按需同步 ASR，发布并验收 VPS 更新清单和文件。旧 Tailscale HTTP 地址作为兼容镜像随发布同步。镜像离线时，`status` 会标出 `compatibilityPending`，连接恢复后可用同版本 `resume` 补同步。

## 旧发布节点兼容流程

原发布机器可沿用本机服务切换与 Tailscale HTTP 更新地址 `http://100.124.150.1:18767`。旧客户端从节点读取 `GET /v1/app-updates/latest`，再从 `/v1/app-updates/apks/<sha256>.apk` 下载。文件支持 Range 下载，客户端核对长度和 SHA-256 后交给系统安装器。

手工发布的旧版本应查看当时的验收文件。CLI 的 `resume` 需要已有的 `release-state.json`。

旧流程手工打包时，将已验签的 APK 和发布说明传给 `scripts/publish-update.py`，参数见 `--help`。脚本验证包名与版本，先写入哈希命名的 APK，再原子更新本机清单。GitHub Release 只在明确授权时使用 `--github-release`，并按授权同步对应的 Git 提交。

## 主节点服务代码隔离

主节点服务使用发布提交的快照 `workspace/deployments/<commit>/server`（具体提交记录在发布目录的部署验收文件中）；LaunchAgent 的 `PYTHONPATH` 指向该目录，避免共享工作区中的并行开发改动混入线上服务。后续涉及服务端的发布，需要生成目标提交的快照并更新该路径后重启 Relay。若发布会话本身由 Relay 承载，由独立进程在该会话最终回复落盘后完成切换与 HTTP 验证，避免等待自身结束造成循环等待。

### 服务切换与失败恢复

服务端配置变更必须使用 `scripts/restart-service.py --candidate <新配置.plist> --submit --log-dir <发布目录>`，
不得直接串联 `bootout` / `bootstrap`。候选配置独立保存；工具预检快照和可执行文件，
加排他锁并保存 `.rollback.plist`，对加载失败进行有界重试，检查本地健康接口；
启动或健康检查失败自动恢复原配置并重新加载，且以失败状态退出。
重启操作只针对 `local.rivo-relay`，不操作 Codex 原生运行时。
将工具标准输出及错误重定向到本次发布目录的 `deployment.log`；日志为带 UTC 时间的阶段事件。
服务端切换完成后仍须验证 Tailscale HTTP 清单及 APK 大小、SHA-256，全部通过才标记发布成功。
HTTP 响应日志记录 UTC 时间、方法和状态，不记录地址、查询参数、凭据或请求正文。

切换和回滚都先等待 launchd 完成卸载，再加载新配置。

服务切换必须通过 `--submit` 交给独立 launchd job 执行（仅 setsid / start_new_session 无法脱离 Relay 的 launchd 生命周期），避免聊天或命令取消在卸载后杀死部署进程。提交成功不代表部署成功，必须读取 deployment.log 的 complete/rollback 结果并验证 HTTP。

发布主任务和服务切换任务均由独立 launchd job 执行，避免 Relay 卸载时中断后续 APK 发布。提交失败直接报错；提交成功仅代表调度成功，仍须检查 status 和部署日志。发布 worker 在取得全局锁后重新读取状态，避免沿用过期步骤。

一次性任务使用显式 `RunAtLoad=true / KeepAlive=false` 的临时 plist，通过 `launchctl bootstrap` 加载；不要使用 `launchctl submit`，本机实测该方式会重复拉起已完成任务，造成循环停服。验证需覆盖任务退出后至少两个重调度周期，不能只检查首次启动。

服务切换前会同时检查候选配置和回滚配置的可执行文件、工作目录及服务快照；收到 SIGTERM 时进入回滚流程，任务异常退出会写入 `worker_failed`。SIGKILL、断电等无法由进程内异常处理恢复，不能据此保证自动回滚。

可按需执行隔离的真实 launchd 演练：`RIVO_TEST_LAUNCHD=1 .venv/bin/python -m unittest discover -s server/tests -p test_restart_launchd_integration.py`。它使用随机测试服务名、临时目录和本地端口，验证成功切换及健康失败回滚；默认单元测试跳过该演练，不操作线上 Relay 或 Codex 原生运行时。

CLI 传入 `--expected-plist launchagent-before.plist`，部署 worker 在重启锁内核对当前配置；准备后配置已变化时提前失败，不停服、不覆盖回滚基准。launchd 明确返回提交失败时会持久化 `submission_failed`，resume 立即报告提交失败，不再空等部署完成；结果不明的提交仍禁止盲目重试。

### 所选原生运行时连续性

发布前按主节点 LaunchAgent 的 `--native-socket` 和 `--codex-home`（或 `CODEX_HOME`）只读连接原生接口，沿用 Relay 的主机身份核验。要求明确配置 `app_server`；记录实际 socket、PID、启动时间、可执行文件、数据目录和平台，在服务切换前后逐项比较。不会扫描并比较所有同路径 Codex 进程，也不会把每次连接产生的 generation 当成主机身份。

辅助进程的启动或退出不再中止发布；所选主机变化、不可连接或身份无法核实时仍停止。部署记录保存 `deploymentBefore.nativeHost` 和验收中的 `nativeHost`。仅保存旧全进程列表的历史计划不能自动补造基准，需要核查后建立新计划。已完成服务切换的恢复仍先核对候选配置及主机身份，再继续发布，不重复重启服务。

恢复发布时，仍先核对本地源码与更新清单；若存在未完成部署，则先核对部署结果，再要求线上 HTTP 清单可访问。结果不明确或恢复失败时停止。确认旧服务已回滚并修复原因后，可用 `resume <版本> --retry-deploy` 重试切换。`--retry-deploy` 先持久化日志归档意图，日志移走后中断可由下一次 resume 接续。已完成发布再次执行也会复核服务快照，服务版本发生变化时不重新发布 APK。
