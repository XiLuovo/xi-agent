# Verification-Driven Completion v1

## 目标

Xi 的普通交互默认保持兼容，不把所有任务强制绑定到 pytest 或完整测试套件。
需要质量门的任务可启用严格 CompletionContract：最后一次成功文件修改后必须有
相关验证证据，并通过最终 Patch Review；验证失败会反馈给同一 Agent Loop。

## 领域状态

- `verified_complete`：声明的验证和补丁审查都通过；
- `unverified_complete`：没有可见验证命令，但任务显式允许诚实未验证结束；
- `rejected_continue`：证据缺失或验证失败，模型收到结构化反馈并继续；
- `blocked`：重复失败或完成拒绝预算耗尽，运行明确终止。

## CLI 配置

```powershell
xi -p "修复并验证" `
  --require-verification `
  --verification-kind test `
  --verification-command "python -m unittest -q test_example.py" `
  --verification-scope src `
  --patch-review `
  --completion-rejection-budget 3 `
  --repeated-failure-budget 2
```

没有可见验证命令时，可以显式使用 `--allow-unverified-complete`；结果会记录
`unverified_complete`，不会伪装成已验证。`--patch-review-exclude` 接受 glob 形式的
生成文件排除规则，审查器不会自动删除任何文件。

## 通用补丁卫生规则（v13 补强）

以下五条规则只基于"文件是否被跟踪 / 是否被忽略 / 是否显式允许"等通用属性，
不针对任何具体仓库、题目、文件名或标准答案：

1. **未跟踪文件默认不进最终 patch。** `WorkspacePatchReviewer` 对比初始快照与最终
   工作区：相对快照新出现且未匹配 `allowed_untracked_patterns`（CLI
   `--patch-review-allow-untracked` / 实例元数据 `patch_review_allow_untracked`）的
   文件进入 `suspicious_files`，`passed=False`。Adapter 导出前再次审查，
   `export_paths` 排除 suspicious 文件后再取 `git diff`，因此 Agent 自创的临时
   复现/调试脚本不会混入最终 patch；带未配置未跟踪文件的实例会被分类为
   `patch_review_failure` 而不是产出脏 patch。显式允许的未跟踪文件可以保留。
   glob 语义：模式同时与完整相对路径和 basename 做 `fnmatch` 匹配（模式中的
   反斜杠统一归一为 `/`），与平台的 `git ls-files` posix 输出保持一致。
2. **untracked 判定与 Git 的 `.gitignore` 语义对齐。** `WorkspacePatchReviewer`
   不要求 Git、按磁盘快照枚举；Git 工作区的调用方（SWE-bench Adapter）用
   `git ls-files --others --ignored --exclude-standard` 计算被忽略的 untracked
   文件并经 `git_ignored_files` 传入，这些被 `.gitignore` 忽略的构建产物
   （如 `pip install -e` 生成的 `.c`/`.h`/`_version.py`）不算 changed/untracked/
   suspicious、绝不进 patch，与 `_git_patch` 导出时用的 untracked 枚举语义保持
   一致，避免合法构建产物被误判为可疑文件。这是通用语义，不针对任何具体
   仓库或文件名；不传该参数时 reviewer 行为与之前完全一致。
3. **严格模式可要求 tracked 源码变更。** `StrictCompletionContract` 新增
   `require_tracked_change`（默认 `False` 保持兼容；CLI 参数
   `--require-tracked-change`，本身即可启用严格契约）。开启后 `evaluate()`
   要求最终 Patch Review 的 `tracked_changed_files` 非空，否则进入
   `rejected_continue` 并反馈"尚未修改任何受版本控制的源文件"；review 缺失时
   复用现有"尚未完成最终补丁审查"反馈。这挡住了"只新增一个 untracked 复现
   脚本就宣称完成、没有修改任何受版本控制源码"的假完成。
4. **SWE-bench worktree 强制字节一致（Windows 行尾防御）。** Adapter 创建
   worktree 时通过 `WorktreeManager(local_git_config=...)` 注入
   `core.autocrlf=false` 与 `core.fileMode=false`：配置随 `git -c ... worktree add`
   在 checkout 时生效，并持久化到 worktree 的 local 配置（随 worktree 一起
   回收，不触碰源仓库或宿主全局配置）。否则 Windows 宿主的
   `core.autocrlf=true` 会把 checkout 写成 CRLF，而 `_git_base_snapshot` 从
   git blob（LF）取基线，字节不一致会把整个仓库误判为已修改，进而让
   `git diff` 命令行超长（WinError 206）。配套防御：`_git_patch` 的
   `include_paths` 按每批 50 个路径分批执行 `git diff` 再拼接
   （`_path_batches` 纯函数），极端情况下单条命令也不会超过平台长度上限。

5. **验证后清理复现/临时文件（源头 + 兜底指引）。** 验证驱动契约鼓励模型
   "修改后运行验证命令"，而基准环境里模型通常只能自建复现脚本做验证；为避免
   验证完脚本残留被 untracked 门拦截，机制从两侧引导模型清理：
   - 源头——Adapter 给 Xi CLI 的任务提示词尾部追加通用工作流说明：复现/验证
     脚本是临时工具，验证完成后必须删除（或移入工作区临时目录），最终补丁只
     含受版本控制源码的真实修改；
   - 兜底——严格契约在 Patch Review 失败且存在可疑文件时，`missing` 反馈会
     列出具体文件并明确指引"删除这些临时/复现文件，或确认属于正式交付产物后
     通过补丁审查配置允许，然后再请求完成"。
   两侧措辞均为通用规则，与 SWE-agent submit review 的"提交前清理复现脚本、
   还原测试修改"语义对齐，不针对任何具体仓库、题目或文件名。

## 事件与预算

严格运行会追加 `verification_observed`、`patch_reviewed` 和增强的
`completion_decided` 事件。`run_finished`/`run_failed` 记录：

- `completion_status`；
- `termination_reason`；
- `steps_used`；
- `completion_rejections`；
- `verification_attempts`；
- `repeated_failure_count`；
- Patch Review 摘要。

验证执行通过 `VerificationExecutor` seam 适配：默认适配器只观察当前
`run_command` 的结果，不偷偷执行第二个命令；嵌入者或评测 harness 可以替换为 fake、
容器或其他验证环境。Trace 的 `verification_environment` 记录 requested image、实际
executor、适配器名称和 `fallback=false`，不会把 hidden test 或 gold patch 传给模型。

验证失败仍使用同一 Runtime Loop，不偷偷提高 `max_steps` 或 `max_duration`。相同命令
和失败输出重复达到预算时标记 `blocked`，防止坏环境或无效策略形成无限循环。

## SWE-bench Adapter

外部任务默认启用文件修改门、tracked 源码修改门（`--require-tracked-change`，
实例元数据 `require_tracked_change: false` 可覆盖关闭）和 Patch Review；如果
instance 元数据显式提供 `verification_command`（也接受通用
`test_command`/`test_cmd` 字段），Adapter 会要求修改后该验证成功。没有可见命令时
允许 `unverified_complete`，并在 Trace/报告中保留状态。Adapter 不针对具体仓库、
instance、文件名或标准答案硬编码验证逻辑。普通交互任务不默认启用这些门。

Adapter 在导出 prediction 前再次执行独立 Patch Review。显式配置的 glob/目录可隔离
生成或临时文件；未配置允许规则的未跟踪文件、格式异常 patch 或审查失败会分类为
`patch_review_failure`，不会把脏 patch 当作成功，也不会自动删除用户文件。导出审查
的 untracked 判定与 `.gitignore` 对齐（上文第 2 条），构建产物不会造成误判。

Runtime 还支持可选的 `no_progress_step_budget` 与 `repeated_tool_failure_budget`。
默认关闭，严格任务可启用；连续相同工具失败或无有效新观察会以
`termination_reason=stagnated` 提前结束，并记录 `no_progress_steps` 和
`repeated_tool_failure_count`。

Windows 平台通用防御：命令执行与 worktree 回收以**进程树**为单位——子进程
超时被终止时整棵进程树一并杀掉（`taskkill /T`），避免模型 spawn 的孙进程
（如 pip install 派生的 python）成为孤儿占用 worktree 目录，导致
`git worktree remove` 报 Permission denied；回收失败时还会带延迟重试一次。
详见 [Worktree Executor 设计](../design/worktree-executor.md) 的
"Windows 进程树防御与回收兜底"一节。

本实验记录只描述机制，不包含真实 Pilot 成绩；真实任务需单独固定模型、镜像、命令、
预算和数据版本。

## 本轮离线 probe

```powershell
.\.venv\Scripts\python.exe .xi\verification-v13-probe.py
```

结果：退出码 `0`。Runtime 在重复失败第 2 步以 `termination_reason=stagnated` 阻塞，
记录 `repeated_tool_failure_count=1`；Adapter 把包含未配置未跟踪文件的结果标记为
`patch_review_failure`，导出 patch 为 `130` 字节且不含该临时文件；普通 permissive
Runtime 仍以 `unverified_complete` 正常成功。该 probe 使用 fake/ScriptedModel 和本地
临时 Git 仓库，不调用真实模型或官方 evaluator。

通用规则回归测试位于 `tests/test_completion.py`（reviewer 契约/字节语义/
`git_ignored_files` 语义）与 `tests/test_swebench_adapter_git.py`（worktree 字节
一致性、`_git_patch` 分批、`.gitignore` 对齐的端到端 git 用例），无新依赖：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_completion.py tests\test_swebench_adapter_git.py -q
```

最新一次运行结果：聚焦 `9 passed`，项目回归 `pytest tests -q` 为 `19 passed`
（未运行真实模型或官方 evaluator）。
