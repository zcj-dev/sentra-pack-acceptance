# -*- coding: utf-8 -*-
"""
Sidecar v3 四项修复的 A/B 消融实验
====================================

为什么做这个
------------
2026-10-29 验收采集实测发现，端侧 Agent 在真实业务题上失败，
根因是框架缺陷而非模型能力不足。本轮修复了四项：

  ① Action 优先于 Final Answer
     原生逻辑「先看 Final Answer, 有就 return」→ 模型同轮双出时 Action 被丢弃
  ② 重复动作熔断（stuck）
     修复①的副作用：小模型每轮重复输出 Action → 永不终止
  ③ 连续观测失败熔断（error_streak）
     工具报错后小模型原地打转到 maxsteps
  ④ 框架级工具策略（policy）
     小模型无法可靠自主发起正确工具调用 → 由框架取数注入权威上下文

这个脚本做**消融实验**：逐个关闭修复，量化每个修复值多少百分点。
没有对照的改进等于没有改进 —— 客户凭什么信你多收这笔钱。

用法：
    python ablation_sidecar_v3.py qwen2.5:1.5b
    python ablation_sidecar_v3.py qwen2.5:1.5b --rounds 2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "alita-main"))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

os.environ.setdefault("LLM_BASE_URL", "http://127.0.0.1:11434/v1")
os.environ.setdefault("LLM_API_KEY", "ollama")
os.environ.setdefault("MAX_STEPS", "6")
os.environ.setdefault("TEMPERATURE", "0.0")

from alita.core.agent import ReActAgent                     # noqa: E402
from alita.core.tools import ToolRegistry                    # noqa: E402
from alita.modules.profile import COMPANION                  # noqa: E402
from alita.tools.builtin import register_builtin_tools        # noqa: E402

from acceptance_evidence import (                              # noqa: E402
    build_policies,
    build_scenarios,
    check_fact,
)
from alita_sidecar import (                                    # noqa: E402
    SidecarLLM,
    SidecarReActAgent,
    _is_error_observation,
)


class AblationSidecar(SidecarReActAgent):
    """支持按开关关闭单项修复的 Sidecar 变体。

    flags:
      action_priority  ① Action 优先（关掉则回到原生「Final Answer 优先」）
      stuck_guard      ② 重复动作熔断
      error_guard      ③ 连续失败熔断
      policy           ④ 框架级工具策略
    """

    def __init__(self, llm, tools, flags, policies=None):
        super().__init__(llm, tools, policies=policies, flags=flags)
        self.flags = flags

    def run(self, messages, verbose=True):
        if self.flags.get("action_priority", True):
            return super().run(messages, verbose=verbose)
        # ── 关闭①：还原原生 ALITA 的判断顺序 ──
        working = list(messages)
        self.trace = []
        policy = self._match_policy(
            next((m["content"] for m in reversed(messages)
                  if m.get("role") == "user"), "")
        ) if self.flags.get("policy", True) else None
        if policy is not None:
            gt = self._run_policy(policy, "")
            if gt:
                self.policy_hits += 1
                working[0] = {"role": working[0].get("role", "system"),
                              "content": working[0].get("content", "") + "\n\n" + gt}
        for step in range(1, 6):
            reply = self.llm.chat(working)
            if "Final Answer:" in reply:
                self.trace.append({"step": step, "kind": "final", "reply": reply,
                                   "action": None, "observation": None})
                return self._clean_final(reply)
            action = self._extract_action(reply)
            if action is None:
                working.append({"role": "assistant", "content": reply})
                working.append({"role": "user", "content": "请继续。"})
                continue
            obs = self.tools.call(action[0], action[1])
            self.trace.append({"step": step, "kind": "tool", "reply": reply,
                               "action": [action[0], action[1]], "observation": obs})
            working.append({"role": "assistant", "content": reply})
            working.append({"role": "user", "content": f"Observation: {obs}"})
        self.trace.append({"step": 6, "kind": "maxsteps", "reply": None,
                           "action": None, "observation": None})
        return "（达到最大步数仍未完成，请尝试简化问题或增加 MAX_STEPS。）"


def run_group(label, flags, model, scenarios, policies, kb_path, rounds):
    """跑一个对照组，返回统计。"""
    fact_pass = tool_pass = total = 0
    detail = []
    for r in range(rounds):
        for sc in scenarios:
            llm = SidecarLLM(model=model)
            tools = ToolRegistry()
            register_builtin_tools(tools)
            engine = AblationSidecar(
                llm, tools, flags,
                policies=policies if flags.get("policy", True) else None,
            )
            t0 = time.time()
            error = None
            answer = ""
            try:
                answer = engine.ask(sc["question"], persona=COMPANION.render(),
                                    verbose=False)
            except Exception as e:  # noqa: BLE001
                error = f"{type(e).__name__}: {str(e)[:120]}"
            dt = round(time.time() - t0, 1)
            used = engine.used_tools()
            tool_ok = (not sc["need_tool"]) or (sc["tool"] in used)
            fact_ok, _ = (False, "") if error else check_fact(sc, answer)
            fact_pass += int(fact_ok)
            tool_pass += int(tool_ok)
            total += 1
            detail.append({
                "round": r + 1, "id": sc["id"], "fact_ok": fact_ok,
                "tool_ok": tool_ok, "seconds": dt, "tools": used,
                "error": error,
                "answer": answer[:200],
            })
    return {
        "label": label,
        "flags": flags,
        "fact_pass": fact_pass, "tool_pass": tool_pass, "total": total,
        "fact_pct": round(fact_pass / total * 100),
        "tool_pct": round(tool_pass / total * 100),
        "detail": detail,
    }


def main():
    ap = argparse.ArgumentParser(description="Sidecar v3 消融实验")
    ap.add_argument("model", nargs="?", default="qwen2.5:1.5b")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--kb", default=str(HERE / "knowledge" / "客户知识库_样例.md"))
    args = ap.parse_args()

    kb_path = Path(args.kb).resolve()
    scenarios = build_scenarios(kb_path)
    policies = build_policies(kb_path)

    print("=" * 78)
    print(f"  Sidecar v3 四项修复 · 消融实验")
    print(f"  模型={args.model} · 每组 {args.rounds} 轮 × {len(scenarios)} 场景")
    print("=" * 78)

    groups = [
        ("G0 原生 ALITA（无任何修复）", {"action_priority": False,
                                          "stuck_guard": False,
                                          "error_guard": False,
                                          "policy": False}),
        ("G1 仅①Action优先", {"action_priority": True, "stuck_guard": False,
                               "error_guard": False, "policy": False}),
        ("G2 ①+②熔断", {"action_priority": True, "stuck_guard": True,
                         "error_guard": False, "policy": False}),
        ("G3 ①+②+③", {"action_priority": True, "stuck_guard": True,
                       "error_guard": True, "policy": False}),
        ("G4 全部（①+②+③+④策略）", {"action_priority": True, "stuck_guard": True,
                                     "error_guard": True, "policy": True}),
        ("G5 仅④策略（无①-③）", {"action_priority": False, "stuck_guard": False,
                                  "error_guard": False, "policy": True}),
    ]

    results = []
    for label, flags in groups:
        print(f"\n>>> {label}")
        r = run_group(label, flags, args.model, scenarios, policies,
                      kb_path, args.rounds)
        results.append(r)
        print(f"    F={r['fact_pass']}/{r['total']} ({r['fact_pct']}%)  "
              f"T={r['tool_pass']}/{r['total']} ({r['tool_pct']}%)")
        for d in r["detail"]:
            print(f"      r{d['round']} {d['id']}: F={'Y' if d['fact_ok'] else 'N'} "
                  f"T={'Y' if d['tool_ok'] else 'N'} {d['seconds']}s "
                  f"tools={','.join(d['tools']) or '-'}")

    # ── 汇总 ────────────────────────────────────────────────────────
    print("\n" + "=" * 78)
    print("  消融结论")
    print("=" * 78)
    base = results[0]
    for r in results:
        df = r["fact_pct"] - base["fact_pct"]
        dt = r["tool_pct"] - base["tool_pct"]
        print(f"  {r['label']:34s} F={r['fact_pct']:>3}% ({df:+d}pp)  "
              f"T={r['tool_pct']:>3}% ({dt:+d}pp)")

    out = {
        "model": args.model,
        "rounds": args.rounds,
        "scenarios": len(scenarios),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "groups": results,
        "conclusion": {
            "baseline_fact_pct": base["fact_pct"],
            "baseline_tool_pct": base["tool_pct"],
            "full_fact_pct": results[-2]["fact_pct"] if results[-1]["label"].startswith("G5") else results[-1]["fact_pct"],
            "full_tool_pct": results[-2]["tool_pct"] if results[-1]["label"].startswith("G5") else results[-1]["tool_pct"],
        },
    }
    outfile = HERE / f"ablation_v3_{args.model.replace(':', '_')}.json"
    outfile.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  结果已写入: {outfile}")


if __name__ == "__main__":
    main()
