# Rivo Relay

Rivo Relay 是自托管的 Android 工作台。手机连接电脑上的 Relay 节点，查看项目与原生会话、处理审批、打开文件，并将待办交给 Codex 执行。

## 开始使用

1. 按[节点部署指南](docs/node-deployment.md)准备运行环境并启动 Codex 节点。接入已有 DeepSeek Harness 时，按 [DSH 指南](docs/dsh-integration.md)配置。
2. 使用 VPS 的 HTTPS 直链安装 Android App，再扫描[节点配对二合一码](docs/vps-gateway.md#手机配对二合一码)。
3. 选择项目，开始或继续会话。普通断线会保留配对，节点撤销授权后需要重新配对。

会话历史、权限和执行状态由原生运行时提供。Relay 保存草稿、待办与提交回执。写入响应丢失时按原提交 ID 核对结果。各项能力见[功能说明](docs/feature-parity.md)。

手机在「设置 → 检查更新」安装新版。节点自动更新和既有设备迁移见 [VPS 统一更新](docs/central-updates.md)，共享桌面会话见 [Codex Desktop 桥接](docs/codex-desktop-bridge.md)。

## 开发

在仓库根目录安装服务端依赖。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -e ./server
```

服务端定向回归示例，按改动替换测试文件名。

```sh
PYTHONPATH=server .venv/bin/python -m unittest discover -s server/tests -p test_api.py
```

Android 构建与测试见[客户端开发指南](client/android/README.md)。运行数据和临时验证产物存放在本地 `workspace/`。

## 文档

- [文档导航](docs/README.md)
- [验证指南](docs/validation.md)
- [GitHub PR 提交规范](docs/github-pr-workflow.md)
