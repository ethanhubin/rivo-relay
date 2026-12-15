# 运行时适配

Relay 通过 [SessionService](../server/rivo_relay/runtime_sessions.py) 处理会话列表、创建、读取、历史、发送、活动状态、停止与交互回应。Codex 和 [DSH](dsh-integration.md) 分别管理原生连接、权限和历史。客户端沿用 `thread / turn / item` 表示，特有功能按能力开放。

## 修改入口

| 关注点 | 代码 | 必须保留的行为 |
| --- | --- | --- |
| 能力 | [runtime_capabilities.py](../server/rivo_relay/runtime_capabilities.py) | 区分支持某操作的 `supported` 与当前能否执行的 `available`。会话只能收紧节点声明。路由和实际执行都要校验。 |
| 提交 | [receipts.py](../server/rivo_relay/receipts.py) · [submissions.py](../server/rivo_relay/submissions.py) | 输入被接受和执行已开始是两种回执。只有后者带执行 ID。重复提交先核对身份和已有回执，不能因能力变化而重发。 |
| 状态 | [runtime_state.py](../server/rivo_relay/runtime_state.py) | 从同一次权威读取生成 `sessionState`。分别报告执行、历史就绪、控制权和待处理交互。禁止将新连接的代际与旧审批拼接。 |
| 交互 | [Codex 交互](../server/rivo_relay/codex/interactions.py) · [DSH 服务](../server/rivo_relay/dsh/service.py) | 回应绑定会话、运行时代际、交互 ID 和修订号。选项 ID 由适配器解析。收到 `session/invalidated` 后清除可操作的旧交互，再读快照。 |

## 断线和兼容

- Codex 用原生历史中的 clientId 核对发送，DSH 查询持久化的 requestId。没有可靠证据时保留 `unknown`。不得自动重发输入或重复回答审批。
- Codex 在锁内占用请求，释放锁后执行原生 I/O。只有确认未发出且原请求仍有效时才恢复待处理状态。DSH 依据桥接连接的身份及租约确认请求。
- 旧节点未声明新协议时沿用兼容路径。新协议格式错误或操作未知时禁止写入。保留已存旧回执和原生标识，详见[兼容协议](api-compatibility.md)与[客户端同步](session-synchronization.md)。
- 工作树、队列、目标、媒体及接管依赖各自的原生能力。新增适配器时分别验证会话身份、可恢复性、审批与执行控制，缺少证据的能力保持关闭。Claude Code 尚未接入。

## 定向验证

从仓库根目录运行以下命令，按改动选取模块。

```sh
PYTHONPATH=server:server/tests .venv/bin/python -m unittest \
  test_receipts test_runtime_capabilities test_runtime_sessions test_runtime_state_adapters
```

真实后端的连接与控制权另按 [Desktop 桥接](codex-desktop-bridge.md) 或 [DSH 指南](dsh-integration.md) 验收。
