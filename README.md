# antigravity-feishu-notifier

本插件监控本机 Google Antigravity App 的任务状态，通过飞书官方 OpenAPI 与长连接向个人飞书单聊发送通知卡片，并支持引用卡片远程续聊。

---

## 1. 快速安装

安装分为两部分：
- **Agent 自动完成**：克隆仓库、创建虚拟环境、安装 `lark-oapi` 依赖、运行健康检查与单元测试。
- **人工手动完成**：在飞书开放平台创建自建应用、在 Antigravity 填入凭证、通过绑定码完成单聊绑定。

### 1.1 让 Agent 自动安装的 Prompt

复制下方 Prompt 发送给本机 Antigravity：

```text
请安装插件 antigravity-feishu-notifier，按以下步骤执行：
1. 将 https://github.com/hzxwonder/antigravity-feishu-notifier.git 克隆到 ~/.gemini/config/plugins/feishu-notifier（目录已存在则拉取最新代码）。
2. 在插件目录运行 bash install.sh，创建虚拟环境、安装依赖并运行 ctl.py doctor 与单元测试。
3. 不要修改 ~/.gemini/config/config.json。
4. 完成后汇报检查结果，并给出插件页链接 customization://feishu-notifier。
```

### 1.2 需要人工处理的事项

Agent 完成代码安装后，人工执行以下操作。

> **警告：** 请勿将真实的 `App ID` 或 `App Secret` 提交到公开仓库。

#### 步骤 A：在飞书开放平台配置自建应用

1. 打开 [飞书开放平台](https://open.feishu.cn/app) 并登录账号。
2. 点击「创建企业自建应用」，填写应用名称后确认创建。
3. 打开左侧「凭证与基础信息」，复制 `App ID` 与 `App Secret`。

![飞书开放平台：凭证与基础信息](docs/images/feishu-01-credentials.png)

4. 打开左侧「添加应用能力」，添加「机器人」。

![飞书开放平台：添加机器人能力](docs/images/feishu-02-bot.png)

5. 打开左侧「权限管理」，搜索并开通以下 3 项权限：
   - `im:message`
   - `im:message:send_as_bot`
   - `im:message.p2p_msg:readonly`

![飞书开放平台：开通最小消息权限](docs/images/feishu-03-permissions.png)

> **注意：** 保存「使用长连接接收事件」前，本机守护进程必须先在线连接一次。请先执行下方「步骤 B」的第 1~3 步，再回到飞书后台完成第 6~8 步。

6. 打开左侧「事件与回调」，将订阅方式设为「使用长连接接收事件」，点击「保存」。
7. 点击「添加事件」，勾选「接收消息」（`im.message.receive_v1`）。

![飞书开放平台：配置长连接与接收消息事件](docs/images/feishu-04-events.png)

8. 打开左侧「版本管理与发布」，创建版本（如 `1.0.0`）并发布。

![飞书开放平台：创建版本并发布](docs/images/feishu-05-release.png)

#### 步骤 B：在 Antigravity 启用插件并绑定飞书单聊

1. 在 Antigravity 打开插件页 `customization://feishu-notifier`。
   - 若提示未找到插件，重启一次 Antigravity App。
2. 在参数框中填入 `FEISHU_APP_ID` 与 `FEISHU_APP_SECRET`。
3. 点击启用插件，启动守护进程并建立长连接。
4. 回到「步骤 A」完成第 6~8 步（保存长连接、添加事件、发布版本）。
5. 在 Antigravity 发送「查看飞书通知绑定码」，获取 6 位绑定码。
6. 打开飞书，搜索该机器人名称，私聊发送 `/bind 6位绑定码`（如 `/bind 123456`）。
7. 收到绿色「绑定成功」卡片即完成绑定。

#### 步骤 C：手机端弹窗设置（可选）

若手机飞书只显示红点、顶部不弹横幅，检查以下 3 处：
- 手机飞书「设置 → 通知」：关闭「桌面端在线时静音移动端」，或退出电脑端飞书。
- 手机系统「设置 → 通知管理 → 飞书」：进入「新消息通知 / 聊天消息」子类别，开启「横幅」「锁屏通知」与「铃声或震动」。
- Android / ColorOS「应用管理 → 飞书 → 耗电管理」：开启「允许完全后台行为」与「允许自启动」。

> **提示：** 绑定完成后，电脑端飞书客户端可退出。本机 Antigravity App 运行且联网时，手机飞书即可接收推送。

---

## 2. 适用条件与使用限制

### 2.1 适用条件

| 项目 | 要求 |
| :--- | :--- |
| **Antigravity 客户端** | Google Antigravity App 桌面端（支持 `hooks.json`、全局插件 Sidecar 与 `agentapi`） |
| **操作系统** | macOS（已验证）；Linux（脚本兼容，未实测）；Windows（暂不支持） |
| **Python 版本** | Python 3.11 及以上（推荐配合 `uv`，`install.sh` 自动创建隔离 `.venv`） |
| **飞书账号** | 个人免费团队或企业飞书账号，支持创建自建应用 |
| **飞书客户端** | 飞书 ≥ 7.20（支持 Card JSON 2.0 折叠面板；旧版自动回退为纯文本卡片） |
| **网络要求** | 本机可访问 `open.feishu.cn`（无需公网 IP、域名或内网穿透） |

### 2.2 使用限制

- 权限审批弹窗与交互式提问弹窗需在电脑端 Antigravity 点选，飞书仅推送提醒。
- 仅响应已绑定的单个飞书账号私聊（`p2p`），忽略群聊与其他账号消息。
- 仅在 macOS 完成完整端到端验证。
- 插件独立读写 `~/.gemini/antigravity/feishu-notifier/` 目录，不修改 Antigravity 全局配置。

---

## 3. 使用效果与核心能力

### 3.1 通知卡片与触发规则

![通知卡片效果](docs/images/usage-cards-overview.png)

- **标题显示会话名称**：守护进程调用本地 `ConversationService/GetConversation` 获取左侧栏会话名称，手机横幅直接显示对应会话。
- **长回复可点击展开**：回复 ≤ 260 字直接完整显示；超过 260 字显示 220 字预览，下方提供原生 `collapsible_panel` 折叠面板（最高保留 5,500 字 Markdown）。
- **仅自动化任务推送开始**：手动发送的消息不推送「开始」卡片；仅 `schedule` 定时唤醒与 `sidecar.json` 定时自动化任务启动时推送。
- **跳过子代理与未完结中间态**：默认忽略内部 Subagent 事件；主会话处于 `fullyIdle=false`（子代理或后台任务仍在运行）时不推送完成通知。
- **10 秒命令执行检测**：对 `run_command` 检查 Antigravity `language_server` 子进程树。命令在 10 秒内实际启动即清除等待标记；10 秒后仍未启动且会话未推进时，推送权限审批提醒。

### 3.2 多会话远程续聊

![多会话远程续聊与架构](docs/images/usage-remote-reply.png)

- **引用回复卡片**：长按任意历史通知卡片点「回复」并发送文本，守护进程通过 `agentapi send-message --as-user` 转发给该卡片对应的原会话。
- **指定会话续聊**：发送 `/status` 查看最近 5 个活跃会话名称与序号，发送 `/r 1 你的内容` 向第 1 个会话发消息。
- **Turbo 项目/会话免审查**：引用卡片回复 `/turbo`，或发送 `/turbo project <项目名>`，跳过该会话或项目的权限等待与待审方案提醒。

---

## 4. 飞书单聊指令

| 指令 | 说明 |
| :--- | :--- |
| `/bind <6位绑定码>` | 绑定本人飞书账号（成功后验证码自动轮换） |
| `/status` | 查看守护进程设置与最近 5 个活跃会话 |
| `/r <序号或短ID> <内容>` | 向指定会话发送续聊消息 |
| **直接引用回复卡片** | 向该卡片对应的原会话发送续聊消息 |
| `/turbo` | 将最近会话（或所引用卡片会话）加入 Turbo 免审查列表 |
| `/turbo project <项目名>` | 将指定项目加入 Turbo 免审查列表 |
| `/turbo list` | 查看当前 Turbo 列表 |
| `/turbo remove <名称或短ID>` | 从 Turbo 列表中移除指定项 |
| `/perm on` / `/perm off` | 开启或关闭「可能等待权限审批」提醒 |
| `/start auto` / `all` / `off` | 切换开始提醒范围（默认 `auto` 仅自动化任务） |
| `/privacy summary` / `minimal` | 切换脱敏摘要模式或极简模式（`minimal` 不发正文） |
| `/reply on` / `/reply off` | 开启或关闭飞书远程续聊 |
| `/mute [分钟]` / `/unmute` | 静音指定时长（默认 30 分钟）或取消静音 |
| `/help` | 显示可用指令列表 |

---

## 5. 本地 CLI 诊断与排错

```bash
# 1. 检查插件配置、虚拟环境、lark-oapi 与 agentapi
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py doctor

# 2. 查看守护进程状态、长连接状态与 6 位绑定码
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py status --show-bind-code

# 3. 发送测试卡片到飞书
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py test-notify

# 4. 解绑当前账号并生成新的 6 位绑定码
python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py reset-bind
```

| 现象 | 处理步骤 |
| :--- | :--- |
| 打开 `customization://feishu-notifier` 提示未找到 | 重启一次 Antigravity App |
| 飞书后台保存「长连接」失败 | 确认插件已启用，并检查 `ctl.py status` 中 `ws_connected` 为 `true` |
| 更新代码后卡片样式未变 | 在插件页关闭再开启 `feishu-notifier`（无需重绑） |
| 查看运行日志 | 读取 `~/.gemini/antigravity/feishu-notifier/daemon.log` |

---

## 6. 工作机制与运行参数

- **钩子脚本**：`scripts/hook_dispatch.py` 仅依赖 Python 标准库，单次运行耗时 < 30 ms，不发起外部网络请求。
- **本地队列**：事件与状态存放在 `~/.gemini/antigravity/feishu-notifier/`（目录权限 `0700`，文件权限 `0600`），不监听本地端口。
- **流量控制**：发送端令牌桶限流（约 1 条 / 1.5 秒，突发 3 条）、事件去重、5 分钟过期丢弃、入站续聊上限 10 条 / 分钟、断连指数退避（15 秒至 300 秒）。
- **内容脱敏**：外发前自动替换常见 API Key、Token、密码与私钥片段；卡片渲染失败时自动回退为纯文本 Card 2.0 卡片。

---

## 7. 开源协议

本项目采用 [MIT License](LICENSE)。
