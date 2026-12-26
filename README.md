# Companion Bot

![Python](https://img.shields.io/badge/Python-3.12+-5B7C99?style=flat)
![Memory](https://img.shields.io/badge/Memory-SQLite%20%2B%20Markdown-6B8E78?style=flat)
![Channels](https://img.shields.io/badge/Channels-QQ%20%7C%20Feishu%20%7C%20MCP-8C7A6B?style=flat)
![License](https://img.shields.io/badge/License-MIT-7A7A7A?style=flat)

一个给日常留一点温度的私人 AI 陪伴底座。

我并不想造什么无所不能的“超级助手”，只是希望在每天都会打开的 QQ 和飞书里，有一个熟悉、坦诚、能记住生活细碎片段的伙伴——想聊时接得住话，不想聊时安静待着；哪怕以后模型一代代更迭，留下的记忆与相处感依然还在。

> 删删改改这么久，最后留给它的标准其实很简单：  
> **用得越久，我还愿意继续和它聊下去吗？**

## 一点不算宏大、但认真的坚持

- **把主动权还给“人”，而不是功能清单**  
  能做的事可以很多，但不需要每一轮都急着刷存在感。记忆平时安静躺着，用到时再翻；后台的主动心跳帮你留意邮件、GitHub 和刚冒头的 AI 圈动态，绝大多数时候保持沉默（`SILENT`），只在真的值得提一嘴时，像朋友顺手发来一句消息。
- **工程守住边界，语气留给当下**  
  以前也试过写很多条条框框去规范 AI 怎么说话，后来发现越管越像客服。现在把分工想明白了：代码只负责把底子打稳（不断流、不丢话、保护隐私、半夜不打扰），至于怎么接话、认真还是打趣，交给模型和当下的语境。换模型像换电池，记忆与关系原封不动。
- **所有记忆，都该是人打开就能读懂的文字**  
  放弃了黑盒向量库。聊过的原话留在 SQLite，沉淀下来的记忆和笔记都是纯本地 Markdown（配上随时可重建的 FTS5 索引）。就算哪天不再运行这套程序，它们依然是干干净净、属于你自己的记录。

## 房间布局

- `nonebot/app_core/` — 极简微内核（根部只留 `runtime.py`、`engine.py`、`config.py`、`paths.py`；按职责拆为 `kernel/`、`infra/`、`storage/`、`channel/`、`host/` 五个子包）
- `nonebot/extensions/` — 9 个现役按需扩展：`core_memory` · `md_memory` · `recall_ext` · `web_ext` · `draw_ext` · `heartbeat_ext` · `inbox_ext` · `media` · `ops_cmd`
- `nonebot/adapters/` & `plugins/` — QQ / 飞书 / 终端通道适配
- `ops/` — 原子发布、备份恢复演练与 25 项离线验证（测试集中于 `ops/tests/`，入口 `python ops/verify.py --profile all`）

[架构与扩展](docs/01-架构与扩展.md) · [部署与运维](docs/02-部署与运维.md) · [配置示例](nonebot/config.example.yaml) · [安全说明](SECURITY.md) · [MIT](LICENSE)

---

这不是一个追求大而全或一键开箱的商业框架，只是一块我打算长期打理的自留地。如果你恰好路过，在这里看到了某一点有共鸣的思路，那把它敞开门放在这里，就已经很值得了。
