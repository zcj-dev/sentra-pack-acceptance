# -*- coding: utf-8 -*-
"""
证据验伪脚本 —— 客户侧独立验证证据是否被改动
==================================================

用途：客户拿到验收单后，一条命令确认「这份证据是现场跑出来的，没被改过」。

原理：证据 JSON 里存了 integrity.sha256，是采集时对「除 integrity 外全部内容」
      做规范化 JSON（键名排序、无空格）后的 SHA-256。
      本脚本重新算一遍，比对是否一致。

用法：
    python verify_acceptance.py evidence/evidence-xxx.json
    python verify_acceptance.py evidence/evidence-xxx.json --expect <客户约定的指纹>

退出码：
    0 = 指纹一致，证据未被改动
    1 = 指纹不一致（证据被修改）
    2 = 文件无法读取 / 结构不合法
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path


def canonical_hash(payload: dict) -> str:
    body = {k: v for k, v in payload.items() if k != "integrity"}
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="端侧 AI 验收证据验伪")
    ap.add_argument("evidence", help="evidence JSON 路径")
    ap.add_argument("--expect", default="", help="客户约定的指纹（可选，命中则比对）")
    args = ap.parse_args()

    src = Path(args.evidence)
    if not src.exists():
        print(f"[FAIL] 文件不存在: {src}")
        return 2

    try:
        ev = json.loads(src.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"[FAIL] 文件不是合法 JSON: {e}")
        return 2

    integ = ev.get("integrity")
    if not isinstance(integ, dict) or "sha256" not in integ:
        print("[FAIL] 证据中缺少 integrity.sha256 字段，文件结构不合法")
        return 2

    stored = str(integ["sha256"]).strip().lower()
    actual = canonical_hash(ev)

    print("=" * 66)
    print("  端侧 AI 验收证据 · 完整性校验")
    print("=" * 66)
    print(f"  文件      : {src.name}")
    print(f"  覆盖范围  : {integ.get('covered', '—')}")
    print(f"  记录指纹  : {stored}")
    print(f"  重算指纹  : {actual}")
    print()

    ok = (stored == actual)
    if ok:
        print("  [PASS] 指纹一致 —— 证据内容未被改动。")
    else:
        print("  [FAIL] 指纹不一致 —— 证据内容与采集时记录不符，文件已被修改。")

    if args.expect:
        exp = args.expect.strip().lower()
        match = (exp == actual)
        print(f"  约定指纹  : {exp}")
        print(f"  {'[PASS]' if match else '[FAIL]'} 与约定指纹"
              f"{'一致' if match else '不一致'}")
        ok = ok and match

    print("=" * 66)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
