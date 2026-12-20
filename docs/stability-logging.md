# 稳定性日志

节点和中转使用单行 JSON 运行事件，时间为 UTC。Mac 见 `workspace/local-node/logs/relay-error.log`、`gateway-error.log`；Windows 见节点及连接器 workspace 的 `node.log`；VPS 使用 `journalctl -u rivo-gateway --since '24 hours ago' -o cat`。上线新版服务后才会产生新增字段。

- `gateway_connected`、`gateway_disconnected`、`gateway_reconnecting`：连接器连接状态与下一次重试秒数；异常只记录类型，不记录异常正文。
- `gateway_node_connected`、`gateway_node_disconnected`：中转观察到的节点控制连接变化；node 是接入槽位，不是密钥。
- `gateway_request_finished`：中转请求结束，包含 request_id、node、status、outcome、duration_ms。只有 outcome=completed 表示收到上游 EOF 且写完响应；200 加异常 outcome 仍是中断。rejected 表示未进入成功传输，需结合状态码判断（例如节点离线 503）。
- `http_response`：节点开始发送响应时的状态码和 request_id。
- `node_request_finished`：节点处理函数退出时的耗时和状态。handler_returned 仅表示函数正常返回，不承诺客户端完整收到响应。

中转生成新的随机 request_id，覆盖外部同名请求头，通过连接器传入节点；直连节点生成或接收合法的 32 位小写十六进制 ID。该字段只用于排查，不作为鉴权依据。按相同 request_id 对照两端事件，可找出中转失败但节点没有收到、节点处理慢、节点已返回但中转未完成等情况。日志不记录 URL、查询参数、请求正文、令牌或一次性票据。

分析时按固定时间窗口统计请求总数、5xx 比例、非 completed 的中转请求数量、连接断开次数与重连间隔。短请求可统计耗时分位数；当前没有路由分类，SSE 和下载会拉长耗时，不能直接把所有请求的 P95 当作交互延迟。耗时使用单调时钟，跨机器事件排序仍需系统校时。

边界：这些是被动事件，不是持续健康探测；没有请求的时间段不能推断服务可用。`/health` 只证明 HTTP 存活。进程强制退出可能没有结束事件，需结合系统服务日志。日志仍沿用系统/部署现有保存方式，本次没有自动轮转、保留周期或告警配置；长期采集前应为文件日志配置轮转，并确认 journald 保留期限。

## Codex 更新后的自动恢复

使用 `--codex-runtime stdio` 时，Relay 每 10 秒检查配置路径上的文件是否与启动各子进程时一致。`/health` 的 HTTP 200 表示节点仍在响应。请同时查看 `nativeConnected` 和 `nativeIssue`。检测到可执行文件已替换（`native_executable_changed`）、路径暂不可用（`native_executable_unavailable`）或进程身份校验失败（`native_host_unverified`）时，节点将 `nativeConnected` 报为 false。`/internal/monitor` 使用同一口径。

只有检测到文件替换才会尝试自动切换。Relay 先核验新进程，并检查请求、队列、提交及节点升级状态。会话、子任务和持续目标全部空闲后，才能整体切换。切换不会重发任务，也不会重启桌面端或外部守护进程。

在托管节点的 `workspace/auto-update/node.log` 中查找 `stdio_recovery`。

- `waiting_idle` 表示暂缓切换。检查 `reason` 及未完成的工作。
- `metadata_recovered` 表示仅切换了查询进程。旧会话忙、待审批、尚未发送首条消息或状态未明时，若查询进程未加载会话、没有进行中的读取或交互，Relay 可先恢复文件下载和新建会话。已有会话仍用原进程，健康检查会继续报告版本变化。
- `recovered` 表示整体切换完成。再检查 `nativeConnected`，读取原会话，核对历史状态和任务回执。

排队任务处于 `waiting` 或 `running` 时，Relay 可以在两次队列检查之间单独切换空闲的查询进程，保留原会话和审批。派发中、结果未明的任务和未确认的提交仍会阻止切换。节点升级、重启和全部会话进程的切换仍需等待队列空闲。

如果旧会话进程因 Codex 更新而无法核验历史，队列会通过已核验的新查询进程读取该会话最新一轮的状态。只有队首运行中任务的回合 ID 与原生完成回执一致，且没有冲突的实时状态时，才将该任务记为完成。核对失败时保留原状态，不重发任务。

## 读取拥堵保护

普通鉴权 GET 的业务路由使用 30 秒协作式读取预算；同会话操作锁、writer 锁、历史一致性锁等待和只读原生 RPC 等待会检查预算。经连接器访问的本地明文 HTTP 还能检测对端断开，停止等待并清理 RPC pending；不终止原生运行时。超限返回 `504/read_deadline`。SSE、文件传输以及 POST/PATCH 等提交操作不进入该预算。已发出的 resume、修复或写操作仍保留原有结果核对语义，不因 HTTP 读取预算强制中断。

预算不是线程强杀：其他同步 I/O、已开始的修复/重建和非只读 RPC 仍按原有超时完成；直连 TLS 不使用 MSG_PEEK 检查断开，但保留预算检查。因此不能把 30 秒解释成所有接口严格的端到端上限。

连接器将 VPS（49 连接，含控制连接）与本地 HTTP（48 连接）分池，避免 48 个传输任务各占两条连接时争用原来的单一 64 连接池。节点工作线程满载时，明文入口返回 503、Connection: close 和 Retry-After: 1；未完成 TLS 握手的入口仍关闭连接，不发送明文 HTTP。

新增诊断字段/事件：

- `http_response.headers_ms`：处理开始至发送响应头的耗时，与 SSE 存续时间分开。
- `node_request_finished.route`：固定白名单类别，未知类别为 other；不包含会话 ID、原始路径或查询参数。
- `gateway_transfer_failed.stage/request_id`：传输失败阶段；收到请求描述前 request_id 为空。
- `read_lock_wait`：至少 1 秒的锁等待及是否取得锁，不含会话身份。
- `http_worker_rejected`：工作线程容量拒绝。

## 空闲订阅断开清理

中转关闭本地明文连接后，节点在等待 SSE 事件时检查 TCP EOF 并释放订阅名额。TLS 直连继续通过写入失败检测断开。

数据通道握手结束后，中转在交付连接前重新核对票据和等待状态。握手失败或请求取消时释放通道。
