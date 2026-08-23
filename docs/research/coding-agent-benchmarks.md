# 通用 Coding Agent 公开 Benchmark 调研

> 调研日期：2026-08-23  
> 目的：区分端到端 Coding Agent benchmark、终端 Agent benchmark 和只测模型/组件的代码 benchmark，判断 Xi 是否应该接入。  
> 方法：优先使用 benchmark 官方论文、官方仓库、官方文档和官方数据集卡；动态数据集均应在复现实验时固定 revision/日期。

## 结论先行

我们现在做的 Core Suite 确实是自己设计的 benchmark，但这并不是问题。它和公开 benchmark 回答的是不同问题：

| 类型 | 主要问题 | Xi 当前的用途 |
| --- | --- | --- |
| Xi Core Suite | Agent 的 Trace、工具循环、上下文策略和 Executor 是否按预期工作？ | 开发回归与架构实验 |
| SWE-bench / SWE-bench-Live | Agent 能否修复真实仓库中的 GitHub issue？ | 外部可比性与泛化 |
| Terminal-Bench | Agent 能否在隔离终端中完成复杂、开放式任务？ | 后期端到端压力测试 |
| RepoBench / CRUXEval | 模型的仓库检索、补全或代码推理能力如何？ | 组件级实验，不能当作 Agent 总成绩 |

因此，不建议把所有公开 benchmark 一次性塞进 Xi，也不应把 5 个自有 case 的成功率写成“达到 SWE-bench 水平”。推荐路线是：

1. 保留 Core Suite，继续记录 success、Trace、首次定位、无效读取、patch 大小和 Executor 开销；
2. 第一个外部适配器接入 SWE-bench Lite，先跑 5–20 个公开 dev/指定实例；
3. 稳定后再做 SWE-bench Verified 的小样本或完整 500 题结果；
4. 用固定 revision 的 SWE-bench-Live 做“新鲜 issue”泛化实验；
5. Terminal-Bench 放到后期，作为高成本的终端能力 sanity check；
6. Multilingual 先选一个小语言切片，Multimodal 暂缓。

## 如何判断一个 benchmark 是否适合 Xi

我们把 benchmark 分为三层：

1. **端到端 Agent benchmark**：输入自然语言任务和仓库/终端环境，Agent 自主调用工具，最后由测试或环境状态评分。它能回答“整个 Runtime 是否有用”，但成本高、受模型和环境影响大。
2. **组件 benchmark**：只测检索、补全、输入/输出预测等固定生成任务。它适合验证 Context Builder 或 Model adapter，不足以评价权限、工具循环、Trace、Worktree 或 Docker。
3. **业务工具交互 benchmark**：测 API 工具和用户模拟器的多轮交互。它不是 Coding Agent benchmark，不能因为有 tool calling 就混为一谈。

外部 benchmark 的结果必须固定并报告：数据集名称与 revision、实例数、模型、system prompt、最大步数/成本预算、执行镜像、worker 数、缓存、总耗时、patch apply/error/infra failure，以及评分脚本版本。

## 1. SWE-bench 家族：最重要的外部 Coding Agent 参照

### 1.1 任务和评分

SWE-bench 从真实 GitHub issue–PR 对构造任务。给定 issue、仓库在修复前的 `base_commit` 和测试信息，Agent 在仓库里工作并提交 patch；官方 harness 将 patch 应用到容器，在隔离环境运行测试。核心测试集合包括：

- `FAIL_TO_PASS`（F2P）：修复相关的测试必须从失败变为通过；
- `PASS_TO_PASS`（P2P）：原本通过的回归测试必须继续通过。

官方主指标是 resolved rate，即同时满足相关测试通过且没有回归的任务比例。Harness 还区分 patch 无法应用、空 patch、运行错误和基础设施错误。原始论文特别提醒：测试通过不等于补丁语义、可读性或设计一定正确。

来源：

- 原始论文：[SWE-bench: Can Language Models Resolve Real-world GitHub Issues?](https://arxiv.org/abs/2310.06770)
- 官方数据集说明：[Dataset guide](https://swebench.com/SWE-bench/guides/datasets/)
- 官方评测说明：[Evaluation guide](https://swebench.com/SWE-bench/guides/evaluation/)
- 官方评分代码：[grading.py](https://github.com/SWE-bench/SWE-bench/blob/main/swebench/harness/grading.py)
- 官方仓库与许可证（MIT）：[SWE-bench](https://github.com/SWE-bench/SWE-bench)、[LICENSE](https://github.com/SWE-bench/SWE-bench/blob/main/LICENSE)

### 1.2 Full、Lite 和 Verified

- **Full**：原始数据集，官方当前页面列出约 2,294 个任务，来自 12 个 Python 仓库。适合最终大规模结果，不适合开发机上的快速迭代。
- **Lite**：官方制作的较小子集（官方页面/脚本定义为 300 test、23 dev），过滤掉部分难以复现或成本过高的任务。它保留真实 issue 形式，是最适合 Xi 第一个外部 adapter 的入口。
- **Verified**：500 个由人工逐题确认“问题描述清楚、测试 patch 正确且给定信息可解”的任务。它提升了任务质量和可解性，但并不保证模型生成的补丁语义正确，也不能消除静态数据污染和弱测试问题。

完整 harness 使用 Docker。官方建议完整运行准备约 120GB 可用磁盘、16GB RAM、8 个 CPU；实际小样本可低很多，但镜像下载、构建和测试仍是主要成本。数据源由多个第三方仓库组成，SWE-bench harness 是 MIT 并不意味着所有被测仓库内容都统一是 MIT，发布结果或缓存数据时应遵守各仓库许可证。

对 Xi 的建议：

- 先实现一个**prediction adapter**，把 Xi 最终 patch 和 `instance_id` 输出为官方 JSONL；不要把 SWE-bench 数据复制进仓库。
- 第一轮只跑固定 5–20 个 Lite/dev 实例，使用 Docker、固定模型和预算，报告 resolved/apply/error/infra 分项。
- 通过后再跑 Verified；把官方 resolved rate 与 Xi Trace 指标并列，不用一个指标替代另一个。

### 1.3 SWE-bench Multimodal

Multimodal 仍然是 issue resolution，但 issue 附带截图、图表、UI mockup 或其他视觉上下文；官方资料说明任务主要来自 JavaScript/TypeScript 仓库。模型必须接收图像并在代码仓库中修复，测试仍在容器内执行。

该数据集的任务数量会随官方版本/页面发生口径变化（官网、论文、HF 卡曾出现 517、约 500/510 及其他 revision 说法），因此复现实验必须记录 HF revision 或提交日期。官方 test split 不是完全公开可本地评分的常规数据，通常需要通过官方提交/云评测流程；部分前端镜像很大，且某些测试会访问外部规则引擎。

来源：

- [官方论文](https://arxiv.org/abs/2410.03859)
- [官方页面](https://swebench.com/multimodal.html)
- [HF 数据集卡](https://huggingface.co/datasets/SWE-bench/SWE-bench_Multimodal)
- [sb-cli 官方仓库](https://github.com/swe-bench/sb-cli)

Xi 当前不应接入：我们的 Model 输入协议、Trace schema 和 Executor 尚未为图像资产、浏览器依赖及外部网络做专门设计。它适合作为未来“多模态 Coding Agent”里程碑，而不是第十里程碑的低成本验证。

### 1.4 SWE-bench Multilingual

Multilingual 将相同的 issue–patch–test 思路扩展到 C、C++、Go、Java、JavaScript、TypeScript、PHP、Ruby、Rust 等语言（官方页面列 300 个 curated tasks；仓库/HF 不同 revision 的仓库数量有轻微口径差异）。评测仍依赖预构建 Docker 镜像和 F2P/P2P 测试协议。

它适合验证 Xi 的 Executor、测试命令抽象和上下文策略是否真正语言无关，但不应直接把“多语言数据集通过”解释成通用能力：不同语言任务难度分布不均，官方页面也说明有些仓库因无法构建或测试过慢被剔除。

来源：

- [官方页面](https://swebench.com/multilingual.html)
- [HF 数据集卡](https://huggingface.co/datasets/SWE-bench/SWE-bench_Multilingual)
- [官方仓库](https://github.com/SWE-bench/SWE-bench)

建议在 Python 版稳定后，只选 JS/TS 或 Go 的 1–2 个小切片；先验证 patch/test/镜像适配，再考虑完整 300 题。

### 1.5 SWE-bench-Live

SWE-bench-Live 的目标是持续自动更新任务，降低静态 benchmark 的训练数据污染，并覆盖近期 GitHub issue。Microsoft 官方仓库提供 Python、MultiLang 和 Windows 变体，以及任务创建/容器评测脚本。因为数据集持续更新，任务数量和 split 会变化；报告必须锁定 HF revision、抓取日期和 split，不能把某篇论文中的旧总数当作当前规模。

来源：

- [Microsoft 官方仓库](https://github.com/microsoft/SWE-bench-Live)
- [官方 README](https://raw.githubusercontent.com/microsoft/SWE-bench-Live/main/README.md)
- [官方论文：SWE-bench Goes Live!](https://arxiv.org/abs/2505.23419)
- [Python 数据集卡](https://huggingface.co/datasets/SWE-bench-Live/SWE-bench-Live)
- [官方评测说明](https://github.com/microsoft/SWE-bench-Live/blob/main/evaluation/README.md)
- [许可证（MIT）](https://raw.githubusercontent.com/microsoft/SWE-bench-Live/main/LICENSE)

它是 Xi 的第二阶段外部实验：先固定某一日期的 10–20 个任务，调用官方 evaluator，报告 fresh-task resolved rate 和基础设施错误。它的研究价值高于再扩大一批自造小 Bug，但动态数据和构建成本也更高。

## 2. Terminal-Bench：最贴近“通用终端 Agent”，但成本最高

Terminal-Bench 不是只修 GitHub issue，而是在真实终端/容器中完成多领域、开放式任务。官方任务包含自然语言指令、容器环境、验证测试和 reference/oracle solution；示例包括调试异步代码、修复安全问题、数据科学和其他复杂工作。Terminal-Bench 2.0 的任务经过多小时人工和 LM 辅助验证，以确认可解、现实且规格清楚。

官方现在通过 Harbor 运行：

```bash
uv run harbor run --dataset terminal-bench@2.0 \
  --agent <agent> --model <provider/model> --n-concurrent 4
```

环境可用本地 Docker 或云 sandbox，并能接入 Claude Code、Codex CLI、OpenHands 等 agent adapter。全量运行需要下载大量镜像、消耗模型 token 并占用并发 CPU；官方文档建议先用 oracle 多次验证本地 sandbox，再运行真实 Agent。项目与 Harbor 采用 Apache-2.0（具体任务数据仍应检查其声明）。

来源：

- [Terminal-Bench 官方仓库](https://github.com/laude-institute/terminal-bench)
- [Terminal-Bench 2.0 仓库](https://github.com/laude-institute/terminal-bench-2)
- [官方任务/排行榜页面](https://www.tbench.ai/benchmarks/terminal-bench-2)
- [Harbor 官方仓库](https://github.com/harbor-framework/harbor)
- [运行文档](https://harborframework.com/docs/running-tbench)

对 Xi 的建议：Terminal-Bench 是后期最有说服力的外部 sanity check，但不是当前开发回路的第一步。先做 adapter，选择少量公开任务验证：Xi 的 `Executor`、Worktree、Trace 和结果收集能否接入 Harbor；不要在没有成本预算和缓存策略时跑全量。

## 3. SWE-agent：不是独立 benchmark，而是重要的官方评测实现参照

SWE-agent 是 Agent harness/系统，不是与 SWE-bench 并列的数据集。官方文档展示它如何在 Docker、云或本机环境中运行，并将生成的 patch 写入 `preds.json`/JSONL，再交给 SWE-bench evaluator。其 `run-batch` 文档支持 Lite、Multimodal 等 subset；每个实例还可设置模型成本上限。

来源：

- [SWE-agent 官方仓库](https://github.com/SWE-agent/SWE-agent)
- [Hello world](https://swe-agent.com/latest/usage/hello_world/)
- [Batch mode / SWE-bench](https://swe-agent.com/latest/usage/batch_mode/)
- [安装与 Docker 说明](https://swe-agent.com/latest/installation/source/)
- [许可证（MIT）](https://raw.githubusercontent.com/SWE-agent/SWE-agent/main/LICENSE)

对 Xi 的启发是接口和实验记录，而不是复制其实现：明确区分 problem statement、agent loop、environment deployment 和 patch submission；记录完整 trajectory、模型成本上限、Docker 镜像和提交 patch。另需注意官方 README 当前提示 mini-SWE-agent 已取代多数 SWE-agent 开发工作，因此比较结果时必须锁定具体版本和配置。

## 4. Aider Polyglot：轻量的代码编辑端到端基线

Aider 官方 benchmark 基于 Exercism 练习，将自然语言编码请求交给 Agent，保存对现有文件的编辑并运行单元测试。当前 Polyglot 集合覆盖 C++、Go、Java、JavaScript、Python、Rust，共 225 个经过难度筛选的题目；官方 harness 还记录 pass rate、格式良好率、每题耗时、总成本和模型/编辑格式。官方明确要求在 Docker 中运行，因为模型生成的代码会被直接执行。

来源：

- [Aider benchmark harness](https://github.com/Aider-AI/aider/blob/main/benchmark/README.md)
- [Polyglot benchmark 数据仓库](https://github.com/Aider-AI/polyglot-benchmark)
- [Aider benchmark 说明与结果](https://aider.chat/2024/12/21/polyglot.html)
- [Aider 官方仓库/许可证](https://github.com/Aider-AI/aider)

它比 SWE-bench 便宜、比单函数补全更接近实际编辑，但任务来自练习题而不是真实 issue。Xi 不必复制数据集；可以借鉴其报告字段（pass@k、well-formed、cost、seconds/case），未来作为跨语言编辑 smoke test。

## 5. RepoBench：仓库级检索/补全组件 benchmark，不是 Agent benchmark

RepoBench 的官方定义是 repository-level code auto-completion。它有三个设置：

- `RepoBench-R`：从跨文件候选中检索相关代码，报告 Accuracy@k；
- `RepoBench-C`：给定上下文预测下一行代码；
- `RepoBench-P`：组合检索和补全的 pipeline。

官方 v1.1 提供 Python 和 Java 数据，代码和 HF 数据集可独立下载；评测脚本计算 Exact Match、Edit Similarity，另有 CodeBLEU 结果。它不要求 Agent 自主调用 `search/read/edit/run`，因此不能衡量 Xi 的工具循环、Policy、Executor、Worktree 或 Trace。

来源：

- [官方仓库](https://github.com/Leolty/repobench)
- [官方 README](https://raw.githubusercontent.com/Leolty/repobench/main/README.md)
- [数据说明](https://raw.githubusercontent.com/Leolty/repobench/main/data/README.md)
- [HF 数据集](https://huggingface.co/datasets/tianyang/repobench_python_v1.1)
- [官方论文](https://arxiv.org/abs/2306.03091)

对 Xi 的建议：不要完整接入 RepoBench 作为第十里程碑；把它当作 Context Builder 的 micro-eval 参考，未来可抽取小样本，专门比较 `search` 和 `repo-map` 的召回/定位，而不是宣称 Agent 端到端性能。

## 6. CRUXEval：廉价代码推理 smoke test，不是仓库 Agent benchmark

CRUXEval 含 800 个短 Python 函数及输入输出对：

- CRUXEval-I：给代码和输出，预测输入/调用；
- CRUXEval-O：给代码和输入，预测输出。

官方 evaluator 执行生成内容并用断言检查，报告 `pass@1`/`pass@5`；评分本身可在 CPU 上较快完成，代码执行带短超时。它不涉及仓库搜索、补丁、权限、隔离或多轮工具调用。

来源：

- [官方仓库](https://github.com/facebookresearch/cruxeval)
- [官方 README](https://raw.githubusercontent.com/facebookresearch/cruxeval/main/README.md)
- [官方评分脚本](https://raw.githubusercontent.com/facebookresearch/cruxeval/main/evaluation/evaluate_generations.py)
- [官方论文](https://arxiv.org/abs/2401.03065)
- [MIT 许可证](https://github.com/facebookresearch/cruxeval/blob/main/LICENSE)

Xi 可以把它作为未来 Model adapter 或 Python executor 的廉价 smoke test，但不能把它列为“通用 Coding Agent 主要 benchmark”。若时间有限，优先级低于 SWE-bench Lite。

## 7. τ-bench：应明确排除

τ-bench/τ²/τ³-bench 测量的是“工具 Agent 与模拟用户在 airline、retail、banking 等业务域中的动态对话”。Agent 使用领域 API 和 policy，用户由模型模拟；官方指标包括多次尝试的 Pass^k，并可做错误归因。它不提供代码仓库、补丁或终端执行环境。

来源：

- [τ-bench 官方仓库](https://github.com/sierra-research/tau-bench)
- [τ³-bench 官方仓库](https://github.com/sierra-research/tau2-bench)
- [τ-bench 论文](https://arxiv.org/abs/2406.12045)

它对 Xi 的 Policy、工具参数和多轮状态机设计有启发，但不应作为 Coding Agent 成绩，也不值得当前接入。只有未来研究“通用工具 Agent”而非“Coding Agent”时才考虑。

## 8. 推荐的 Xi 接入计划

### 阶段 A：保留并改进自有 Core Suite（现在）

Core Suite 是可控实验集。它应继续回答：同一任务和 ScriptedModel 下，切换 Context Builder、Executor、Worktree 后，步骤、工具调用、首次定位、无效读取、patch 大小和隔离开销如何变化。它的价值是可重复和可审计，而不是和社区 leaderboard 争夺单一分数。

### 阶段 B：SWE-bench Lite adapter（第一个外部里程碑）

只实现数据读取、任务 checkout、自然语言 prompt、Xi patch 导出和官方 evaluator 调用；先跑 5–20 个公开 dev/指定实例。报告至少包含：

- resolved / attempted；
- patch apply failure；
- test/infrastructure error；
- model、prompt、最大步数、Docker image/cache、总耗时和成本；
- Xi Trace 中的 steps、tool calls、invalid reads 和定位指标。

### 阶段 C：Verified 与 Live（标准与新鲜性）

在 Lite adapter 稳定后，固定 Verified 的 revision/小样本；再固定某个月的 SWE-bench-Live revision，比较静态题与新鲜题的差距。不要把不同 agent、模型或版本的 leaderboard 数值直接横比。

### 阶段 D：Terminal-Bench 少量任务（后期）

实现 Harbor adapter，先跑 oracle/单任务确认环境，再选少量任务。它适合证明 Xi 不只会修 Python bug，还能在真实终端完成开放式工作；但不应阻塞当前核心开发。

### 阶段 E：多语言/多模态（按能力成熟度）

先做 SWE-bench Multilingual 的 JS/TS 或 Go 小切片；只有在 Model 输入协议、Trace 和 Docker/browser 能记录视觉上下文后，再考虑 Multimodal。

## 9. 简历表述边界

可以写：

> 设计并实现可审计的 Core Suite，比较 search/repo-map、local/Docker、Worktree 等运行时条件；并计划通过 SWE-bench Lite/Verified 的官方 evaluator 做外部验证。

完成真实外部实验后，才可以写：

> 在固定版本和配置下，通过 SWE-bench Lite/Verified 的 X/Y 个任务，resolved rate 为 Z%，同时记录 patch apply、基础设施失败和 Agent Trace 指标。

不应写：

- “自有 5 个 case 达到 SWE-bench 水平”；
- “RepoBench 分数等于 Coding Agent 成功率”；
- “τ-bench 证明 Coding Agent 能力”；
- “单次 scripted run 证明 repo-map 优于 search”。

## 主要官方来源索引

- [SWE-bench 官方仓库](https://github.com/SWE-bench/SWE-bench)
- [SWE-bench 原始论文](https://arxiv.org/abs/2310.06770)
- [SWE-bench Lite](https://swebench.com/lite.html)
- [SWE-bench Verified](https://swebench.com/verified.html)
- [SWE-bench Multimodal](https://swebench.com/multimodal.html)
- [SWE-bench Multilingual](https://swebench.com/multilingual.html)
- [SWE-bench-Live](https://github.com/microsoft/SWE-bench-Live)
- [Terminal-Bench](https://github.com/laude-institute/terminal-bench)
- [Harbor](https://github.com/harbor-framework/harbor)
- [SWE-agent](https://github.com/SWE-agent/SWE-agent)
- [Aider benchmark](https://github.com/Aider-AI/aider/blob/main/benchmark/README.md)
- [RepoBench](https://github.com/Leolty/repobench)
- [CRUXEval](https://github.com/facebookresearch/cruxeval)
- [τ-bench](https://github.com/sierra-research/tau-bench)

