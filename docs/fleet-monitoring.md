# 管理员节点监控与重启 CLI

在 VPS 当前服务快照目录运行（需要部署包含本功能的网关与节点版本）：

```sh
python3 scripts/fleet-status.py
python3 scripts/fleet-status.py --json
```

本机管理员通过已有 SSH 执行同一 CLI：

```sh
ssh -o IdentitiesOnly=yes -i /Users/ethan/Documents/QiGuangBot.pem root@134.175.156.219 'python3 /opt/rivo-relay/current/scripts/fleet-status.py --json'
```

首次安装时运行 `python3 scripts/fleet-status.py --init-token`，再将 `/var/lib/rivo-gateway/monitor-token` 所有者设为网关服务用户 `rivo-gateway`。创建模式为 0600，已有文件拒绝覆盖；令牌不打印、不作为命令行参数、不提交 Git。CLI、证书及令牌可用 `--url`、`--ca-file`、`--token-file` 指定。HTTPS 校验证书，拒绝重定向。

网关 `GET /admin/monitor` 仅接受独立管理员令牌，节点接入密钥与手机授权不能查询全网。节点本地 `/internal/monitor` 仅接受 loopback 访问，网关代理不转发 internal 路径。报告不含手机令牌、设备配对 ID、请求正文或项目路径。

## 统计口径

- 注册槽位与在线控制通道分列，槽位不等同于电脑；独立 ASR 等服务可能占一个槽位。
- 节点每 15 秒上报名称、节点 ID、版本码、原生连接状态、自动更新阶段及阻塞原因；45 秒未收到报告即过期，断线后立即不计为新鲜报告。
- 活跃 App 配对：最近 90 秒有已认证请求，或仍有在途请求/SSE 的节点配对身份数。同一配对多个请求只计一次；直接访问节点的请求也计入。撤销授权后不再计入。
- 这是按节点配对统计，同一手机配对不同节点会分别计数，不能称为全网唯一物理手机数。CLI 明示此范围。
- 请求/SSE 数是当前仍在处理的已认证请求数；数据通道数是网关传输通道数，两者都不是 App 数量。
- 老节点和独立服务未实现报告时显示未知，App 总数注明覆盖不完整；离线、过期报告不累加。报告仅驻留内存，网关重启后等待重新上报；保留的旧版本信息明确标为过期。

监控令牌只允许查询。重启需要单独的管理员凭据。

## 重启指定节点的 Rivo 服务

首次启用时先部署支持重启的网关与 CLI，在 VPS 当前服务快照目录执行以下命令。沿用已有的监控令牌。新令牌文件权限为 0600，已存在时拒绝覆盖，不要把令牌内容复制到终端或日志。

```sh
python3 scripts/fleet-status.py --init-restart-token
chown rivo-gateway:rivo-gateway /var/lib/rivo-gateway/restart-token
```

通过常规纯节点发布分发支持重启的 Relay 与连接器。已有托管节点会在空闲时自动升级，沿用现有更新代理，无需升级 Android 或重新配对。用以下命令核对名称和完整槽位 ID，再选定一个槽位执行。槽位 ID 是 32 位小写十六进制字符串，不接受简称、通配符或批量操作。

```sh
python3 scripts/fleet-status.py
python3 scripts/fleet-status.py --restart "$SLOT"
```

- CLI 先用监控令牌读取当前进程标识，再用独立的重启令牌向 `POST /admin/restart/{slot}` 提交带 `If-Match` 的请求。可用 `--restart-token-file` 指定重启令牌文件。请求只通过目标节点现有的控制连接传递，不需要节点开放 SSH。网关不会转发本地 `/internal/restart` 路由。
- 离线、上报过期、旧版本、非托管服务、正在更新或原生状态无法确认时拒绝。节点在本地暂停新业务请求并复用升级前的任务检查。运行中任务或持续目标、等待用户操作、队列待处理、提交结果未确认、在途业务请求都会阻止重启。检查超时也会拒绝。拒绝后不会排队、自动重发或强制结束任务。
- 接受后目标 Relay 正常退出，由现有更新代理在下一次巡检时重新启动，通常需要等待至多一个约 60 秒的巡检周期再加启动时间。期间此节点暂时不可用，其他节点不受影响。保留工作区、配对和版本，不重启独立的 Codex 桌面端或外部守护进程。
- HTTP 202 仅表示已接受。CLI 轮询约 90 秒，同一槽位及节点 ID 出现新进程标识且原生服务已连接才返回 0。返回 1 表示拒绝或请求失败，返回 2 表示未确认恢复。若确认消息丢失，CLI 只查询状态。可查看 `journalctl -u rivo-gateway` 的 `gateway_restart_requested`、`gateway_restart` 事件以及节点 `workspace/auto-update/agent.log` 和 `node.log`。重新上线不能证明上游账号或网络问题已恢复。
