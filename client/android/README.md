# Rivo Relay Android

Android 客户端使用 Kotlin、Compose、StateFlow 和 OkHttp，单个 `:app` 模块，包名 `dev.rivo.relay`，最低支持 Android API 26。

## 构建

需要 JDK 17 和 Android SDK 37。配置 `JAVA_HOME` 与 `ANDROID_HOME`，在 `client/android` 中执行以下命令。

```sh
./gradlew :app:assembleDebug
./gradlew :app:testDebugUnitTest --tests dev.rivo.relay.CatalogControllerTest
```

按改动替换测试类的完整包名。只检查设备测试源码能否编译时运行 `./gradlew :app:compileDebugAndroidTestKotlin`。APK 位于 `app/build/outputs/apk/debug/`。设备测试包使用 `:app:assembleDebugAndroidTest` 构建，设备检查见[验证指南](../../docs/validation.md)。

## 模块职责

- `connection`：扫码与手动配对、Android Keystore 凭据存储。
- `data`：HTTP、SSE 和原生数据投影。
- `codex`：项目、会话订阅、历史分页与提交结果核对。
- `ui`：项目、聊天、审批、待办和文件交互。
- `AppState` / `App`：节点生命周期和导航。

## 会话与附件

首次发送时创建会话，草稿按节点保存。写入使用提交 ID，断线后核对原提交结果。会话权限根据节点最新状态显示，外部占用时可预览接管影响范围。

图片支持 JPEG、PNG、WebP，可裁剪和标注。支持逐张上传的 Codex 节点每轮最多 30 张，旧节点和其他未声明此能力的运行时最多 10 张。单张上限 20 MiB，手机选图合计上限 40 MiB。发送时逐张上传原图并核对 SHA-256，全部成功后提交图片路径。在同一聊天页面重试会复用已校验的图片。

支持断点续传的节点会按 512 KiB 接收分片。手机先核对节点已保存的进度，遇到网络中断、节点繁忙或回执丢失时自动退避重试，连续无进展最多重试 5 次。已完成的上传直接取回校验结果。手动重试或重新打开草稿时，原配对设备可在同一会话或新建会话的同一项目中恢复上传。节点将超过 24 小时的分片与回执在后续请求时清理。旧节点继续使用原有上传方式。自动重试仅针对可核对的图片分片请求，不重发聊天任务。

手机文件通过系统选择器上传，最多 16 个，单文件上限 1 GiB。工作区文件可直接浏览并引用。

文本预览上限 4 MiB，界面最多显示 200,000 个字符；完整文件可保存到手机。语音输入使用节点配置的 ASR。

## 输入区上下文用量

`thread/tokenUsage/updated` 更新会话的 `tokenUsage`。环形图标使用最近一次调用的 `last.totalTokens / modelContextWindow`，保留原始精度，百分比向下取整并限制在 0–100%。提示框显示原始用量与窗口容量。缺少有效数据时隐藏图标，已上报的零仍显示。压缩后用量可以下降。

统计不计未发送草稿，也不使用会话累计消耗。参考 [Codex 的用量定义](https://github.com/openai/codex/blob/e58bf8f5233b51e7cd1679d947e3028c1ed91b06/codex-rs/protocol/src/protocol.rs) 和 `ContextUsageTest`。列表、详情和断线恢复见[会话同步](../../docs/session-synchronization.md)。

## 权限与更新

新会话默认使用节点项目配置。权限菜单提供“请求审批”“自动审批”“完全访问”，所选预设作用于会话。项目自定义权限在节点 `.codex/config.toml` 中维护。

“设置 → 检查更新”使用当前配对节点的 VPS 统一更新源（仅直连配置保留旧更新源），下载后校验大小与 SHA-256，再打开系统安装界面。发布流程见[节点更新](../../docs/node-updates.md)。
