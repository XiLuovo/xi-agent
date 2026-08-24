# SWE-bench Lite Pilot v1

## 目的与边界

Pilot 是正式外部评测前的可复现编排层。它固定一小组实例、调用已有
SWE-bench Adapter、归档 predictions/Trace/worktree 产物，并为官方 evaluator 的
归一化结果提供严格导入接口。它不下载 SWE-bench、不隐式 clone、不自动安装或运行
官方 evaluator，也不调用真实模型，除非用户显式选择 `--mode live`。

Pilot 与正式 Full/Lite split 的区别是规模和实验控制：Pilot 必须显式使用 instance
IDs、selection manifest 或正整数 limit；正式评测则应锁定完整 split、数据 revision、
镜像、模型、prompt 和预算后再批量执行。Pilot 的成功表示编排和产物完整，不表示任务
已经被官方测试解决。

## 固定选择

输入沿用 Adapter 的 SWE-bench 风格 JSONL。每行至少包含 `instance_id`、`repo`、
`base_commit`、`problem_statement`，并可带 `FAIL_TO_PASS`、`PASS_TO_PASS`、版本等
元数据。

选择方式互斥：

```powershell
# 显式、可审计的实例顺序
.\.venv\Scripts\python.exe benchmarks\swebench_pilot.py `
  --instances <instances.jsonl> --repo-root <checkout-root> `
  --instance-id owner__repo-1 --instance-id owner__repo-7 `
  --mode scripted --script <responses.json>

# 按 instance_id 字典序固定取前 N 个
.\.venv\Scripts\python.exe benchmarks\swebench_pilot.py `
  --instances <instances.jsonl> --repo-root <checkout-root> `
  --limit 5 --data-revision <revision> --data-date 2026-08-23 `
  --mode scripted --script <responses.json>
```

也可以用 `--selection-manifest` 读取之前生成的 `selection.json`，以其中的
`instance_ids` 顺序复现。未提供任何选择条件会拒绝运行，避免误跑整个 split。

每次 Pilot 生成独立目录：

```text
.xi/swebench-pilot/<pilot-id>/
├── selection.json
├── predictions.jsonl
├── pilot-report.json
├── pilot-report.md
└── adapter/                 # 既有 Adapter 的逐实例 Trace/worktree/report
```

`selection.json` 记录源 JSONL、选择规则、数据 revision/date、实例 ID、repo 和
base commit。报告还记录模型名、prompt profile、预算、executor 和失败分类。

## Evaluator summary 导入

Adapter/Pilot 不猜测官方评分。外部 harness 输出必须先转换为明确的 normalized JSON：

```json
{
  "schema_version": 1,
  "evaluated": 5,
  "resolved": 3,
  "patch_apply_failures": 1,
  "test_failures": 1,
  "infra_failures": 0,
  "per_instance": [
    {"instance_id": "owner__repo-1", "status": "resolved"}
  ]
}
```

`evaluated` 必须为正整数，且必须满足：

```text
evaluated = resolved + patch_apply_failures + test_failures + infra_failures
```

如果提供 `per_instance`，其实例必须属于本次 selection、不能重复，数量和 status
计数必须与汇总一致。只有成功导入后报告才设置：

```text
pilot_resolved_rate = resolved / evaluated
evaluation_status = imported
```

未导入时固定为 `evaluation_status=not_run`、`pilot_resolved_rate=null`；损坏或计数
不一致的 summary 会令报告失败并记录 `evaluation_status=invalid`，不会静默成功。

导入既可以在运行时完成：

```powershell
.\.venv\Scripts\python.exe benchmarks\swebench_pilot.py `
  --instances <instances.jsonl> --repo-root <checkout-root> --limit 5 `
  --mode scripted --script <responses.json> `
  --evaluation-summary <normalized-summary.json>
```

也可以对已有 `pilot-report.json` 使用同一模块的 `import_evaluation_summary` 接口，
避免重新运行 Agent。

## 真实评测准备与许可证

真实 Lite Pilot 运行前必须由用户确认：固定数据集/HF revision 或日期、实例选择、
模型和版本、system/prompt profile、最大步数/时长/成本预算、local/Docker executor、
镜像及缓存策略。官方 evaluator 仍需按锁定版本单独运行；SWE-bench harness 的许可证
不自动覆盖被测仓库的许可证。不要把第三方 JSONL、checkout、镜像缓存或大体积产物提交
到 Xi 仓库。

本里程碑不包含真实任务成绩，不预写 resolved rate。任何正式结果应同时报告 resolved、
patch apply failure、test failure、infra failure、模型/镜像/数据版本和总成本。

## 真实 Pilot 结果（2026-08-24，Docker 模式）

在本地固定 5 个 astropy SWE-bench Lite 实例（`lite-first-5.jsonl`，data revision
`6ec7bb89…`）上运行真实模型 Pilot：

- 模型：`deepseek-v4-flash`；执行器：`docker`（每实例使用官方 swebench 镜像
  `swebench/sweb.eval.x86_64.astropy_1776_astropy-<id>:latest`，镜像内含对应
  base_commit 已编译的 testbed conda 环境，模型可直接运行 pytest 验证）；
- 预算：每题 1 次尝试，max 40 steps / 1800s；
- Adapter 启用 v13 验证驱动完成机制（文件修改门、tracked 源码门、补丁审查、
  `.gitignore` 对齐、进程树清理）；
- 官方 evaluator：`swebench==5.0.2`，`--report_dir logs/run_evaluation/xi-docker-5t-20260824`。

结果：**resolved 4/5（80%）**：

| instance | 基线（local/20 步） | Docker/40 步 |
| --- | --- | --- |
| `astropy__astropy-12907` | resolved | resolved |
| `astropy__astropy-14182` | test_failure | **resolved** |
| `astropy__astropy-14365` | test_failure | test_failure |
| `astropy__astropy-14995` | resolved | resolved |
| `astropy__astropy-6938` | resolved | resolved |

对比基线（local executor、20 步、无验证驱动）的 3/5：Docker 模式 + 验证驱动
完成机制把 14182 从失败翻转为 resolved——模型在容器内可运行真实测试，验证
"修改→测试→补丁卫生"闭环得以完成。仍失败的 14365（qdp 正则）属于模型修复
质量本身，不是基础设施问题。产物归档在 `.xi/p/20260824-132256-bd56e3db/`。

