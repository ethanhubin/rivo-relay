# Codex Desktop 桥接

需要共享 Desktop 已初始化的 `AppServerConnection` 时，显式选择 `--codex-runtime desktop`。宿主必须已加载桥接模块，且内部原生连接就绪。Relay 不修改应用包，不启动或停止 Desktop。

## 配置与检查

1. 宿主集成调用 [desktop_host.cjs](../server/rivo_relay/codex/desktop_host.cjs) 的 `startDesktopBridge({connection, directory, appVersion})`，传入已有连接。模块创建仅当前用户可访问的 `bridge.sock` 和随机 `token`，不会自动替换已有端点。
2. Relay 用 `--desktop-bridge-dir` 指向同一目录。未指定时依次读取 `RIVO_CODEX_DESKTOP_BRIDGE_DIR`、`QIGUANG_CODEX_DESKTOP_BRIDGE_DIR`，默认目录为 `~/Library/Application Support/QiGuang/codex-desktop-bridge`。令牌必须是当前用户所有的普通文件，组和其他用户均无权限。
3. 通过 `GET /v1/node` 的 `runtime` 检查桥接可用性、连接就绪状态及选中的 writer，再核对会话的 `nativeRuntime`。验证双向消息与审批时分别检查手机和 Desktop，记录实际执行范围。

默认 `auto` 遇到声明 `sessionIsolation` 的后端会保留独立 writer。只有不提供该隔离的后端才自动评估 Desktop，需要核对主机名、Codex 主目录、平台及连接代际，且就绪状态持续两秒。已有会话不会因此更换 writer。桥接掉线或提交超时后按原提交身份核对结果。

## 宿主约定

协议版本为 1。宿主提供 `sendAppServerRequest`、`handleClientResponse`、`getConnectionState` 和内部通知、连接状态、服务端请求三个注册接口。桥接模块限制帧大小、并发和缓冲区，观察人工请求时返回 `null`，保留 Desktop 审批界面。动态工具仍由 Desktop 执行。过期请求不能再次回答，关闭桥接只移除自身端点。

主机身份通过所选原生连接核实。历史修复和自动选择不能用 Relay 本地目录推断远端身份。详见[运行时路由](../server/rivo_relay/codex/runtime.py)与[架构](architecture.md)。
