# Coding Agent 的验证与完成判断实践

> 调研日期：2026-08-23  
> 范围：OpenAI Codex、Claude Code、SWE-agent / mini-SWE-agent、Aider。  
> 方法：只引用官方文档和官方源码；“未发现强制机制”仅表示公开资料中没有统一硬门槛，不表示产品内部从不做验证。

## 结论先行

Xi 当前提出的“修改后验证、失败后继续修、结束前检查补丁”方向是对的，而且与成熟 Coding Agent 的实践一致。但不宜实现成：

> 任何代码修改后都无条件运行完整测试套件，否则永远不允许结束。

主流实现更接近以下分层：

1. **Agent 自主选择最相关的验证命令**，项目规则可以提供推荐或明确命令；
2. 命令的 stdout、stderr 和退出码作为 observation 回到同一个 Agent loop；
3. 测试失败时模型继续定位和修改，而不是把“执行过测试”误当成成功；
4. 是否必须验证由任务类型、项目规则、权限模式和运行成本共同决定；
5. 更严格的质量门通常放在 Stop hook、submit review 或 benchmark harness，而不是写死在基础模型循环里；
6. 最终隐藏测试必须与 Agent 可见验证分离，避免答案泄露。

因此，Xi 最合适的设计不是“强制 pytest”，而是一个**证据驱动、可配置的完成契约**：代码任务在最后一次修改后需要一条成功的、与变更相关的验证证据，并需要一次最终 Patch 审查；无法验证时允许诚实结束，但状态必须是 `unverified_complete`，不能伪装成已验证成功。

## 横向比较

| Agent | 默认是否硬性强制测试 | 验证命令来源 | 失败如何回到 loop | 完成门槛 | Diff / 临时文件 |
| --- | --- | --- | --- | --- | --- |
| Codex | 否；官方提示词是“有测试时考虑运行”，从聚焦检查逐步扩展 | 模型结合仓库规则、改动范围和工具自主选择；`AGENTS.md` 可明确命令 | shell 结果进入上下文，模型继续工作 | 主要由模型判断；项目规则可加强 | 支持查看和跟踪改动，但公开提示词没有“未看 diff 就拒绝结束”的统一硬门槛 |
| Claude Code | 默认不统一强制；可通过 Hooks 变成硬门槛 | 模型自主选择，`CLAUDE.md` 或 Hook 可提供命令 | `PostToolUse` / `PostToolUseFailure` 和命令结果回灌；Stop hook 可阻止结束并给出原因 | Stop、TaskCompleted、TeammateIdle hook 可以强制质量门 | Agent hook 可读文件、测试输出并检查条件；临时文件清理仍需项目规则或 Hook 明确要求 |
| SWE-agent | 默认配置强烈引导“复现—修复—再复现”；不是通用测试命令硬编码 | Agent 在 shell 中选择复现和测试命令 | action observation 回到下一轮；编辑时 linter 可直接拒绝语法错误 | 默认 submit review 会展示 diff，要求清理复现脚本、还原测试修改后再次提交 | 四者中最接近“提交前补丁审查”；默认 review 明确要求删除复现脚本并撤销测试文件修改 |
| mini-SWE-agent | 普通配置靠 prompt 推荐验证；SWE-bench 配置强化提交协议 | Agent 自主使用 shell | 每次命令输出进入消息，直到提交标记或限制触发 | 基础 runtime 主要识别提交标记；SWE-bench 配置要求先生成并检查 patch | SWE-bench 配置只提交指定源文件，排除复现、测试和辅助文件 |
| Aider | 默认自动 lint 编辑文件；自动测试是可配置项，默认不是全局强制 | 用户通过 `/test`、`--test-cmd` 指定；也可 `/run` 任意命令 | 非零退出的 lint/test 输出交给模型，Aider 尝试修复 | 交互产品由用户控制；benchmark harness 用 edit/lint/test 状态判定“plausible”并重试 | Git 集成便于审查/撤销；benchmark 最终丢弃对测试的修改，避免污染评分 |

## 1. OpenAI Codex

Codex 的官方模型提示词要求 Agent 持续工作到确认任务解决，并把验证描述为一种有判断力的行为：代码库有测试或构建能力时，应考虑在完成后验证；先运行与改动最相关的聚焦检查，再随着信心增加扩大范围。它同时明确不要修复无关失败。[Codex 官方源码：`gpt_5_2_prompt.md`](https://github.com/openai/codex/blob/83d1fe0e67b1323f71febc2925817732b449f1d9/codex-rs/core/gpt_5_2_prompt.md#L111-L153)

这说明 Codex 默认不是一个简单的 `tests_ran == true` 硬门槛：验证的类型和范围由模型根据任务与仓库决定，项目内的 `AGENTS.md` 可以覆盖成更具体的规则。Codex 自身仓库就是一个例子：其 `AGENTS.md` 明确要求格式化、项目级测试，并只在特定高风险模块改动后扩大到完整测试套件。[Codex 官方仓库 `AGENTS.md`](https://github.com/openai/codex/blob/83d1fe0e67b1323f71febc2925817732b449f1d9/AGENTS.md#L64-L70)

验证还受审批模式影响。官方提示词规定，在非交互 `never` 模式下可主动运行测试和 lint；在交互式 `untrusted` / `on-request` 模式下，通常等用户准备收尾时再建议验证，避免昂贵检查拖慢迭代；测试相关任务则可以主动验证。[Codex 官方源码：验证与审批](https://github.com/openai/codex/blob/83d1fe0e67b1323f71febc2925817732b449f1d9/codex-rs/core/gpt_5_2_prompt.md#L136-L153)

对 Xi 的启发：

- 权限决定“命令能否执行”，完成契约决定“证据是否足够”，两者不能混为一层；
- 让模型选择聚焦测试，项目规则只提供约束和推荐；
- 被拒绝或无法运行测试时，不应无限循环，应记录 `blocked_by_policy` 或 `unverified`。

## 2. Claude Code

Claude Code 的公开 Hooks 机制展示了更明确的“可插拔完成门”。`PostToolUse` 可在 Write/Edit 后异步运行测试并把结果作为 `additionalContext` 返回 Claude；测试失败后，Claude 在后续 loop 中能看到失败输出并继续处理。[Claude Code Hooks：Run tests after file changes](https://code.claude.com/docs/en/hooks#run-tests-after-file-changes)

`Stop` hook 可以返回 `decision: "block"` 和原因，阻止 Claude 结束；官方示例直接给出“请在结束前运行测试套件”。Prompt hook 还可以同时检查“用户任务是否完成、是否仍有错误、是否需要后续工作”，返回 `ok: false` 后，原因会成为 Claude 的下一条指令。[Claude Code Hooks：Stop decision control](https://code.claude.com/docs/en/hooks#stop-decision-control) [Check multiple conditions before stopping](https://code.claude.com/docs/en/hooks#check-multiple-conditions-before-stopping)

Claude Code 还提供实验性的 agent hook：它能读取文件、搜索代码和检查测试输出，再返回结构化的通过/拒绝决定。这证明“完成检查器”可以比简单命令模式更丰富，但官方仍建议生产环境优先使用确定性的 command hook。[Claude Code Hooks：Agent-based hooks](https://code.claude.com/docs/en/hooks#agent-based-hooks)

权限方面，Manual 模式下 Bash 通常需要批准，只有内置只读命令例外；其他模式和 allow/ask/deny 规则改变是否询问。Hook 保持沉默不会自动批准工具，它仍会进入正常权限流程。[Claude Code Permissions](https://code.claude.com/docs/en/permissions) [Hooks：How a hook resolves](https://code.claude.com/docs/en/hooks#how-a-hook-resolves)

对 Xi 的启发：

- CompletionContract 应当是 Runtime 的可插拔 policy，而不是写进某一道 benchmark 的 prompt；
- 拒绝完成时，把缺失证据作为普通 observation 返回模型，继续原 Agent loop；
- 必须设置最大拒绝次数或预算，避免“测试环境坏了—永远不许结束”的死循环。

## 3. SWE-agent 与 mini-SWE-agent

SWE-agent 的默认任务模板要求：先创建并运行复现脚本确认错误，修改源码后重新运行脚本确认修复，并考虑边界情况。[SWE-agent 默认配置](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/config/default.yaml#L13-L26)

它的 Agent-Computer Interface 还会在编辑时运行 linter；如果代码语法不正确，编辑不会通过。这是一种“尽早阻止明显坏状态”的局部验证，而不是等最后才发现补丁无法解析。[SWE-agent ACI](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/docs/background/aci.md#L7-L15)

更值得 Xi 借鉴的是 submit review：默认配置在提交时把完整 diff 返回给 Agent，要求它在最后一次修改后重新运行复现、删除复现脚本、撤销测试文件修改，然后再次提交。[SWE-agent submit review 配置](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/config/default.yaml#L47-L64)

mini-SWE-agent 把机制进一步简化。基础 runtime 反复执行“模型查询 → shell action → observation”，直到出现 exit 消息；它本身并不理解 pytest 是否通过。[mini-SWE-agent loop](https://github.com/SWE-agent/mini-swe-agent/blob/25941c89cfbc91eb40b3f8756348c91d9977d57e/src/minisweagent/agents/default.py#L89-L156) 普通配置通过 prompt 推荐复现、修复、再次验证，然后执行专门提交标记。[默认任务模板](https://github.com/SWE-agent/mini-swe-agent/blob/25941c89cfbc91eb40b3f8756348c91d9977d57e/src/minisweagent/config/default.yaml#L23-L33)

mini-SWE-agent 的 SWE-bench 配置则把补丁卫生写得很明确：只为修改过的源文件生成 patch，排除复现文件、测试和辅助脚本；随后必须查看 `patch.txt`，确认内容和 diff header，再执行不可逆的提交命令。[SWE-bench 配置](https://github.com/SWE-agent/mini-swe-agent/blob/25941c89cfbc91eb40b3f8756348c91d9977d57e/src/minisweagent/config/benchmarks/swebench.yaml#L75-L107)

对 Xi 的启发：

- 复现脚本和正式补丁应有明确边界；
- 最终 Patch Review 是独立于测试结果的证据；
- 不必让 Runtime 识别所有测试框架，但 Runtime 应识别“最后一次修改之后是否存在成功验证”和“最终 diff 是否已审查”。

## 4. Aider

Aider 默认会对编辑过的文件自动 lint；测试则由用户通过 `/test` 或 `--test-cmd` 指定，`--auto-test` 才会在每次 AI 编辑后自动运行。lint 或 test 返回非零退出码时，输出会交给模型，Aider 尝试修复错误。[Aider：Linting and testing](https://aider.chat/docs/usage/lint-test.html)

Aider 的早期代码编辑 benchmark 已经采用“第一次实现 → 运行单元测试 → 把失败输出发回模型 → 第二次修复”的闭环，而且只截取有限的失败输出，避免测试日志淹没上下文。[Aider 官方 benchmark 方法](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/website/docs/benchmarks.md#L101-L126)

在 SWE-bench harness 中，Aider 将编辑、lint、已有测试均无未解决错误定义为“plausible solution”；若不满足，就从干净状态重新尝试。隐藏 acceptance tests 始终在 Agent 外部运行，Agent 看不到它们；最终评分前还会丢弃 Agent 对测试文件的修改。[Aider SWE-bench 方法](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/website/_posts/2024-05-22-swe-bench-lite.md#L54-L83) [Testing and plausible solution](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/website/_posts/2024-05-22-swe-bench-lite.md#L298-L390)

这也提醒我们：测试通过只是“可接受候选”的证据，不等于真实 issue 已 resolved；最终 evaluator 必须保持独立。

## 5. 对 Xi 的具体建议

### 5.1 不做“测试命令白名单”，做验证证据协议

验证证据建议结构化记录：

```text
kind: test | reproduction | build | static | manual | none
command: 原始命令
exit_code: 退出码
started_after_last_change: true/false
scope: focused | related | full
executor: local | docker
timestamp / tool_call_id
```

Runtime 不需要猜出每个仓库的唯一正确测试命令。命令可以来自：

1. issue 中明确给出的命令；
2. `AGENTS.md` / 项目配置；
3. Benchmark manifest；
4. 模型根据 `pyproject.toml`、CI、已有测试和改动路径自主选择。

### 5.2 CompletionContract v2 的推荐规则

对于发生代码修改的任务，Agent 请求结束时检查：

1. 是否有非空、可应用的最终 patch；
2. 最后一次文件修改之后，是否有成功的相关验证；
3. 是否执行过最终 patch review；
4. 是否存在未解释的新增文件、测试修改或常见临时产物；
5. 是否有仍未处理的失败验证。

结果不要只有 true/false，而应至少区分：

- `verified_complete`：相关验证成功且 patch 已审查；
- `unverified_complete`：由于权限、依赖、环境或预算无法验证，但原因清楚；
- `rejected_continue`：仍有可修复的失败或缺少低成本证据，返回 loop；
- `blocked`：环境问题已重复出现，继续尝试没有意义。

### 5.3 验证失败的 loop

建议流程：

```text
模型选择验证命令
  → Policy / approval
  → Executor 执行
  → 结构化 verification event
  → 失败摘要返回模型
  → 模型修改或选择更合适的验证
  → 请求完成
  → CompletionContract 检查证据
```

只将最相关的失败片段返回上下文，完整日志保存在 Trace。连续运行完全相同且同样失败的命令应提示模型改变策略，避免无意义重试。

### 5.4 Patch Review 与临时文件

最终 review 应同时提供：

- `git diff --stat`；
- tracked unified diff；
- untracked 文件列表；
- 修改测试/配置/依赖文件的醒目标记；
- 常见临时文件提示，但不要仅凭文件名自动删除。

复现脚本默认写入 worktree 内的 `.xi/tmp/<run_id>/`，提取 SWE-bench `model_patch` 时排除该目录。正式新增测试仍然允许进入 patch，但必须由模型明确确认，不能把“所有 test 文件”一概删除。

### 5.5 权限与测试成本

- Policy 决定命令是否获准；CompletionContract 只读取已经发生的证据；
- 用户拒绝测试、Docker 不可用或依赖无法安装时，应允许 `unverified_complete`；
- 默认先跑聚焦验证，完整套件需要项目规则明确要求、用户批准或在无人值守 benchmark 中预授权；
- 真实 SWE-bench Pilot 中，Agent 可见已有测试和自行编写的复现，但不可见 `test_patch`、gold patch 和隐藏 evaluator 结果。

## 6. 对下一里程碑的判断

“Verification-Driven Completion v1”值得做，但建议把范围收敛为三个可泛化机制：

1. **最后修改后的验证证据**，而不是硬编码 pytest；
2. **完成请求可被拒绝并回到原 loop**，同时有拒绝次数和预算上限；
3. **最终 Patch Review + 临时产物隔离**。

这三点分别能直接应对当前 Pilot 暴露的“修改不完整”“实现错误未被发现”“调试文件污染补丁”，同时没有包含 Astropy、具体 instance ID、特定文件名或题目答案。之后用原 5 题和预注册的跨仓库 holdout 做配对实验，才能判断它是否真正泛化。

## 一手资料索引

- [Codex CLI features](https://developers.openai.com/codex/cli/features)
- [Codex 官方源码：模型提示词](https://github.com/openai/codex/blob/83d1fe0e67b1323f71febc2925817732b449f1d9/codex-rs/core/gpt_5_2_prompt.md)
- [Claude Code Hooks reference](https://code.claude.com/docs/en/hooks)
- [Claude Code Permissions](https://code.claude.com/docs/en/permissions)
- [SWE-agent 默认配置](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/config/default.yaml)
- [SWE-agent ACI](https://github.com/SWE-agent/SWE-agent/blob/3ea751c087f32b16e039a2233dd6eefecef325d5/docs/background/aci.md)
- [mini-SWE-agent 默认配置](https://github.com/SWE-agent/mini-swe-agent/blob/25941c89cfbc91eb40b3f8756348c91d9977d57e/src/minisweagent/config/default.yaml)
- [mini-SWE-agent SWE-bench 配置](https://github.com/SWE-agent/mini-swe-agent/blob/25941c89cfbc91eb40b3f8756348c91d9977d57e/src/minisweagent/config/benchmarks/swebench.yaml)
- [Aider lint/test 文档](https://aider.chat/docs/usage/lint-test.html)
- [Aider SWE-bench Lite 方法](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/aider/website/_posts/2024-05-22-swe-bench-lite.md)
