# Companion Bot

![Python](https://img.shields.io/badge/Python-3.12+-5B7C99?style=flat)
![Memory](https://img.shields.io/badge/Memory-SQLite%20%2B%20Markdown-6B8E78?style=flat)
![Channels](https://img.shields.io/badge/Channels-QQ%20%7C%20Feishu%20%7C%20Console-8C7A6B?style=flat)
![License](https://img.shields.io/badge/License-MIT-7A7A7A?style=flat)

一个给日常留一点温度的私人 AI 陪伴底座。

我并不想造什么无所不能的“超级助手”，只是希望在每天都会打开的 QQ、飞书或本地终端里，有一个熟悉、坦诚、能记住生活细碎片段的伙伴——想聊时接得住话，不想聊时安静待着；哪怕以后模型一代代更迭，留下的记忆与相处感依然还在。

> 删删改改这么久，最后留给它的唯一标准其实很简单：  
> **用得越久，我还愿意继续和它聊下去吗？**

## 从零到一本地体验

不需要 QQ、飞书或云端服务器，3 分钟就能在终端里跟它聊起来：

```sh
pip install -e .
cp nonebot/config.example.yaml nonebot/config.yaml
cp nonebot/personas/persona.example.json nonebot/data/persona.json
```

编辑 `nonebot/config.yaml`，填好 `admin.user_id`（例如 `"local"`）与任意 OpenAI 兼容模型的 `llm.api`、`llm.key_ref`（支持 `env:变量名`）、`llm.model`，然后启动终端对话：

```sh
python nonebot/adapters/console.py
```

输入 `/ping` 可立即检查配置、主人身份、人格文件与扩展状态；输入 `/help` 查看可用命令。想先体验极简底座，保持 `extensions.enabled: []` 即可；想体验完整记忆、检索、网页阅读与主动心跳，按 [部署与运维](docs/02-部署与运维.md) 启用对应扩展。

## 一点认真的坚持

- **把主动权还给“人”，而不是功能清单**：记忆平时安静躺着，聊到旧事再按需翻；主动心跳绝大多数时候保持静默（`SILENT`），只在真的值得提一嘴时，像朋友顺手发来一句短话。
- **工程守住边界，语气留给当下**：代码只负责把底子打稳（不断流、不丢话、保护隐私、报错不说吓人的堆栈、半夜不打扰），至于怎么接话，交给模型与当下的语境。换模型像换电池，记忆与关系原封不动。
- **所有记忆，都该是人打开就能读懂的文字**：放弃黑盒向量库。聊过的原话留在 SQLite，沉淀下来的记忆与笔记都是纯本地 Markdown（配随时可重建的 FTS5 索引）。就算哪天不再运行这套程序，它们依然是干干净净属于你的记录。

## 房间布局

- `nonebot/app_core/` — 极简微内核（根部留 `runtime.py`、`engine.py`、`config.py`、`paths.py`；按职责拆为 `kernel/`、`infra/`、`storage/`、`channel/`、`host/`）
- `nonebot/extensions/` — 9 个现役按需扩展：`core_memory` · `md_memory` · `recall_ext` · `web_ext` · `draw_ext` · `heartbeat_ext` · `inbox_ext` · `media` · `ops_cmd`
- `nonebot/adapters/` & `plugins/` — 终端 / QQ / 飞书通道适配（含 `personas/persona.example.json` 与 `personas/stranger.json` 样例）
- `ops/` — 原子发布、备份恢复演练与 25 项离线验证（测试集中于 `ops/tests/`，入口 `python ops/verify.py --profile all`）

[项目理念与底线](AGENTS.md) · [架构与扩展](docs/01-架构与扩展.md) · [部署与运维](docs/02-部署与运维.md) · [配置示例](nonebot/config.example.yaml) · [安全说明](SECURITY.md) · [MIT](LICENSE)

---

这不是一个追求大而全或一键开箱的商业框架，只是一块打算长期打理的自留地。如果它里面有一点能让你想继续聊下去的设计，把门敞开放在这里就已经很值得了。
