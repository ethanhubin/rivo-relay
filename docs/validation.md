# 验证指南

按改动选择相关检查。服务端和 Android 单元测试命令见[开发入口](../README.md#开发)，验证工具见[脚本导航](../scripts/README.md)。

| 场景 | 验证入口 |
| --- | --- |
| Relay 服务 | `scripts/verify-service.py` 通过指定地址和本地配对文件检查服务。带 `--project-id` 时会在指定的隔离项目发起原生测试任务。 |
| Codex 原生协议 | 在仓库根目录运行 `PYTHONPATH=server .venv/bin/python -m unittest discover -s server/tests -p test_codex.py`。Desktop 共享会话按[桥接指南](codex-desktop-bridge.md)检查。 |
| DSH 节点 | 按[接入指南](dsh-integration.md)核对版本和连接，再验证受改动影响的聊天、审批或恢复流程。 |
| Windows 节点 | 按[节点部署指南](node-deployment.md#手机验收与维护)检查后台服务、双通道配对和实际任务。 |
| 会话与列表 | Android 选 `CatalogControllerTest`、`SessionControllerTest`、`NodeActivitySyncTest`。服务端选 `test_activity`、`test_shared_thread_catalog` 与[适配器契约测试](multi-runtime-architecture.md#定向验证)。 |
| 待办与离线恢复 | 按改动选择 `TodoSyncTest`、`ConversationStoreTest`、`test_todo_details` 或 `test_api`。 |
| Android | 按[客户端指南](../client/android/README.md)构建设备测试包。模拟器脚本会清除测试 App 的本地数据。 |
| 更新与发布 | 按[发布 CLI](node-updates.md)和[统一更新指南](central-updates.md#日常发布)验收版本、签名、清单与下载。 |

在 PR 或交付摘要中注明代码版本、已执行检查及结果、相关未执行项和真机或模拟器范围。临时日志、截图和实时磁盘检查结果放在本地 `workspace/artifacts/`。旧记录可按路径从 Git 历史查阅。
