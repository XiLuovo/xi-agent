# SWE-bench Lite Adapter v1

## 目标与边界

本里程碑实现的是可复现、可审计的外部任务适配层，不是 SWE-bench 官方评测器，也
不下载或缓存第三方数据。Core Suite 继续负责 Xi Runtime 的白盒回归；SWE-bench Lite
Adapter 负责把外部 issue 实例、固定 revision、本地 checkout 和 Xi 生成的 patch 接到
官方 prediction 格式。

Lite 与 Verified 是不同的数据切片：Lite 适合较低成本的外部 smoke，Verified 是人工
核验过的另一组任务。两者都不能用 Core Suite 成功率替代，也不能在没有官方 evaluator
运行时写成 resolved rate。

## 输入契约

输入是标准风格 JSONL，每个非空行至少包含：

```json
{
  "instance_id": "owner__repo-123",
  "repo": "owner/repo",
  "base_commit": "<固定 revision>",
  "problem_statement": "...",
  "FAIL_TO_PASS": ["..."],
  "PASS_TO_PASS": ["..."]
}
```

Loader 会拒绝非法 JSON、重复 `instance_id`、缺失必填字段、无效 revision 和错误的
测试数组；版本、测试和其他元数据保留在内存投影并写入逐实例报告。`repo` 默认解析
为 `repo-root/<repo>`，也可通过显式 `--repo-map` 指向本地 checkout。Adapter 从不
隐式 clone、联网或下载数据。

## 执行与产物

```powershell
.\.venv\Scripts\python.exe benchmarks\swebench_adapter.py `
  --instances <instances.jsonl> `
  --repo-root <local-checkout-root> `
  --mode scripted --script <responses.json>
```

每个实例在 `base_commit` 上创建独立 detached Worktree；默认结束时回收，
`--keep-worktree` 保留目录供审查。Xi CLI 使用该 worktree 作为 workspace，Trace 始终
写到 worktree 外的输出目录。Adapter 通过 `git diff --binary <base_commit>` 提取最终
unified patch，报告保留 worktree 创建、base revision、cleanup 状态、Trace 路径和错误。

预测文件每行只写官方核心字段，避免将内部审计元数据混入 evaluator 输入：

```json
{"instance_id":"...","model_name_or_path":"xi-agent","model_patch":"..."}
```

报告另行记录 attempted、agent_completed、patch_bytes、patch_empty、失败分类
（infra/agent/empty-patch）和总耗时。Agent 非零、仓库映射缺失、worktree 回收失败或
空 patch 都会使总体退出码非零；不会静默当成功。

## 官方 evaluator 与许可证

v1 只导出 predictions，不强制安装官方 harness。外部评分应在官方固定 revision、
镜像和 evaluator 版本下单独执行，并把 `resolved`、patch apply、测试失败和基础设施
错误分开记录。报告中的 `evaluation_status` 在本里程碑固定为 `not_run`。

官方 harness 调用示意（必须用锁定版本的 `--help` 确认实际参数）：

```powershell
python -m swebench.harness.run_evaluation `
  --predictions_path <output>/predictions.jsonl `
  --swebench_tasks swebench-lite `
  --log_dir <evaluation-output> `
  --testbed <testbed-root>
```

该命令不属于本轮唯一验证，也不会由 Adapter 自动启动。

SWE-bench harness 的许可证与被测仓库许可证不是同一个概念；下载数据、构建镜像、保存
patch 或发布结果前，必须遵守数据集和每个第三方仓库的许可与再分发边界。本项目不提交
第三方数据集或大体积运行产物。

## 本次唯一离线 probe

本轮只运行一个 `.xi` probe：它创建本地 Git checkout 和 SWE-bench-shaped JSONL，
通过真实 Adapter CLI 与 ScriptedModel 修改文件，并断言 schema、固定 revision
worktree、源仓库不变、默认回收、非空 unified patch、外部 Trace 和
`evaluation_status=not_run`。该 probe 不调用真实模型、不下载 SWE-bench、不运行官方
evaluator，因此不能得出 resolved rate 或泛化结论。

实际命令：

```powershell
.\.venv\Scripts\python.exe .xi\swebench-adapter-probe.py
```

结果：退出码 `0`，`SWEBENCH_ADAPTER_PROBE=SUCCESS`。单个 probe instance 成功生成
`162` 字节 unified patch，Agent exit code 为 0；报告为 `attempted=1`、
`agent_completed=1`、`nonempty_patches=1`，三类失败计数均为 0，默认 worktree 已回收，
Trace 与 predictions 保存在 `.xi/swebench-adapter-smoke-b8b07338/`。该目录只含本次
本地构造的临时数据和产物，不包含下载的 SWE-bench 或第三方仓库数据。
