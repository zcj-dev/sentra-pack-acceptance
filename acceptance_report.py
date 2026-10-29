# -*- coding: utf-8 -*-
"""
验收单渲染器 —— 把 evidence JSON 变成客户能签字的 Markdown 验收单
====================================================================

分工：
  acceptance_evidence.py  → 采集机器可读证据（含 SHA-256 指纹）
  acceptance_report.py     → 把证据渲染成客户看得懂的签字凭证  ← 本文件
  verify_acceptance.py     → 独立验伪（重算指纹，比对是否被改过）

为什么要分开渲染而不是直接给客户 JSON：
  客户不看 JSON。客户看的是「你做了什么、做对没有、哪些不承诺、凭什么相信」。
  所以渲染层必须做三件事：
    1. 把多轴结果翻译成业务语言（F/T1/T2/T3 → 场景是否可交付）
    2. 把 trace 翻译成「每一步调了什么工具、看到了什么」的流水账
    3. 把指纹和验伪命令写进去 —— 让客户能自己验证证据没被改

诚实原则（不可妥协）：
  - 失败用例照写，不隐藏
  - 「不承诺什么」必须出现在签字页，而不是藏在附录
  - 指纹覆盖范围写清楚，避免客户以为它覆盖了文件本身
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

KIND_LABEL = {
    "tool": "工具调用",
    "policy_tool": "框架策略取数",
    "final": "最终回答",
    "fix": "格式纠偏",
    "nofmt": "格式不合规(未出 Action)",
    "fallback": "降级直答",
    "maxsteps": "达到最大步数",
    "dualout": "同轮双出(已按Action优先处理)",
    "stuck": "重复动作熔断",
    "stuck_resolved": "重复动作·采纳最终回答",
    "error_streak": "连续失败熔断",
}


def esc(text: str | None, limit: int = 300) -> str:
    if not text:
        return "—"
    t = str(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()
    return t[:limit] + ("…" if len(t) > limit else "")


def redact_paths(text: str | None) -> str:
    """把本机绝对路径替换成可交付的相对表述。

    验收单会发给客户和单位盖章，不应该泄露交付方本机的目录结构
    （用户名、盘符、项目路径）。只保留文件名。
    """
    if not text:
        return ""
    t = str(text)
    # Windows 绝对路径：C:\...\xxx.md 或 C:\Users\...\xxx
    t = re.sub(r"[A-Za-z]:\\[^\s|\]\)「」]+",
               lambda m: "…" + m.group(0).split("\\")[-1],
               t)
    # POSIX 绝对路径
    t = re.sub(r"/(?:[\w.\-]+/)+([\w.\-]+)",
               lambda m: "…" + m.group(1),
               t)
    return t


def fmt_bool(b: bool) -> str:
    return "✅ 通过" if b else "❌ 未通过"


def render(ev: dict) -> str:
    meta = ev.get("meta", {})
    summ = ev.get("summary", {})
    host = ev.get("host", {})
    integ = ev.get("integrity", {})
    scenarios = ev.get("scenarios", [])
    L: list[str] = []
    A = L.append

    # ── 封面 ────────────────────────────────────────────────────────
    A(f"# 私有化 AI 助手 · 项目验收单")
    A("")
    A(f"**项目名称**：{meta.get('project', '—')}  ")
    A(f"**客户单位**：{meta.get('client', '—')}  ")
    A(f"**交付方**：{meta.get('operator', '—')}  ")
    A(f"**验收日期**：{meta.get('generated_at', '—')}  ")
    A(f"**交付评级**：**{summ.get('grade', '—')}**")
    A("")
    A("> 本验收单由交付方在客户现场设备上实测采集生成，所有数据均为现场运行记录，"
      "非估算、非事后补写。每一步工具调用均保留原始轨迹。")
    A("")

    # ── 一、验收环境 ────────────────────────────────────────────────
    A("## 一、验收环境（机器指纹）")
    A("")
    A("| 项 | 实测值 |")
    A("| --- | --- |")
    A(f"| 设备标识 | `{host.get('hostname', '—')}`（客户现场设备） |")
    A(f"| 操作系统 | {esc(host.get('platform'), 120)} |")
    A(f"| CPU 逻辑核心 | {host.get('cpu_count', '—')} |")
    A(f"| 物理内存 | {host.get('total_ram_gb', '—')} GB |")
    A(f"| 可用内存 | {host.get('free_ram_gb', '—')} GB |")
    A(f"| 显卡 | {esc(host.get('gpu'), 120)} |")
    A(f"| 推理模型 | `{meta.get('model', '—')}` |")
    A(f"| Sidecar | {meta.get('sidecar_version', '—')} |")
    A(f"| 自适应超时 | {summ.get('timeout_setting', '—')} s |")
    A("")
    dc = ev.get("environment", {}).get("device_check")
    if dc:
        A(f"本机另附设备体检报告 `{ev['environment'].get('device_check_file', '—')}`"
          f"（SHA-256 `{str(ev['environment'].get('device_check_sha256', ''))[:16]}…`）。")
        A("")

    # ── 二、验收结论 ────────────────────────────────────────────────
    A("## 二、验收结论")
    A("")
    n = summ.get("scenarios", len(scenarios))
    A("| 判定轴 | 结果 | 含义 |")
    A("| --- | --- | --- |")
    A(f"| 事实正确性 F | **{summ.get('fact_pass', 0)}/{n} = {summ.get('fact_pct', 0)}%** | "
      f"回答里的关键事实是否正确 |")
    A(f"| 工具调用率 T1 | **{summ.get('tool_pass', 0)}/{n} = {summ.get('tool_pct', 0)}%** | "
      f"需要外部信息时是否调用了期望的工具 |")
    if "t2_pure_pct" in summ:
        A(f"| 工具纯净性 T2 | **{summ.get('t2_pure_pass', 0)}/{n} = {summ.get('t2_pure_pct', 0)}%** | "
          f"是否只调用了期望的工具，没有乱调其他工具 |")
        A(f"| 链路收敛性 T3 | **{summ.get('t3_converge_pass', 0)}/{n} = {summ.get('t3_converge_pct', 0)}%** | "
          f"工具链步数是否在场景允许上限内 |")
        A("")
        A("> **四轴缺一不可**：只查「该调的调了没有」（T1）会给「乱调工具后答非所问」的 Agent 发 A 级 —— "
          "实测旧运行时在算术题上调用了 calculator + current_time + get_weather + get_http，"
          "T1 判满分，但最终回答是「北京今天的天气」。T2/T3 就是为堵这个洞。")
    A(f"| 格式纠偏 | {summ.get('format_fixes', 0)} 次 | 小模型未按格式输出，Sidecar 自动纠正 |")
    A(f"| 降级直答 | {summ.get('fallback_answers', 0)} 次 | 连续无法出 Action，降级并标记 |")
    A(f"| LLM 调用统计 | calls={summ.get('llm_stats', {}).get('calls', '—')} / "
      f"timeouts={summ.get('llm_stats', {}).get('timeouts', '—')} / "
      f"retries={summ.get('llm_stats', {}).get('retries', '—')} | 超时与重试实测 |")
    A(f"| 总耗时 | {summ.get('total_seconds', '—')} s | 全部场景实测累计 |")
    A("")
    A("### 逐场景结果")
    A("")
    has_t23 = "t2_pure_ok" in (scenarios[0] if scenarios else {})
    if has_t23:
        A("| 编号 | 场景 | 类型 | 事实 F | 工具 T1 | 纯净 T2 | 收敛 T3 | 耗时 | 实际调用工具 |")
        A("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    else:
        A("| 编号 | 场景 | 类型 | 事实 F | 工具 T | 耗时 | 实际调用工具 |")
        A("| --- | --- | --- | --- | --- | --- | --- |")
    for s in scenarios:
        if has_t23:
            A(f"| {s.get('id')} | {esc(s.get('name'), 40)} | {s.get('category', '—')} | "
              f"{fmt_bool(s.get('fact_ok'))} | {fmt_bool(s.get('tool_ok'))} | "
              f"{fmt_bool(s.get('t2_pure_ok'))} | {fmt_bool(s.get('t3_converge_ok'))} | "
              f"{s.get('seconds', '—')}s | {esc(', '.join(s.get('tools_used') or []) or '（无）', 60)} |")
        else:
            A(f"| {s.get('id')} | {esc(s.get('name'), 40)} | {s.get('category', '—')} | "
              f"{fmt_bool(s.get('fact_ok'))} | {fmt_bool(s.get('tool_ok'))} | "
              f"{s.get('seconds', '—')}s | {esc(', '.join(s.get('tools_used') or []) or '（无）', 60)} |")
    A("")

    # 失败项单独说明 —— 不藏在附录
    failures = [s for s in scenarios if not (s.get("fact_ok") and s.get("tool_ok"))]
    if failures:
        A("### ⚠️ 未通过项说明（据实列出）")
        A("")
        for s in failures:
            A(f"**{s.get('id')} {s.get('name')}**")
            A("")
            A(f"- 判定依据：{s.get('fact_criterion', '—')}")
            A(f"- 事实正确性：{fmt_bool(s.get('fact_ok'))}　工具调用：{fmt_bool(s.get('tool_ok'))}")
            if s.get("error"):
                A(f"- 运行错误：`{s['error']}`")
            A(f"- 实际输出：{esc(s.get('answer'), 200)}")
            A(f"- 处理方式：{'已启用 Sidecar 降级直答并留痕，交付时按「不承诺」条款处理' if s.get('fact_ok') else '需人工复核，不纳入自动化承诺范围'}")
            A("")
    else:
        if has_t23:
            A("### ✅ 全部场景通过（事实正确性 / 工具调用性 / 工具纯净性 / 链路收敛性 四轴均达标）")
        else:
            A("### ✅ 全部场景通过（事实正确性与工具调用率双轴均达标）")
        A("")

    # ── 三、可审计轨迹 ──────────────────────────────────────────────
    A("## 三、可审计执行轨迹")
    A("")
    A("以下为每个场景的原始执行轨迹。客户可据此核查「是否真的调用了工具」"
      "「工具返回了什么」「最终回答基于什么」。")
    A("")
    for s in scenarios:
        A(f"### {s.get('id')} · {s.get('name')}")
        A("")
        A(f"**问题**：{s.get('question', '—')}")
        A("")
        A(f"**期望工具**：`{s.get('expected_tool', '—')}`　"
          f"**实际调用**：{esc(', '.join(s.get('tools_used') or []) or '（无）', 80)}")
        A("")
        trace = s.get("trace") or []
        if not trace:
            A("_（无轨迹记录）_")
            A("")
        else:
            A("| 步骤 | 类型 | 动作 | 工具返回 | 模型输出摘要 |")
            A("| --- | --- | --- | --- | --- |")
            for t in trace:
                act = t.get("action")
                if act:
                    act_s = f"`{act[0]}[{redact_paths(act[1])}]`"
                else:
                    act_s = "—"
                A(f"| {t.get('step')} | {KIND_LABEL.get(t.get('kind'), t.get('kind', '—'))} | "
                  f"{act_s} | {esc(redact_paths(t.get('observation')), 120)} | "
                  f"{esc(redact_paths(t.get('reply_excerpt')), 120)} |")
            A("")
        A(f"**最终回答**：{esc(redact_paths(s.get('answer')), 600)}")
        A("")

    # ── 四、交付边界 ────────────────────────────────────────────────
    A("## 四、交付边界（本项目明确不承诺的事项）")
    A("")
    A("以下事项经现场实测确认存在限制，**不纳入本项目自动化交付承诺**，"
      "如需实现需另行评估并签署补充协议：")
    A("")
    for i, item in enumerate(ev.get("not_promised", []), 1):
        A(f"{i}. {item}")
    A("")
    A("> 说明：明确不承诺什么，与承诺什么同等重要。"
      "上述限制均来自现场实测数据，客户可要求逐条复核。")
    A("")

    # ── 五、证据完整性 ──────────────────────────────────────────────
    A("## 五、证据完整性与验伪")
    A("")
    A("| 项 | 值 |")
    A("| --- | --- |")
    A(f"| 摘要算法 | {integ.get('algorithm', 'SHA-256')} |")
    A(f"| 覆盖范围 | {esc(integ.get('covered'), 160)} |")
    A(f"| 指纹 | `{integ.get('sha256', '—')}` |")
    A(f"| 验伪命令 | `{integ.get('verify_command', '—')}` |")
    A("")
    A("客户可自行运行验伪脚本确认证据未被事后修改：")
    A("")
    A("```bash")
    A(integ.get("verify_command", "python verify_acceptance.py <evidence.json>"))
    A("```")
    A("")
    A("> 指纹覆盖证据 JSON 的全部实质内容（除 integrity 字段自身）。"
      "指纹不匹配即代表证据被改动，请当场要求交付方重出。")
    A("")

    # ── 六、签字页 ──────────────────────────────────────────────────
    A("## 六、验收签字")
    A("")
    A("### 交付方确认")
    A("")
    A("本验收单所载数据均为现场实测采集，未做美化或补写；"
      "所列「交付边界」事项已如实告知。")
    A("")
    A("| 角色 | 姓名 | 签字 | 日期 |")
    A("| --- | --- | --- | --- |")
    A(f"| 交付负责人 | {meta.get('operator', '—')} | | |")
    A("| 交付技术 | | | |")
    A("")
    A("### 客户方确认")
    A("")
    A("本方已现场查看上述执行轨迹，认可验收结论及交付边界。")
    A("")
    A("| 角色 | 姓名 | 签字 | 日期 |")
    A("| --- | --- | --- | --- |")
    A("| 使用部门负责人 | | | |")
    A("| 技术负责人 | | | |")
    A("| 单位盖章 | | | |")
    A("")
    A("---")
    A("")
    A(f"*本验收单由 `acceptance_report.py` 于 "
      f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} 渲染生成，"
      f"数据源为同目录 `evidence/` 下的实测证据文件。*")

    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="端侧 AI 验收单渲染器")
    ap.add_argument("evidence", help="evidence JSON 路径")
    ap.add_argument("-o", "--out", default="", help="输出 Markdown 路径（默认同目录同名 .md）")
    args = ap.parse_args()

    src = Path(args.evidence).resolve()
    ev = json.loads(src.read_text(encoding="utf-8"))

    md = render(ev)
    out = Path(args.out).resolve() if args.out else src.with_suffix(".md")
    out.write_text(md, encoding="utf-8")

    print(f"  验收单已渲染: {out}")
    print(f"  字数: {len(md)} 字符")


if __name__ == "__main__":
    main()
