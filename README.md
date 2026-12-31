# Companion Bot

![Python](https://img.shields.io/badge/Python-3.12+-5B7C99?style=flat)
![Memory](https://img.shields.io/badge/Memory-SQLite%20%2B%20Markdown-6B8E78?style=flat)
![Channels](https://img.shields.io/badge/Channels-QQ%20%7C%20Feishu%20%7C%20Console-8C7A6B?style=flat)
![License](https://img.shields.io/badge/License-MIT-7A7A7A?style=flat)

一个能在 QQ、飞书和本地终端里继续昨天那段对话的私人 AI 伙伴。人格、原话和笔记保存在自己的运行目录里。换模型时可以沿用这些资料，具体的语气和理解能力仍取决于模型。

> **用得越久，我还愿意继续和它聊下去吗？**

## 第一次在终端聊天

在仓库根目录使用 Python 3.12 或更高版本。建议用独立虚拟环境。只用文字聊天时无需安装 QQ 或飞书。

```sh
python -m pip install -e .
python nonebot/adapters/console.py --init
```

初始化只创建缺少的文件。默认写入本仓库下的 `nonebot/config.yaml`、`nonebot/data/persona.json` 和 `nonebot/data/persona-stranger.json`。如果设置了 `QQBOT_ROOT`，先确认它指向你想使用的环境。

打开 `nonebot/config.yaml`，把本地终端的 `admin.user_id` 改为 `"local"`。若用 OpenAI 兼容接口，修改已有的 `llm` 段，例如下面这样。把示意地址和模型名换成服务商为你的账户提供的值。

```yaml
admin:
  user_id: "local"
llm:
  protocol: openai_compatible
  api: "https://provider.example/v1/chat/completions"
  key_ref: "env:COMPANION_CHAT_KEY"
  model: "your-model"
  thinking: false
extensions:
  enabled: []
```

让启动进程能读取环境变量 `COMPANION_CHAT_KEY`。也可以用 `key_ref: chat_main`，对应运行根下的 `qqbot-data/keys.json` 里的 `chat_main` 字符串。终端不会自动读取 NoneBot 的 `.env` 文件。不要把密钥写进配置示例、Git 或聊天记录。

```sh
python ops/check-runtime.py
python nonebot/adapters/console.py
```

- 先发 `/ping` 和 `/help`。这两条命令不请求模型。缺凭证时仍能检查本地配置。显示访客模式时请检查主人身份。
- 试着聊两句，用 `/quit` 退出，重新运行最后一条命令。沿用相同的运行根和主人身份就能读取原来的上下文。
- 想自己决定记住哪些事，可以启用 `md_memory`，用 `/digest 7` 看候选，再用 `/digest keep 1` 确认。总结模型需单独核对，详见[部署与运维](docs/02-部署与运维.md)。
- 要删自己的某条原话，先用 `/forget find:关键词` 对照编号，再用 `/forget raw:编号`。只想以后少提这个话题，用 `/forget mute:关键词`。历史备份和已发出的消息有各自的保留范围，见[隐私说明](SECURITY.md)。

## 日常维护

| 想做的事 | 去哪里看 |
| --- | --- |
| 了解人格、会话、记忆和扩展 | [架构与扩展](docs/01-架构与扩展.md) |
| 接 QQ 或飞书、检查模型路由、备份和回滚 | [部署与运维](docs/02-部署与运维.md) |
| 对照默认值 | [配置示例](nonebot/config.example.yaml) |
| 跑完整离线验证 | 安装 `nonebot/requirements.txt` 后分别运行 `python ops/verify.py --profile static`、`--profile ci` 和 `--profile all` |
| 理解取舍 | [项目理念与底线](AGENTS.md) · [MIT 许可](LICENSE) |

核心代码在 `nonebot/app_core/`，扩展在 `nonebot/extensions/`，平台接入在 `nonebot/adapters/` 和 `nonebot/plugins/`。运行数据、人格和备份留在自己的环境里。
