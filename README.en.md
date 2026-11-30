<div align="center">

# companion

**It serves exactly one person. It remembers you across months, knows which window you spoke from, and knows when to say nothing.**

Self-hosted · single process · local SQLite · shared relationship with per-window isolation · swap model or channel and it is still *it*

[![CI](https://github.com/Fqh22/companion-bot/actions/workflows/lint.yml/badge.svg?branch=main)](https://github.com/Fqh22/companion-bot/actions/workflows/lint.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)

[Quick start](#five-minute-quick-start) · [How it works](#how-it-works) · [Add a channel](#add-a-channel) · [Docs](#docs)

> This English overview mirrors the authoritative Chinese [README.md](README.md).

</div>

> **Unofficial project**: not affiliated with Tencent, Feishu/Lark or any IM platform.
> The QQ channel relies on third-party OneBot implementations — use a secondary account for personal use only. Personal WeChat is not supported.

---

## What it is

**Not "a chatbot with an LLM bolted on", and not role-play.**

On real companion traffic, only about **3.4%** of messages actually need cross-turn recall; stuffing ten memories into every prompt causes topic drift and over-interpretation. Its first pillar is **judgement and deterministic boundaries**, not retrieval volume:

| Dimension | Typical chatbot | companion |
|---|---|---|
| **Every turn** | retrieve → stuff context → answer | batch burst inputs, gauge intent, retrieve or verify only when warranted |
| **Multi-device & quotes** | either siloed per app or mixed blindly | QQ & Feishu share one relationship/memory while isolating per-window media and quotes |
| **Delivery & crashes** | silently drop or double-send after timeouts | 3-state receipts (`delivered / rejected / unknown`) + turn journal; `unknown` never auto-resends |
| **Memory & forgetting** | append-only or delete vector while leaving digest residue | source-weighted evidence + 3-tier `/forget` (`mute`, `derived`, `raw` with hash-only tombstones) |

Plus two hard engineering guarantees:

- **Carryable** — persona, memories, profile, relations, corrections, follow-ups and forget tombstones export to a human-readable, diffable bundle (`ops/export-subject.py`) with SHA-256 verification; vector spaces are version-tagged and rebuildable.
- **Authorizable** — side-effecting tools write to a hash-chained audit log (`audit.jsonl`) and `turn_effects`; optional `/approve` gate tracks expiry and mid-execution interruptions.

---

## How it works

```mermaid
flowchart TD
    P[Platform<br/>QQ / Feishu / Terminal] -->|stage_inbound & dedup| I[inbound_turns<br/>per-window batching / media staging / supersede]
    I --> R[runner & turn_journal<br/>turn ledger / intent / delivery watchdog]
    R --> T[chat_turn<br/>gather → unified evidence → model-first compose]
    T --> M[(Memory & Raw Evidence<br/>space-tagged vectors / profile / notes)]
    T --> L[Fast/Strong LLM + bounded tool loop]
    R -->|3-state Receipt / Unknown| J[(turn_effects & unprojected_delivery<br/>atomic projection / crash resume)]
    J --> P
```

- **Pre-aggregation staging & supersede**: raw user text and attachment specs are persisted before batching (`staged_inbound`) to deduplicate redeliveries and resume media downloads after restarts; short text supplements cleanly supersede unstarted replies in the same window.
- **Unified evidence selection**: reconciles direct user statements, speaker-verified platform quotes, window-scoped captions/OCR, long-term facts, digests and web search while keeping emotional or banter turns lightweight.
- **Crash recovery & step-wise compensation**: acknowledged text, voice and proactive sends recover into history on boot; failed summary sub-steps (`batch / followup / contradiction / digest`) retry independently in `summary_derivations` without advancing past lost data.

---

## Five-minute quick start

Talk to it locally in the terminal — no chat platform required (**Python 3.12**):

```bash
git clone https://github.com/Fqh22/companion-bot.git
cd companion-bot
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r nonebot/requirements.txt

export QQBOT_CODE_DIR=$PWD/nonebot
python ops/lint-plugins.py           # layering & facade checks, seconds
python ops/drill-console.py          # isolated temp root, touches no production data
```

---

## Add a channel

`app_core` has zero `import nonebot`. A channel declares supported `forms` and returns a 3-state delivery result (`Receipt` / `False` / `DELIVERY_UNKNOWN`):

```python
from app_core.delivery import DELIVERY_UNKNOWN, Receipt

class MyChannel:
    forms = {"text", "image", "voice"}

    async def send_text(self, session: str, text: str):
        try:
            mid = await sdk.send(session, text)
            return Receipt("myplat", str(mid), text)
        except ExplicitRejectError:
            return False               # rejected: eligible for single retry / fallback
        except TimeoutError:
            return DELIVERY_UNKNOWN    # unknown: halt without faking history or resending

    async def send_part(self, session: str, part): ...
    async def typing(self, session: str, on: bool) -> None: ...
```

---

## Verification & Deploy

CI runs **35 suites** on every push, including static layering (`lint-layers.py`), offline regression, mutation-checked prompt golden baselines (`test-prompt-golden.py --mutate`), full-lifecycle fault injection & data-bearing rollback drills (`test-overhaul-acceptance.py`), and real plugin boot:

```bash
python ops/verify.py --profile static
python ops/verify.py --profile ci
python ops/deploy.py --host <ssh-host> --key /path/to/key.pem
```

`ops/deploy.py` archives `HEAD`, snapshots production, runs pre-switch verification in `/opt/nonebot-releases/<sha>-<ts>`, atomically swaps `/opt/nonebot` via `renameat2`, and verifies post-switch health with instant rollback support.

---

## Docs

Four evergreen Chinese architecture documents under [docs/](docs/README.md):
- [01-定义与决策](docs/01-定义与决策.md) — identity, contracts and trade-offs
- [02-系统与扩展](docs/02-系统与扩展.md) — turn journal, unified evidence, recovery state machines and extension points
- [03-运维与通道](docs/03-运维与通道.md) — atomic deploy, data-bearing rollback, compensation, vector rebuild and channels
- [04-评测与实验](docs/04-评测与实验.md) — full-chain acceptance, conversational feel benchmarks and truth sources

## License

[MIT](LICENSE) © companion-bot contributors
