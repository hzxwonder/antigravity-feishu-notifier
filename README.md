# antigravity-feishu-notifier

本插件监控本机 Google Antigravity App 的任务状态，并通过飞书官方 OpenAPI 与长连接向个人飞书单聊推送通知卡片。

> 本文档遵循 **ASD-STE100**（简化技术规范）中文本土化原则编写：术语统一、短句表达、一句一事、步骤以动词开头。

---

## 1. 快速开始：Agent 自动安装与人工配置

本插件的安装分为两部分：
- **Agent 自动完成**：克隆仓库、创建虚拟环境、安装飞书官方 SDK、运行健康检查与单元测试。
- **人工手动完成**：在飞书开放平台创建自建应用、在 Antigravity 填入凭证、通过绑定码完成单聊绑定。

### 1.1 让 Agent 自动安装的 Prompt

> **注意：** 不要把真实的 `App ID` 或 `App Secret` 直接发在公开仓库或聊天截图中。

复制下方 Prompt 发送给本机 Antigravity：

```text
请帮我安装开源插件 antigravity-feishu-notifier，严格按以下步骤执行：
1. 将仓库 https://github.com/hzxwonder/antigravity-feishu-notifier.git 克隆到 ~/.gemini/config/plugins/feishu-notifier（若目录已存在则拉取最新代码）。
2. 在插件目录运行 bash install.sh，创建插件专属虚拟环境、安装飞书官方 lark-oapi 依赖，并执行 ctl.py doctor 与全部单元测试。
3. 严禁手动读写 ~/.gemini/config/config.json。
4. 安装并测试通过后，向我汇报检查结果，并给出插件管理页链接 customization://feishu-notifier，等待我手动填入飞书凭证并启用插件。
```

### 1.2 需要人工处理的事项

Agent 完成代码安装后，请人工完成以下 3 项操作。

> **警告：** 飞书凭证包含敏感密钥。请仅在 Antigravity 插件设置弹窗中填写，切勿写入代码仓库或公开日志。

#### 事项 A：在飞书开放平台创建自建应用（约 5 分钟）

![飞书开放平台 5 步配置指南](docs/images/setup-feishu-console.png)

1. 打开 [飞书开放平台](https://open.feishu.cn/) 并登录个人团队或企业团队账号。
2. 进入「开发者后台」，点击「创建企业自建应用」。
3. 打开左侧「凭证与基础信息」，复制 `App ID` 与 `App Secret`。
4. 打开左侧「添加应用能力」，添加「机器人」。
5. 打开左侧「权限管理」，开通以下 3 项最小权限：
   - `im:message`
   - `im:message:send_as_bot`
   - `im:message.p2p_msg:readonly`

> **注意：** 第 6 步「保存长连接」要求本机守护进程先在线连接一次。请先完成「事项 B」的第 1~3 步，再回到飞书后台保存长连接并发布版本。

6. 打开左侧「事件与回调」，将订阅方式设为「使用长连接接收事件」并点击「保存」。
7. 点击「添加事件」，勾选「接收消息」（`im.message.receive_v1`）。
8. 打开左侧「版本管理与发布」，创建版本（如 `1.0.0`）并提交发布。

#### 事项 B：在 Antigravity 启用插件并绑定单聊（约 2 分钟）

![Antigravity 启用插件与飞书绑定指南](docs/images/setup-antigravity-bind.png)

1. 在 Antigravity 中点击插件页链接 `customization://feishu-notifier`。
   - 注意：若页面提示未找到新插件，请重启一次 Antigravity App。
2. 在插件配置框中填入 `FEISHU_APP_ID` 与 `FEISHU_APP_SECRET`。
3. 点击启用插件，启动本机守护进程并建立飞书长连接。
4. 回到「事项 A」完成第 6~8 步（保存长连接、添加接收消息事件、发布版本）。
5. 在 Antigravity 中发送「查看飞书通知绑定码」，获取 6 位绑定码。
6. 打开飞书，搜索你的机器人名称，私聊发送 `/bind 6位绑定码`（例如 `/bind 123456`）。
7. 收到绿色「绑定成功」卡片后，配置全部完成。

#### 事项 C：检查手机端横幅弹窗设置（防只收红点不弹窗）

若手机飞书收到消息但顶部不弹横幅，请人工检查以下 3 处：
- 打开手机飞书「设置 → 通知」，关闭「桌面端在线时静音移动端」（或退出电脑端飞书）。
- 打开手机系统「设置 → 通知管理 → 飞书」，点进「新消息通知 / 聊天消息」子类别，开启「横幅」「锁屏通知」与「铃声或震动」。
- 在 Android / ColorOS 手机的「应用管理 → 飞书 → 耗电管理」中，开启「允许完全后台行为」与「允许自启动」。

> **提示：** 绑定完成后，电脑端飞书客户端可随时退出。只要本机 Antigravity App 运行且电脑联网，手机飞书即可正常收到通知。

---

## 2. 适用条件与功能边界

### 2.1 适用条件

| 检查项 | 要求说明 |
| :--- | :--- |
| **Antigravity 客户端** | Google Antigravity App 桌面端（需支持 `hooks.json`、全局插件 Sidecar 与 `agentapi`） |
| **操作系统** | macOS（已完整实测）；Linux 兼容（未完整实测）；Windows 暂不支持 |
| **Python 环境** | Python 3.11 及以上（推荐同时安装 `uv`，`install.sh` 会自动创建独立 `.venv`） |
| **飞书账号** | 个人免费团队或企业飞书账号，具备创建自建应用权限 |
| **飞书客户端版本** | 飞书 ≥ 7.20（支持 Card JSON 2.0 折叠面板；旧版本自动降级为纯文本卡片） |
| **网络条件** | 本机可访问 `open.feishu.cn`（无需公网 IP、无需域名、无需内网穿透） |

### 2.2 不适用场景与安全边界

本插件严格遵循 Antigravity 与飞书开放平台规范，不提供以下高风险能力：
- **不自动放行权限审批**：所有命令授权、沙箱外执行与交互式提问弹窗，均需人工在电脑端 Antigravity 亲自点选。
- **不读写 `config.json`**：绝不读取或修改 `~/.gemini/config/config.json`，也不调用受限内部 RPC。
- **不响应群聊与陌生人**：仅响应已绑定本人的飞书单聊（`p2p`），自动忽略一切群聊与未授权账号消息。
- **不向外部泄露密钥**：消息外发前自动脱敏常见 API Key、Token、密码与私钥片段。

---

## 3. 使用效果与核心能力

### 3.1 飞书 Card JSON 2.0 通知卡片与展开效果

![飞书 Card JSON 2.0 通知卡片与横幅总览](docs/images/usage-cards-overview.png)

- **标题直出会话名称**：守护进程调用官方 `ConversationService/GetConversation` 获取左侧栏会话名称，手机横幅一眼识别对应会话。
- **长文本可点击展开**：回复 ≤ 260 字时直接完整展示；超过 260 字时展示 220 字分段预览，并在下方收纳为飞书原生 `collapsible_panel` 折叠面板（最高保留 5,500 字 Markdown）。
- **默认仅自动化任务推开始**：手动发送的消息不推「开始」卡片；仅 `schedule` 定时唤醒与 `sidecar.json` 定时自动化任务启动时推送。
- **过滤子代理与未完结中间态**：默认跳过内部 Subagent 全部事件；主会话处于 `fullyIdle=false`（仍有后台任务或子代理运行）的中间暂停不推送完成通知。
- **10 秒命令执行检测**：对 `run_command` 实时检查 Antigravity `language_server` 子进程树。只要命令在 10 秒内实际启动执行，立即清除等待标记；仅 10 秒后仍未执行且会话未推进时，推送权限审批提醒。

### 3.2 多会话远程续聊与运行架构

![多会话远程续聊与合规架构](docs/images/usage-remote-reply.png)

- **引用回复精准定位会话**：长按任意历史通知卡片点「回复」并发送文本，守护进程通过官方 `agentapi send-message --as-user` 将消息发往对应会话。
- **编号或短 ID 指定续聊**：发送 `/status` 查看最近 5 个活跃会话名称与序号，发送 `/r 1 你的指令` 即可向第 1 个会话续聊。
- **按项目或会话设置 Turbo 免审查**：引用卡片回复 `/turbo` 或发送 `/turbo project <项目名>`，永久跳过该会话或项目的权限等待与待审方案提醒。

---

## 4. 飞书单聊指令表

仅已绑定的本人单聊可使用以下指令：

| 指令 | 作用 |
| :--- | :--- |
| `/bind <6位绑定码>` | 首次绑定本人飞书账号（绑定成功后验证码立即轮换失效） |
| `/status` | 查看守护进程设置与最近 5 个活跃会话名称 |
| `/r <序号或短ID> <内容>` | 向指定会话发送续聊文本 |
| **直接引用回复卡片** | 向该卡片对应的原会话发送续聊文本 |
| `/turbo` | 将最近会话（或所引用卡片对应会话）加入 Turbo 免审查列表 |
| `/turbo project <项目名>` | 将整个项目加入 Turbo 免审查列表 |
| `/turbo list` | 查看当前 Turbo 项目与会话列表 |
| `/turbo remove <名称或短ID>` | 从 Turbo 列表中移除指定项目或会话 |
| `/perm on` / `/perm off` | 全局开启或关闭「疑似权限审批等待」提醒 |
| `/start auto` / `all` / `off` | 切换开始提醒范围（默认 `auto` 仅自动化任务） |
| `/privacy summary` / `minimal` | 切换脱敏摘要模式或极简模式（`minimal` 不发正文内容） |
| `/reply on` / `/reply off` | 开启或关闭飞书远程续聊功能 |
| `/mute [分钟]` / `/unmute` | 临时静音（默认 30 分钟）或立即恢复推送 |
| `/help` | 查看全部可用指令 |

---

## 5. 本地 CLI 管理与排查

在终端或通过本插件自带 Skill 可运行以下诊断命令：

```bash
# 1. 校验插件配置、虚拟环境、lark-oapi 与 agentapi
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py doctor

# 2. 查看守护进程状态、长连接状态与 6 位绑定码
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py status --show-bind-code

# 3. 发送一条实机测试卡片到飞书
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py test-notify

# 4. 解绑当前账号并生成新的 6 位绑定码
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py reset-bind
```

### 常见排查项

| 现象 | 排查动作 |
| :--- | :--- |
| 点击 `customization://feishu-notifier` 提示未找到 | 重启一次 Antigravity App，刷新桌面端插件缓存 |
| 飞书后台保存「长连接」失败 | 确认 Antigravity 已填入凭证并启用插件，再检查 `ctl.py status` 中 `ws_connected` 为 `true` |
| 升级代码后卡片样式未变 | 在 Antigravity 插件页关闭再重新开启 `feishu-notifier`（无需重绑） |
| 守护进程日志排查路径 | 查看 `~/.gemini/antigravity/feishu-notifier/daemon.log` |

---

## 6. 安全与合规设计

- **钩子极速非阻塞**：`scripts/hook_dispatch.py` 仅使用 Python 标准库，平均耗时 < 30 ms，不发起外部网络请求。
- **本地私有队列隔离**：事件队列与状态文件存放在 `~/.gemini/antigravity/feishu-notifier/`（目录权限 `0700`，文件权限 `0600`），不监听任何本地端口。
- **防刷屏与防风控**：内置令牌桶限流（约 1 条 / 1.5 秒，突发上限 3 条）、事件去重、5 分钟过期丢弃、入站续聊频控（≤ 10 条 / 分钟）以及断连指数退避（15s → 300s）。
- **容错降级**：若复杂 Markdown 卡片触发飞书校验失败，守护进程自动降级重发纯文本 Card 2.0 卡片。

---

## 7. 开源协议

本项目基于 [MIT License](LICENSE) 开源。
