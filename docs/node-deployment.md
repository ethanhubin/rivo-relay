# 在其他电脑部署节点

支持 VPS 自动更新的新部署及现有节点迁移见[统一更新](central-updates.md)。下方描述原有手工启动方式；迁移到代理后不要同时启动这些旧服务。

Windows、macOS 和 Linux 使用同一份 Python 服务端、VPS 连接器和 v2 配对协议。只有后台进程管理方式不同。每台机器保留自己的 Codex 登录、workspace、节点身份和独立 VPS 接入凭据；不要复制其他机器的数据库或 `.codex` 登录文件。

## 准备

- 使用当前主线源码和已发布的 Android App。
- 安装 Python 3.11 或更高版本。
- 在实际运行节点的用户下安装、登录官方 Codex，并确认 `codex --version`、`codex login status` 正常。Windows 后台执行使用实际 `codex.exe`，不要传 npm 的 `codex.cmd`。
- 由 VPS 管理员为每台电脑签发独立凭据，安全交给该电脑用户。不要把凭据放进 Git、截图或发布说明。

管理员在现有 VPS 执行：

```sh
cd /opt/rivo-relay
sudo -u rivo-gateway .venv/bin/python -m rivo_relay.gateway issue-key \
  --workspace /var/lib/rivo-gateway --ip 134.175.156.219 --port 80
```

从 `/var/lib/rivo-gateway/access-key.json` 安全读取凭证，并确认以 `rivo2.` 开头；若不是，先更新 VPS 签发程序，不能继续分发旧格式。此命令不撤销已有节点。凭证已包含地址与端口，80 端口运行 TLS，保留证书指纹验证。

## Windows：无窗口后台服务

以下在源码根目录执行。使用节点用户的管理员 PowerShell 安装计划任务；后台任务以该用户的 Limited/S4U 身份运行，不使用交互桌面。先准备官方 CLI 的实际路径，例如 npm 安装位置：

```powershell
$codex = "$env:APPDATA\npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe"
Test-Path $codex
# 必须返回 True；其他安装方式请使用实际路径。
.\scripts\start-node.ps1 -CodexExecutable $codex
.\.venv\Scripts\python.exe -m pip install -e './server[gateway]'
```

默认创建 `Rivo Relay` 计划任务、`workspace\windows-node`。服务只监听 loopback，不需要开放局域网端口。若有已验证的 Tailscale Serve 入口，首次配置时把下方 `--mode relay` 换成 `--mode auto --direct-url https://你的节点.ts.net:端口`；没有 Tailscale 直接使用 VPS 即可。

```powershell
.\.venv\Scripts\python.exe -m rivo_relay.gateway node --workspace workspace\windows-node --attach --mode relay --pair-only
```

按提示粘贴该电脑的独立接入凭据。这一步保存 `gateway-client.json`，暂时生成的二维码要等后台连接器启动后重新生成。不要将这里的初始化终端当作常驻服务。

安装后台连接器（复用同一个无窗口包装器）：

```powershell
$root = (Get-Location).Path
$dir = Join-Path $root 'workspace\windows-gateway'
New-Item -ItemType Directory -Force $dir | Out-Null
@{repository=$root; module='rivo_relay.gateway'; arguments=@('node','--workspace',
  (Join-Path $root 'workspace\windows-node'),'--attach','--no-pair')} |
  ConvertTo-Json -Depth 5 | Set-Content "$dir\background.json" -Encoding UTF8
$action = New-ScheduledTaskAction -Execute "$root\.venv\Scripts\pythonw.exe" `
  -Argument "`"$root\scripts\windows-node-background.py`" `"$dir\background.json`"" -WorkingDirectory $root
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value) -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Rivo Relay Gateway' -Action $action -Principal $principal `
  -Settings $settings -Trigger (New-ScheduledTaskTrigger -AtStartup)
Start-ScheduledTask -TaskName 'Rivo Relay Gateway'
Get-Content workspace\windows-gateway\node.log -Tail 10
```

### Windows 发码

看到 `gateway_connected` 后生成正式二维码。

```powershell
.\.venv\Scripts\python.exe -m rivo_relay.gateway node --workspace workspace\windows-node --attach --pair-only
```

图片为 `workspace\windows-node\artifacts\pairing.png`。后续重生成仍用此命令，**不要改用旧版 `rivo_relay pair`**，后者不包含 VPS 路由及证书指纹。

这两项任务分别管理 Relay 和连接器；共用业务代码，没有 Windows 专用功能分支。运行时无控制台窗口，日志分别在两个 workspace 子目录的 `node.log`。任务已存在时先检查，不要盲目覆盖；服务升级只在节点空闲时安排。

## macOS / Linux

已有确认可用的原生 socket 时，沿用原 Relay 及 workspace，使用连接器 `--attach`。新节点也可明确使用官方 CLI stdio；这不会自动取得 Codex Desktop UI 的共享运行时。

```sh
# 首次交互配置，输入本机独立接入凭据。
./scripts/start-node.sh --mode relay --codex-runtime stdio --codex-executable /实际绝对路径/codex
```

已有 Tailscale HTTPS 入口时改用 `--mode auto --direct-url https://你的节点.ts.net:端口`。默认 workspace 是 `workspace/local-node`。首次运行确认连接后 Ctrl+C，随后把同一命令交给系统后台管理器，并增加 `--no-pair`。已有 Relay 时使用其 workspace 和 `--attach`，不要重复监听端口。

macOS LaunchAgent 使用以下配置字段（路径均替换为绝对路径，不能用 `~`）：

- `Label`: 自定义唯一名称，如 `local.rivo-relay.node`。
- `ProgramArguments`: `[/源码/.venv/bin/python, -m, rivo_relay.gateway, node, --workspace, /源码/workspace/local-node, --no-pair]`。
- `WorkingDirectory`: 源码绝对路径；`RunAtLoad` 和 `KeepAlive`: `true`。
- `StandardOutPath` / `StandardErrorPath`: 已创建且当前用户可写的日志路径。

保存为 `~/Library/LaunchAgents/local.rivo-relay.node.plist`，用 `plutil -lint` 检查 plist，再执行 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.rivo-relay.node.plist`。这是登录用户服务；用户未登录时运行不在此部署范围内。首次保存的 runtime、入口和密钥配置会被复用。

Linux 可使用用户 systemd 服务，`ExecStart` 使用上述绝对路径参数，设置 `WorkingDirectory`、`Restart=on-failure`、`RestartSec=5`，安装到 `~/.config/systemd/user/rivo-relay.service` 后执行 `systemctl --user daemon-reload`、`systemctl --user enable --now rivo-relay`。需要注销后保持运行时，由管理员配置该用户的 linger。不要以 root 运行用户的 Codex。

### macOS 与 Linux 发码

后台就绪后生成二维码。

```sh
.venv/bin/python -m rivo_relay.gateway node --workspace workspace/local-node --attach --pair-only
```

## 手机验收与维护

1. 扫描当前机器生成的 v2 二维码，5 分钟内有效、只能使用一次。双通道共用一个码和节点身份；没有 Tailscale 时自动走 VPS。普通节点不要加 `--update-source`，避免覆盖主节点的 App 更新源。
2. 查看项目，发起小型实际任务，检查结果和文件读取。Windows Session 0 的受限 `workspace-write` 沙箱可能无法启动原生任务，部署时按所需权限模式单独验收。按实际需求显式选择会话权限，不自动放宽其他会话或全局配置。
3. Windows 检查 `Get-Process pythonw | Select-Object Id,SessionId,MainWindowHandle`：本部署预期 Session 0、窗口句柄 0。检查计划任务启动、故障恢复及整机重启后的自启动。
4. `connection closed` 先检查二维码是否含 VPS 路由、连接器是否记录 `gateway_connected`。`node_offline` 检查电脑服务和连接器；配对码过期则重新生成。浏览器直接访问自签名 VPS 不等价于 App 的指纹校验测试，不要关闭 TLS 校验。
5. 备份同一机器的 workspace（包含数据库及私有配置）。升级保留 workspace 和接入凭据，停止本机对应服务、更新源码及虚拟环境依赖，再启动并复验；不要删除原生 Codex 数据或顺手重启其他节点。

## 迁移现有节点

1. 记录本机服务、用户、端口、workspace、原生运行时参数及语音等依赖。备份 SQLite、网关配置、服务文件和环境配置，保留节点身份、配对和原生数据。迁移源码使用独立目录，不复制其他机器的工作区或凭据。
2. 按[统一更新指南](central-updates.md#一次性部署)准备。首次部署可以在旧服务运行期间执行 `--prepare-only`。已有 `auto-update/bootstrap` 时先备份 `prepared.json`，保留安装环境，按需[升级 bootstrap](central-updates.md#显式升级已有-bootstrap)。
3. 等待运行中任务、目标、队列和未确认提交处理完毕。停用旧 Relay、独立连接器及其重复自启动项，保留外部 Codex 进程。停服后再调整运行时配置，核对 `prepared.json` 中的 `managed-node` 参数与激活配置，补齐服务环境变量。
4. 用相同配置执行 `--activate`。核对节点 ID、原配对、版本、`auto-update/` 下的日志及 `state.json`，确认没有 pending 或 failed，并完成[手机验收](#手机验收与维护)。失败时先停止新服务，再恢复备份配置和原服务注册，复查健康状态。
5. 后续由代理从 VPS 获取更新。手机安装使用[统一更新中心](central-updates.md)清单中的 APK，核对版本、大小和 SHA-256。

### macOS 无 GUI 开机服务

`install-managed-node.py` 支持 `--system-service --service-user <普通用户名>`，将代理注册到 `/Library/LaunchDaemons` 的 system 域，进程仍以指定普通用户运行。必须显式传入 `--codex-runtime stdio --codex-executable <绝对路径> --codex-home <绝对路径>`，不能使用桌面 socket。

首次准备使用原服务用户，激活使用 sudo。旧 LaunchAgent 需要卸载并备份移走对应 plist。停服后备份 `gateway-client.json` 并移除 `native_socket`。确认新 plist 属主为 root、权限为 0644，`UserName` 指向原普通用户。桌面上的在途任务和其他 LaunchAgent（如语音服务）不会随节点迁移。

验收应检查本地 health、VPS 节点连接和实际任务执行，并在退出 GUI 后及重启后复验。启用 FileVault 的 Mac 断电重启后仍可能需要先解锁磁盘。
