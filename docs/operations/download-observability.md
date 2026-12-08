# 公网下载诊断

公网入口经过 HAProxy 8443，后端监听 `127.0.0.1:18080`。

## 数据来源与语义

- `scripts/haproxy-download-observability.cfg` 是 `frontend rivo_public` 内的配置片段。只记录更新包路径的请求，不记录 URL、查询串、令牌、Cookie 或正文；其他请求静默。
- 完成日志 `rivo_public_download` 包括 peer/local、状态、字节数、后端连接与响应头耗时、active_ms、termination、后端生成的 download_id 和 Range 标记。`fc_*` 来自前端公网 socket，不再误用后端 loopback 指标。
- `retrans_inflight`、`lost_inflight` 是当时在途计数，不是累计重传。HAProxy 的 active_ms 结束于数据交给内核，可能早于客户端收到全部内容，不能单独当作实际下载耗时。
- `scripts/sample-download-tcp.py` 每秒只采样 8443 established socket，记录 connection-wide 累计收发/重传、RTT、cwnd、snd_wnd、发送队列及 rwnd_limited/sndbuf_limited 时长。按 peer/local 和时间与请求日志关联；同连接多次请求不能直接把累计计数当作单请求计数。
- 短于采样周期的连接可能没有快照；closed 的 last_* 只是最后一次采样值，不是关闭瞬间最终值。缺失指标不推断为零。

## 部署与维护

脚本安装为 `/opt/rivo-relay/diagnostics/sample-download-tcp.py`，unit 使用 `scripts/rivo-download-tcp.service`，运行用户 rivo-gateway。日志在 `/var/log/rivo-download/tcp.jsonl`，目录 0700、文件 0600；每文件 2 MiB，保留 3 份备份，最多约 8 MiB。只含网络元数据，无应用内容。服务 MemoryMax=64M，最多采样 512 条连接，ss 命令最多等待 3 秒。

修改 HAProxy 前备份并执行 `haproxy -c -f /etc/haproxy/haproxy.cfg`，通过后 reload。当前备份为 `/etc/haproxy/haproxy.cfg.before-download-logging`。不重启 Codex 原生运行时、不修改更新清单。停止采样用 `systemctl disable --now rivo-download-tcp`；回退代理日志仅恢复备份并检查配置后 reload，不删除证书及密钥。

读取：

```sh
journalctl -u haproxy --since '10 minutes ago' --no-pager | grep rivo_public_download
tail -n 60 /var/log/rivo-download/tcp.jsonl
```

## 客户端下载行为

设置页使用单连接流式下载。传输异常时按已接收字节发起 Range 续传，并在下载结束后校验长度和 SHA-256。聊天中的更新包链接使用通用续传，并额外校验路径声明的摘要。
