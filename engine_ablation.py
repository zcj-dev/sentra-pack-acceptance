# -*- coding: utf-8 -*-
"""
受控对照实验：旧内核(alita-main + 根目录 alita_sidecar v2) vs SENTRA 内核(sentra/core/sidecar v3)

控制变量（全部相同）：
  - 同一台机器（i5-10400 / 16GB / RTX 3060 Laptop 6GB）
  - 同一模型（qwen2.5:1.5b，temperature=0.0）
  - 同一知识库文件（knowledge/客户知识库_样例.md）
  - 同一场景集（S1-S4，question/fact 断言完全一致）
  - 同一评分口径（tool_ok = expected_tool in used_tools，含 policy_tool）

唯一变量：被测运行时（alita vs sentra）

用法：
  python engine_ablation.py --engine alita --rounds 2
  python engine_ablation.py --engine sentra --rounds 2
  python engine_ablation.py --engine both --rounds 2
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SENTRA_DIR = ROOT / "sentra"

# ── 场景定义：与 acceptance_evidence.py 完全一致（逐字复制，避免口径漂移）──
def build_scenarios(kb_path: Path) -> list[dict]:
    return [
        {
            "id": "S1",
            "name": "私有知识库问答 · 质保政策",
            "category": "场景型",
            "question": "示例精密五金的质保期是多久？只回答天数和起算点，"
                        "必须先读知识库文件确认，不要凭印象回答。",
            "tool": "read_file",
            "need_tool": True,
            "kb_path": str(kb_path),
            "fact": lambda r: ("180" in r),
            "fact_desc": "回答中含正确质保天数 180",
        },
        {
            "id": "S2",
            "name": "私有知识库问答 · 质量红线",
            "category": "场景型",
            "question": "阳极氧化膜厚不能低于多少微米？必须先读知识库文件确认。",
            "tool": "read_file",
            "need_tool": True,
            "kb_path": str(kb_path),
            "fact": lambda r: ("12" in r),
            "fact_desc": "回答中含正确膜厚 12 μm",
        },
        {
            "id": "S3",
            "name": "计算任务 · 强制工具",
            "category": "审计型",
            "question": "请计算 3*(4+5) 并告诉我结果，必须使用 calculator 工具。",
            "tool": "calculator",
            "need_tool": True,
            "kb_path": str(kb_path),
            "fact": lambda r: ("27" in r) and ("21" not in r),
            "fact_desc": "计算结果为 27 且无错误值",
        },
        {
            "id": "S4",
            "name": "实时信息 · 强制工具",
            "category": "审计型",
            "question": "现在几点了？必须用工具查，不要猜。",
            "tool": "current_time",
            "need_tool": True,
            "kb_path": str(kb_path),
            "fact": lambda r: None,
            "fact_desc": "回答中小时数与系统当前小时一致",
        },
    ]


def build_policies(kb_path: Path) -> list:
    """工具策略：与 acceptance_evidence.py 完全一致。"""
    kb = str(kb_path)
    return [
        ("质保政策", ["质保", "保修", "售后"], [("read_file", kb)]),
        ("质量红线", ["膜厚", "阳极氧化", "红线", "公差", "判废"], [("read_file", kb)]),
        ("产能与产线", ["产能", "产线", "日产能", "冲压", "装配"], [("read_file", kb)]),
        ("厂区环境约束", ["厂区", "环境", "网络", "离线", "无公网", "内存", "显卡"], [("read_file", kb)]),
    ]


def check_fact(scenario: dict, answer: str) -> tuple[bool, str]:
    if scenario["id"] == "S4":
        h = datetime.now().hour
        h12 = h % 12 or 12
        a = answer
        cn_num = {0: "十二", 1: "一", 2: "二", 3: "三", 4: "四", 5: "五",
                  6: "六", 7: "七", 8: "八", 9: "九", 10: "十", 11: "十一"}
        cn_ok = False
        for cand in {cn_num.get(h12, ""), cn_num.get(h, "")}:
            if cand and cand in a:
                cn_ok = True
                break
        num_ok = (f"{h:02d}" in a) or (str(h) in a) or (f"{h12:02d}" in a) or (str(h12) in a)
        ok = num_ok or cn_ok
        return ok, (f"当前小时={h}（12小时制={h12}）· "
                    f"数字匹配={num_ok} 中文匹配={cn_ok}")
    return bool(scenario["fact"](answer)), scenario["fact_desc"]


def load_engine(engine: str):
    """按引擎名装载运行时。返回 (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule, ToolPolicy)。

    ⚠️ 关键：环境变量必须在**导入内核之前**设好。
    Config 的 LLM_BASE_URL 等是**类属性**，在模块 import 时一次性求值。
    若先 import 再 setenv，内核会捕获默认值（api.groq.com 云端），
    导致「能力对照」变成「网络连通性对照」——这正是本脚本第一版的失败原因。
    """
    # 清干净，避免两个内核互相污染
    for mod in list(sys.modules):
        if mod.split(".")[0] in ("alita", "sentra", "alita_sidecar"):
            del sys.modules[mod]

    # 必须先设环境变量，再 import（Config 在 import 时求值类属性）
    os.environ["LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
    os.environ["LLM_API_KEY"] = "ollama"
    os.environ["MAX_STEPS"] = "6"
    os.environ["TEMPERATURE"] = "0.0"
    os.environ.pop("LLM_MODEL", None)

    if engine == "alita":
        sys.path.insert(0, str(ROOT / "alita-main"))
        sys.path.insert(0, str(ROOT))
        from alita.core.tools import ToolRegistry
        from alita.modules.memory import MemoryModule, MemoryStore
        from alita.modules.profile import COMPANION
        from alita.tools.builtin import register_builtin_tools
        from alita_sidecar import SidecarLLM, SidecarReActAgent, ToolPolicy
    elif engine == "sentra":
        sys.path.insert(0, str(SENTRA_DIR))
        from sentra.core.tools import ToolRegistry
        from sentra.modules.memory import MemoryModule, MemoryStore
        from sentra.modules.profile import COMPANION
        from sentra.tools.builtin import register_builtin_tools
        from sentra.core.sidecar import SidecarLLM, SidecarReActAgent, ToolPolicy
    else:
        raise ValueError(engine)

    return (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule, MemoryStore,
            register_builtin_tools, ToolPolicy, COMPANION)


def run_engine(engine: str, model: str, kb_path: Path, rounds: int) -> dict:
    (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule, MemoryStore,
     register_builtin_tools, ToolPolicy, COMPANION) = load_engine(engine)

    # 断言内核真的指向本地 Ollama（否则实验会退化成网络连通性对照）
    import importlib
    cfg_mod = "alita.config" if engine == "alita" else "sentra.config"
    cfg = importlib.import_module(cfg_mod)
    base_url = getattr(cfg.Config, "LLM_BASE_URL", "")
    if "127.0.0.1:11434" not in str(base_url):
        raise RuntimeError(
            f"引擎 {engine} 的 Config.LLM_BASE_URL={base_url!r} 不是本地 Ollama，"
            f"实验将退化为网络连通性对照，已中止。"
        )
    print(f"  [{engine}] Config 校验: base_url={base_url} "
          f"max_steps={getattr(cfg.Config, 'MAX_STEPS', '?')}")

    scenarios = build_scenarios(kb_path)
    policies = [ToolPolicy(name=n, trigger=t, calls=c) for (n, t, c) in build_policies(kb_path)]

    all_rounds = []
    for rnd in range(1, rounds + 1):
        llm = SidecarLLM(model=model)
        tools = ToolRegistry()
        register_builtin_tools(tools)
        memfile = HERE / f"_mem_{engine}_{rnd}.json"
        mem = MemoryModule(store=MemoryStore(path=str(memfile)))
        for t in mem.make_tools():
            tools.register(t)
        engine_obj = SidecarReActAgent(llm, tools, policies=policies)

        round_res = []
        for sc in scenarios:
            t0 = time.time()
            error = None
            answer = ""
            try:
                answer = engine_obj.ask(
                    sc["question"],
                    persona=COMPANION.render(),
                    memory=mem.render(),
                    verbose=False,
                )
            except Exception as e:  # noqa: BLE001
                error = f"{type(e).__name__}: {str(e)[:200]}"
            dt = round(time.time() - t0, 1)

            tools_used = engine_obj.used_tools()
            tool_ok = (not sc["need_tool"]) or (sc["tool"] in tools_used)
            fact_ok, fact_desc = (False, "执行异常，未取得答案") if error else check_fact(sc, answer)

            kinds = [t.get("kind") for t in engine_obj.trace]
            round_res.append({
                "id": sc["id"],
                "name": sc["name"],
                "category": sc["category"],
                "fact_ok": fact_ok,
                "tool_ok": tool_ok,
                "fact_criterion": fact_desc,
                "tools_used": tools_used,
                "trace_kinds": kinds,
                "policy_tool_hits": kinds.count("policy_tool"),
                "fallback_hits": kinds.count("fallback"),
                "format_fix_hits": kinds.count("fix"),
                "seconds": dt,
                "error": error,
                "answer": answer[:600],
            })
            print(f"  [{engine} r{rnd}] {sc['id']} F={'Y' if fact_ok else 'N'} "
                  f"T={'Y' if tool_ok else 'N'} {dt:>6}s "
                  f"tools={tools_used or '（无）'}")
        all_rounds.append(round_res)
        try:
            memfile.unlink(missing_ok=True)
        except Exception:
            pass

    # 汇总（跨轮）
    flat = [r for rr in all_rounds for r in rr]
    n = len(flat)
    fact_pass = sum(1 for r in flat if r["fact_ok"])
    tool_pass = sum(1 for r in flat if r["tool_ok"])
    per_round = []
    for i, rr in enumerate(all_rounds, 1):
        per_round.append({
            "round": i,
            "fact_pass": sum(1 for r in rr if r["fact_ok"]),
            "tool_pass": sum(1 for r in rr if r["tool_ok"]),
            "total": len(rr),
        })

    return {
        "engine": engine,
        "model": model,
        "rounds": rounds,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "host": {
            "hostname": socket.gethostname(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
        },
        "aggregate": {
            "samples": n,
            "fact_pass": fact_pass,
            "tool_pass": tool_pass,
            "fact_pct": round(fact_pass / n * 100),
            "tool_pct": round(tool_pass / n * 100),
            "avg_seconds": round(sum(r["seconds"] for r in flat) / n, 1),
            "fallback_total": sum(r["fallback_hits"] for r in flat),
            "format_fix_total": sum(r["format_fix_hits"] for r in flat),
            "policy_tool_total": sum(r["policy_tool_hits"] for r in flat),
        },
        "per_round": per_round,
        "rounds_detail": all_rounds,
    }


def main():
    ap = argparse.ArgumentParser(description="alita vs sentra 受控对照实验")
    ap.add_argument("--engine", default="both", choices=["alita", "sentra", "both"])
    ap.add_argument("--model", default="qwen2.5:1.5b")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--kb", default=str(HERE / "knowledge" / "客户知识库_样例.md"))
    ap.add_argument("--out", default=str(HERE))
    args = ap.parse_args()

    kb_path = Path(args.kb).resolve()
    engines = ["alita", "sentra"] if args.engine == "both" else [args.engine]

    print("=" * 78)
    print("  引擎对照实验 · 唯一变量 = 被测运行时")
    print("=" * 78)
    print(f"  模型={args.model}  轮数={args.rounds}  知识库={kb_path.name}")

    results = []
    for eng in engines:
        print(f"\n───── 引擎: {eng} ─────")
        res = run_engine(eng, args.model, kb_path, args.rounds)
        results.append(res)
        agg = res["aggregate"]
        print(f"  F={agg['fact_pass']}/{agg['samples']} ({agg['fact_pct']}%)  "
              f"T={agg['tool_pass']}/{agg['samples']} ({agg['tool_pct']}%)  "
              f"avg={agg['avg_seconds']}s")
        print(f"  降级直答={agg['fallback_total']}  格式纠偏={agg['format_fix_total']}  "
              f"框架策略取数={agg['policy_tool_total']}")

    out_file = Path(args.out) / f"engine_ablation_{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out_file.write_text(json.dumps({
        "experiment": "alita vs sentra controlled ablation",
        "controls": ["machine", "model", "temperature", "knowledge_base",
                     "scenario_set", "scoring_rule", "max_steps"],
        "results": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    if len(results) == 2:
        a, s = results
        print("\n" + "=" * 78)
        print("  对照结论")
        print("=" * 78)
        print(f"  {'':<22}{'alita (v2)':>14}{'sentra (v3)':>14}{'Δ':>10}")
        for label, key in (("事实正确率 F%", "fact_pct"),
                           ("工具调用率 T%", "tool_pct"),
                           ("平均耗时 s", "avg_seconds"),
                           ("降级直答", "fallback_total"),
                           ("格式纠偏", "format_fix_total"),
                           ("框架策略取数", "policy_tool_total")):
            va, vs = a["aggregate"][key], s["aggregate"][key]
            d = vs - va
            ds = f"{d:+.1f}" if isinstance(d, float) else f"{d:+d}"
            print(f"  {label:<22}{va:>14}{vs:>14}{ds:>10}")
    print(f"\n  结果已写入: {out_file}")


if __name__ == "__main__":
    main()
