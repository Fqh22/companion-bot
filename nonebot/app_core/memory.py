"""[orchestration] 记忆层：复用 LivingMemory 的 schema（documents / memory_atoms），
自己管一张向量表。不依赖 AstrBot。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import time
import uuid
from pathlib import Path

from app_core import paths as _paths
from app_core import config
from app_core import embed_provider
from app_core import memory_score
from app_core import provider_routes
from app_core.kernel import keys
from app_core.memory_common import EMBED_API, EMBED_MODEL, PERSONA_ID, _zhipu_key
from app_core.vec import cos as _cos
from app_core.vec import pack as _pack
from app_core.vec import unpack as _unpack

DB = _paths.MEM_DB

log = logging.getLogger("qqbot.memory")






from app_core.memory_embed import EmbedMixin
from app_core.memory_index import IndexMixin
from app_core.memory_store import StoreMixin


class Memory(StoreMixin, IndexMixin, EmbedMixin):
    def __init__(self) -> None:
        # 三家参数统一由 embed_provider.spec() 与 provider_routes 解析：
        # 显式 api/model/dim/key_ref 覆盖 provider 默认值。
        cfg = config.load().get("embedding") or {}
        prov = str(cfg.get("provider") or "")
        _spec = embed_provider.spec(
            provider=prov,
            api=str(cfg.get("api") or ""),
            model=str(cfg.get("model") or ""),
            dim=int(cfg.get("dim") or 0))
        self.api = _spec["api"] or EMBED_API
        self.model = _spec["model"] or EMBED_MODEL
        self.dim = _spec["dim"]
        self.vector_space = hashlib.sha256(
            json.dumps((prov, self.api, self.model, self.dim), ensure_ascii=True).encode()).hexdigest()
        self.legacy_vector_space = self.vector_space
        key_ref = provider_routes.embedding_key_ref(
            prov, str(cfg.get("key_ref") or ""), self.api)
        self.key = keys.get(key_ref) if key_ref != "zhipu" else _zhipu_key()
        if not self.dim:
            log.error("embedding.dim 未配置：写侧不做维度校验，换家后旧向量会静默失效")
        mem_cfg = config.load().get("memory") or {}
        self.recall_min_score = float(mem_cfg.get("recall_min_score", 0.35))
        # 时间 / 重要性调制参数（见 recall 里的公式）
        self.time_tau_days = max(1.0, float(mem_cfg.get("recall_time_tau_days", 30)))
        # 「刚说过的事」降权：窗口内被召回过的记忆乘 (1 - repeat_penalty×剩余比例)
        self.repeat_window_min = max(1.0, float(mem_cfg.get("recall_repeat_window_min", 30)))
        self.repeat_penalty = max(0.0, min(0.9, float(mem_cfg.get("recall_repeat_penalty", 0.35))))
        self.time_w = float(mem_cfg.get("recall_time_weight", 0.3))
        self.imp_w = float(mem_cfg.get("recall_importance_weight", 0.1))
        self.keep_important = float(mem_cfg.get("recall_keep_important", 0.8))
        # 主题词表（给摘要复用），带 TTL 缓存
        self._vocab: list[str] | None = None
        self._vocab_ts = 0.0
        # 归一化向量矩阵的进程内缓存（条数一变就重建）
        self._mat = None
        self._ids: list[str] = []
        self._mat_n = -1
        self._imp = None
        self._last = None
        self._ctime = None

    def init(self) -> None:
        # 全新环境按 README 启动时，qqbot-data 可能还不存在。sqlite 不会建父目录，
        # 这里不建的话第一条记忆就 OperationalError: unable to open database file。
        DB.parent.mkdir(parents=True, exist_ok=True)
        c = self._conn()
        # 全新机器上这个库是空的：先把完整表结构建出来。
        # 云端一直是老库（AstrBot 时代建好的），所以之前只补了 memory_vectors 等三张表，
        # documents / memory_atoms 靠历史安装遗留——新装的人会直接崩在第一条记忆上。
        try:
            schema = Path(__file__).with_name("memory_schema.sql")
            if schema.exists():
                c.executescript(schema.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("记忆库建表失败（schema）：%s", e)
        with c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS memory_vectors ("
                "doc_id TEXT PRIMARY KEY, vec BLOB NOT NULL, ts REAL NOT NULL, space TEXT NOT NULL DEFAULT '')"
            )
            if "space" not in {r[1] for r in c.execute("PRAGMA table_info(memory_vectors)")}:
                c.execute("ALTER TABLE memory_vectors ADD COLUMN space TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE TABLE IF NOT EXISTS vector_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute("INSERT OR IGNORE INTO vector_metadata VALUES ('legacy_space',?)", (self.vector_space,))
            self.legacy_vector_space = c.execute(
                "SELECT value FROM vector_metadata WHERE key='legacy_space'").fetchone()[0]
            # 幂等键：一段对话只固化一次。崩溃在「写完记忆、还没推水位」之间时，
            # 重跑会撞上这个主键，直接返回已有 doc_id。
            c.execute(
                "CREATE TABLE IF NOT EXISTS memory_ranges ("
                "range_key TEXT PRIMARY KEY, doc_id TEXT NOT NULL, ts REAL NOT NULL)"
            )
            # 记忆被重写前留一份原样，回滚就是一条 INSERT ... SELECT。
            # 只由 ops/rebuild.py 写，正常运行不会碰它。
            c.execute(
                "CREATE TABLE IF NOT EXISTS documents_history ("
                "doc_id TEXT NOT NULL, text TEXT, metadata TEXT, atoms TEXT, "
                "replaced_at REAL NOT NULL)"
            )
        c.close()
        # 原子事实去重：同一句话不再重复插入 memory_atoms
        try:
            c = self._conn()
            with c:
                try:
                    c.execute("ALTER TABLE memory_atoms ADD COLUMN content_hash TEXT")
                except Exception:
                    pass
                c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_atom_hash "
                          "ON memory_atoms(content_hash)")
            c.close()
        except Exception:
            pass
        try:
            # 预热：numpy 首次 import 要 200-300ms，放在启动时比放在
            # 用户第一条消息上更划算；顺带把矩阵先建好。
            self._matrix()
        except Exception:
            pass

    def _conn(self) -> sqlite3.Connection:
        DB.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(DB, timeout=15)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=15000")
        return c

    def vector_space_params(self) -> tuple[str, int]:
        return self.vector_space, int(self.vector_space == self.legacy_vector_space)

    def _lexical_recall(self, query: str, top_k: int, *, touch: bool) -> list[dict]:
        terms = memory_score.lexical_terms((query or "")[-400:])
        if not terms or top_k <= 0:
            return []
        matched = []
        for doc in self.recent(256, touch=False):
            hits = terms & memory_score.lexical_terms(doc.get("text") or "")
            if hits:
                matched.append((sum(len(term) for term in hits), doc))
        out = [dict(doc, recall_kind="lexical")
               for _, doc in sorted(matched, key=lambda item: -item[0])[:top_k]]
        if touch and out:
            self.touch([doc["doc_id"] for doc in out])
        return out

    async def recall(self, query: str, top_k: int = 5,
                     qv: list[float] | None = None,
                     touch: bool = True) -> list[dict]:
        """按向量召回，返回前会刷新被召回记忆的访问时间。

        qv 可由调用方预先算好传入，避免同一次回复里重复 embedding。
        touch=False 给影子用：只想知道"会捞到什么"，不该改变"被想起过"的记账，
        否则影子里那一次会把访问时间推高，污染清理和重复召回降权。
        """
        if qv is not None and len(qv) == 0:
            return self._lexical_recall(query, top_k, touch=touch)
        mat, ids = self._matrix()
        if mat is None:
            return self._lexical_recall(query, top_k, touch=touch)
        if qv is None:
            qv = (await self.embed([query]))[0]
        if not qv:
            return self._lexical_recall(query, top_k, touch=touch)

        import numpy as np

        q = np.asarray(qv, dtype=np.float32)
        nq = float(np.linalg.norm(q))
        if not math.isfinite(nq) or nq == 0:
            return self._lexical_recall(query, top_k, touch=touch)
        # 维度不一致 = 换过 embedding 模型却没重建向量。以前这里直接 recent()，
        # 用户只看到「它记不住了」，日志里什么都没有。现在降级仍然保留（服务不能挂），
        # 但必须留下 error 日志 + 一条告警，让静默失败变成可数的失败。
        # qv 可由调用方传入（预计算的向量、离线 golden 的低维假向量），所以读侧
        # 只判断「矩阵与查询是否在同一空间」；配置维度的校验属于写侧 embed()，
        # 拿 self.dim 来卡 qv 会把正常的预计算召回全部误判成换家降级。
        ok, why = embed_provider.check_dim(
            int(mat.shape[1]), int(q.shape[0]))
        if not ok:
            log.error("召回降级：%s", why)
            try:
                from app_core import alerts
                alerts.record("error", "embed_dim_mismatch", why)
            except Exception:  # noqa: BLE001
                pass
            return self._lexical_recall(query, top_k, touch=touch)
        scores = mat @ (q / nq)          # 矩阵已归一化，点积即余弦

        # 时间 + 重要性 + 重复召回降权：纯函数在 memory_score，改排序不用读整个 Memory。
        final = memory_score.rank(
            scores, self._imp, self._ctime, self._last, time.time(),
            self.time_tau_days, self.time_w, self.imp_w, self.keep_important,
            self.repeat_window_min, self.repeat_penalty)

        k = min(top_k, len(ids))
        # 候选放宽到 3k：已归档的记忆会在 _docs_by_ids 里被过滤掉，
        # 只取 k 个的话，清理跑得越久、召回能凑齐的条数越少
        # （表现是「它明明记得，却说没找到相关的」）。
        order = np.argsort(-final)[:min(len(ids), max(k * 3, k))]
        # 0.35 是实测出来的切点：相关 query 的 top-5 均在 0.36–0.48，
        # 无关 query（如"我喜欢吃什么"而库里没有饮食记忆）整体落在 0.24–0.28。
        # 原来的 0.25 几乎总是凑满 5 条，等于每轮都硬塞 1100 字无关记忆。
        top = [ids[i] for i in order if scores[i] > self.recall_min_score]
        docs = self._docs_by_ids(top)
        out = [docs[d] for d in top if d in docs][:k]
        # 日志/影子只认真正进 prompt 的那几条
        _keep = {d["doc_id"] for d in out}
        order = np.asarray([i for i in order if ids[i] in _keep])
        # 带上「多久以前」：没有时间戳的话，「下周三出差」和「下周四出差」
        # 会并列出现，模型没法判断哪条更新。
        # 同时带上原始余弦分：memory_trace 的 injected 要能看出「注入的是不是
        # 勉强过线的一条」。final 是调制后的排序分，别把它当相似度报出去。
        _score_by_id = {ids[i]: float(scores[i]) for i in order}
        for d in out:
            ct = float((d.get("meta") or {}).get("create_time") or 0)
            d["age_days"] = round((time.time() - ct) / 86400.0, 1) if ct else None
            d["score"] = _score_by_id.get(d["doc_id"])
        if touch:
            self.touch([d["doc_id"] for d in out])
        # 调参用：看时间/重要性调制到底改变了什么。
        # 日志里 cos 是原始相似度，f 是调制后的分数，两者排序不同就说明时间起作用了。
        if order.size:
            try:
                parts = []
                for i in order[:3]:
                    age = (time.time() - float(self._ctime[i])) / 86400.0 if self._ctime is not None else 0
                    imp = float(self._imp[i]) if self._imp is not None else 0
                    parts.append(f"{ids[i][:6]} cos={scores[i]:.3f} f={final[i]:.3f} "
                                 f"age={age:.0f}d imp={imp:.2f}")
                log.info("召回 %r → %s", (query or "")[:14], " | ".join(parts))
            except Exception:
                pass
        return out
