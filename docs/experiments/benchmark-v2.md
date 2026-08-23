# Xi Benchmark v2：评测集与定位效率指标

## 研究问题

在同一任务、ScriptedModel 轨迹、Policy、AgentRuntime 和评分标准下，`search` 与
`repo-map` 的探索成本是否不同？本实验把“是否修复成功”扩展为可由 Trace 和最终
工作区审计的定位指标。

## 实验设置

- 评测集：Xi Core Suite 的 5 个稳定 Python Bug Case；
- 条件：`search`、`repo-map`；
- 默认模式：`scripted`，不调用真实模型；
- 重复次数：默认 1，可用 `--repeat` 增加；
- 执行后端：默认 `local`，可显式传给现有 Runner 的 `--executor docker`；
- 编排：`benchmark_v2.py` 只调用 `benchmarks/run.py`，不复制执行/评分逻辑。

## 指标定义

### 定位与探索

- `first_correct_file_step`：Trace 中首次成功的 `search_code`、`read_file` 或
  `apply_patch` 事件明确命中 manifest 的 `correct_paths` 的 Agent step。若旧 Case
  没有 `correct_paths`，Runner 兼容使用 `allowed_changed_paths`。指标不读取模型
  自然语言总结，也不把“读取测试文件”当作产品根因定位。
- `invalid_read_count`：失败的 `read_file` 次数，包括不存在文件、越界路径和其他
  失败读取。
- `patch_size_bytes`：fixture 与最终 workspace 对变化文件生成 unified diff 后的
  UTF-8 字节数，包含 diff 头；新增/删除文件按对应一侧为空处理。
- `files_changed_count`：最终 workspace 快照中发生变化的文件数量；Runner 已忽略
  `__pycache__`、`.pyc`、`.pyo`。

### 其他成本

报告同时保留 Case/Suite 成功率、Agent 完成/verification、步骤、工具调用、Agent/总
耗时以及 Trace 可用的 `usage.total_tokens`。字符与字节指标不是 token 估算；耗时受
本机环境影响。

## 判定标准

每个策略/轮次必须生成唯一可读的 Runner `result.json`。Runner 非零、结果缺失或 JSON
损坏会使调用失败，不会静默折算为成功。报告会分别保留策略的 Case 成功率和 Suite
通过率，并列出每次调用的产物路径与错误。

## 运行命令

```powershell
.\.venv\Scripts\python.exe benchmarks\benchmark_v2.py --mode scripted --suite core --repeat 1
```

## 本次 scripted 实际结果

唯一验证命令：

```powershell
.\.venv\Scripts\python.exe benchmarks\benchmark_v2.py --mode scripted --suite core --repeat 1
```

实验 ID：`20260823-084453-cf1a7952`。报告目录：
`.xi/benchmark-v2/20260823-084453-cf1a7952/`。两种策略各运行一次 Core Suite，
共 2 次 Runner 调用、10 个 Case 执行，全部产物可读且 Runner 返回 0。

| 策略 | Case 成功率 | Suite 通过率 | 首次正确文件步骤 mean | 无效读取 mean | 补丁 bytes mean | 改动文件数 mean | 步骤 mean | 工具调用 mean | Case 总耗时 mean(s) | token usage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `search` | 100% (5/5) | 100% (1/1) | 1.8 | 0 | 987.2 | 1.0 | 7.4 | 6.4 | 0.7970 | 未提供 |
| `repo-map` | 100% (5/5) | 100% (1/1) | 1.8 | 0 | 987.2 | 1.0 | 7.4 | 6.4 | 0.7534 | 未提供 |

两种 scripted 轨迹的定位与补丁指标完全相同；本次运行不能据此宣称某一上下文策略
优于另一策略。`repo-map` 的 Case 平均耗时在该次运行中低约 0.0436 秒，但这是单轮
本机观测，不能外推。每个策略的首次正确文件步骤序列均为 `[1, 1, 3, 1, 3]`，
每个 Case 最终只改动 1 个允许文件。报告的 JSON/Markdown 与每次 Runner 产物保留在
上述 `.xi/benchmark-v2/` 目录中。

## 旧结果兼容与局限

旧 `result.json` 没有 v2 字段时，`read_result_metrics` 使用已有
`workspace_changes.changed_paths` 推导改动文件数量；缺失的定位、无效读取和补丁
大小保守为 `None`/`0`，不伪造历史数据。旧结果中的 Trace 不会被重写。

该实验只说明固定任务集合上的可解释指标和条件差异，不能证明策略对未见仓库、真实
模型或其他语言具有泛化优势。Docker 条件仍继承现有 Runner 的宿主 baseline/verification
语义，不把该报告当作绝对安全性证明。
