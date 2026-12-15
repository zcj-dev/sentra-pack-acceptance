# 端侧 AI 私有化交付包 · 验收凭证 v1.2

[![GitHub release](https://img.shields.io/github/v/release/zcj-dev/sentra-pack-acceptance)](https://github.com/zcj-dev/sentra-pack-acceptance/releases)
[![CI](https://github.com/zcj-dev/sentra-pack-acceptance/actions/workflows/ci.yml/badge.svg)](https://github.com/zcj-dev/sentra-pack-acceptance/actions/workflows/ci.yml)
[![Secret Scan](https://github.com/zcj-dev/sentra-pack-acceptance/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/zcj-dev/sentra-pack-acceptance/actions/workflows/secret-scan.yml)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![python](https://img.shields.io/badge/python-3.10%2B-blue)

> **这个包解决一个问题**：客户问「你怎么证明它真的调了工具、真的做对了？」
> 答不上来，就拿不到验收单；拿不到验收单，就没有第一张带签字的凭证。

---

## 0. 三十秒上手

```powershell
# 1) 采集证据（客户现场跑，4 个真实业务场景）
python acceptance_evidence.py --project "某某项目" --client "某某公司" --operator "你的名字" --runtime sentra

# 2) 渲染验收单（客户签字的 Markdown）
python acceptance_report.py evidence\evidence-xxx.json

# 3) 客户自行验伪（确认证据没被改过）
python verify_acceptance.py evidence\evidence-xxx.json
```

三条命令产出三样东西：**机器可读证据 → 客户签字验收单 → 独立验伪工具**。

---

## 0.1 ⚠️ 交付前必读：两条会让验收失效的坑

### 坑一：验收对象 ≠ 交付对象

**验收脚本必须显式指定 `--runtime`**，验的必须是你**真正要交给客户的那套运行时**。

历史上出过一次事故：内核已从 `alita-main/` 改名为 `sentra/`，
Sidecar 也从 v2（25KB）换成 v3（41KB），
但验收脚本仍硬编码旧路径 —— 结果是**你给自己签的验收单，验的不是你打算交付的那个东西**。
客户签字那一刻，交付物还没被测过。

| `--runtime` | 对应运行时 | 说明 |
|---|---|---|
| `sentra`（默认） | `sentra/sentra/core/sidecar.py` v3 | **当前实际交付物** |
| `alita` | `alita-main/` + 根目录 `alita_sidecar.py` v2 | 历史版本，仅供对照 |

实际运行时版本会如实写进证据的 `meta.sidecar_version`，客户看得到。

### 坑二：端侧验收可能悄悄跑在云端

`Config.LLM_BASE_URL` 是**类属性**，在**模块 import 时一次性求值**：

```python
class Config:
    LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
```

所以**环境变量必须在 import 内核之前设好**。若先 import 再 setenv，
内核会捕获默认的云端地址，**「端侧验收」变成「云端连通性测试」**，
你却拿着一份云端跑出来的验收单去跟客户说「数据不出机」。

本包已做三重加固：

1. 环境变量前移到 import 之前
2. 装载运行时后**断言** `Config.LLM_BASE_URL` 必须含 `127.0.0.1:11434`，否则直接中止
3. 清除残留的 `LLM_MODEL`，避免云端模型名覆盖本地模型名

> 你不需要信任脚本的作者，只需要看它有没有这条断言。

---

## 1. 目录结构

```plain
交付包_端侧AI验收_v1.0/
├── acceptance_evidence.py     证据采集器（跑场景 · 判双轴 · 算指纹）
├── acceptance_report.py       验收单渲染器（证据 → 客户签字的 Markdown）
├── verify_acceptance.py       验伪脚本（客户侧独立校验完整性）
├── ablation_sidecar_v3.py     消融实验（量化每项框架修复值多少百分点）
├── knowledge/
│   └── 客户知识库_样例.md      私有知识库样例（交付时替换为客户文档）
└── evidence/
    ├── evidence-<项目>-<时间戳>.json   机器可读证据（含 SHA-256 指纹）
    └── evidence-<项目>-<时间戳>.md     渲染出的验收单
```

---

## 2. 核心机制：四轴判定（F / T1 / T2 / T3）

| 轴 | 判定什么 | 为什么不能只看一个 |
| --- | --- | --- |
| **F 事实正确性** | 回答里的关键事实对不对 | 7B 会算对 27 但不调工具；1.5B 会调工具但把 2026 年说成 2023 年 |
| **T1 工具调用性** | 需要外部信息时是否真的调了工具 | 答案对了不代表过程合规 —— 生产环境必须能区分「蒙对」和「做对」 |
| **T2 工具纯净性** | 有没有调用期望工具之外的工具 | T1 会被「乱调工具」骗过 —— 只查「该调的调了没有」会漏掉跑偏 |
| **T3 链路收敛性** | 工具链步数是否在场景允许上限内 | 端侧小模型的多轮工具链天花板必须变成可量化边界，而不是客户自己发现 |

业务门槛按场景定：

| 场景类型 | F | T1 | T2 | T3 |
| --- | --- | --- | --- | --- |
| 场景型（知识库问答 / 摘要 / 分类） | 100% | 可人工兜底 | 100% | ≤ 2 步 |
| 审计型（Agent 编排 / 自动执行） | 100% | 100% | 100% | ≤ 3 步 |

交付评级规则（四轴全过才给 A）：

| 条件 | 评级 |
| --- | --- |
| F + T1 + T2 + T3 全过 | **A · 可直接做场景型 + 审计型交付** |
| F + T1 + T2 过，T3 未过 | B · 可做场景型交付（工具链收敛性需人工复核） |
| F ≥ 80% | C · 仅可做摘要/分类类弱审计场景 |
| 其他 | D · 不建议本地交付 |

### 2.1 T2 纯净性：为什么「调了工具」不等于「调对了工具」

**T1 只检查「期望的工具有没有出现」，不检查「有没有乱调其他工具」。**

实测反例（旧内核 v2 · 算术题 S3）：

```
期望工具：calculator
实际调用：calculator, current_time, get_weather, get_http
最终回答：北京今天的天气是晴朗，温度大约在18°C到26°C之间……
```

**T1 判满分，F 判 0%** —— 问的是 `3*(4+5)`，答的是北京天气。

| 轴 | 含义 | 状态 |
|---|---|---|
| F 事实正确性 | 回答里的关键事实对不对 | ✅ 已实现 |
| T1 调用性 | 期望的工具有没有被调用 | ✅ 已实现 |
| **T2 纯净性** | **有没有调用期望工具之外的工具** | ✅ **已实现** |
| **T3 收敛性** | **工具链步数是否在场景允许上限内** | ✅ **已实现** |

**T2 的判定细节（重要）**：框架级策略取数（`policy_tool`）**不算乱调** ——
那是交付方主动去取权威数据源，属于设计行为，不是模型跑偏。
只有「模型自己发起的额外工具调用」才判不纯。
记忆类工具（`save_memory` / `recall_memory` 等）计入白名单，
因为那是 Agent 的正常内务，不改变业务语义。

> **一句话**：只查「该调的调了没有」的验收单，会给一个跑偏的 Agent 发 A 级。
> 客户是在为一个「会乱调工具、最后答非所问」的东西付钱。
> 四轴齐备，是这份验收单敢写进合同的前提。

---

## 3. 证据里有什么

```jsonc
{
  "schema": "alita-acceptance-evidence/v1.0",
  "meta":   { "project": "...", "client": "...", "model": "qwen2.5:1.5b", ... },
  "host":   { "cpu_count": 12, "total_ram_gb": 15.81, "gpu": "RTX 3060 Laptop 6144 MiB" },
  "summary": { "fact_pct": 100, "tool_pct": 100, "grade": "A · 可直接做场景型 + 审计型交付" },
  "not_promised": [ "...4 条明确不承诺的事项..." ],
  "scenarios": [
    {
      "id": "S1", "fact_ok": true, "tool_ok": true,
      "tools_used": ["read_file"],
      "answer": "示例精密五金的质保期是自签收之日起 180 天 内…",
      "trace": [ { "step": 0, "kind": "policy_tool", "action": ["read_file", "..."],
                   "observation": "# 示例精密五金 · 私有化知识库…" }, ... ]
    }
  ],
  "integrity": { "algorithm": "SHA-256", "sha256": "6e27…", "verify_command": "..." }
}
```

**关键设计**：失败用例照样写进证据。交付方敢把失败项和「不承诺什么」一起放进给客户签字的文档，客户才敢签。

---

## 4. 完整性验伪

证据的 `integrity.sha256` 是对「除 integrity 外全部内容」做规范化 JSON（键名排序、无空格）后的 SHA-256。

客户一条命令即可验证：

```powershell
python verify_acceptance.py evidence\evidence-xxx.json
```

| 输出 | 含义 |
| --- | --- |
| `[PASS] 指纹一致` | 证据未被改动 |
| `[FAIL] 指纹不一致` + 退出码 1 | 证据被修改过，当场要求重出 |

> 指纹覆盖证据 JSON 的全部实质内容，但**不覆盖文件本身**（文件可被重命名/移动）。
> 这一点在验收单里也写明了 —— 不夸大自己的保障范围。

### 4.1 验伪工具必须被反向测试（已实测）

**一个从不被篡改测试过的验伪工具，等于没有验伪工具。**

本包已实测篡改检测（2026-10-29）：

```powershell
# 篡改 summary.fact_pct 与 S1 的 answer
python verify_acceptance.py tampered_evidence.json
```

```
记录指纹：6f4b21a5c96ee2c83369dc8c17a7f6db...
重算指纹：6c84d400e934c71b42e7ad8338aaffa7...

[FAIL] 指纹不一致 —— 证据内容与采集时记录不符，文件已被修改。
退出码 = 1
```

**每次发布本包前，请重复这个测试，并确认退出码为 1。**

---

## 5. 端侧适配层 Sidecar v3（本轮四次框架级修复）

2026-10-29 验收实测发现：端侧 Agent 失败的主因不是模型能力不足，而是**框架缺陷**。本轮修复五项：

| # | 修复 | 现象 | 机制 |
| --- | --- | --- | --- |
| ① | **Action 优先于 Final Answer** | 模型同轮输出 `Action:` + `Final Answer:` 时，Action 被丢弃、工具从未执行 | Action 是显式调用意图，比同轮顺手写的答案可靠 |
| ② | **重复动作熔断** | 修复①的副作用：小模型每轮重复输出 Action → 永不终止 | 已见过同一 observation 仍要求同一动作 → 判定打转 |
| ③ | **连续失败熔断** | 工具报错后小模型原地打转到 maxsteps | 连续 2 次观测失败 → 熔断并升级为明确业务提示 |
| ④ | **框架级工具策略** | 1.5B 无法可靠自主发起正确工具调用（S1 调 save_memory、S4 完全不调） | 交付方知道权威数据源 → 框架去取 → 注入「本地权威数据」 |
| ⑤ | **策略命中后锁定工具** | 模型拿到权威数据后仍多调一次 search_web → 失败 → 熔断 → 把正确答案一起丢掉 | 框架层拦截，强制模型基于已有数据作答 |

**熔断的黄金法则**：熔断的目的是「停止无效循环」，**不是「丢弃已有成果」**。
消融实验一度出现 G4（全开）F=50% < G5（仅策略）F=100% 的反常，
根因就是熔断把模型已写出的正确答案一起丢了。修复后加了 `_best_available_final()` 抢救逻辑。

---

## 6. 消融实验（自己跑出来的对照数据）

```powershell
python ablation_sidecar_v3.py qwen2.5:1.5b --rounds 2
```

> 数据见 `ablation_v3_qwen2.5_1.5b.json`。详见归档文档《端侧 AI 交付实测 · v4.0》。

**没有对照的改进等于没有改进** —— 客户凭什么信你多收这笔钱。

---

## 7. 交付边界（写进每一份验收单）

1. 多轮工具编排（连续 2 轮以上工具链）—— 实测为端侧小模型共同天花板，本方案以 Sidecar 兜底并留审计记录
2. 零配置开箱即用 —— 客户机需先执行一次体检，体检结论决定最终选型
3. 事实正确率不依赖中间件 —— Sidecar 提升的是过程合规与可审计性，答案正确性靠场景收敛 + 人工复核
4. 与公有云大模型的同等推理质量 —— 本方案卖的是数据不出机 + 离线可用 + 一次性买断

> 明确不承诺什么，与承诺什么同等重要。

---

## 8. 前置依赖

| 项 | 要求 |
| --- | --- |
| Python | 3.11+（含 `requests`） |
| Ollama | 已启动，11434 端口可达 |
| 模型 | `qwen2.5:1.5b`（16GB 机器）或 `qwen2.5:7b` |
| SENTRA 运行时 | `sentra/` 目录（与本包同级），含 `sentra/core/sidecar.py` v3 |

> **路径约定**：本包的采集与消融脚本以 `HERE.parent` 为根，向上找 `sentra/` 与 `alita-main/`。
> 交付时请把 **`sentra/` 与本包并列放在同一目录下**，不要把本包塞进 `sentra/` 内部。
>
> 目录形如：
>
> ```plain
> 交付根/
> ├── sentra/                      ← 运行时（必需）
> │   └── sentra/core/sidecar.py   ← v3 Sidecar
> └── 交付包_端侧AI验收_v1.0/      ← 本包
> ```
>
> 仅做对照实验（`--runtime alita` / `--engine alita`）时，才需要额外的 `alita-main/` 目录。

### 8.1 环境变量（端侧硬性要求）

采集脚本会在 import 内核**之前**设置下列变量，并在装载后断言 `LLM_BASE_URL` 含 `127.0.0.1:11434`：

```powershell
$env:LLM_BASE_URL = "http://127.0.0.1:11434/v1"
$env:LLM_API_KEY  = "local"
$env:LLM_MODEL    = "qwen2.5:1.5b"
```

**若这行断言失败，脚本会直接中止而不是产出一份「跑在云端」的验收单。**

---

## 9. 隐私处理

验收单渲染层会自动脱敏本机绝对路径（`C:\Users\demo\...` → `...文件名`），
避免交付方本机目录结构泄露给客户单位。证据 JSON 本身保留完整路径（用于内部审计与验伪），
**对外只发 Markdown 验收单**。

---

## Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Offline, stdlib only. Covers canonical hashing (order-independent, ignores the integrity block) and
the CLI exit codes: intact evidence → `PASS` (0), tampered evidence → `FAIL` (1).
