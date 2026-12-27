---
name: feishu-notifier
description: >-
  Manage and troubleshoot the local Antigravity Feishu Notifier plugin: check
  daemon and WebSocket long-connection status, view the 6-digit binding code,
  send test notification cards, toggle start/stop/input notifications, switch
  privacy mode, mute alerts, or enable/disable remote chat continuation.
---

# 飞书任务通知插件管理（Feishu Notifier）

使用本插件自带的 CLI 脚本进行查询与配置（绝不手改 `~/.gemini/config/config.json`）：

```bash
CTL="python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py"
```

## 常用操作

1. **查看运行状态、绑定码与最近会话**：
   ```bash
   python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py status
   ```
   如需在已绑定后重新查看绑定码，追加 `--show-bind-code`。

2. **健康检查（校验配置、Python 3.11 `.venv`、`lark-oapi` 与 `agentapi`）**：
   ```bash
   python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py doctor
   ```

3. **发送一条实机测试卡片到飞书**：
   ```bash
   python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py test-notify
   ```

4. **调整推送开关 / 隐私模式 / 静音**：
   - 切换隐私极简模式（不向飞书发指令与回复正文）：
     ```bash
     python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py config --privacy-mode minimal
     ```
   - 开启或关闭飞书远程续聊：
     ```bash
     python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py config --remote-reply-enabled true
     ```
   - 静音 60 分钟（`0` 表示解除静音）：
     ```bash
     python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py config --mute-minutes 60
     ```
   - 单独开关「开始通知模式 / 结束 / 待输入 / 疑似权限等待 / Subagent」提醒：
     ```bash
     python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py config --start-notify-mode automation_only --notify-on-stop true --notify-on-input true --notify-on-permission-wait true --notify-subagents false
     ```

5. **解绑并轮换新的 6 位绑定验证码**：
   ```bash
   python3 -B ~/.gemini/config/plugins/feishu-notifier/scripts/ctl.py reset-bind
   ```

## 管理插件启停与填写飞书 App ID / App Secret

引导用户在 Antigravity 插件管理页 [feishu-notifier](customization://feishu-notifier) 填写 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` 并启用插件；如新安装后点击链接提示未找到，刷新界面或重启 Antigravity App 即可识别。
