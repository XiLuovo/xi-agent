"""Command-line adapters for the shared Xi AgentRuntime."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence
from uuid import uuid4

try:  # Optional at import time; the package remains usable with ScriptedModel.
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - exercised only in dependency-free installs
    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        return False

try:  # Rich is declared by the project, but keep ``xi --help`` usable before install.
    from rich.console import Console
    from rich.panel import Panel
    from rich.prompt import Confirm, Prompt
    from rich.text import Text
except ImportError:  # pragma: no cover - exercised only in dependency-free installs
    class Text:
        def __init__(self, value: Any = "", style: str | None = None) -> None:
            self.value = str(value)

        def append(self, value: Any, style: str | None = None) -> None:
            self.value += str(value)

        def __str__(self) -> str:
            return self.value

    class Console:
        def __init__(self, *, stderr: bool = False) -> None:
            self._stream = sys.stderr if stderr else sys.stdout

        def print(self, *values: Any, **_kwargs: Any) -> None:
            rendered = " ".join(_strip_markup(str(value)) for value in values)
            print(rendered, file=self._stream)

    class Panel:
        def __init__(self, value: Any, **kwargs: Any) -> None:
            self.value = value

        @classmethod
        def fit(cls, value: Any, **kwargs: Any) -> "Panel":
            return cls(value, **kwargs)

        def __str__(self) -> str:
            return str(self.value)

    class Prompt:
        @staticmethod
        def ask(prompt: str, *, console: Console | None = None) -> str:
            return input(_strip_markup(prompt) + ": ")

    class Confirm:
        @staticmethod
        def ask(prompt: str, *, default: bool = False, console: Console | None = None) -> bool:
            answer = input(_strip_markup(prompt) + (" [Y/n]: " if default else " [y/N]: "))
            if not answer.strip():
                return default
            return answer.strip().lower() in {"y", "yes", "是"}

    def _strip_markup(value: str) -> str:
        return re.sub(r"\[/?[A-Za-z][^\]]*\]", "", value)

from .completion import (
    EvidenceCompletionContract,
    StrictCompletionContract,
    VerificationSpec,
    WorkspacePatchReviewer,
)
from .context import (
    ContextBuilder,
    RepoGraphContextBuilder,
    RepoMapContextBuilder,
    SearchContextBuilder,
)
from .events import Event, JsonlSessionStore
from .executor import DockerExecutor, DryRunExecutor, RestrictedLocalExecutor
from .executor import ToolResultVerificationExecutor
from .models import OpenAICompatibleModel, ScriptedModel
from .mcp import MCPDispatchExecutor, MCPError, MCPServerManager
from .policy import DefaultPolicy
from .replay import ReplayError, load_trace
from .runtime import AgentRuntime
from .session import SessionProjection, SessionProjectionError, project_session
from .tools import ToolExecutor
from .worktree import WorktreeError, WorktreeManager


_console = Console()
_error_console = Console(stderr=True)


def _configure_windows_utf8_streams() -> None:
    """Use UTF-8 for Windows stdout/stderr when their wrappers allow it."""

    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:
            # Embedded callers may replace the standard streams with wrappers
            # that expose but do not support reconfiguration. CLI startup must
            # remain usable in those hosts.
            continue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xi",
        description="Xi：在受限工作区内搜索、修改并验证代码的 Python Coding Agent",
    )
    parser.add_argument("command", nargs="?", help="可直接写任务，或使用 run 子命令")
    parser.add_argument("command_args", nargs="*", help="run 子命令后的任务文本")
    parser.add_argument("--task", help="--prompt 的兼容别名")
    parser.add_argument("-p", "--prompt", help="一次性执行任务后退出（headless）")
    parser.add_argument(
        "--workspace",
        help="源 Git 仓库或受限工作区；普通运行默认当前目录，resume/fork 使用来源 trace 工作区",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="在源 Git 仓库的 detached 临时 worktree 中执行本轮任务",
    )
    parser.add_argument(
        "--worktree-root",
        help="临时 worktree 的显式根目录；默认源仓库父目录下的 .xi-worktrees",
    )
    parser.add_argument(
        "--keep-worktree",
        action="store_true",
        help="任务结束后保留 worktree 供人工检查；默认自动回收",
    )
    parser.add_argument("--trace", help="JSONL trace 路径；默认写入 .xi/traces")
    parser.add_argument(
        "--at-event",
        help="fork 的来源 run_finished event_id",
    )
    parser.add_argument("--jsonl", action="store_true", help="--json 的兼容别名")
    parser.add_argument("--script", help="ScriptedModel 的 JSON/JSONL 响应文件")
    parser.add_argument("--model", help="OpenAI-compatible 模型名")
    parser.add_argument("--base-url", help="OpenAI-compatible API base URL")
    parser.add_argument("--api-key", help="API key；也可使用 XI_API_KEY/OPENAI_API_KEY")
    parser.add_argument(
        "--context-strategy",
        choices=("search", "repo-map", "repo-graph"),
        default="search",
        help=(
            "上下文策略：search 按需搜索；repo-map 预先提供受限仓库地图；"
            "repo-graph 在地图基础上按 Python 依赖关系与任务相关性排序"
        ),
    )
    parser.add_argument(
        "--context-budget-chars",
        type=int,
        help="显式启用上下文压缩的字符预算；默认关闭（不是 token 计数）",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "answer", "plan", "implement"),
        default="auto",
        help=(
            "任务能力模式：auto 为只读优先（交互可确认升级，Headless 拒绝副作用）；"
            "answer/plan 强制限制；implement 显式预授权修改和命令执行。默认 auto"
        ),
    )
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument(
        "--max-duration",
        type=float,
        default=None,
        help="运行时长上限（秒）；默认交互模式 1800，headless 300",
    )
    # default=None so the XI_MODEL_TIMEOUT fallback in models.py is reachable;
    # a concrete default here would silently shadow the environment variable.
    parser.add_argument(
        "--model-timeout",
        type=float,
        default=None,
        help="单次模型请求超时（秒）；默认 XI_MODEL_TIMEOUT 或 60",
    )
    parser.add_argument(
        "--model-max-retries",
        type=int,
        default=None,
        help=(
            "单次模型请求的重试次数；默认 XI_MODEL_MAX_RETRIES 或 2。"
            "一次调用的最坏时长约为 超时 ×（重试次数 + 1）加退避"
        ),
    )
    parser.add_argument("--command-timeout", type=float, default=30.0)
    parser.add_argument(
        "--executor",
        choices=("local", "docker"),
        default="local",
        help="命令执行后端：local 为受限本地进程；docker 为隔离容器",
    )
    parser.add_argument(
        "--docker-image",
        help="Docker Executor 镜像；默认 XI_DOCKER_IMAGE 或 python:3.11-slim",
    )
    parser.add_argument(
        "--allow-command",
        action="append",
        default=[],
        help="精确允许一条命令；可重复使用，适合固定 benchmark 测试命令",
    )
    parser.add_argument(
        "--require-file-change",
        action="store_true",
        help="完成前必须产生至少一次成功的文件修改；默认关闭",
    )
    parser.add_argument(
        "--require-tracked-change",
        action="store_true",
        help=(
            "完成前必须修改至少一个受版本控制（tracked）的源文件；"
            "仅新增未跟踪文件不算完成；默认关闭，SWE-bench Adapter 默认启用"
        ),
    )
    parser.add_argument(
        "--require-successful-command",
        action="append",
        default=[],
        help="完成前必须成功执行的精确命令；可重复使用，文件修改后需重新执行",
    )
    parser.add_argument(
        "--require-verification",
        action="store_true",
        help="启用 Verification-Driven Completion；要求修改后相关验证成功",
    )
    parser.add_argument(
        "--verification-kind",
        default="command",
        help="验证证据类型，例如 command、test 或 check",
    )
    parser.add_argument(
        "--verification-command",
        action="append",
        default=[],
        help="严格完成契约的验证命令；可重复使用",
    )
    parser.add_argument(
        "--verification-scope",
        action="append",
        default=[],
        help="验证相关的文件/目录 scope；可重复使用",
    )
    parser.add_argument(
        "--patch-review",
        action="store_true",
        help="完成前审查工作区补丁、未跟踪文件和疑似临时文件",
    )
    parser.add_argument(
        "--patch-review-exclude",
        action="append",
        default=[],
        help="补丁审查排除 glob；可重复使用，不会删除文件",
    )
    parser.add_argument(
        "--patch-review-exclude-dir",
        action="append",
        default=[],
        help="补丁审查排除目录名；可重复使用，不会删除目录",
    )
    parser.add_argument(
        "--patch-review-allow-untracked",
        action="append",
        default=[],
        help="允许保留的未跟踪文件 glob；未配置的未跟踪文件会拒绝完成",
    )
    parser.add_argument(
        "--patch-review-suspicious",
        action="append",
        default=[],
        help="显式疑似临时文件 glob；可重复使用",
    )
    parser.add_argument(
        "--allow-unverified-complete",
        action="store_true",
        help="没有可见验证命令时允许以 unverified_complete 结束",
    )
    parser.add_argument(
        "--completion-rejection-budget",
        type=int,
        default=3,
        help="完成拒绝上限；达到后标记 blocked",
    )
    parser.add_argument(
        "--repeated-failure-budget",
        type=int,
        default=2,
        help="相同验证失败重复次数上限",
    )
    parser.add_argument(
        "--no-progress-step-budget",
        type=int,
        help="连续无有效新观察的工具调用上限；默认关闭",
    )
    parser.add_argument(
        "--repeated-tool-failure-budget",
        type=int,
        help="相同失败工具调用重复上限；默认关闭",
    )
    parser.add_argument(
        "--empty-reply-retry-budget",
        type=int,
        default=2,
        help="模型返回空回复时的自动重试次数上限；默认 2，0 表示关闭",
    )
    parser.add_argument(
        "--verification-executor",
        default="tool-result",
        choices=("tool-result",),
        help="验证观察适配器；v1 默认复用当前 run_command 执行结果",
    )
    parser.add_argument(
        "--verification-image",
        help="验证环境请求镜像，仅记录/传递给验证适配器，不静默 fallback",
    )
    parser.add_argument("--auto-approve", action="store_true", help="自动批准未命中拒绝规则的命令")
    parser.add_argument("--dry-run", action="store_true", help="只记录修改和命令，不实际执行")
    parser.add_argument("--json", action="store_true", help="将事件以 JSONL 输出到 stdout")
    parser.add_argument(
        "--mcp-config",
        help="显式启动配置中的 MCP stdio Server；仅暴露明确列入只读信任清单的工具",
    )
    parser.add_argument("--version", action="version", version="xi-agent 0.1.0")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_windows_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    args.json = args.json or args.jsonl
    if args.command == "mcp":
        return _prepare_mcp_command(parser, args)
    if args.context_budget_chars is not None and args.context_budget_chars <= 0:
        parser.error("--context-budget-chars 必须是正整数")
    if args.completion_rejection_budget <= 0 or args.repeated_failure_budget <= 0:
        parser.error("完成拒绝和重复失败预算必须是正整数")
    for option, value in (
        ("--no-progress-step-budget", args.no_progress_step_budget),
        ("--repeated-tool-failure-budget", args.repeated_tool_failure_budget),
    ):
        if value is not None and value <= 0:
            parser.error(f"{option} 必须是正整数")
    if args.require_verification and not args.verification_command:
        parser.error("--require-verification 必须至少提供一个 --verification-command")
    if (
        args.verification_scope
        or args.patch_review_exclude
        or args.patch_review_exclude_dir
        or args.patch_review_allow_untracked
        or args.patch_review_suspicious
    ) and not (
        args.require_verification
        or args.patch_review
        or args.allow_unverified_complete
        or args.verification_command
        or args.require_tracked_change
    ):
        parser.error("验证 scope/补丁排除规则需要启用严格完成契约")
    if args.dry_run and args.executor == "docker":
        parser.error("--dry-run 与 --executor docker 不能同时使用")
    if args.docker_image and args.executor != "docker":
        parser.error("--docker-image 仅用于 --executor docker")
    if args.command != "fork" and args.at_event is not None:
        parser.error("--at-event 仅用于 xi fork")
    if args.keep_worktree and not args.worktree:
        parser.error("--keep-worktree 仅用于 --worktree")
    if args.worktree_root and not args.worktree:
        parser.error("--worktree-root 仅用于 --worktree")
    if args.worktree and args.command in {"resume", "fork", "replay"}:
        parser.error("--worktree 当前只支持新的普通任务，不支持 resume/fork/replay")
    if args.command == "replay":
        return _run_replay_command(parser, args)
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
    projection: SessionProjection | None = None
    session_action: str | None = None
    if args.command == "resume":
        session_action = "resume"
        projection = _load_resume_projection(parser, args)
        if projection is None:
            return 1
        prompt = args.prompt if args.prompt is not None else args.task
    elif args.command == "fork":
        session_action = "fork"
        projection = _load_fork_projection(parser, args)
        if projection is None:
            return 1
        prompt = args.prompt if args.prompt is not None else args.task
    else:
        prompt = _resolve_prompt(args)
    if args.json and prompt is None:
        parser.error("--json/--jsonl 仅用于一次性 headless 任务")
    source_workspace = (
        projection.workspace
        if projection is not None and args.workspace is None
        else Path(args.workspace or ".").expanduser().resolve()
    )
    if projection is not None and source_workspace != projection.workspace:
        parser.error(
            f"{session_action} 必须使用来源 trace 中记录的工作区；当前为 "
            f"{source_workspace}"
        )
    if not source_workspace.exists() or not source_workspace.is_dir():
        parser.error(f"工作区不是目录: {source_workspace}")
    worktree_manager: WorktreeManager | None = None
    worktree_record = None
    workspace = source_workspace
    if args.worktree:
        worktree_manager = WorktreeManager(
            source_workspace,
            root=args.worktree_root,
            keep=args.keep_worktree,
        )
        try:
            worktree_record = worktree_manager.create()
        except WorktreeError as exc:
            _error_console.print(Text(f"worktree 创建失败：{exc}", style="red"))
            return 1
        workspace = worktree_record.worktree_path
    if session_action == "resume" and projection is not None:
        trace_path = projection.source
    elif session_action == "fork" and projection is not None:
        trace_path = _resolve_fork_trace_path(parser, args.trace, workspace, projection)
    else:
        trace_path = _resolve_trace_path(
            args.trace,
            source_workspace if worktree_record is not None else workspace,
        )
    if session_action == "resume" and projection is not None and args.trace is not None:
        requested_trace = Path(args.trace).expanduser().resolve()
        if requested_trace != projection.source:
            parser.error("resume 会继续写入原 trace，不能通过 --trace 改写到其他文件")

    on_append = _print_event if args.json else (_render_interactive_event if prompt is None else None)
    store: JsonlSessionStore | None = None
    mcp_manager: MCPServerManager | None = None
    additional_tools = ()
    additional_readonly_tools: tuple[str, ...] = ()
    exit_code = 1
    try:
        store = JsonlSessionStore(trace_path, on_append=on_append)
        model = _build_model(args)
        executor = _build_executor(args, workspace)
        if args.mcp_config:
            mcp_manager = MCPServerManager.from_config(args.mcp_config)
            executor = MCPDispatchExecutor(executor, mcp_manager)
            additional_tools = mcp_manager.tools
            additional_readonly_tools = mcp_manager.tool_names
        context_strategy = projection.context_strategy if projection is not None else args.context_strategy
        context_budget_chars = (
            args.context_budget_chars
            if args.context_budget_chars is not None
            else (projection.context_budget_chars if projection is not None else None)
        )
        completion_contract, patch_reviewer = _build_completion_contract(args, workspace)
        verification_executor = ToolResultVerificationExecutor(
            actual_executor=args.executor,
            requested_image=args.verification_image,
            fallback=False,
            config={"adapter": args.verification_executor},
        )
        runtime = AgentRuntime(
            model,
            workspace=workspace,
            executor=executor,
            policy=DefaultPolicy(
                allowed_commands=args.allow_command,
                additional_readonly_tools=additional_readonly_tools,
            ),
            additional_tools=additional_tools,
            additional_readonly_tools=additional_readonly_tools,
            session_store=store,
            context_builder=_build_context_builder(context_strategy),
            completion_contract=completion_contract,
            max_steps=args.max_steps,
            max_duration_seconds=(
                args.max_duration
                if args.max_duration is not None
                else (1800.0 if prompt is None else 300.0)
            ),
            interactive=prompt is None,
            auto_approve=args.auto_approve,
            approval_callback=_approval_prompt,
            context_budget_chars=context_budget_chars,
            workspace_metadata=(worktree_record.summary() if worktree_record else None),
            patch_reviewer=patch_reviewer,
            completion_rejection_budget=args.completion_rejection_budget,
            repeated_failure_budget=args.repeated_failure_budget,
            verification_executor=verification_executor,
            no_progress_step_budget=args.no_progress_step_budget,
            repeated_tool_failure_budget=args.repeated_tool_failure_budget,
            empty_reply_retry_budget=args.empty_reply_retry_budget,
            mode=args.mode,
        )
        if session_action == "resume" and projection is not None:
            runtime.restore_session(projection)
        elif session_action == "fork" and projection is not None:
            runtime.fork_session(projection)
        if prompt is not None:
            result = runtime.run(
                prompt,
                interactive=False,
                continue_session=projection is not None,
            )
            if not args.json:
                _console.print(Text(result.text))
                _error_console.print(Text(f"trace: {trace_path}", style="dim"))
            exit_code = 0 if result.success else 1
        else:
            exit_code = _interactive_loop(runtime, trace_path)
    except KeyboardInterrupt:
        _error_console.print("\n已退出。")
        exit_code = 130
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            message = Text("xi 启动失败：", style="red")
            message.append(str(exc))
            _error_console.print(message)
        exit_code = 1
    finally:
        if mcp_manager is not None:
            mcp_manager.close()
        if worktree_manager is not None and worktree_record is not None:
            try:
                cleanup = worktree_manager.remove()
                lifecycle_events = list(store.events) if store is not None else []
                if lifecycle_events:
                    last_event = lifecycle_events[-1]
                    payload = worktree_record.summary()
                    payload.update({"cleanup": cleanup.summary(), "state": cleanup.state})
                    if store is not None:
                        store.append(
                            Event(
                                type="worktree_removed",
                                run_id=last_event.run_id,
                                session_id=last_event.session_id,
                                parent_id=last_event.event_id,
                                payload=payload,
                            )
                        )
                if cleanup.error:
                    exit_code = 1
                    _error_console.print(Text(f"worktree 回收失败：{cleanup.error}", style="red"))
            except WorktreeError as exc:
                exit_code = 1
                _error_console.print(Text(f"worktree 生命周期失败：{exc}", style="red"))
        if store is not None:
            store.close()
    return exit_code


def _prepare_mcp_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    parts = list(args.command_args)
    if len(parts) != 2 or parts[0] != "inspect":
        parser.error("用法：xi mcp inspect <config.json> [--json]")
    try:
        manager = MCPServerManager.from_config(parts[1], inspect_all=True)
    except MCPError as exc:
        _error_console.print(Text(f"MCP Server 检查失败：{exc}", style="red"))
        return 1
    try:
        tools = manager.inspect()
    finally:
        manager.close()
    if args.json:
        print(json.dumps({"tools": tools}, ensure_ascii=False))
    elif not tools:
        _console.print("这些 MCP Server 没有公开 Tools。")
    else:
        for tool in tools:
            trust = "已列入只读信任清单" if tool["trusted_read_only"] else "未信任（不会暴露给模型）"
            _console.print(Text(
                f"{tool['qualified_name']} [{trust}]\n"
                f"  server: {tool['server']}\n"
                f"  server description (untrusted): {tool['server_description_untrusted']}\n"
                f"  local trusted description: {tool['trusted_description'] or '(none)'}\n"
                f"  input schema: {json.dumps(tool['input_schema'], ensure_ascii=False)}"
            ))
    return 0


def _run_replay_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.prompt is not None or args.task is not None:
        parser.error("replay 不接受任务 prompt；用法：xi replay <trace.jsonl>")
    if len(args.command_args) != 1:
        parser.error("用法：xi replay <trace.jsonl>")
    try:
        trace = load_trace(args.command_args[0])
    except ReplayError as exc:
        message = Text("replay 失败：", style="red")
        message.append(str(exc))
        _error_console.print(message)
        return 1
    _console.print(Text(trace.render()))
    return 0


def _load_resume_projection(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> SessionProjection | None:
    if len(args.command_args) != 1:
        parser.error("用法：xi resume <trace.jsonl>；继续任务可加 -p \"任务\"")
    try:
        return project_session(args.command_args[0])
    except SessionProjectionError as exc:
        message = Text("resume 失败：", style="red")
        message.append(str(exc))
        _error_console.print(message)
        return None


def _load_fork_projection(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> SessionProjection | None:
    if len(args.command_args) != 1 or not args.at_event:
        parser.error(
            "用法：xi fork <source-trace> --at-event <run_finished事件ID>；"
            "执行一轮可加 -p \"任务\""
        )
    try:
        return project_session(
            args.command_args[0],
            at_event_id=args.at_event,
        )
    except SessionProjectionError as exc:
        message = Text("fork 失败：", style="red")
        message.append(str(exc))
        _error_console.print(message)
        return None


def _resolve_prompt(args: argparse.Namespace) -> str | None:
    if args.prompt is not None:
        return args.prompt
    if args.task is not None:
        return args.task
    if args.command == "run":
        value = " ".join(args.command_args).strip()
        return value or None
    if args.command:
        suffix = " ".join(args.command_args).strip()
        return (args.command + (" " + suffix if suffix else "")).strip()
    return None


def _build_completion_contract(
    args: argparse.Namespace,
    workspace: Path,
):
    strict_enabled = bool(
        args.require_verification
        or args.patch_review
        or args.allow_unverified_complete
        or args.verification_command
        or args.verification_scope
        or args.require_tracked_change
    )
    if strict_enabled:
        commands = tuple(
            dict.fromkeys(
                [
                    *args.verification_command,
                    *args.require_successful_command,
                ]
            )
        )
        spec = VerificationSpec(
            kind=args.verification_kind,
            commands=commands,
            scope=tuple(args.verification_scope),
            required=bool(args.require_verification or commands),
            allow_unverified=bool(args.allow_unverified_complete),
        )
        reviewer = WorkspacePatchReviewer(
            workspace,
            exclude_patterns=args.patch_review_exclude,
            exclude_dirs=args.patch_review_exclude_dir,
            suspicious_patterns=args.patch_review_suspicious,
            allowed_untracked_patterns=args.patch_review_allow_untracked,
        )
        return (
            StrictCompletionContract(
                require_file_change=bool(args.require_file_change),
                require_tracked_change=bool(args.require_tracked_change),
                verification_spec=spec,
                patch_review_required=True,
                allow_unverified_complete=args.allow_unverified_complete,
                repeated_failure_budget=args.repeated_failure_budget,
            ),
            reviewer,
        )
    if args.require_file_change or args.require_successful_command:
        return (
            EvidenceCompletionContract(
                require_file_change=args.require_file_change,
                required_commands=args.require_successful_command,
            ),
            None,
        )
    return None, None


def _build_model(args: argparse.Namespace):
    if args.script:
        path = Path(args.script).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"script 文件不存在: {path}")
        return ScriptedModel(_load_script(path))
    return OpenAICompatibleModel(
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        timeout_seconds=args.model_timeout,
        max_retries=args.model_max_retries,
    )


def _build_context_builder(strategy: str) -> ContextBuilder:
    """Map the strategy name to a builder.

    All three strategies share the same Runtime, tools and Policy; only the
    pre-model context differs, which is what makes them comparable in the
    benchmark.
    """

    if strategy == "repo-graph":
        return RepoGraphContextBuilder()
    if strategy == "repo-map":
        return RepoMapContextBuilder()
    return SearchContextBuilder()


def _build_executor(args: argparse.Namespace, workspace: Path) -> ToolExecutor:
    if args.dry_run:
        return DryRunExecutor(workspace)
    if args.executor == "docker":
        executor = DockerExecutor(
            workspace,
            image=args.docker_image,
            command_timeout_seconds=args.command_timeout,
        )
        if not executor.available:
            raise RuntimeError(executor.availability_error or "Docker CLI 不可用")
        return executor
    return RestrictedLocalExecutor(
        workspace,
        command_timeout_seconds=args.command_timeout,
    )


def _load_script(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(value, list):
        return value
    return [value]


def _resolve_trace_path(raw: str | None, workspace: Path) -> Path:
    if raw:
        return Path(raw).expanduser().resolve()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return workspace / ".xi" / "traces" / f"{stamp}-{uuid4().hex[:8]}.jsonl"


def _resolve_fork_trace_path(
    parser: argparse.ArgumentParser,
    raw: str | None,
    workspace: Path,
    projection: SessionProjection,
) -> Path:
    trace_path = _resolve_trace_path(raw, workspace)
    if trace_path == projection.source:
        parser.error("fork 必须写入新 trace，不能覆盖或追加来源 trace")
    if trace_path.exists():
        parser.error(f"fork 目标 trace 已存在，必须使用新路径: {trace_path}")
    return trace_path


def _print_event(event) -> None:
    print(event.to_json(), flush=True)


def _render_interactive_event(event) -> None:
    payload = event.payload
    if event.type == "model_requested":
        _console.print(Text(f"思考中（第 {payload.get('step')} 步）…", style="dim"))
    elif event.type == "tool_started":
        line = Text("→ ", style="cyan")
        line.append(str(payload.get("tool")))
        _console.print(line)
    elif event.type == "tool_finished":
        succeeded = bool(payload.get("success"))
        line = Text("✓ " if succeeded else "✗ ", style="green" if succeeded else "red")
        line.append(str(payload.get("tool")))
        _console.print(line)
    elif event.type == "policy_decided" and payload.get("decision") == "deny":
        line = Text("策略拒绝：", style="yellow")
        line.append(str(payload.get("reason")))
        _console.print(line)
    elif event.type == "completion_decided" and payload.get("accepted") is False:
        missing = payload.get("missing") or []
        line = Text("完成契约要求继续：", style="yellow")
        line.append("；".join(str(item) for item in missing))
        _console.print(line)


def _approval_prompt(tool_name, arguments, _decision) -> bool:
    details = json.dumps(dict(arguments), ensure_ascii=False, indent=2)
    _console.print(Panel(Text(details), title=f"需要确认：{tool_name}", border_style="yellow"))
    return Confirm.ask("允许执行？", default=False, console=_console)


def _interactive_loop(runtime: AgentRuntime, trace_path: Path) -> int:
    _console.print(
        Panel.fit(
            "输入任务开始；[bold]/help[/bold] 查看命令；[bold]/exit[/bold] 退出。",
            title="Xi Coding Agent",
            border_style="cyan",
        )
    )
    while True:
        try:
            task = Prompt.ask("\n[bold cyan]你[/bold cyan]", console=_console).strip()
        except EOFError:
            task = "/exit"
        if not task:
            continue
        if task in {"/exit", "/quit", ":q"}:
            _console.print(Text(f"会话 trace: {trace_path}", style="dim"))
            return 0
        if task == "/help":
            _console.print("直接输入任务；[bold]/reset[/bold] 清除对话上下文；[bold]/exit[/bold] 退出。")
            continue
        if task == "/reset":
            runtime.reset_conversation()
            _console.print("已清除当前对话上下文。")
            continue
        result = runtime.run(task, interactive=True, continue_session=True)
        # 最终回答直接输出纯文本：Panel 的边框字符（│、┌ 等）会被终端选区
        # 一起复制，粘贴出去会污染答案。成功/失败只用颜色区分，颜色不会
        # 进入剪贴板。
        _console.print()
        _console.print(
            Text(result.text, style=None if result.success else "red"),
        )


__all__ = ["build_parser", "main"]
