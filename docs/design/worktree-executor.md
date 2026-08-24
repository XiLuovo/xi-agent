# Worktree Executor v1 设计

## 目标与 seam

Worktree 是代码工作区生命周期 Adapter，不是新的 Agent loop，也不是命令执行器。
`WorktreeManager` 对调用者提供三个小接口：`create()` 创建 detached worktree，
`summary()` 返回可审计元数据，`remove()` 按 cleanup policy 回收或保留。Git 命令、
路径约束、错误处理和回收细节集中在该模块内；CLI 只做参数适配，AgentRuntime 继续
接收普通 `workspace` 路径和同一套 Executor/Policy。

## 生命周期

1. `create()` 校验源仓库可解析为 Git 根目录并读取 `HEAD`。
2. 在显式 worktree root 下生成唯一目录，执行 `git worktree add --detach`。
3. Runtime 使用新目录执行文件工具和 `run_command`；源仓库保持不变。
4. 事件记录 `workspace_mode`、`source_repo`、`worktree_path`、`base_revision` 和
   `cleanup_policy`，并追加 `worktree_created` / `worktree_removed`。
5. 默认执行 `git worktree remove --force`。`--keep-worktree` 不删除目录，生命周期
   状态为 `retained`，由用户自行处理。

worktree root 是显式删除范围：回收只操作本次 Manager 生成的路径，不能通过参数把
`git worktree remove` 指向 root 外部。回收失败保留结构化错误，不静默吞掉。

## Windows 进程树防御与回收兜底

在 Windows 上，`run_command` / adapter 对子命令以**进程树为单位**启动和终止
（`src/xi/process_tree.py`）：子进程带 `CREATE_NEW_PROCESS_GROUP` 作为新进程组
根，超时时用 `taskkill /PID <pid> /T /F` 终止**整棵**进程树。否则模型在
worktree 里跑的 `py -m pip install -e .` 一类命令超时后，只杀直接子进程会让
`pip` 再 spawn 的孙进程（python）成为**孤儿**，继续占用工作区目录，导致
`git worktree remove` 报 `Permission denied`、回收判 `cleanup_failed`。非
Windows 用进程组 + `SIGKILL` 等价处理。

配套兜底：`WorktreeManager.remove()` 在首次 `git worktree remove --force`
失败且目录仍在时，等待一小段延迟（`remove_retry_delay_seconds`，默认 1.5s，
给进程树释放目录句柄留时间）并 `git worktree prune` 后**再重试一次**；仍失败
才判 `cleanup_failed` 并保留明确错误。只重试一次，不无限重试、不吞掉错误。
这是平台通用防御，不针对任何具体仓库或命令。

## 边界

v1 使用 detached worktree，不创建分支、不 commit、不 merge、不自动提交 PR。保留的
worktree 适合人工查看 `git diff` 和自行提交。Worktree 只隔离代码目录；它不隔离宿主
进程、环境变量、工作区凭据或 Docker 容器。需要进程限制时仍应单独选择 Docker Executor，
两种隔离可以组合但语义不同。
