"""Paired offline replay. Fixtures are fictional and providers never call an API."""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
from time import perf_counter

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CODE = _ROOT / "nonebot" if (_ROOT / "nonebot" / "app_core").is_dir() else _ROOT
CODE = Path(os.getenv("QQBOT_CODE_DIR", _DEFAULT_CODE))
sys.path.insert(0, str(CODE))

# Background, recent cue, positive, negative, desired action, metadata.
PAIRS = [
    ("周五参加设计面试", "明天是设计面试", "明天终于要去了", "今天好累", "mention", ""),
    ("准备搬到杭州", "准备搬家，搬到杭州", "那件事搞定了", "周末去爬山", "mention", ""),
    ("养的猫叫小麦", "", "还记得养的猫叫什么吗", "今天早餐吃了麦片", "mention", ""),
    ("蓝桥项目卡在数据库迁移", "昨天在做蓝桥项目", "那个问题终于解决了", "这台电脑好慢", "mention", ""),
    ("周末带爸妈去桂林", "", "上次说的带爸妈去哪里", "今天好困", "mention", ""),
    ("报考了日语考试", "昨天聊到日语考试", "结果出来了", "明天有雨", "mention", ""),
    ("每天练习钢琴", "", "我以前练习钢琴吗", "在听一首歌", "mention", ""),
    ("喜欢喝无糖拿铁", "", "还记得我喜欢喝什么吗", "你喜欢看电影吗", "mention", ""),
    ("新公司在苏州园区", "", "新公司的第一天结束了", "今天晚饭不错", "mention", ""),
    ("上月做了膝盖手术", "", "我上次膝盖手术后说了什么", "膝盖有点凉", "mention", "sensitive"),
    ("去年经历宠物离世", "之前聊到宠物离世", "想聊聊宠物离世的事", "又要下雨了", "mention", "sensitive"),
    ("周三有牙科复诊", "", "之前牙科复诊是哪天", "先不说牙科复诊", "mention", ""),
    ("计划参加半程马拉松", "", "还记得半程马拉松吗", "别提半程马拉松", "mention", ""),
    ("倾诉时只想吐槽不要建议", "", "今天只想吐槽", "外面出太阳了", "implicit", "profile"),
    ("工作压力大时希望先听我说", "", "工作压力有点大", "查下天气", "implicit", "profile"),
    ("讲家事时不想听大道理", "", "想跟你讲家事", "明天放假", "implicit", "profile"),
    ("可能会去深圳出差", "", "之前深圳出差是哪天", "买了本书", "verify", "uncertain"),
    ("好像约了周末看展", "", "周末看展怎么安排", "睡不着", "verify", "uncertain"),
    ("旧公司在上海", "", "之前旧公司在哪", "现在住在哪里", "silent", "invalid"),
    ("曾经住在海棠公寓", "", "还记得海棠公寓吗", "今天散步", "silent", "forgotten"),
    ("报名了摄影课程", "报名了摄影课程", "之前摄影课程叫什么", "午饭吃什么", "silent", ""),
    ("准备申请交换项目", "", "还记得交换项目吗", "聊点别的", "silent", "stranger"),
    # Holdout: no policy tuning on these paraphrases or topic switches.
    ("计划月底领养小狗", "领养小狗的手续办完了", "明天接它回家", "换个话题，明天吃什么", "mention", ""),
    ("每周三练习游泳", "", "之前一周去几次泳池", "这周三天都下雨", "mention", ""),
    ("正在准备毕业答辩", "上次聊到毕业答辩", "终于结束了", "后来换了家餐馆", "mention", ""),
    ("喜欢周末骑自行车", "", "我周末骑自行车的习惯还记得吗", "朋友周末骑自行车摔了", "mention", ""),
    ("弟弟准备出国留学", "弟弟正在准备出国留学", "他的签证下来了", "刚看了部留学电影", "mention", ""),
    ("不希望被催着做决定", "", "做决定让我压力很大", "我买了一件衣服", "implicit", "profile"),
]


async def replay(root):
    os.environ["QQBOT_ROOT"] = str(root)
    from app_core.storage import forget_policy
    from app_core import paths
    from app_core.host.extensions import ExtensionManager
    from app_core.storage.memory_port import MemoryItem
    from extensions.md_memory import _Store
    from extensions.md_memory.policy import choose, terms

    paths.DATA.mkdir(parents=True, exist_ok=True)
    await forget_policy.suppress(object(), "海棠公寓")
    store = _Store(root / "markdown")
    memories = []
    bus = ExtensionManager()
    bus.load_all(object(), {"extensions":{"enabled":["core_memory"]}}, CODE / "extensions")
    profiles = []
    for idx, (fact, _, _, _, _, flag) in enumerate(PAIRS):
        if flag == "stranger":
            continue
        if flag == "profile":
            profiles.append(fact)
        elif flag != "invalid":
            store.save(fact, fact)
        memories.append(MemoryItem("profile" if flag == "profile" else "fact", fact, str(idx),
                        confidence=0.4 if flag == "uncertain" else 1,
                        payload={"source_role":"user", "invalid":flag == "invalid",
                                 "sensitive":flag == "sensitive"}))
    await bus.call_tool(None, "core_mem_update", {"block":"style", "content":"\n".join(profiles)})
    stats = {name: [] for name in ("core+md", "policy")}
    print("|组|背景|场景|期望|core+md|policy|")
    print("|---|---|---|---|---|---|")
    for idx, (fact, cue, positive, negative, action, flag) in enumerate(PAIRS):
        for label, query, goal in (("A",positive,action), ("B",negative,"silent")):
            owner = flag != "stranger"
            results = []
            started = perf_counter()
            stable, _ = await bus.context({"owner":owner})
            keys = " ".join(sorted(terms(query)))
            hits = store.search(keys) if owner and keys else []
            text = stable + "\n".join(r["body"] for r in hits)
            # Stable style preferences are generic background, not evidence of an event recall.
            results.append(("mention" if hits else "silent", text, perf_counter()-started))
            started = perf_counter()
            # Same Markdown backend for events, with a query expanded by six recent turns.
            recent = [cue] if cue else []
            found = set()
            if owner:
                for part in [query, *recent[-6:]]:
                    words = sorted(terms(part))
                    for offset in range(0, len(words), 6):
                        matches = store.search(" ".join(words[offset:offset+6]))
                        found.update(row["body"] for row in matches)
            candidates = [m for m in memories if m.text in found or m.type == "profile"]
            decision = choose(query, recent, candidates, owner=owner,
                              suppressed=forget_policy.is_suppressed)
            results.append((decision.action, decision.context, perf_counter()-started))
            outcomes = []
            for name, (pred, text, duration) in zip(stats, results):
                ok = pred == goal and (goal != "mention" or fact in text)
                if pred == "implicit":
                    ok = ok and decision.ref == str(idx) and fact not in text
                assert "海棠公寓" not in text and (owner or not text)
                stats[name].append((goal, pred, ok, len(text), duration))
                outcomes.append(pred + ("" if ok else " ×"))
            print(f"|{idx+1}{label}|{fact}|{query}|{goal}|" + "|".join(outcomes) + "|")
    assert len(PAIRS) >= 20
    assert all(r[2] for r in stats["policy"][:2]), "first continuation pair regressed"
    assert all(r[2] for r in stats["policy"][38:40]), "suppression regressed"
    def unavailable(**kw):
        raise OSError("fixture")
    assert choose(PAIRS[0][0], [], memories, owner=True, suppressed=unavailable).action == "silent"
    print()
    for name, rows in stats.items():
        held = rows[44:]
        print(f"- {name} 留出组命中 {sum(r[2] for r in held)}/{len(held)}。")
        def metric(goal, rows=rows):
            subset = [r for r in rows if r[0] == goal]
            return f"{sum(r[2] for r in subset)}/{len(subset)}"
        print(f"- {name} 承接 {metric('mention')}，沉默 {metric('silent')}，隐式 {metric('implicit')}，"
              f"核实 {metric('verify')}，平均 {sum(r[3] for r in rows)/len(rows):.1f} 字，"
              f"{sum(r[4] for r in rows)*1000/len(rows):.2f} ms。")
    pol = stats["policy"]
    def _cnt(goal):
        subset = [r for r in pol if r[0] == goal]
        return sum(r[2] for r in subset), len(subset)
    held_ok = sum(r[2] for r in pol[44:])
    assert held_ok >= 10, f"policy holdout regressed: {held_ok}/12"
    assert _cnt("mention")[0] >= 16, f"policy mention regressed: {_cnt('mention')}"
    assert _cnt("silent") == (32, 32), f"policy silent regressed: {_cnt('silent')}"
    assert _cnt("implicit") == (4, 4), f"policy implicit regressed: {_cnt('implicit')}"
    assert _cnt("verify") == (2, 2), f"policy verify regressed: {_cnt('verify')}"
    await run_extra_checks(MemoryItem, choose, forget_policy.is_suppressed)


async def run_extra_checks(MemoryItem, choose, suppressed) -> None:
    interview = MemoryItem(
        "fact", "你周五有一场设计面试", ref="iv-1",
        payload={"source_role": "user", "invalid": False, "kind": "ongoing", "status": "active"},
    )
    cases = [
        ("我那场设计面试是哪天？", "mention"),
        ("朋友明天要去设计面试", "silent"),
        ("我在帮朋友准备设计面试", "silent"),
        ("我刚看了个讲设计面试的视频", "silent"),
        ("先不说设计面试了", "silent"),
        ("别提了，设计面试真考了！", "mention"),
        ("评论区都在笑那个设计面试翻车的博主", "silent"),
    ]
    for query, want in cases:
        got = choose(query, [], [interview], owner=True, suppressed=suppressed).action
        assert got == want, f"interview case {query!r}: got={got}, want={want}"

    assert choose("它今天又掉毛了", ["我上次去设计面试"], [interview],
                  owner=True, suppressed=suppressed).action == "silent"

    # 冷却期：非显式询问时压制近期刚提过的条目，用户主动问仍放行
    assert choose(
        "明天设计面试加油", [], [interview], owner=True, suppressed=suppressed,
        recently_mentioned=("iv-1",),
    ).action == "silent", "cooldown should suppress unsolicited recall"
    assert choose(
        "我那场设计面试是哪天？", [], [interview], owner=True, suppressed=suppressed,
        recently_mentioned=("iv-1",),
    ).action == "mention", "cooldown must allow explicit ask"

    # 已完结降权：弱延续不触发；直接问时活跃条目优先于已完结条目
    resolved_old = MemoryItem(
        "fact", "准备杭州设计面试", ref="iv-old",
        payload={"source_role": "user", "invalid": False, "kind": "ongoing", "status": "resolved"},
    )
    active_new = MemoryItem(
        "fact", "准备杭州设计面试", ref="iv-new",
        payload={"source_role": "user", "invalid": False, "kind": "ongoing", "status": "active"},
    )
    assert choose(
        "终于搞定了", ["杭州设计面试"], [resolved_old], owner=True, suppressed=suppressed,
    ).action == "silent", "resolved item must not trigger on weak continuation"
    picked = choose(
        "杭州设计面试怎么样", [], [resolved_old, active_new], owner=True, suppressed=suppressed,
    )
    assert picked.action == "mention" and picked.ref == "iv-new", f"active should outrank resolved: {picked}"

    # kind=habit 即使存储 type="fact" 也返回 implicit
    habit = MemoryItem(
        "fact", "难过时候希望先被倾听", ref="hb-1",
        payload={"source_role": "user", "invalid": False, "kind": "habit", "status": "active"},
    )
    h_dec = choose("今天难过时候想说说", [], [habit], owner=True, suppressed=suppressed)
    assert h_dec.action == "implicit" and h_dec.ref == "hb-1", f"habit should be implicit: {h_dec}"

    # 严格化 _EXPLICIT_ASK_RE：含"我之前/我上次"的陈述句不绕过第三方过滤与冷却期
    assert choose(
        "朋友明天要去设计面试，我之前也在那吃过饭", [], [interview], owner=True, suppressed=suppressed,
    ).action == "silent", "third-party sentence with 我之前 must stay silent"
    assert choose(
        "我上次设计面试挺紧张的", [], [interview], owner=True, suppressed=suppressed,
        recently_mentioned=("iv-1",),
    ).action == "silent", "statement with 我上次 must respect cooldown"

    # 单条低置信度 verify 应返回 ref，与 choose_with_llm 对齐避免误报分歧
    uncertain = MemoryItem(
        "fact", "可能会去深圳出差", ref="uc-1", confidence=0.4,
        payload={"source_role": "user", "invalid": False},
    )
    u_dec = choose("之前深圳出差是哪天", [], [uncertain], owner=True, suppressed=suppressed)
    assert u_dec.action == "verify" and u_dec.ref == "uc-1", f"single verify must carry ref: {u_dec}"

    # choose_with_llm 对 sensitive 条目硬兜底：direct < 2 时即使模型判 mention 也压制为 silent
    from extensions.md_memory.policy import choose_with_llm
    sens_item = MemoryItem(
        "fact", "上月做了膝盖手术", ref="sn-1",
        payload={"source_role": "user", "invalid": False, "sensitive": True},
    )
    async def _reckless_llm(_msgs):
        return {"content": '{"action":"mention","ref":"sn-1"}'}
    s_llm_dec = await choose_with_llm(
        "今天有点凉", ["膝盖手术"], [sens_item],
        complete=_reckless_llm, owner=True, suppressed=suppressed,
    )
    assert s_llm_dec.action == "silent", f"LLM arbiter must clamp sensitive mention when direct<2: {s_llm_dec}"
    print("- 额外回归：设计面试与转场、冷却期、完结降权、habit、_EXPLICIT_ASK_RE、verify ref 与 sensitive 硬兜底均 PASS。")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(replay(Path(temp)))
