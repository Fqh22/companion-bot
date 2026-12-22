# Companion Bot

极简微内核个人陪伴机器人。面向单主人私聊（QQ / 飞书，可扩展多平台适配器），支持任意 OpenAI 兼容模型热切换。

[文档索引](docs/README.md) · [配置示例](nonebot/config.example.yaml) · [安全说明](SECURITY.md) · [MIT](LICENSE)

## 设计原则

- **内核极简**：只负责对话编排、原始历史、身份隔离与投递，不夹带业务逻辑。
- **能力外置**：记忆、语音、表情包、笔记、联网与 MCP 均为可拔插扩展，关闭后仍可正常对话。
- **数据归自己**：原话在 SQLite，记忆与笔记是纯本地 Markdown + 可重建 FTS5，无向量库锁定。
- **模型可换**：通过 `openai_compatible` 或 `deepseek` 协议配置路由，切模型不丢记忆与关系。

## 目录结构

| 路径 | 职责 |
|---|---|
| `nonebot/app_core/` | 微内核与基础设施（`runtime` / `history` / `llm` / `extensions` / `delivery`） |
| `nonebot/extensions/` | 独立可扩展能力模块（通过 `setup(ctx)` 注册工具、钩子与命令） |
| `nonebot/adapters/` | 平台消息适配（QQ、飞书及可选 `nanobot` 桥接） |
| `nonebot/plugins/` | NoneBot 通道入口（`chat` / `feishu`） |
| `ops/` | 部署、原子切换、备份恢复、健康检查与离线校验脚本 |

## 内置推荐扩展

| 扩展 | 能力 |
|---|---|
| `core_memory` | 稳定前缀 3 块（`user` / `focus` / `style`），支持自动捕捉长期纠正 |
| `md_memory` | Markdown 双时态记忆 + FTS5（默认 `auto_recall: false`，按需检索） |
| `history_search` | 只读检索 `chat.db` L0 历史原话（FTS5） |
| `media` | 语音收发与主动 `voice_send` 工具 |
| `meme_ext` | 表情包工具 `meme_send` 与媒体压缩 |
| `draw_ext` | 按需生图工具 `draw_image`（复用百炼 `qwen-image-3.0-pro` 等多模态生图端点） |
| `heartbeat_ext` | 可插拔主动心跳（默认 `dry_run: true`，`email` / `github` / `ai_radar` 实时源 + 国内精搜，`/heartbeat` 控制） |
| `kb_ext` | 本地 Markdown 笔记读写与 FTS5 检索 |
| `web_ext` | 联网搜索、网页抓取与天气感知 |
| `ops_cmd` | `/ping` `/usage` `/inspect` `/reload_persona` `/help` |
| `mcp_connector` | 外接标准 MCP 服务（stdio / SSE / Streamable HTTP） |

## 离线验证

```sh
python -m pip install -e ".[all]"
python ops/verify.py --profile static
python ops/verify.py --profile all
```

多工作树或独立运行目录时，用 `QQBOT_CODE_DIR` 指向目标 `nonebot/`，用 `QQBOT_ROOT` 隔离数据根。
