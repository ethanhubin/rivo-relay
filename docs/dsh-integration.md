# 接入已有 DeepSeek Harness 运行时

本方案让 Rivo 节点连接正在运行的 DSH Web/Desktop Host，Android 继续使用原有节点、项目、会话和审批界面。DSH 保持历史与执行权威，Rivo 负责扫码鉴权、移动显示和提交核对。一个验证节点使用独立的 Rivo workspace 与端口，避免替换现有 Codex 节点。

当前插件 `0.2.4` 适配 DeepSeek Harness `0.4.1-alpha.1`。仍在使用 DSH `0.2.3-alpha.4` 的节点请保留插件 `0.2.3`。DSH 启动时会跳过与当前版本不匹配的插件。

## 先核实并更新实际运行时

检查桌面“关于”和官方更新入口，更新实际运行的 DSH 桌面/Web 包。旧全局 CLI 或 npm 缓存版本不一定是当前 Host 的版本。升级前保留 profile 配置；有活动任务时先按 DSH 自己的流程处理，不用结束进程来强制升级。

项目提供只读检查脚本：

```sh
python3 scripts/verify-dsh.py \
  --app '/Applications/DeepSeek Harness.app' \
  --bridge-socket "$HOME/.dsh/rivo/bridge.sock" \
  --relay-url http://127.0.0.1:18785
```

它读取安装包的 `Info.plist` 和官方更新 feed，核对桥的适配版本，再查询桥状态与 Relay `/health`。JSON 中任何检查失败会返回非零退出码。首次尚未安装桥/启动 Relay 时，相应检查失败是预期结果。脚本不安装、不修改 profile、不重启服务、不生成配对码、不清除 APP 数据，也不访问聊天历史。`/health` 本身不返回后端类型，必须同时核对下方 `--runtime dsh` 启动参数。

升级后若「设置 → 会话模式」显示传统模式加载失败，先检查原生错误。若出现 `agent-preset/invalid`，且提示 `workflow-ptc` 和 `tool-workflow` 未启动，请备份当前 profile 的 `cordis.patch.yml`。DSH `0.4.1-alpha.1` 已移除这两个组件。只从受影响的预设中删除这两个插件条目及各自的子配置，保留同组的子智能体工具。待任务及审批结束后重启 DSH，再检查传统模式和 Rivo 连接。仅检查 `/health` 无法发现预设加载失败。

## 安装 Rivo Relay 插件

桥源码和 npm 包位于 [`integrations/rivo-dsh-bridge`](../integrations/rivo-dsh-bridge/DEVELOPMENT.md)。在仓库根目录打包，使用实际运行的 DSH profile 安装。桌面通常是 `desktop`，Web 通常是 `web`。

```sh
mkdir -p "$PWD/workspace/artifacts"
npm pack ./integrations/rivo-dsh-bridge --pack-destination "$PWD/workspace/artifacts"
dsh plugin --profile desktop add "$PWD/workspace/artifacts/rivo-dsh-bridge-0.2.4.tgz"
```

从旧版迁移时，先停用之前手动添加的 `index.mjs` 插件行，释放原桥 socket，再安装 bundle。确认「插件 → Rivo Relay」已启用。桥使用 DSH 当前 Host 的原生会话服务；桥接 socket 默认为 `$DSH_HOME/rivo/bridge.sock`，未设置 `DSH_HOME` 时使用 `~/.dsh/rivo/bridge.sock`。

桥接 socket 和管理 socket 都要求绝对路径，父目录归当前用户且权限为 `0700`，socket 权限为 `0600`。若有异常退出残留的 socket，先确认原进程已经停止。在待处理审批完成后更改桥配置，避免桥重载让旧审批退回 DSH 审批链。

节点更新前继续通过桥的 `updateStatus` 被动检查当前 Agent 的执行、排队输入和待回应请求。冷历史记录无需激活或迁移。无法读取状态、断连、旧代际或旧桥不支持此接口时，更新继续暂缓。

## 启动独立验证节点

先按仓库开发说明准备 Python 3.11+ 和已安装服务端依赖的 `.venv`。以下命令在仓库根目录执行，使用 Android 模拟器访问宿主机的标准地址：

```sh
scripts/run-server.sh \
  --runtime dsh \
  --dsh-bridge-socket "$HOME/.dsh/rivo/bridge.sock" \
  --workspace "$PWD/workspace/dsh-validation/relay" \
  --dsh-admin-socket "$HOME/.dsh/rivo/relay-admin.sock" \
  --host 127.0.0.1 --port 18785 \
  --url http://10.0.2.2:18785
```

此命令持续运行。`--dsh-admin-socket` 启用本机管理入口；若工作区路径较长，可将管理 socket 放到更短的同用户私有目录。DSH 节点只使用 DSH 运行时参数。

真实手机使用可达的节点地址。普通局域网远程监听应配置受信任 HTTPS，例如启动参数改为 `--host 0.0.0.0 --cert /绝对路径/cert.pem --key /绝对路径/key.pem --url https://节点域名:18785`。证书应匹配域名并受手机信任。已有 Tailscale/VPS 路径按[节点部署](node-deployment.md)和[双通道指南](vps-gateway.md)单独配置；本次 DSH 验证不自动更改公网路由或发布服务。

## 生成二维码并在 APP 配对

在「插件 → 已安装插件 → Rivo Relay」打开详情，查看直连状态和地址。插件默认发现同一 DSH 用户目录下的 `rivo/relay-admin.sock`。已有节点使用自定义 socket 时，在「高级配置」中填写相应路径。点「生成配对二维码」，在 Rivo Relay APP 的连接管理中扫码。二维码 5 分钟有效、仅能兑换一次，页面会显示兑换结果。此入口使用直连地址。

也可继续使用 `python -m rivo_relay pair` 在终端发码，`--workspace` 和 `--url` 与运行中的节点一致。二维码或配对 JSON 含短期凭据，输出应留在忽略目录中。

需要包含本次适配的 Android APK。开发构建为：

```sh
cd client/android
./gradlew :app:assembleDebug
```

在测试设备上安装对应 APK 后扫码。没有必要清除现有 APP 数据；新增 DSH 节点即可。扫码后选 DSH 已登记的工作区和会话，或在工作区内新建会话。桥的 `create` 接受工作区或目录二选一；工作区外的验证会话可能归入 DSH 的未分组区域，不能据此断言项目列表里一定可见。

## 交互与恢复语义

- 文本聊天使用同一原生聊天界面。输入被 DSH 接收后以持久 `requestId` 确认，不把“已接收”伪装成已有执行轮次。
- DSH 原生工具审批显示为通用授权卡片，只提供允许一次、拒绝和取消；权限含义由 DSH 执行。测试审批使用专用会话的 workspace-write/ask，不能改变用户已有会话或全局权限。
- Rivo 轮询存活时承接已查看/发送会话的审批；轮询停止超过 30 秒会使旧审批 key 失效，并退回 DSH 原审批链。其他会话保持原有审批路径。
- 断线重连后读取 DSH 权威快照补齐历史。事件缓冲缺口要求 reset；手机未核对的缓存不授权执行。输入结果未知时只查持久接受证据，不自动重发。
- 创建前保存原生会话 ID 与项目绑定，回执丢失后只按这两个身份核对原生创建结果；旧记录没有身份时保留未知状态。桥只将已确认的执行前拒绝标为失败，阶段不明的原生异常仍保留未知状态。
- 未承接的原生问题和已交回 DSH 的审批显示具体待处理提示，需在 DSH 客户端完成；手机单独离线不会使仍在轮询的 Relay 审批租约失效。历史失败、重试诊断和实时思考内容使用 APP 现有消息展示。
- 停止操作携带期望轮次，在 DSH 进程内核对同一轮次后同步取消，避免旧停止按钮误取消随后开始的新任务。
- 历史图片保留原生附件与 Markdown 文件引用，复用 APP 图片预览、保存和分享。媒体引用绑定会话、事件及图片位置；读取使用 DSH 自身附件服务或文件预览 provider，支持其可读的已引用工作区外文件与符号链接。不会把 `media.read` 等同于任意文件读取权限。
- 更新 Relay 和桥接插件后，历史 Markdown 链接引用的本地 MP4 可在 Android 会话中打开，单个视频上限 20 MiB。视频使用独立于图片的会话事件定位，源文件移动或删除后会在预览中显示读取错误。
- 模型和推理强度取自 DSH 原生目录及会话设置，不套用 Codex 的固定选项。DSH 的 `selectModel` 会同时保存未来会话默认模型，这是原生行为；模型变更与后续输入不是原子事务，输入失败后已选模型可能保留。Rivo 不展示 DSH 不支持的 Codex 快速模式和权限选项。
- 图片输入使用原生 image block，普通文件使用原生会话上传回执。新会话和已有会话的文件先放在 Rivo 私有暂存区，发送时绑定确切会话和提交 ID；项目附件须核对目标会话归属。未知上传结果不会自动重传，已接收输入仍按原生 requestId 核对。
- 节点通过 `capabilities.limits.maxAttachmentBytes` 声明附件上限，APP 在准备与读取文件时执行限制。历史图片定位跳过代码示例，引用式图片转换为内联展示；预览和下载独立于通用文件权限，编辑入口只对编辑器支持的格式显示。
- 本机测试包以独立包名安装并关闭正式更新；项目页和连接设置通过认证节点元信息持久化后端类型，显示 Codex 或 DeepSeek Harness 官方图标，不通过节点名称猜测后端。

### 普通与计划模式

桥检测到 DSH 原生命令服务时声明 `session.plan`。APP 发送消息时，桥先检查该 requestId 是否已经被接收，再针对目标 Agent 执行原生 `/plan` 或 `/plan off`，然后通过队列提交通常消息。重复提交跳过已应用的模式选择。会话的预设决定是否提供计划命令。

快照统一读取原生 `plan` 投影中的 active/pending 状态。桥按冷会话投影或实时读取的语义解析 pending，APP 在原生确认选择后跟随会话状态。计划完成后的 `plan-review` 在 APP 显示原生计划详情与选项，回答交回 DSH 决定是否退出计划模式。

### 原生提问与计划确认

桥承接已查看会话的 `user-questions/request`：普通单选和自由文本问题复用 APP 回答界面；带 `approval` 或 `plan-review` 意图的单个问题复用审批卡片，保留原生详情与选项。服务端校验会话、运行时代际、请求版本，再映射为原生 `{answers:[{id,selected,custom?}]}`；桥再次核对当前 key、租约、完整问题 ID 和选项。计划确认不接受自由文本代替明确选择。

带原生超时的问题通过 `userQuestions.attachWait` 持有等待声明；回答、取消、桥关闭或 Relay 轮询租约到期时释放。租约到期交回 DSH 原处理链，旧回答不能再使用。手机单独离线不等于 Relay 租约停止，恢复 APP 时仍读取同一权威待办。多选、超过支持范围及已经转为后台继续的问题仍交由 DSH 处理，不从历史重建可执行请求。

会话目录根据原生待回应事件和桥持有的请求显示待回答或待授权，无需额外打开历史。

### 原生待发队列

支持队列的桥会同步 DSH 原生待发消息。会话运行时，手机可以继续发送、查看待发消息、编辑纯文字、撤回整条消息，或将消息移到当前轮次。DSH 管理队列顺序。

## 能力与限制

桥按原生可用能力开放模型、推理强度、文件输入和历史媒体。单个上传文件及历史图片当前限制为 20 MiB，图片输入合计 40 MiB。Rivo 暂存区上限 256 MiB，24 小时未使用的内容可清理；只清理 Rivo 自有文件，不删除 DSH 原生附件。历史图片支持 PNG、JPEG、WebP、GIF、AVIF、BMP、ICO、SVG；SVG 原字节下载保留，缩略图静态渲染并禁用外部资源。原路径消失时按 DSH 当前读取结果报告错误，不猜测另一附件是其替代文件；桌面 HTTP 缓存不等同于原生文件仍可读取。

当前仍未开放目标模式、代码审查/差异、通用文件管理、历史普通文档下载、会话分叉/删除、Codex writer 接管等功能。未知非图片内容保留可见说明，不静默丢弃。较大的历史读取有界，超过适配窗口会报错，不静默返回不完整历史。

后端没有复制一份已完成聊天数据库；显示缓存与提交去重记录仍归 Rivo。上游接口迭代很快，每次 DSH 升级后应重新运行版本/连接检查及受影响的真实闭环验证。
