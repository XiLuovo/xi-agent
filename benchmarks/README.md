# Xi Benchmarks

这里存放 Xi 的可重复 Coding Agent 内部评测基础设施。普通用户仍通过 `xi`
或 `xi -p "任务"` 进行自然语言交互，benchmark 不属于产品 CLI。

## Case 与 Suite

Benchmark Case 是一个独立任务，包含稳定失败的 fixture、自然语言任务、唯一验证命令、
受保护路径、允许改动路径，以及不访问真实 API 的 ScriptedModel 响应。

Runner 会为每个 Case 自动启用证据驱动的完成契约：至少产生一次成功文件改动，并在
最后一次改动后成功运行该 Case 的唯一验证命令。模型若只说“接下来修改并测试”，
Runtime 不会结束，而会把缺失证据反馈给模型继续执行。该约束只影响 Benchmark；普通
产品交互默认仍采用宽松完成语义。

Benchmark Suite 是一个按稳定顺序列出多个 Case 的 manifest。Runner 会为每个 Case
创建全新工作区；某个 Case 失败后仍继续执行后续 Case，最终生成一份聚合结果。

Core Suite 包含五类不同任务：

| Case | 类型 | 预期根因文件 |
| --- | --- | --- |
| `order_total_quantity` | 单文件金额逻辑遗漏数量 | `order_total.py` |
| `boundary_condition` | 分页空输入/整页 off-by-one | `pagination.py` |
| `multi_file_call_chain` | 跨 checkout/pricing/discounts 调用链 | `pricing.py` |
| `exception_handling` | 配置错误被吞掉，异常契约错误 | `settings.py` |
| `api_contract` | 提供方字段名和类型与消费方不一致 | `profile_service.py` |

## 运行命令

不指定目标时仍兼容原行为，运行默认单 Case：

```powershell
.\.venv\Scripts\python.exe benchmarks\run.py --mode scripted
```

显式运行一个 Case：

```powershell
.\.venv\Scripts\python.exe benchmarks\run.py --case order_total_quantity --mode scripted
```

离线确定性运行整个 Core Suite：

```powershell
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode scripted
```

使用真实 OpenAI-compatible 模型运行 Core Suite：

```powershell
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode live
```

选择上下文策略：

```powershell
# 现有基线：模型按需调用 search_code/read_file
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode live --context-strategy search

# 实验策略：首次请求附带受限路径/符号地图，之后仍可按需搜索
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode live --context-strategy repo-map
```

`search` 是默认值，因此旧命令行为不变。公平对比时应保持 Suite、模型、模型参数和
Case 顺序一致，只改变 `--context-strategy`。建议至少重复多轮真实模型运行，避免把一次
采样波动当作策略收益。

## 多轮策略对比

`compare.py` 是 Suite Runner 外的一层编排器。它不会复制 Case 或 Suite 执行逻辑，
而是为每个“轮次 × 策略”创建独立 `--output-root`，调用 `run.py` 并读取该调用唯一的
Suite `result.json`。各轮会轮转首发策略，减少总由同一种策略先运行带来的顺序偏差。

完全离线比较默认两种策略：

```powershell
.\.venv\Scripts\python.exe benchmarks\compare.py --suite core --mode scripted
```

重复三轮真实模型比较：

```powershell
.\.venv\Scripts\python.exe benchmarks\compare.py --suite core --mode live --repeat 3
```

也可以显式指定策略和报告根目录：

```powershell
.\.venv\Scripts\python.exe benchmarks\compare.py `
  --suite core `
  --mode scripted `
  --strategies search repo-map `
  --repeat 2 `
  --output-root .xi\benchmark-comparisons
```

Compare 会为每种策略统计 Case 成功率、整套 Suite 通过率，以及每 Suite 的步骤、工具
调用、prompt/completion/total token、首次上下文字符数和耗时；连续多轮时输出
完成契约拒绝次数、mean、median、min、max 和总体标准差。最终同时生成 `report.json`
和 `report.md`。

某个 Runner 返回非零（例如 Suite 中存在失败 Case）不会中断后续策略，也不会丢失
报告。Compare 的退出码只表示是否成功取得全部调用的 Suite 结果：全部产物可读取时为
0；Runner 未启动、未生成结果或结果损坏时为非零。`scripted` 模式使用固定响应，完全
离线；`live` 会产生真实 API 调用与费用。

`--case` 与 `--suite` 互斥。Live 模式读取项目根目录的 `.env`，可能产生真实
API 调用与费用；Scripted 模式完全离线。

## 执行后端与隔离 A/B

`run.py` 默认继续使用 `local` Executor。也可以只把 Agent 的 `run_command` 切换到
Docker；Case 的 baseline 和最终 verification 仍由宿主机 Python 执行并在结果中明确
标记为 `host`：

```powershell
# 默认本地后端
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode scripted --executor local

# Docker 后端；Core fixture 只依赖标准库，因此可直接使用该镜像
.\.venv\Scripts\python.exe benchmarks\run.py --suite core --mode scripted `
  --executor docker --docker-image python:3.11-slim
```

Docker 条件使用容器内的 `python -m unittest ...`，不会把 Windows 的
`.venv\Scripts\python.exe` 路径传入 Linux 容器。两种条件复用相同 Case、自然语言任务
模板、ScriptedModel 响应模板、Policy 规则、AgentRuntime 和评分逻辑；只有唯一测试命令
占位符会被适配为对应执行环境可运行的等价命令。

`execution.py` 是现有 Runner 外的一层薄编排器，默认对同一个 Core Suite 顺序运行
`local` 与 `docker` 两个独立条件：

```powershell
.\.venv\Scripts\python.exe benchmarks\execution.py --mode scripted --suite core

# 可选：单 Case 或指定镜像/产物根目录
.\.venv\Scripts\python.exe benchmarks\execution.py --mode scripted `
  --case order_total_quantity `
  --docker-image python:3.11-slim `
  --output-root .xi\benchmark-execution
```

编排器不会复制 Case 执行或评分逻辑。它读取每个条件唯一的 `result.json`，校验结果与
Trace 记录的 Executor，生成成功率、Agent/verification 状态、步骤、工具调用、Agent
耗时、包含宿主评分在内的总耗时、Docker 命令失败和 fallback 计数，以及
local→docker 的差值与耗时开销百分比。Runner 非零、结果缺失或 JSON 损坏都会保留为
明确失败；Docker 条件绝不会切换到 local 伪装成功。

```text
.xi/benchmark-execution/core/<experiment-id>/
├── local/                    # 独立 run.py Suite 产物
├── docker/                   # 独立 run.py Suite 产物
├── report.json
└── report.md
```

运行 Docker 条件需要可用的 Docker CLI、Linux daemon、镜像，以及 Windows Docker
Desktop 对当前工作区盘符的 bind mount 权限。`python:3.11-slim` 足以运行当前纯标准库
Core fixture，因此 v1 不维护重复的 Benchmark Dockerfile。报告只比较执行后端，不把
宿主机 baseline/verification 称为容器验证，也不证明 Docker 是绝对安全沙箱。容器默认
断网并受资源限制，但工作区以读写方式挂载，工作区内的 `.env` 或其他凭据文件仍可能
可见。本实验没有独立的环境变量泄露探针，因此不会作“所有宿主环境变量均不可见”的
额外结论。

## 长会话上下文压缩 Case

`long_session_compaction` 是独立于 Core Suite 的长会话研究 Case：fixture 包含一个
发票汇总 Bug、测试、受保护的历史资料和固定 ScriptedModel 轨迹。轨迹会经过
`search_code`、多次 `read_file`（包括较大输出）、`apply_patch` 和唯一测试命令；只允许
修改 `invoice_summary.py`。它不改变 Core Suite 的五个 Case，也不把实验结果混入 Suite。

使用专门编排器比较关闭压缩和两个字符预算：

```powershell
.\.venv\Scripts\python.exe benchmarks\compaction.py --mode scripted
```

编排器为每个条件创建独立工作区，复用 `benchmarks/run.py` 的 Case 执行与评分 seam，
并生成 `report.json`、`report.md` 以及每个条件的 Trace/Workspace 产物：

```text
.xi/benchmark-compaction/long_session_compaction/<experiment-id>/
├── runs/
│   ├── off/
│   ├── budget-1800/
│   └── budget-4200/
├── report.json
└── report.md
```

Runner 与实验报告记录 `context_compactions`、压缩前后字符数、模型请求次数及其
稳定 JSON 字符数（字符预算不是 token 估算），并保留步骤、工具调用、耗时、改动文件和
路径契约。实验只有在关闭条件没有压缩、至少一个预算条件发生实际压缩且所有条件的
Agent/验证/保护路径标准通过时才返回 0；Runner 非零退出不会被静默视为成功。实验是
内部评测基础设施，普通用户仍通过 `xi` 或 `xi -p "任务"` 交互。

## 评分与产物

每个 Case 至少检查：

- `baseline_bug_reproduced`：原始 fixture 的测试稳定失败；
- `agent_completed`：Xi 正常完成任务；
- `verification_passed`：唯一验证命令最终通过；
- `protected_files_unchanged`：测试和规则等受保护文件未变；
- `allowed_changed_paths_respected`：最终文件变化只出现在 manifest 允许范围内。

工作区快照忽略 `__pycache__`、`.pyc` 和 `.pyo`，不会把解释器缓存误算成 Agent
补丁。单 Case 产物保持原布局：

```text
.xi/benchmarks/<case-id>/<run-id>/
├── workspace/
├── trace.jsonl
├── scripted_responses.json   # 仅 scripted
└── result.json
```

Suite 产物采用稳定布局：

```text
.xi/benchmarks/suites/core/<suite-run-id>/
├── cases/
│   ├── order_total_quantity/
│   │   ├── workspace/
│   │   ├── trace.jsonl
│   │   └── result.json
│   └── ...其余 Case
└── result.json                # 成功率、耗时、工具调用和逐 Case 摘要
```

Suite 的 `result.json` 记录上下文策略、总 Case 数、通过/失败数、成功率、总耗时、
汇总工具调用、模型 token 用量，以及每个 Case 的步骤、上下文大小、耗时、改动文件、
失败标准/原因和产物路径。执行后端运行还会记录 `executor`、`docker_image`、Agent 与
baseline/verification 的执行位置、Agent/总耗时、Docker 命令与失败数、`fallback_count`
以及各 Case Trace 实际记录的后端；旧结果缺少这些字段时，读取方仍按 local/零计数兼容。

Compare 产物按一次实验隔离：

```text
.xi/benchmark-comparisons/core/<comparison-id>/
├── runs/
│   ├── round-001/
│   │   ├── 01-search/       # 内含 run.py 的独立 Suite 产物
│   │   └── 02-repo-map/
│   └── ...
├── report.json              # 机器可读原始调用与聚合统计
└── report.md                # 面试/研究记录可直接阅读的对比表
```

## Benchmark v2：定位效率指标

Benchmark v2 在既有 Case/Suite Runner 之上增加可解释的探索成本指标，不改变
AgentRuntime 主循环，也不复制执行或评分逻辑。它默认用同一 Core Suite 的固定
ScriptedModel 响应分别运行 `search` 与 `repo-map`：

```powershell
.\.venv\Scripts\python.exe benchmarks\benchmark_v2.py --mode scripted --suite core --repeat 1
```

也可以指定单 Case、重复次数、执行后端和产物根目录：

```powershell
.\.venv\Scripts\python.exe benchmarks\benchmark_v2.py `
  --case multi_file_call_chain --mode scripted --repeat 2
```

每次策略调用拥有独立 Runner output-root，编排器只读取唯一 `result.json`，生成
`report.json` 与 `report.md`。报告同时保留 Runner 非零、结果缺失或 JSON 损坏的
错误，不会把失败静默算成成功。

指标定义：

- `first_correct_file_step`：Trace 中首次成功的 `search_code`、`read_file` 或
  `apply_patch` 明确命中 Case manifest 的 `correct_paths`（旧 Case 未声明时兼容
  使用 `allowed_changed_paths`）的 Agent step；不读取模型总结文本。
- `invalid_read_count`：失败的 `read_file` 次数，包括不存在文件、越界路径和其他
  失败读取。
- `patch_size_bytes`：fixture 与最终 workspace 对发生变化文件计算的 unified diff
  UTF-8 字节数，包含 diff 头；不是 token，也不是模型输出长度。
- `files_changed_count`：最终 workspace 快照中发生变化的文件数，Runner 已排除
  `__pycache__`、`.pyc` 和 `.pyo`。

旧的 `result.json` 没有这些字段时，v2 使用零/空值和已有 `changed_paths` 做保守
兼容，并在报告中保留缺失语义；不凭空宣称旧 Trace 曾定位过正确文件。

## SWE-bench Lite Adapter v1

SWE-bench Adapter 是外部任务适配层，不是新的 Agent loop。它读取标准 SWE-bench
风格 JSONL，在用户已经准备好的本地 checkout 上按 `base_commit` 创建独立 detached
worktree，复用 Xi CLI、ScriptedModel/真实模型入口和现有 local/Docker Executor，最后
导出官方 evaluator 可消费的 predictions JSONL。它**不会隐式 clone、下载数据集或把
第三方数据复制进仓库**。

离线 scripted 用法：

```powershell
.\.venv\Scripts\python.exe benchmarks\swebench_adapter.py `
  --instances .xi\swebench\instances.jsonl `
  --repo-root D:\checkouts\swebench `
  --mode scripted `
  --script .xi\swebench\script.json `
  --output-root .xi\swebench-runs
```

实例至少需要 `instance_id`、`repo`、`base_commit`、`problem_statement`；
`FAIL_TO_PASS`、`PASS_TO_PASS` 和其他版本/元数据会保留到报告。`repo` 默认解析为
`repo-root/<repo>`；如果 checkout 不在该根目录，可用 `--repo-map mapping.json`
提供显式 `repo slug -> 本地路径` 映射。缺少映射、revision 无效或仓库不是 Git 仓库
都会明确失败，不会联网补齐。

输出目录包含：

```text
.xi/swebench-runs/<experiment-id>/
├── instances/<instance-id>/trace.jsonl
├── instances/<instance-id>/worktrees/       # 默认结束后回收
├── predictions.jsonl                         # 仅官方核心字段
├── report.json
└── report.md
```

每行 prediction 至少为：

```json
{"instance_id":"...","model_name_or_path":"...","model_patch":"diff --git ..."}
```

报告逐实例记录 attempted、Agent 状态、patch 字节数/是否为空、Trace、worktree
生命周期、错误和 `infra_failure`、`agent_failure`、`empty_patch` 分类。官方 evaluator
本轮不自动安装或运行，报告固定写 `evaluation_status=not_run`；官方评分示例需在外部
按锁定的 SWE-bench revision、镜像和仓库许可证要求执行。Lite 是较小外部子集，Verified
是人工核验的另一数据切片，两者不能用本地 probe 或 Core Suite 结果替代。

官方 harness 调用示意（先锁定 SWE-bench revision，并以该版本 `--help` 为准；Adapter
不会自动执行）：

```powershell
python -m swebench.harness.run_evaluation `
  --predictions_path .xi\swebench-runs\<experiment-id>\predictions.jsonl `
  --swebench_tasks swebench-lite `
  --log_dir .xi\swebench-evaluation `
  --testbed .xi\swebench-testbed
```

## SWE-bench Lite Pilot v1

Pilot 是正式外部评测前的固定选择与结果归档层，复用 `swebench_adapter.py`，不复制
Agent loop、Worktree 或 patch 提取。它要求显式 `--instance-id`、`--selection-manifest`
或 `--limit`，并生成 `selection.json`、`predictions.jsonl`、`pilot-report.json` 和
`pilot-report.md`：

```powershell
.\.venv\Scripts\python.exe benchmarks\swebench_pilot.py `
  --instances <instances.jsonl> --repo-root <checkout-root> `
  --limit 5 --data-revision <revision> --data-date 2026-08-23 `
  --mode scripted --script <responses.json>
```

报告区分 attempted、Agent 完成、非空 patch、infra/agent/empty-patch，并在未运行官方
评分时固定 `evaluation_status=not_run`、`pilot_resolved_rate=null`。外部 evaluator
结果必须先转换为 normalized summary（`schema_version=1`、`evaluated`、`resolved`、
`patch_apply_failures`、`test_failures`、`infra_failures`，计数完整覆盖 evaluated），
再通过 `--evaluation-summary` 导入；只有成功导入后才计算 `resolved/evaluated`。
Pilot 不下载数据、不自动安装 evaluator，也不预写真实成绩。Lite Pilot 与正式 Full/Lite
split、Verified 的规模和实验目的不同，详见
[SWE-bench Lite Pilot 实验记录](../docs/experiments/swebench-lite-pilot.md)。

## Verification-Driven Completion v1

SWE-bench Adapter 默认向 Xi CLI 传入 `--require-file-change`、`--require-tracked-change`
（实例元数据 `require_tracked_change: false` 可覆盖关闭）、`--patch-review` 和
`--allow-unverified-complete`。如果实例元数据显式提供 `verification_command`（或通用
`test_command`/`test_cmd`），Adapter 会额外要求最后一次修改后该命令成功；没有可见
命令时结果会诚实标记为 `unverified_complete`。这套机制不针对具体仓库或答案硬编码。

严格机制也可在普通 CLI 任务中显式开启：

```powershell
xi -p "修复并验证" `
  --require-verification `
  --verification-kind test `
  --verification-command "python -m unittest -q test_example.py" `
  --patch-review
```

验证失败会反馈回同一 Agent Loop；重复失败或完成拒绝预算耗尽会标记 `blocked`。Trace
记录 `verification_observed`、`patch_reviewed`、增强的 `completion_decided` 以及
`completion_status`、`termination_reason`、`steps_used`、验证尝试和拒绝/重复失败计数。
Adapter 导出前会再次审查最终 patch；未配置允许规则的未跟踪文件、格式异常或明显临时
产物会进入 `patch_review_failure`，不会把脏 patch 写成成功结果。验证环境通过可替换
适配器记录 requested image、实际 executor 和 `fallback=false`。Runtime 的无进展预算
默认关闭，严格任务可启用以在重复失败时以 `stagnated` 提前结束。
