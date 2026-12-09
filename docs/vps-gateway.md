# VPS 中转与节点直连

同一个桌面 Relay 可以通过普通局域网、Tailscale 和 VPS 连接。Android 按节点 ID 保存一个节点，路径切换保留连接令牌、设备 ID、草稿和缓存。旧版 v1 二维码及原直连启动命令保持支持。

完整的新机器安装、后台启动和验收步骤见[跨平台节点部署指南](node-deployment.md)。

## 桌面使用

需要 Python 3.11+，本机已有可用的 Codex 原生运行时。macOS / Linux：

```sh
git clone <仓库地址> Rivo-Relay
cd Rivo-Relay
./scripts/start-node.sh
```

首次只需粘贴一条 `rivo2.…` 节点接入凭证，已包含 VPS IP、端口、独立节点密钥和证书指纹，不再分别填写 IP 与密钥。脚本建立虚拟环境并安装依赖，保存配置、启动 Relay、连接 VPS，生成 `workspace/local-node/artifacts/pairing.png`。终端支持时同时显示二维码。手机使用支持 v2 配对的开发版 App 扫描；二维码有效期为 5 分钟，只能兑换一次。

脚本会复用已有 Tailscale Serve HTTPS 映射，不自动修改 Tailscale 配置。没有映射时可通过 VPS 配对。已有明确入口可用 `--direct-url http://100.124.150.1:18767` 或目标节点 HTTPS 地址指定。监听本地端口默认 18765；与已有服务共享 workspace 时校验健康接口的节点 ID 后自动接入，不再启动第二个 Relay。

- `--mode direct`：仅直连，需要可用直连地址。
- `--mode relay`：配对码只保存 VPS 地址。
- `--mode auto`：配对码保存可用的 Tailscale 地址和 VPS 地址（默认）。
- `--configure`：重新粘贴节点接入凭证。
- `--workspace PATH --local-port PORT`：其他 workspace / 本地端口。
- `--pair-only`：为已运行节点生成新二维码，不建立第二条控制连接。
- `--update-source`：将此节点声明为 App 更新源。普通节点不覆盖手机已保存的更新源。
- `--no-pair`：后台运行时不生成配对码。

启动命令默认前台常驻；退出会关闭其创建的 Relay 子进程，接入已有 Relay 时只关闭连接器。后台保活应由 launchd/systemd 管理此命令；保存配置后不再需要输入。Windows 使用同一 `rivo_relay.gateway node` 命令，配合无窗口计划任务运行；平台差异仅限进程、信号及后台启动方式。

仅支持 `rivo2.…` 完整接入凭证，其中包含 VPS 地址、端口、独立密钥和证书指纹，节点安装只需粘贴一次，不再接受旧凭证或单独输入 IP。升级旧节点前，管理员须将其凭证迁移为 v2（保留原槽位、secret 与证书指纹）。凭证是封装而非加密，须像密码一样保管。

配置 `gateway-client.json` 包含密钥，权限为 0600；workspace 不进入 Git。每个桌面节点使用一份独立接入密钥。同一密钥同时连接第二个桌面时网关拒绝连接，不会替换在线节点。

## 手机配对二合一码

扫描一次即可保存同一节点的 VPS 中转地址和已配置的 Tailscale 地址。App 在自动模式下选择可用路径。

1. 用浏览器打开系统信任的 VPS HTTPS APK 直链并安装。日常部署使用统一更新中心的已发布 APK；公开入口见[受信任的 HTTPS 配置](#公开受信任的-ip-https-入口)。
2. 节点与 VPS 连接就绪后，使用原节点的 workspace、端口和运行时配置生成配对码。已运行节点使用 [Windows 发码命令](node-deployment.md#windows-发码)或 [macOS 与 Linux 发码命令](node-deployment.md#macos-与-linux-发码)。交付前检查 `artifacts/pairing.json` 的 v2 链接中 `direct`、`relay` 和 `pin` 均有值，再交付同目录下的 `pairing.png`。码有效期为 5 分钟，只能兑换一次。
3. 在 Rivo 首次登录页或连接设置中扫描二维码。配对后打开项目并检查连接。

## VPS 部署

在 VPS 上将仓库放入服务用户可访问的 `/opt/rivo-relay`，以 root 执行：

```sh
cd /opt/rivo-relay
./scripts/install-gateway-service.sh <公网IP>
```

安装器创建受限用户 `rivo-gateway`、systemd 服务和 `/var/lib/rivo-gateway` 私有状态目录。首次自动生成自签名 TLS 证书与一份包含地址的节点接入凭证。凭证在 `/var/lib/rivo-gateway/access-key.json`，由管理员安全复制给桌面用户。不要公开这个文件或将其放入日志。

默认入口为 `https://公网IP:80`，**80 上运行 TLS，不是明文 HTTP**。本部署的 443 已被 Merge Release 使用，80 已在云防火墙放通；因此采用这一端口。其他部署可通过安装脚本第二参数指定端口，签发凭证时使用相同的 `--port`，桌面无需再输入端口。IP 未指定端口时固定使用 80。需要在云防火墙放通所选 TCP 端口。

每增加一台桌面，签发独立密钥：

```sh
sudo -u rivo-gateway /opt/rivo-relay/.venv/bin/python -m rivo_relay.gateway issue-key \
  --workspace /var/lib/rivo-gateway --ip <公网IP> --port 80
```

该命令更新 `access-key.json` 的 `key` 字段为新的完整凭证，不撤销已有密钥；交互终端也会显示新密钥。证书和密钥库应一并备份。不要删除证书后重新生成；证书改变需要重新分发节点密钥及手机二维码。

撤销某节点：

```sh
sudo -u rivo-gateway /opt/rivo-relay/.venv/bin/python -m rivo_relay.gateway revoke-key \
  --workspace /var/lib/rivo-gateway --slot <节点接入槽位>
systemctl restart rivo-gateway
```

重启使已有长连接立即退出；其他节点自动重连。手机连接令牌的撤销仍使用桌面原有 `rivo-relay revoke` 命令。

## Android 行为

设置 → 连接设置提供「自动选择」「仅 Tailscale 直连」和「仅 VPS 中转」。升级 App 和桌面节点后，自动模式使用 mDNS 发现同一 IPv4 局域网内的已配对节点。App 优先用局域网 HTTPS，失败时使用 VPS，VPS 不可用时还可以尝试已配置的 Tailscale 入口。连接设置会显示所用路径。旧节点沿用原有选路。

App 首次通过已有的可信 HTTPS 连接读取并保存局域网证书指纹。之后在同一局域网可直接连接，包括 VPS 暂时无法访问时。手机与节点之间需允许 UDP 5353 的 mDNS 多播。桌面防火墙需允许当前局域网访问 Relay 进程的 HTTPS 监听端口，该端口由系统分配。有 VPS 配置的桌面节点默认启用。使用 `rivo-relay serve` 时可用 `--lan-discovery` 启用，或用 `--no-lan-discovery` 关闭。

v2 二维码包含节点 ID、两条访问地址、网关证书 SHA-256 指纹及一次性配对码。二维码不包含桌面接入密钥。已配对手机重新扫描同节点 v2 码时，通过绑定配对码、节点身份及访问地址的双向 HMAC 校验，服务端在同一事务里复用未撤销的连接令牌和设备 ID；旧 Bearer 不发送到新扫码地址；旧授权已撤销时创建新授权。

GET 可以在另一条路径上恢复。POST、PUT、PATCH、DELETE 不在传输层重试；发送消息的未知结果继续交给既有 submissionId 核对流程。SSE 由现有订阅逻辑重连，携带事件游标。下载复用已有 Range/ETag 缓存和续传机制；上传中断不会自动重复提交。

旧客户端的更新源独立于活动会话节点，只有扫描带 `--update-source` 标记的二维码才更换。新版客户端直接使用当前已配对节点所属的 VPS 更新中心，无需更新源标记。更新请求不携带节点令牌；清单和 APK 沿用大小与 SHA-256 校验。旧版网关转发桌面 `updates/` 文件；迁移后的统一更新接口由 VPS 的 `releases/` 独立托管，详见[统一更新](central-updates.md)。普通开发不自动发布 APK 或覆盖 latest.json。

## 传输与信任

VPS 是可信中转端：手机到 VPS 为 HTTPS，桌面到 VPS 为固定证书校验的 WebSocket TLS。桌面仍通过 loopback HTTP 调用本地 Relay。当前不是手机到桌面的端到端加密，VPS 可以看到请求内容及手机 Bearer 令牌。

证书按完整 DER 的 SHA-256 固定，不是关闭证书验证。Android 对该网关校验固定证书和有效期；普通 HTTPS 直连继续使用系统信任。Python 连接器使用 aiohttp Fingerprint 固定校验。证书初始有效期 10 年，到期前需计划轮换及重新扫码。

控制通道只下发一次性请求票据，每个请求建立独立数据通道，按 64 KiB 分块并施加背压。单节点最多 48 个进行中请求，网关总计最多 256 个；单请求上传上限 1 GiB。数据连接绑定节点接入密钥和一次性票据，只能访问固定本地端口的 `/health` 与 `/v1/`，不是任意 TCP 代理。取消会关闭数据通道并取消上游请求。控制连接断开会关闭该节点的数据通道，连接器指数退避重连。

## 本机部署位置

- VPS：`134.175.156.219:80`，`rivo-gateway.service`，程序 `/opt/rivo-relay`，状态 `/var/lib/rivo-gateway`。
- 主节点 Relay：原 `local.rivo-relay` 服务及 `workspace/local-node`，使用已发布提交的 `workspace/deployments/<commit>/server` 快照。
- 主节点连接器：`~/Library/LaunchAgents/local.rivo-relay.gateway.plist`，连接器日志在 `workspace/local-node/logs/gateway*.log`。
- 原 Relay 启动配置与数据库部署前备份：`workspace/gateway-deployment/`。此目录包含私有文件，不进入 Git。

Windows 双通道配对与后台服务检查见[节点验收](node-deployment.md#手机验收与维护)。

## 公开受信任的 IP HTTPS 入口

无域名部署可通过 Let's Encrypt 的 `shortlived` profile 签发 IP 证书。当前新增入口为 `https://134.175.156.219:8443`，用于浏览器与 App 普通文件链接；不需要安装私有 CA 或配置下载器指纹。原 `https://134.175.156.219:80` 仍使用原证书，兼容已配对手机和节点，不可直接替换其证书。

VPS 使用 HAProxy：80/TCP 的 TLS 流量原样转发至原 Rivo 服务 18080；明文 HTTP 仅转发至 ACME standalone 验证器 `127.0.0.1:18888`。8443/TCP 终止公开 TLS 后，经验证旧证书的 HTTPS 上游转发至 `127.0.0.1:18080`。443 的其他业务保持原状。腾讯云防火墙需要允许 TCP 8443；不要额外开放后端 18080 或验证端口 18888。

配置位置：

- `/etc/haproxy/haproxy.cfg`，旧配置备份 `.before-rivo`。
- `/etc/systemd/system/rivo-gateway.service.d/public-https.conf`，将原服务监听调整为 `--port 18080 --listen-host 127.0.0.1`。
- `/opt/rivo-certbot`：独立 Certbot 虚拟环境。
- `/etc/letsencrypt/live/rivo-public-ip/`：公开证书及私钥，不进入仓库。
- `/etc/letsencrypt/renewal-hooks/deploy/rivo-haproxy`：更新 HAProxy 证书、检查配置后 reload，失败恢复旧文件。
- `rivo-cert-renew.timer`：每 6 小时检查续期，随机延迟最多 15 分钟；IP 证书约 6 天有效，必须保持续期任务。

验证续期：`/opt/rivo-certbot/bin/certbot renew --dry-run --no-random-sleep-on-renew`。公开接口验收必须使用系统默认信任，不使用 `curl -k`。共享文件链接只改变入口端口为 8443，路径和既有鉴权要求保持一致；未授权媒体仍不能匿名下载。

回退时先停 HAProxy，再移除 `public-https.conf` 并 daemon-reload、重启 `rivo-gateway`，原服务将重新监听 80；如需回退代码，将 `/opt/rivo-relay/current` 恢复到部署前快照。不要删除原私有证书与节点密钥。
