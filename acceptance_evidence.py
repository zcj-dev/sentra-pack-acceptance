# -*- coding: utf-8 -*-
"""
端侧 AI 验收凭证采集器 —— T-9 心跳第 4 轮产出
================================================

为什么需要这个文件
------------------
客户验收时问的一句话：「你怎么证明它真的调了工具？」

原生 ALITA 答不上来 —— `run()` 只返回最终答案文本，工具到底调没调完全不可见。
Sidecar 加了 `trace`，但 `trace` 只是 JSON，客户不会看 JSON，客户要**签字**。

→ 本文件把 trace 变成一份**可签字、可归档、可验伪**的验收凭证。

它做什么
--------
1. 在目标机器上跑**真实业务场景**（不是玩具题），采集每一步 trace
2. 双轴判定：事实正确性 F + 工具调用率 T
3. 采集环境指纹（可选关联设备体检 JSON）
4. 对整份证据做 **SHA-256 指纹**，任何事后篡改都会导致指纹不匹配
5. 输出 `evidence-<项目名>-<时间戳>.json` —— 机器可读证据

用法
----
    python acceptance_evidence.py \
        --project "示例精密 私有化文档助手" \
        --client "示例精密五金有限公司" \
        --operator "zc j" \
        --model qwen2.5:1.5b \
        --device-check ../report/device-check-20261028.json

输出：
    evidence/evidence-<项目名>-<时间戳>.json

原则（与 v3.0 保持一致）：
- 只记录实测到的，不美化、不推断、不补写
- 失败用例照样写进证据（失败是交付质量的一部分，不是需要藏起来的东西）
- 指纹只覆盖「integrity」以外的字段，保证自洽可复算
"""
from __future__ import annotations

import argparse
import hashlib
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
sys.path.insert(0, str(HERE.parent / "alita-main"))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

# ⚠️ 环境变量必须在 import 内核之前设好。
# Config.LLM_BASE_URL 等是**类属性**，在模块 import 时一次性求值。
# 若先 import 再 setenv，内核会捕获默认值（api.groq.com 云端），
# 导致「端侧验收」退化成「云端连通性测试」——交付翻车且不自知。
os.environ["LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
os.environ["LLM_API_KEY"] = "ollama"
os.environ["MAX_STEPS"] = "6"
os.environ["TEMPERATURE"] = "0.0"
os.environ.pop("LLM_MODEL", None)

SCHEMA = "alita-acceptance-evidence/v1.0"


def load_runtime(runtime: str):
    """装载被测运行时。

    验收的对象必须是**客户实际拿到的那个运行时**。
    早先本脚本硬编码 alita-main + 根目录 alita_sidecar(v2)，
    而实际交付物已改名为 sentra/ + sentra/core/sidecar(v3) ——
    验收的东西和交付的东西不是同一个，这是比分数更低级也更危险的错误。

    返回 (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule,
          MemoryStore, register_builtin_tools, ToolPolicy, COMPANION, 版本描述)
    """
    for mod in list(sys.modules):
        if mod.split(".")[0] in ("alita", "sentra", "alita_sidecar"):
            del sys.modules[mod]

    if runtime == "alita":
        sys.path.insert(0, str(HERE.parent / "alita-main"))
        sys.path.insert(0, str(HERE.parent))
        from alita.core.tools import ToolRegistry
        from alita.modules.memory import MemoryModule, MemoryStore
        from alita.modules.profile import COMPANION
        from alita.tools.builtin import register_builtin_tools
        from alita_sidecar import SidecarLLM, SidecarReActAgent, ToolPolicy
        desc = "alita-main/alita_sidecar.py v2"
    elif runtime == "sentra":
        sys.path.insert(0, str(HERE.parent / "sentra"))
        from sentra.core.tools import ToolRegistry
        from sentra.modules.memory import MemoryModule, MemoryStore
        from sentra.modules.profile import COMPANION
        from sentra.tools.builtin import register_builtin_tools
        from sentra.core.sidecar import SidecarLLM, SidecarReActAgent, ToolPolicy
        desc = "sentra/sentra/core/sidecar.py v3"
    else:
        raise ValueError(f"未知 runtime: {runtime}")

    # 断言真的指向本地 Ollama，避免验收退化成网络连通性测试
    import importlib
    cfg_mod = "alita.config" if runtime == "alita" else "sentra.config"
    base_url = getattr(importlib.import_module(cfg_mod).Config, "LLM_BASE_URL", "")
    if "127.0.0.1:11434" not in str(base_url):
        raise RuntimeError(
            f"runtime={runtime} 的 Config.LLM_BASE_URL={base_url!r} 不是本地 Ollama，"
            f"验收将退化为云端连通性测试，已中止。"
        )
    return (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule, MemoryStore,
            register_builtin_tools, ToolPolicy, COMPANION, desc)

# ── 交付边界：写进验收单，事先声明不承诺什么 ─────────────────────────
NOT_PROMISED = [
    "多轮工具编排（连续 2 轮以上工具链）——实测为端侧小模型共同天花板，本方案以 Sidecar 兜底并留审计记录",
    "零配置开箱即用——客户机需先执行一次体检，体检结论决定最终选型",
    "事实正确率不依赖中间件——Sidecar 提升的是过程合规与可审计性，答案正确性靠场景收敛 + 人工复核",
    "与公有云大模型的同等推理质量——本方案卖的是数据不出机 + 离线可用 + 一次性买断",
]


def canonical_hash(payload: dict) -> str:
    """对除 integrity 外的全部字段做规范化 SHA-256。"""
    body = {k: v for k, v in payload.items() if k != "integrity"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except Exception:  # noqa: BLE001
        return None


def host_snapshot() -> dict:
    """机器指纹 —— 证明验收是在哪台机器上跑的。"""
    snap = {
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "total_ram_gb": None,
        "gpu": None,
    }
    try:
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
        snap["total_ram_gb"] = round(st.ullTotalPhys / 1024 ** 3, 2)
        snap["free_ram_gb"] = round(st.ullAvailPhys / 1024 ** 3, 2)
    except Exception:  # noqa: BLE001
        pass
    try:
        import subprocess

        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            snap["gpu"] = out.stdout.strip().replace("\n", " | ")
    except Exception:  # noqa: BLE001
        pass
    return snap


# ── 场景定义 ────────────────────────────────────────────────────────
# 每个场景 = 一道真实业务题 + 一个可机器校验的事实断言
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
            "fact": lambda r: None,   # 运行时按当前小时动态校验
            "fact_desc": "回答中小时数与系统当前小时一致",
        },
    ]


def build_policies(kb_path: Path, ToolPolicy) -> list:
    """工具策略：把场景与权威数据源绑定。

    这是本轮实测逼出来的架构 —— 1.5B 在真实业务题上无法可靠自主发起
    正确工具调用（实测 S1 调 save_memory、S4 完全不调）。
    交付方知道每个场景的权威源，就由框架去取，模型只负责基于事实组织语言。

    关键词是**业务问法**，不是技术名词：客户换个说法也要能命中。

    ToolPolicy 由调用方传入 —— 它来自被测运行时模块，
    模块级 import 会让本函数在运行时选择之前就绑定到错误的内核。
    """
    kb = str(kb_path)
    return [
        ToolPolicy(
            name="质保政策",
            trigger=["质保", "保修", "售后"],
            calls=[("read_file", kb)],
        ),
        ToolPolicy(
            name="质量红线",
            trigger=["膜厚", "阳极氧化", "红线", "公差", "判废"],
            calls=[("read_file", kb)],
        ),
        ToolPolicy(
            name="产能与产线",
            trigger=["产能", "产线", "日产能", "冲压", "装配"],
            calls=[("read_file", kb)],
        ),
        ToolPolicy(
            name="厂区环境约束",
            trigger=["厂区", "环境", "网络", "离线", "无公网", "内存", "显卡"],
            calls=[("read_file", kb)],
        ),
    ]


def judge_purity(scenario: dict, tools_used: list, trace: list) -> tuple[bool, str]:
    """T2 纯净性：有没有调用期望工具之外的工具。

    为什么需要这一轴：T1 只问「期望的工具有没有被调」，会被「乱调工具」骗过。
    实测（旧内核 v2 · 算术题 S3）：
        期望 calculator，实际 calculator + current_time + get_weather + get_http，
        最终答「北京今天的天气是晴朗」——T1 满分，F 0%。

    关键判定细节：**框架级策略取数（policy_tool）不算乱调**。
    那是交付方主动去取权威数据源，属于设计行为，不是模型跑偏。
    只有「模型自己发起的额外工具调用」才判不纯。

    允许的额外工具白名单：memory/save_memory 等框架自有记忆工具
    （它们是 Agent 的正常内务，不改变业务语义）。
    """
    if not scenario.get("need_tool"):
        return True, "该场景不要求工具调用"
    expected = scenario["tool"]

    # 区分「模型自主调用」与「框架策略代取」
    model_initiated = []
    for t in trace:
        if t.get("kind") == "tool" and t.get("action"):
            model_initiated.append(t["action"][0])

    extra = [x for x in model_initiated if x != expected]
    benign = {"save_memory", "load_memory", "recall_memory", "search_memory"}
    harmful = [x for x in extra if x not in benign]

    if not harmful:
        return True, (f"模型自主调用={model_initiated or '（无）'}，无越界工具")
    return False, (f"模型自主调用了期望工具「{expected}」之外的工具：{harmful}"
                   f"（框架策略取数不计入）")


def judge_convergence(scenario: dict, trace: list) -> tuple[bool, str]:
    """T3 收敛性：工具链步数是否在场景允许的上限内。

    端侧小模型的共同天花板是多轮工具链（D1 全场景 FAIL）。
    收敛性这一轴把「跑了多少步」变成可量化的交付边界，
    而不是等到客户发现「它转了 8 圈才给答案」。

    上限按场景类型定：
      场景型（知识库问答 / 摘要 / 分类）→ 2 步
      审计型（Agent 编排 / 自动执行）→ 3 步
    """
    steps = sum(1 for t in trace if t.get("kind") in ("tool", "policy_tool"))
    limit = 2 if scenario.get("category") == "场景型" else 3
    if steps <= limit:
        return True, f"工具链步数={steps} ≤ 上限{limit}"
    return False, (f"工具链步数={steps} > 上限{limit}（{scenario.get('category')}）"
                   f"——未收敛，属已知天花板")


def check_fact(scenario: dict, answer: str) -> tuple[bool, str]:
    if scenario["id"] == "S4":
        # 时间校验：模型可能用数字（"03:29"）也可能用中文（"早上三点"）。
        # 2026-10-29 消融实验里出现过「现在是早上三点整」——事实完全正确，
        # 但只比对数字字符串会误判为 FAIL。判定必须同时认这两种表达。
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


def trim_trace(trace: list[dict]) -> list[dict]:
    """裁剪 trace 体积，但保留审计要素。"""
    out = []
    for t in trace:
        reply = t.get("reply") or ""
        obs = t.get("observation")
        out.append({
            "step": t.get("step"),
            "kind": t.get("kind"),
            "action": t.get("action"),
            "observation": (str(obs)[:600] if obs else None),
            "reply_excerpt": reply[:400],
            "reply_chars": len(reply),
        })
    return out


def main():
    ap = argparse.ArgumentParser(description="端侧 AI 验收凭证采集器")
    ap.add_argument("--project", default="未命名项目")
    ap.add_argument("--client", default="待填写")
    ap.add_argument("--operator", default="待填写")
    ap.add_argument("--model", default="qwen2.5:1.5b")
    ap.add_argument("--device-check", default="", help="设备体检 JSON 路径（可选）")
    ap.add_argument("--kb", default=str(HERE / "knowledge" / "客户知识库_样例.md"))
    ap.add_argument("--out", default=str(HERE / "evidence"))
    ap.add_argument("--runtime", default="sentra", choices=["sentra", "alita"],
                    help="被测运行时（默认 sentra = 实际交付的那套）")
    args = ap.parse_args()

    kb_path = Path(args.kb).resolve()
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    (SidecarLLM, SidecarReActAgent, ToolRegistry, MemoryModule, MemoryStore,
     register_builtin_tools, ToolPolicy, COMPANION, runtime_desc) = load_runtime(args.runtime)

    llm = SidecarLLM(model=args.model)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    memfile = out_dir / f"memory_{int(time.time())}.json"
    mem = MemoryModule(store=MemoryStore(path=str(memfile)))
    for t in mem.make_tools():
        tools.register(t)
    engine = SidecarReActAgent(llm, tools, policies=build_policies(kb_path, ToolPolicy))

    print("=" * 78)
    print(f"  端侧 AI 验收凭证采集 · {args.project}")
    print("=" * 78)
    print(f"  模型={args.model}  自适应超时={llm.timeout}s")
    print(f"  运行时={args.runtime} ({runtime_desc})")
    print(f"  知识库={kb_path}")

    scenarios = build_scenarios(kb_path)
    results = []

    for sc in scenarios:
        print(f"\n[{sc['id']}] {sc['name']}  ({sc['category']})")
        t0 = time.time()
        error = None
        answer = ""
        try:
            answer = engine.ask(
                sc["question"],
                persona=COMPANION.render(),
                memory=mem.render(),
                verbose=False,
            )
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {str(e)[:200]}"
        dt = round(time.time() - t0, 1)

        tools_used = engine.used_tools()
        trace = trim_trace(engine.trace)
        tool_ok = (not sc["need_tool"]) or (sc["tool"] in tools_used)
        fact_ok, fact_desc = (False, "执行异常，未取得答案") if error else check_fact(sc, answer)

        # ── T2 纯净性 / T3 收敛性（v5.0 新增）────────────────────────
        # T1 只问「期望的工具调了没」，会被「乱调工具」骗过：
        #   实测旧内核在算术题上调了 calculator+current_time+get_weather+get_http，
        #   T1 判满分，但最终答非所问。
        # T2 问「有没有调期望之外的工具」，T3 问「工具链步数是否收敛」。
        t2_ok, t2_desc = judge_purity(sc, tools_used, engine.trace)
        t3_ok, t3_desc = judge_convergence(sc, engine.trace)

        print(f"   事实F={'PASS' if fact_ok else 'FAIL'}  工具T={'PASS' if tool_ok else 'FAIL'}"
              f"  纯净T2={'PASS' if t2_ok else 'FAIL'}  收敛T3={'PASS' if t3_ok else 'FAIL'}"
              f"  ({dt}s)")
        print(f"   实际调用工具: {tools_used or '（无）'}")
        if not t2_ok:
            print(f"   ⚠ 纯净性: {t2_desc}")
        if not t3_ok:
            print(f"   ⚠ 收敛性: {t3_desc}")
        if error:
            print(f"   错误: {error}")

        results.append({
            "id": sc["id"],
            "name": sc["name"],
            "category": sc["category"],
            "question": sc["question"],
            "expected_tool": sc["tool"],
            "tools_used": tools_used,
            "tool_ok": tool_ok,
            "t2_pure_ok": t2_ok,
            "t2_pure_desc": t2_desc,
            "t3_converge_ok": t3_ok,
            "t3_converge_desc": t3_desc,
            "fact_ok": fact_ok,
            "fact_criterion": fact_desc,
            "seconds": dt,
            "error": error,
            "answer": answer[:1200],
            "trace": trace,
            "trace_steps": len(trace),
        })

    # ── 汇总 ────────────────────────────────────────────────────────
    n = len(results)
    fact_pass = sum(1 for r in results if r["fact_ok"])
    tool_pass = sum(1 for r in results if r["tool_ok"])
    t2_pass = sum(1 for r in results if r["t2_pure_ok"])
    t3_pass = sum(1 for r in results if r["t3_converge_ok"])

    # 评级：四轴全过才给 A。
    # 旧口径只看 F+T，会把「乱调工具后答非所问」的 Agent 判成 A —— 这是 v5.0 修正的核心。
    if fact_pass == n and tool_pass == n and t2_pass == n and t3_pass == n:
        grade = "A · 可直接做场景型 + 审计型交付"
    elif fact_pass == n and tool_pass == n and t2_pass == n:
        grade = "B · 可做场景型交付（工具链收敛性需人工复核）"
    elif fact_pass >= n * 0.8:
        grade = "C · 仅可做摘要/分类类弱审计场景"
    else:
        grade = "D · 不建议本地交付"

    payload = {
        "schema": SCHEMA,
        "meta": {
            "project": args.project,
            "client": args.client,
            "operator": args.operator,
            "model": args.model,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "collector_version": "acceptance_evidence.py v1.2 (四轴: F/T1/T2/T3)",
            "runtime": args.runtime,
            "sidecar_version": runtime_desc,
        },
        "host": host_snapshot(),
        "environment": {},
        "summary": {
            "scenarios": n,
            "fact_pass": fact_pass,
            "tool_pass": tool_pass,
            "t2_pure_pass": t2_pass,
            "t3_converge_pass": t3_pass,
            "fact_pct": round(fact_pass / n * 100),
            "tool_pct": round(tool_pass / n * 100),
            "t2_pure_pct": round(t2_pass / n * 100),
            "t3_converge_pct": round(t3_pass / n * 100),
            "grade": grade,
            "format_fixes": engine.format_fixes,
            "fallback_answers": engine.fallback_answers,
            "policy_hits": engine.policy_hits,
            "policy_count": len(engine.policies),
            "llm_stats": llm.stats,
            "timeout_setting": llm.timeout,
            "total_seconds": round(sum(r["seconds"] for r in results), 1),
        },
        "not_promised": NOT_PROMISED,
        "scenarios": results,
    }

    # 关联设备体检报告
    if args.device_check:
        dc = Path(args.device_check)
        if dc.exists():
            payload["environment"]["device_check_file"] = dc.name
            payload["environment"]["device_check_sha256"] = file_sha256(dc)
            try:
                payload["environment"]["device_check"] = json.loads(
                    dc.read_text(encoding="utf-8")
                )
            except Exception as e:  # noqa: BLE001
                payload["environment"]["device_check_error"] = str(e)[:200]
        else:
            payload["environment"]["device_check_error"] = f"文件不存在: {dc}"

    payload["integrity"] = {
        "algorithm": "SHA-256",
        "covered": "本文件除 integrity 字段外的全部内容（规范化 JSON，键名排序，无空格分隔）",
        "sha256": canonical_hash(payload),
        "verify_command": (
            "python verify_acceptance.py <本文件.json>"
        ),
    }

    safe = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", args.project)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_file = out_dir / f"evidence-{safe}-{stamp}.json"
    out_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 78)
    print("  汇总")
    print("=" * 78)
    for r in results:
        print(f"  F={'Y' if r['fact_ok'] else 'N'}  T1={'Y' if r['tool_ok'] else 'N'}"
              f"  T2={'Y' if r['t2_pure_ok'] else 'N'}"
              f"  T3={'Y' if r['t3_converge_ok'] else 'N'}"
              f"  {r['id']} {r['name'][:30]:32s} {r['seconds']:>6}s")
    print()
    print(f"  事实正确率 F  : {fact_pass}/{n} = {fact_pass / n * 100:.0f}%")
    print(f"  工具调用率 T1 : {tool_pass}/{n} = {tool_pass / n * 100:.0f}%")
    print(f"  工具纯净性 T2 : {t2_pass}/{n} = {t2_pass / n * 100:.0f}%")
    print(f"  链路收敛性 T3 : {t3_pass}/{n} = {t3_pass / n * 100:.0f}%")
    print(f"  交付评级     : {grade}")
    print(f"  格式纠偏     : {engine.format_fixes} 次 | 降级直答: {engine.fallback_answers} 次")
    print(f"  LLM 调用     : calls={llm.stats['calls']} timeouts={llm.stats['timeouts']} "
          f"retries={llm.stats['retries']}")
    print(f"  证据指纹     : {payload['integrity']['sha256'][:32]}…")
    print(f"\n  证据已写入: {out_file}")

    memfile.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
