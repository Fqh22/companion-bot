<div align="center">

# companion

**它只服务一个人。跨月记得你，分得清哪句在哪个窗口说的，也知道什么时候该闭嘴。**

自托管 · 单进程 · 本地 SQLite · 多端同体但窗口隔离 · 换模型换通道仍是它

[![CI](https://github.com/Fqh22/companion-bot/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/Fqh22/companion-bot/actions/workflows/lint.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)

[快速开始](#五分钟跑起来) · [它怎么工作](#它怎么工作) · [接一个通道](#接一个通道) · [文档](#文档)

</div>

> **非官方项目**：与腾讯、飞书及任何 IM 平台无隶属关系。QQ 通道依赖第三方 OneBot 实现，
> 存在协议失效与账号风控风险，请只用独立小号自用；个人微信不做支持。

---

## 它是什么

**不是"接在大模型前面的聊天机器人"，也不是角色扮演。**

真实陪伴对话里只有约 **3.4%** 的消息真的需要跨轮回忆；无差别把十条记忆塞进提示词，只会换来跑题与过度解读。所以它的第一支柱是**判断与确定性边界**，不是堆砌召回：

| 维度 | 普通聊天机器人 | companion |
|---|---|---|
| **每轮做什么** | 检索 → 塞满上下文 → 回答 | 先收件聚合与判意图：该接话、该查证，还是简短收尾 |
| **多端与引用** | 按会话混成一锅，或各端割裂 | QQ / 飞书共享主人关系与记忆，但窗口、原图与平台引用严格隔离 |
| **发送与中断** | 超时或重启后要么丢消息、要么重复发 | 三态回执（`delivered / rejected / unknown`）+ 回合账本，未知状态绝不盲目重发 |
| **记忆与遗忘** | 只增不减，或只删向量不管纪要残留 | 原话、引用、图注、事实与推断分权；支持禁提、清派生、删原话三级遗忘 |

再加两条硬约束：

- **可携带**：人格、记忆、画像、关系、纠正、跟进与遗忘墓碑一键导出成可读、可 diff 的文件集（`ops/export-subject.py`）；向量绑定空间签名，换模型可安全重建。
- **可授权**：查资料、记笔记、设提醒等副作用写入哈希链审计日志（`audit.jsonl`）与回合效果账本；支持开启授权门（`/approve`），中断状态透明可查。

完整的定义、判据与边界见 [docs/01-定义与决策.md](docs/01-定义与决策.md)。

---

## 它怎么工作

### 一轮对话与恢复闭环

```mermaid
flowchart TD
    P[平台<br/>QQ / 飞书 / 终端] -->|stage_inbound 持久化防重投| I[inbound_turns<br/>同窗聚合 / 慢图语音就位 / 补发抢占]
    I --> R[runner & turn_journal<br/>回合登记 / 意图 / 投递看门狗]
    R --> T[chat_turn<br/>取证 → 统一证据选材 → model-first 组装]
    T --> M[(记忆与原话证据<br/>空间化向量 / 画像 / 知识)]
    T --> L[快慢双档 LLM + 受控工具循环]
    R -->|三态回执 Receipt / Unknown| J[(turn_effects & unprojected_delivery<br/>确认入账 / 未知停发 / 重启续传与补记)]
    J --> P
```

- **入站与抢占**：等待连发、图片下载与语音转写前先将原话与附件描述落盘（防重启丢失与平台重投）；旧回复尚未投递或产生副作用时，同窗口补充文字直接抢占合并。
- **统一证据选材**：按来源、说话人、时间与窗口汇合用户原话、核实过身份的平台引用、窗口内图注/OCR、长期记忆与搜索结果，自动压制已被新原话推翻或已撤回的旧记录；情绪与调侃轮保持极简提示词，不添说教。
- **完成语义与自愈**：平台确认送达的文字、语音与主动消息经事务投影进历史；断连或重启导致状态不明时保留 `unknown`（提醒置 `-1`、主动跟进自动冷却、审批中断标 `unknown`），既不伪造历史也不重复打扰。

### 记忆、补偿与分级遗忘

- **写入与按步补偿**：明确自述当场落库，批量总结（8 轮 / 40 条 / 闲置 30 分钟）异步提炼；跟进、矛盾检测或纪要任一步失败均进入 `summary_derivations` 独立退避补偿，绝不跳水位丢数据。
- **学习溯源**：剔除调侃、情绪宣泄与单轮临时指令；持久偏好写入 `provenance.jsonl` 保留原句依据，相反的新要求自动取代旧规则。
- **三级 `/forget`**：`mute:词`（停止引用）· `id:编号`（清除派生记忆、向量、跟进、画像与纪要残留）· `raw:消息号`（物理删除原话、图片、快照及全部派生，墓碑仅留哈希防备份恢复复活）。

---

## 五分钟跑起来

不需要任何聊天平台，直接在终端里对话（**Python 3.12**）：

```bash
git clone https://github.com/Fqh22/companion-bot.git
cd companion-bot
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r nonebot/requirements.txt

export QQBOT_CODE_DIR=$PWD/nonebot
python ops/lint-plugins.py           # 架构分层与插件接口检查，秒级
python ops/drill-console.py          # 终端通道：隔离临时目录，不碰生产库
```

---

## 接一个通道

`app_core` 零平台框架依赖。通道只需声明支持的形式（`forms`）并返回三态投递结果（`Receipt` / `False` / `DELIVERY_UNKNOWN`）：

```python
from app_core.delivery import DELIVERY_UNKNOWN, Receipt

class MyChannel:
    forms = {"text", "image", "voice"}

    async def send_text(self, session: str, text: str):
        try:
            mid = await sdk.send(session, text)
            return Receipt("myplat", str(mid), text)
        except ExplicitRejectError:
            return False               # 明确拒收：允许按策略降级或重试一次
        except TimeoutError:
            return DELIVERY_UNKNOWN    # 状态未知：停在断点，不写假历史也不重发

    async def send_part(self, session: str, part): ...
    async def typing(self, session: str, on: bool) -> None: ...
```

完整协议与扩展路径见 [docs/02-系统与扩展.md](docs/02-系统与扩展.md)，QQ 与飞书配置见 [docs/03-运维与通道.md](docs/03-运维与通道.md)。

---

## 改它与验证

分层与契约由工具强制守门，CI 每次推送执行全部 **35 套**检查：

| 套件 | 覆盖内容 | 命令入口 |
|---|---|---|
| **静态与分层** | 语法、`domain/orchestration/infra` 依赖方向、`CORE_API`、密钥与链接检查 | `python ops/verify.py --profile static` |
| **离线行为与快照** | 全模块离线回归、Prompt 快照基线与 6 项变异自检（`--mutate`） | `python ops/verify.py --profile ci` |
| **全链路与故障验收** | 统一证据四景体感、三级遗忘防复活、媒体/语音/提醒/审批中断恢复、带新数据回滚旧版演练 | `python ops/test-overhaul-acceptance.py` |
| **全链路与插件真启动** | 全模块跑通、真实加载全部 7 个插件与恢复演练 | `python ops/verify.py --profile all` |

扩展的五条标准路径（业务模块 / 通道 / 命令 / 工具 / 定时任务）见 [AGENTS.md](AGENTS.md) 与 [docs/02-系统与扩展.md](docs/02-系统与扩展.md)。

---

## 部署

单台 Linux 服务器（线上 2C4G），`systemd` + 本地 SQLite，无需 GPU；Windows / Linux / macOS 均可一键原子发布：

```bash
python ops/deploy.py --host <ssh-host> --key /path/to/key.pem
```

脚本先扫描密钥，再从 `git archive HEAD` 构建候选目录，通过发布前预检后原子切换 `/opt/nonebot` 并执行发布后全量验证；随时可通过 `release-switch.sh rollback` 带新数据安全回滚。备份、恢复演练与排障见 [docs/03-运维与通道.md](docs/03-运维与通道.md) 与 [SECURITY.md](SECURITY.md)。

---

## 文档

| 想做什么 | 读哪篇 |
|---|---|
| 理解定位、核心契约与取舍依据 | [01-定义与决策](docs/01-定义与决策.md) |
| 改代码：回合账本、证据选材、恢复状态机与五条扩展路径 | [02-系统与扩展](docs/02-系统与扩展.md) |
| 原子部署、带数据回滚、总结补偿、向量重建与排障 | [03-运维与通道](docs/03-运维与通道.md) |
| 全链路回放、四景体感基线与可携带真相源 | [04-评测与实验](docs/04-评测与实验.md) |

阅读地图见 [docs/README.md](docs/README.md)，里程碑记录见 [CHANGELOG.md](CHANGELOG.md)，英文简介见 [README.en.md](README.en.md)。

---

## 已知限制与许可证

- 单用户、单进程设计，不做多租户与公网 Web 后台。
- QQ 通道依赖第三方 OneBot 协议实现，存在风控与失效风险；个人微信不支持。
- 外部路由已统一支持多供应商切换（`provider_routes`），默认 embedding 仍单配一家，换模型后需跑 `ops/rebuild-vectors.py --apply` 重建向量空间。

[MIT](LICENSE) © companion-bot contributors · 对话与记忆数据保存在你自己的服务器上，请自行做好备份与访问控制。
