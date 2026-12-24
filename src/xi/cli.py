"""Command-line adapters for the shared Xi AgentRuntime."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Sequence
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
            print(rendered, file=self._stream, end=_kwargs.get("end", "\n"), flush=True)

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

try:  # Optional: Claude-Code-style slash-command completion.
    from prompt_toolkit import PromptSession
    from prompt_toolkit.application import run_in_terminal
    from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.history import InMemoryHistory
    from prompt_toolkit.key_binding import KeyBindings
except ImportError:  # pragma: no cover - exercised when the optional extra is absent
    PromptSession = None  # type: ignore[assignment]
    run_in_terminal = None  # type: ignore[assignment]
    AutoSuggestFromHistory = None  # type: ignore[assignment]
    Completer = object  # type: ignore[assignment,misc]
    Completion = None  # type: ignore[assignment]
    InMemoryHistory = None  # type: ignore[assignment]
    KeyBindings = None  # type: ignore[assignment]


_PROMPT_TOOLKIT_AVAILABLE = PromptSession is not None

from .completion import (
    EvidenceCompletionContract,
    StrictCompletionContract,
    VerificationSpec,
    WorkspacePatchReviewer,
)
from .context import (
    DEFAULT_MAX_FILES,
    ContextBuilder,
    Experience,
    RepoGraphContextBuilder,
    RepoMapContextBuilder,
    SearchContextBuilder,
)
from .events import Event, JsonlSessionStore
from .goals import GoalError, GoalStore
from .executor import DockerExecutor, DryRunExecutor, RestrictedLocalExecutor
from .executor import ToolResultVerificationExecutor
from .model_config import add_profile_arguments, add_stream_arguments, list_profiles, resolve_model_selection
from .models import ScriptedModel
from .memory import MemoryError, MemoryStore
from .mcp import MCPDispatchExecutor, MCPError, MCPServerManager
from .policy import DefaultPolicy
from .replay import ReplayError, load_trace
from .recall import redact_text
from .recall_index import RecallIndex, RecallIndexError
from .runtime import AgentRuntime
from .session import SessionProjection, SessionProjectionError, project_session
from .tools import ToolExecutor
from .worktree import GoalWorktreeManager, WorktreeError, WorktreeManager


_console = Console()
_error_console = Console(stderr=True)


_HELP_TEXT = """Xi 常用命令

开始
  xi                          交互模式
  xi --tui                    全屏 TUI（可点击折叠思考过程，需要 textual）
  xi "任务"                    直接跑一个任务
  xi -p "任务"                 一次性执行后退出
  xi resume <trace.jsonl>      继续会话
  xi replay <trace.jsonl>      回放
  交互中 Ctrl+T 展开最近一次思考过程（无 prompt_toolkit 时用 /thinking）

记忆
  xi memory                    管理工作区记忆
  xi memory list               看当前会注入什么
  xi memory pending            看模型写入的候选
  xi memory approve <id>       批准候选，进入索引
  xi memory reject <id>        拒绝候选
  xi memory add                交互式添加一条
  xi memory show <id>          看一条正文
  xi memory path               看记忆目录
  xi memory reindex            重建 MEMORY.md
  xi memory rebuild            从 events.jsonl 重建 topics
  xi memory consolidate        检查过期/重复（默认只报告）
  （启动时加 --memory=read 才会注入；模型写入用 --memory=write）

检索
  xi recall "关键词"           搜索当前工作区已保存的 trace（M3 FTS5）
  xi recall "关键词" --trace-dir DIR --recall-rebuild

目标
  xi goal create "描述"         创建跨 Run 的持久目标
  xi goal run <id>              在持久隔离 worktree 中开始目标
  xi goal resume <id>           在同一 worktree 从最近 Trace 续接
  xi goal show <id>             查看状态与关联 Run
  xi goal list                  列出当前工作区目标
  xi goal complete <id>         人工确认完成
  xi goal cancel <id>           取消目标

常用开关
  --memory=read                开启只读记忆
  --memory=write               开启模型写入候选（需审核）
  --context-budget-chars N     开启上下文压缩
  --recall=auto                压缩后允许回查（默认）
  --mode implement             允许改代码/跑命令

更多
  xi --help                    完整参数
  xi help memory               记忆详细说明
"""


_MEMORY_HELP_TEXT = """工作区记忆

  xi memory                    显示本帮助
  xi memory list               看会被注入的条目
  xi memory pending            看模型写入的待审候选
  xi memory approve <id>       批准候选，进入索引
  xi memory reject <id>        拒绝候选
  xi memory add                交互式添加一条（人写，直接生效）
  xi memory show <id>          看一条正文
  xi memory path               打印记忆目录
  xi memory reindex            重建 MEMORY.md
  xi memory rebuild            从 events.jsonl 重建 topics
  xi memory consolidate        检查过期/重复（默认只报告）

rebuild 对 M2b 之前的旧目录要用 --memory-from-topics 导入事件；
consolidate 真正执行拒绝/标记 stale 要加 --memory-apply。

启动时加 --memory=read 才会把索引注入模型。
模型写入要加 --memory=write；写入的是候选，默认不进索引，需 approve。
记忆默认放在工作区外的本地状态目录；同一 git 仓库的 worktree 共用。
仓库内的 .xi/memory 按 source=repo 处理，不会注入，也读不到。
"""


_SLASH_COMMANDS: tuple[tuple[str, str], ...] = (
    ("/help", "查看可用命令"),
    ("/memory", "查看记忆状态/帮助"),
    ("/memory list", "看会被注入的记忆"),
    ("/memory pending", "看模型写入的待审候选"),
    ("/memory approve ", "批准候选（后接 id）"),
    ("/memory reject ", "拒绝候选（后接 id）"),
    ("/memory add", "交互式添加一条"),
    ("/memory show ", "看一条正文（后接 id）"),
    ("/memory path", "打印记忆目录"),
    ("/memory reindex", "重建 MEMORY.md"),
    ("/memory rebuild", "从 events.jsonl 重建 topics"),
    ("/memory consolidate", "检查过期/重复（只报告）"),
    ("/reset", "清除当前对话上下文"),
    ("/exit", "退出"),
    ("/quit", "退出"),
)


def _slash_completions(text: str) -> list[tuple[str, str]]:
    if not text.startswith("/"):
        return []
    return [
        (command, description)
        for command, description in _SLASH_COMMANDS
        if command.startswith(text) and command != text
    ]


if _PROMPT_TOOLKIT_AVAILABLE:
    class _SlashCommandCompleter(Completer):  # type: ignore[misc,valid-type]
        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            for command, description in _slash_completions(text):
                yield Completion(  # type: ignore[misc]
                    command,
                    start_position=-len(text),
                    display=command,
                    display_meta=description,
                )
else:
    _SlashCommandCompleter = None


def _thinking_key_bindings(on_thinking: Any | None) -> Any | None:
    if not _PROMPT_TOOLKIT_AVAILABLE or on_thinking is None:
        return None
    assert KeyBindings is not None
    bindings = KeyBindings()

    @bindings.add("c-t")
    def _show_thinking(event) -> None:
        try:
            if run_in_terminal is not None:
                run_in_terminal(on_thinking)
            else:
                on_thinking()
        except Exception:
            on_thinking()

    return bindings


def _build_prompt_session(*, on_thinking: Any | None = None) -> Any | None:
    if not _PROMPT_TOOLKIT_AVAILABLE:
        return None
    try:
        bindings = _thinking_key_bindings(on_thinking)
        kwargs: dict[str, Any] = {}
        if bindings is not None:
            kwargs["key_bindings"] = bindings
        return PromptSession(  # type: ignore[misc]
            completer=_SlashCommandCompleter(),
            complete_while_typing=True,
            history=InMemoryHistory(),
            auto_suggest=AutoSuggestFromHistory(),
            reserve_space_for_menu=8,
            **kwargs,
        )
    except Exception:
        # prompt_toolkit can refuse a redirected/non-console stdout; the
        # plain rich Prompt remains a usable fallback.
        return None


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
        epilog="常用：xi help；记忆：xi memory；完整参数：xi --help",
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
        "--trace-dir",
        help="xi recall 搜索的 trace 目录；默认 <workspace>/.xi/traces",
    )
    parser.add_argument(
        "--recall-rebuild",
        action="store_true",
        help="xi recall 时强制重建 FTS5 索引",
    )
    parser.add_argument(
        "--recall-limit",
        type=int,
        default=5,
        help="xi recall 返回条数（1–5，默认 5）",
    )
    parser.add_argument(
        "--recall-offset",
        type=int,
        default=0,
        help="xi recall 分页偏移（默认 0）",
    )
    parser.add_argument(
        "--at-event",
        help="fork 的来源 run_finished event_id",
    )
    parser.add_argument("--jsonl", action="store_true", help="--json 的兼容别名")
    parser.add_argument("--script", help="ScriptedModel 的 JSON/JSONL 响应文件")
    parser.add_argument("--subagents", action="store_true", help="启用只读 Explorer/Reviewer、子任务管理和 repo_nav 工具")
    parser.add_argument("--subagent-script", help="子角色的离线响应脚本；与 --subagents --script 一起使用")
    parser.add_argument(
        "--max-model-calls", type=int,
        help="本轮父子任务共享的模型调用上限，含空回复重试；启用子任务时默认等于 --max-steps",
    )
    parser.add_argument("--model", help="OpenAI-compatible 模型名")
    parser.add_argument("--base-url", help="OpenAI-compatible API base URL")
    parser.add_argument("--api-key", help="API key；也可使用 XI_API_KEY/OPENAI_API_KEY")
    add_profile_arguments(parser)
    add_stream_arguments(parser)
    parser.add_argument(
        "--tui",
        action="store_true",
        help="使用 Textual 全屏界面（可点击折叠思考过程；需要可选依赖 textual）",
    )
    parser.add_argument(
        "--context-strategy",
        choices=("search", "repo-map", "repo-graph"),
        default="search",
        help=(
            "上下文策略：search 按需搜索；repo-map 预先提供受限仓库地图；"
            "repo-graph 按 Python/JS/TS 静态导入关系与任务相关性排序"
        ),
    )
    parser.add_argument(
        "--context-budget-chars",
        type=int,
        help="显式启用上下文压缩的字符预算；默认关闭（不是 token 计数）",
    )
    parser.add_argument(
        "--recall",
        choices=("off", "auto", "on"),
        default="auto",
        help=(
            "压缩历史回查：off 不注册 recall；auto 仅在启用 --context-budget-chars "
            "时注册；on 始终注册。默认 auto"
        ),
    )
    parser.add_argument(
        "--memory",
        choices=("off", "read", "write"),
        default="off",
        help=(
            "工作区记忆：off 关闭；read 注入只读索引并注册 read_memory；"
            "write 额外注册 remember（只写候选，需人工 approve）。默认 off"
        ),
    )
    parser.add_argument(
        "--memory-from-topics",
        action="store_true",
        help="xi memory rebuild 时，从现有 topics 初始化缺失的 events.jsonl 事件",
    )
    parser.add_argument(
        "--memory-apply",
        action="store_true",
        help="xi memory consolidate 时实际执行拒绝/标记 stale；默认只报告",
    )
    parser.add_argument(
        "--memory-older-than-days",
        type=int,
        default=14,
        help="consolidate 把超过 N 天的候选视为 stale（默认 14）",
    )
    parser.add_argument(
        "--memory-stale-days",
        type=int,
        default=90,
        help="consolidate 把超过 N 天未核实的 active 标记为 stale（默认 90）",
    )
    parser.add_argument(
        "--experience",
        help=(
            "既往经验文件（文本/Markdown）；作为带出处的 system-reminder 注入首条"
            "系统提示，并在 run_started 记录 sha256。默认关闭"
        ),
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help="repo-map 和 repo-graph 的本地扫描文件数上限（默认 %(default)s），不改变地图字符预算",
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
    parser.add_argument(
        "--yes", dest="goal_cleanup_yes", action="store_true",
        help="执行显式确认的 Goal worktree 清理（默认只预览）",
    )
    parser.add_argument(
        "--include-ignored", dest="goal_cleanup_include_ignored", action="store_true",
        help="确认清理时同时删除 Goal worktree 中被 Git 忽略的文件",
    )
    parser.add_argument("--version", action="version", version="xi-agent 0.1.0")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_windows_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    args.json = args.json or args.jsonl
    if args.goal_cleanup_yes or args.goal_cleanup_include_ignored:
        is_goal_cleanup = (
            args.command == "goal"
            and bool(args.command_args)
            and args.command_args[0] == "cleanup"
        )
        if not is_goal_cleanup:
            parser.error("--yes 和 --include-ignored 仅用于 xi goal cleanup")
    if args.command == "mcp":
        return _prepare_mcp_command(parser, args)
    if args.mcp_config and args.command == "goal":
        goal_action = args.command_args[0] if args.command_args else ""
        if goal_action not in {"run", "resume"}:
            parser.error("--mcp-config 仅用于执行普通任务或 goal run/resume")
    goal_run = None
    if args.command == "goal":
        goal_result = _prepare_goal_command(parser, args)
        if isinstance(goal_result, int):
            return goal_result
        goal_run = goal_result
    if goal_run is not None:
        # Goal Runs always use their own persistent worktree.
        args.worktree = False
        args.keep_worktree = False
        args.worktree_root = None
    if args.context_budget_chars is not None and args.context_budget_chars <= 0:
        parser.error("--context-budget-chars 必须是正整数")
    if args.memory_older_than_days <= 0 or args.memory_stale_days <= 0:
        parser.error("--memory-older-than-days / --memory-stale-days 必须是正整数")
    if not 1 <= args.recall_limit <= 5:
        parser.error("--recall-limit 必须在 1–5 之间")
    if args.recall_offset < 0:
        parser.error("--recall-offset 必须是 >=0 的整数")
    if args.subagent_script and not (args.subagents and args.script):
        parser.error("--subagent-script 需要同时使用 --subagents 和 --script")
    if args.subagents and args.script and not args.subagent_script:
        parser.error("离线委派需要 --subagent-script，不能复用父模型的响应脚本")
    if args.max_model_calls is not None and args.max_model_calls <= 0:
        parser.error("--max-model-calls 必须是正整数")
    if args.max_files <= 0:
        parser.error("--max-files 必须是正整数")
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
    if args.keep_worktree and not args.worktree and goal_run is None:
        parser.error("--keep-worktree 仅用于 --worktree")
    if args.worktree_root and not args.worktree and goal_run is None:
        parser.error("--worktree-root 仅用于 --worktree")
    if args.worktree and args.command in {"resume", "fork", "replay"}:
        parser.error("--worktree 当前只支持新的普通任务，不支持 resume/fork/replay")
    if args.command == "replay":
        return _run_replay_command(parser, args)
    if args.command == "help":
        return _run_help_command(parser, args)
    if args.command == "memory":
        return _run_memory_command(parser, args)
    if args.command == "recall":
        return _run_recall_command(parser, args)
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
    if args.list_profiles:
        try:
            catalog = list_profiles(config_path=args.model_config)
        except ValueError as exc:
            parser.error(str(exc))
        if args.json:
            print(json.dumps(catalog, ensure_ascii=False))
        elif not catalog["profiles"]:
            _console.print(Text("尚无命名配置；请通过 --model-config 指定连接配置文件。"))
        else:
            for profile in catalog["profiles"]:
                marker = "*" if profile["name"] == catalog["default_profile"] else " "
                key_state = "已设置" if profile["key_configured"] else "未设置"
                _console.print(Text(
                    f"{marker} {profile['name']}  {profile['model']}  {profile['endpoint_host']}  "
                    f"{profile['api_key_env']}={key_state}"
                ))
        return 0
    if args.script and (args.profile or args.model_config or args.failover or args.fallback_profile):
        parser.error("--script 不能与命名模型配置或 --failover 混用")
    if not args.script:
        try:
            args._model_selection = _resolve_model_selection(args)
        except ValueError as exc:
            parser.error(str(exc))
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
    if args.memory == "write":
        if args.mode in {"plan", "answer"}:
            parser.error("--memory=write 不能与 plan/answer 模式一起使用")
        if prompt is not None and args.mode != "implement":
            parser.error("headless 写入记忆需要同时使用 --memory=write --mode implement")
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
    if args.tui:
        if args.json:
            parser.error("--tui 不能与 --json 一起使用")
        if prompt is not None:
            parser.error(
                "--tui 仅用于交互模式；一次性任务请直接用 xi -p \"任务\""
            )
        if session_action in {"resume", "fork"}:
            parser.error("--tui 当前不支持 resume/fork")
    if not source_workspace.exists() or not source_workspace.is_dir():
        parser.error(f"工作区不是目录: {source_workspace}")
    experience: Experience | None = None
    if args.experience:
        try:
            experience = Experience.from_path(args.experience)
        except ValueError as exc:
            _error_console.print(Text(f"经验文件不可用：{exc}", style="red"))
            return 2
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
        trace_workspace = (
            goal_run[0].workspace
            if goal_run is not None
            else (source_workspace if worktree_record is not None else workspace)
        )
        trace_path = _resolve_trace_path(args.trace, trace_workspace)
    if goal_run is not None and goal_run[2] == "run" and trace_path.exists():
        parser.error(f"goal run 必须写入新 Trace，目标路径已存在: {trace_path}")
    if session_action == "resume" and projection is not None and args.trace is not None:
        requested_trace = Path(args.trace).expanduser().resolve()
        if requested_trace != projection.source:
            parser.error("resume 会继续写入原 trace，不能通过 --trace 改写到其他文件")

    tui_bridge = None
    tui_app_cls = None
    if args.tui:
        try:
            from .tui import TuiBridge, XiTuiApp
        except ImportError:
            _error_console.print(
                Text(
                    '--tui 需要可选依赖 textual；安装：pip install "xi-agent[tui]"',
                    style="red",
                )
            )
            return 2
        tui_bridge = TuiBridge()
        tui_app_cls = XiTuiApp
    stream_renderer = ModelStreamRenderer(interactive=prompt is None)
    display_on_append = (
        tui_bridge.on_event
        if tui_bridge is not None
        else (_print_event if args.json else stream_renderer)
    )
    if goal_run is None:
        on_append = display_on_append
    else:
        goal_store_for_events, goal_id_for_events, _ = goal_run
        def on_append(event):
            if event.type in {"run_started", "run_finished", "run_failed"}:
                goal_store_for_events.observe_runtime_event(goal_id_for_events, trace_path, event)
            if display_on_append is not None:
                display_on_append(event)

    goal_workspace_metadata = None
    if goal_run is not None:
        goal_store_for_metadata, goal_id_for_metadata, _ = goal_run
        goal_for_metadata = goal_store_for_metadata.get(goal_id_for_metadata)
        if goal_for_metadata.execution_workspace is not None:
            goal_workspace_metadata = {
                "workspace_mode": "worktree",
                "workspace_lifecycle": "goal_persistent",
                "workspace_event_type": (
                    "worktree_created" if not goal_for_metadata.runs else "worktree_reused"
                ),
                "goal_id": goal_for_metadata.goal_id,
                "source_repo": str(goal_for_metadata.workspace),
                "worktree_path": str(goal_for_metadata.execution_workspace),
                "branch": goal_for_metadata.worktree_branch,
                "base_revision": goal_for_metadata.worktree_base_revision,
                "cleanup_policy": "retain",
                "state": "created" if not goal_for_metadata.runs else "reused",
            }
    store: JsonlSessionStore | None = None
    mcp_manager: MCPServerManager | None = None
    additional_tools = ()
    additional_readonly_tools: tuple[str, ...] = ()
    goal_lease = None
    goal_lease_entered = False
    exit_code = 1
    try:
        if goal_run is not None:
            goal_store_for_run, goal_id_for_run, goal_action_for_run = goal_run
            goal_lease = goal_store_for_run.run_lease(goal_id_for_run)
            goal_lease.__enter__()
            goal_lease_entered = True
            current_goal = goal_store_for_run.reconcile_interrupted(goal_id_for_run)
            if goal_action_for_run == "run" and current_goal.status != "ready":
                raise GoalError(
                    f"Goal {goal_id_for_run} 当前状态为 {current_goal.status}；"
                    "只有 ready 目标可用 goal run，后续轮次请用 goal resume"
                )
            if goal_action_for_run == "resume" and current_goal.status not in {"waiting", "blocked"}:
                raise GoalError(
                    f"Goal {goal_id_for_run} 当前状态为 {current_goal.status}；"
                    "只有 waiting/blocked 目标可续接"
                )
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
            context_builder=_build_context_builder(context_strategy, max_files=args.max_files),
            experience=experience,
            completion_contract=completion_contract,
            max_steps=args.max_steps,
            max_duration_seconds=(
                args.max_duration
                if args.max_duration is not None
                else (1800.0 if prompt is None else 300.0)
            ),
            interactive=prompt is None,
            auto_approve=args.auto_approve,
            approval_callback=(
                tui_bridge.approve if tui_bridge is not None else _approval_prompt
            ),
            context_budget_chars=context_budget_chars,
            recall=args.recall,
            memory=args.memory,
            workspace_metadata=(
                worktree_record.summary() if worktree_record else goal_workspace_metadata
            ),
            patch_reviewer=patch_reviewer,
            completion_rejection_budget=args.completion_rejection_budget,
            repeated_failure_budget=args.repeated_failure_budget,
            verification_executor=verification_executor,
            no_progress_step_budget=args.no_progress_step_budget,
            repeated_tool_failure_budget=args.repeated_tool_failure_budget,
            empty_reply_retry_budget=args.empty_reply_retry_budget,
            subagent_model_factory=_build_subagent_model_factory(args),
            max_model_calls=args.max_model_calls,
            navigation_max_files=args.max_files,
            mode=args.mode,
        )
        if session_action == "resume" and projection is not None:
            runtime.restore_session(projection)
        elif session_action == "fork" and projection is not None:
            runtime.fork_session(projection)
        if tui_bridge is not None:
            assert tui_app_cls is not None
            app = tui_app_cls(runtime, trace_path, tui_bridge)
            tui_bridge.attach(app)
            exit_code = app.run() or 0
        elif prompt is not None:
            result = runtime.run(
                prompt,
                interactive=False,
                continue_session=projection is not None,
            )
            if not args.json:
                stream_renderer.finish_result(result)
                _error_console.print(Text(f"trace: {trace_path}", style="dim"))
            exit_code = 130 if result.termination_reason == "interrupted" else (0 if result.success else 1)
        else:
            exit_code = _interactive_loop(runtime, trace_path, stream_renderer=stream_renderer)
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
        if goal_lease is not None and goal_lease_entered:
            goal_lease.__exit__(None, None, None)
    if goal_run is not None:
        goal_store_for_summary, goal_id_for_summary, _ = goal_run
        try:
            current_goal = goal_store_for_summary.get(goal_id_for_summary)
            if args.json:
                print(json.dumps({"goal": current_goal.to_dict()}, ensure_ascii=False))
            else:
                _console.print(
                    f"Goal {goal_id_for_summary}: {current_goal.status} "
                    f"（{len(current_goal.runs)} 个 Run）"
                )
        except GoalError as exc:
            _error_console.print(Text(f"读取 Goal 状态失败：{exc}", style="red"))
            exit_code = 1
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


def _prepare_goal_command(parser: argparse.ArgumentParser, args: argparse.Namespace):
    """Handle Goal management commands or normalize run/resume into the shared CLI path."""

    parts = list(args.command_args)
    action = parts[0] if parts else "help"
    usage = (
        "Goal 用法：xi goal create <描述> | list | show <id> | diff <id> | run <id> | "
        "resume <id> [-p <续接指令>] | complete <id> | cancel <id> | cleanup <id> [--yes] [--include-ignored]"
    )
    if action == "help":
        print(usage)
        return 0
    workspace = Path(args.workspace or Path.cwd()).expanduser().resolve()
    if not workspace.exists() or not workspace.is_dir():
        parser.error(f"Goal 工作区不是目录: {workspace}")
    try:
        store = GoalStore(workspace)
    except GoalError as exc:
        _error_console.print(Text(f"Goal 存储不可用：{exc}", style="red"))
        return 1

    def emit_goal(goal) -> None:
        if args.json:
            print(json.dumps({"goal": goal.to_dict()}, ensure_ascii=False))
        else:
            _console.print(
                f"{goal.goal_id}  {goal.status}  {goal.description}"
            )

    if action == "create":
        description = " ".join(parts[1:]).strip()
        if not description:
            parser.error(f"用法：xi goal create <描述> [--workspace DIR]\n{usage}")
        try:
            goal = store.create(description)
        except GoalError as exc:
            _error_console.print(Text(f"创建 Goal 失败：{exc}", style="red"))
            return 1
        emit_goal(goal)
        return 0

    if action == "list":
        if len(parts) != 1:
            parser.error(f"用法：xi goal list [--workspace DIR]")
        goals = store.list()
        if args.json:
            print(json.dumps({"goals": [goal.to_dict() for goal in goals]}, ensure_ascii=False))
        elif not goals:
            _console.print("当前工作区还没有 Goal。用 xi goal create 创建一个。")
        else:
            for goal in goals:
                _console.print(f"{goal.goal_id}  {goal.status}  {goal.description}")
        return 0

    if action == "show":
        if len(parts) != 2:
            parser.error("用法：xi goal show <id> [--workspace DIR]")
        try:
            goal = store.get(parts[1])
        except GoalError as exc:
            _error_console.print(Text(f"读取 Goal 失败：{exc}", style="red"))
            return 1
        if args.json:
            emit_goal(goal)
        else:
            _console.print(f"Goal {goal.goal_id} [{goal.status}]\n{goal.description}")
            for index, run in enumerate(goal.runs, 1):
                completion = run.completion_status or "进行中"
                _console.print(
                    f"  Run {index}: {run.run_id} [{run.status}; {completion}]\n"
                    f"    session: {run.session_id}\n    trace: {run.trace_path}"
                )
            if goal.execution_workspace is not None:
                _console.print(
                    f"  执行工作区: {goal.execution_workspace}"
                    f" [{goal.worktree_branch}; "
                    f"{'已清理' if goal.worktree_cleaned_at else '保留'}]"
                )
            if goal.completion_source:
                _console.print(
                    f"  完成来源: {goal.completion_source}; {goal.completion_note or ''}"
                )
            if goal.cancellation_note:
                _console.print(f"  取消原因: {goal.cancellation_note}")
        return 0

    if action == "cleanup":
        if len(parts) != 2:
            parser.error(
                "用法：xi goal cleanup <id> [--yes] [--include-ignored] [--workspace DIR]"
            )
        try:
            goal = store.get(parts[1])
            if goal.worktree_cleaned_at is not None:
                payload = {
                    "goal_id": goal.goal_id,
                    "removed": False,
                    "would_remove": False,
                    "already_cleaned": True,
                    "worktree_path": str(goal.execution_workspace),
                    "branch": goal.worktree_branch,
                    "worktree_cleaned_at": goal.worktree_cleaned_at,
                }
                if args.json:
                    print(json.dumps(payload, ensure_ascii=False))
                else:
                    _console.print(f"Goal {goal.goal_id} 的 worktree 已清理。")
                return 0
            if goal.status != "completed":
                raise GoalError("只有已完成的 Goal 才能清理 worktree")
            if goal.execution_workspace is None:
                raise GoalError("Goal 没有关联的持久 worktree")

            manager = GoalWorktreeManager(goal.workspace, goal.goal_id)
            cleanup = manager.cleanup(
                worktree_path=goal.execution_workspace,
                branch=goal.worktree_branch,
                base_revision=goal.worktree_base_revision,
                execute=args.goal_cleanup_yes,
                include_ignored=args.goal_cleanup_include_ignored,
            )
            if cleanup.removed:
                try:
                    goal = store.mark_worktree_cleaned(
                        goal.goal_id,
                        execution_workspace=goal.execution_workspace,
                        branch=goal.worktree_branch,
                        base_revision=goal.worktree_base_revision,
                    )
                except GoalError as exc:
                    _error_console.print(
                        Text(
                            f"worktree 已删除，但 Goal 账本未能记录清理状态：{exc}",
                            style="red",
                        )
                    )
                    return 1
        except (GoalError, WorktreeError) as exc:
            _error_console.print(Text(f"Goal worktree 清理失败：{exc}", style="red"))
            return 1

        payload = cleanup.summary()
        payload.update({
            "goal_id": goal.goal_id,
            "already_cleaned": False,
            "worktree_cleaned_at": goal.worktree_cleaned_at,
        })
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        elif cleanup.removed:
            _console.print(
                f"已清理 worktree：{cleanup.worktree_path}；"
                f"分支 {cleanup.branch} 保留，合并目标为 {cleanup.merged_into}。"
            )
        else:
            _console.print(
                f"清理预检通过：{cleanup.worktree_path} 的分支已合并到 "
                f"{cleanup.merged_into}，且没有未提交改动。\n"
                "当前仅为预览；执行删除请添加 --yes。"
            )
            if cleanup.ignored_paths:
                if args.goal_cleanup_include_ignored:
                    _console.print(
                        "确认删除时也会删除这些 Git 忽略内容："
                        + ", ".join(cleanup.ignored_paths)
                    )
                else:
                    _console.print(
                        "发现 Git 忽略内容；若确定一并删除，请同时添加 --include-ignored："
                        + ", ".join(cleanup.ignored_paths)
                    )
        return 0

    if action == "diff":
        if len(parts) != 2:
            parser.error("用法：xi goal diff <id> [--workspace DIR]")
        try:
            goal = store.get(parts[1])
            if goal.status == "running":
                raise GoalError("Goal 正在运行，请等待本轮结束后再查看 diff")
            if goal.worktree_cleaned_at is not None:
                raise GoalError("Goal worktree 已清理，不能再查看 diff")
            if goal.execution_workspace is None:
                raise GoalError("Goal 尚无隔离工作区；请先运行 xi goal run <id>")
            diff_text = GoalWorktreeManager(goal.workspace, goal.goal_id).diff(
                worktree_path=goal.execution_workspace,
                branch=goal.worktree_branch,
                base_revision=goal.worktree_base_revision,
            )
        except (GoalError, WorktreeError) as exc:
            _error_console.print(Text(f"读取 Goal diff 失败：{exc}", style="red"))
            return 1
        payload = {
            "goal_id": goal.goal_id,
            "status": goal.status,
            "worktree_path": str(goal.execution_workspace),
            "branch": goal.worktree_branch,
            "base_revision": goal.worktree_base_revision,
            "has_changes": bool(diff_text),
            "diff": diff_text,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False))
        elif diff_text:
            _console.print(
                f"Goal {goal.goal_id} 相对 {goal.worktree_base_revision[:12]} 的改动："
            )
            sys.stdout.write(diff_text)
            sys.stdout.flush()
        else:
            _console.print(
                f"Goal {goal.goal_id} 当前没有可显示的改动。"
                "（Git 忽略的文件不会出现在 diff 中。）"
            )
        return 0

    if action in {"complete", "cancel"}:
        if len(parts) != 2:
            parser.error(f"用法：xi goal {action} <id> [--workspace DIR]")
        try:
            goal = (
                store.complete(parts[1])
                if action == "complete"
                else store.cancel(parts[1])
            )
        except GoalError as exc:
            _error_console.print(Text(f"Goal {action} 失败：{exc}", style="red"))
            return 1
        emit_goal(goal)
        return 0

    if action not in {"run", "resume"} or len(parts) != 2:
        parser.error(usage)
    if args.worktree:
        parser.error(
            "xi goal run/resume 已自动使用持久 worktree；如需指定目录，请用 --worktree-root"
        )
    if args.keep_worktree:
        parser.error("Goal worktree 始终保留，不需要 --keep-worktree")
    goal_id = parts[1]
    try:
        goal = store.get(goal_id)
    except GoalError as exc:
        _error_console.print(Text(f"读取 Goal 失败：{exc}", style="red"))
        return 1

    try:
        with store.run_lease(goal_id):
            goal = store.reconcile_interrupted(goal_id)
            if action == "run" and goal.status != "ready":
                raise GoalError(
                    f"Goal {goal_id} 当前状态为 {goal.status}；只有 ready 目标可用 goal run"
                )
            if action == "resume" and goal.status not in {"waiting", "blocked"}:
                raise GoalError(
                    f"Goal {goal_id} 当前状态为 {goal.status}；只有 waiting/blocked 目标可续接"
                )
            if goal.execution_workspace is None:
                if goal.runs:
                    raise GoalError(
                        "此 Goal 的历史 Run 还没有持久隔离工作区；为避免续接时修改源工作区，Xi 拒绝自动迁移。"
                    )
                manager = GoalWorktreeManager(
                    goal.workspace,
                    goal.goal_id,
                    root=args.worktree_root,
                )
                record = manager.ensure()
                goal = store.attach_worktree(
                    goal.goal_id,
                    execution_workspace=record.worktree_path,
                    branch=record.branch,
                    base_revision=record.base_revision,
                )
            else:
                GoalWorktreeManager(goal.workspace, goal.goal_id).ensure(
                    worktree_path=goal.execution_workspace,
                    branch=goal.worktree_branch,
                    base_revision=goal.worktree_base_revision,
                )
            if goal.execution_workspace is None:
                raise GoalError("Goal 持久工作区没有成功记录")
            args.workspace = str(goal.execution_workspace)
    except (GoalError, WorktreeError) as exc:
        _error_console.print(Text(f"Goal 执行工作区不可用：{exc}", style="red"))
        return 1

    requested_prompt = args.prompt if args.prompt is not None else args.task
    if action == "run":
        args.command = "run"
        args.command_args = []
        args.prompt = requested_prompt or goal.description
    else:
        latest = goal.latest_run
        if latest is None:
            parser.error(f"Goal {goal_id} 还没有 Run，先用 xi goal run {goal_id}")
        args.command = "resume"
        args.command_args = [str(latest.trace_path)]
        args.prompt = requested_prompt or f"继续推进目标：{goal.description}"
    return store, goal_id, action


def _run_help_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    topic = args.command_args[0] if args.command_args else ""
    if not topic:
        print(_HELP_TEXT)
        return 0
    if topic == "memory":
        print(_MEMORY_HELP_TEXT)
        return 0
    if topic == "all":
        print(build_parser().format_help())
        return 0
    parser.error("help 只支持 memory 或 all；完整参数用 xi --help")


def _run_recall_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    query = " ".join(args.command_args).strip()
    if not query:
        parser.error('用法：xi recall "关键词" [--trace-dir DIR] [--recall-rebuild]')

    workspace = Path(args.workspace or Path.cwd()).expanduser().resolve()
    if not workspace.is_dir():
        parser.error(f"工作区不是目录: {workspace}")
    trace_dir = (
        Path(args.trace_dir).expanduser()
        if args.trace_dir
        else workspace / ".xi" / "traces"
    )
    if not trace_dir.is_absolute():
        trace_dir = (Path.cwd() / trace_dir).resolve()
    if not trace_dir.is_dir():
        _error_console.print(
            Text(f"trace 目录不存在: {trace_dir}", style="red")
        )
        return 1
    traces = sorted(p for p in trace_dir.glob("*.jsonl") if p.is_file() and not p.is_symlink())
    if not traces:
        print(f"没有找到 trace: {trace_dir}")
        return 0

    try:
        with RecallIndex(workspace) as index:
            if not index.available:
                _error_console.print(
                    Text(f"FTS5 索引不可用：{index.error}", style="red")
                )
                return 1
            indexed = 0
            skipped = 0
            truncated = 0
            entries = 0
            for trace in traces:
                report = index.sync_trace_file(
                    trace,
                    force=args.recall_rebuild,
                )
                entries += report["entries"]
                if report["indexed"]:
                    indexed += 1
                else:
                    skipped += 1
                if report["truncated"]:
                    truncated += 1
            result = index.search(
                query,
                offset=args.recall_offset,
                limit=args.recall_limit,
                max_chars=1200,
                traces=traces,
            )
            counts = {"traces": len(traces), "entries": entries}
    except RecallIndexError as exc:
        _error_console.print(Text(f"recall 失败：{exc}", style="red"))
        return 1

    hits = [
        {
            "source_trace": hit.source_trace,
            "source_event_id": hit.source_event_id,
            "role": hit.role,
            "type": hit.type,
            "step": hit.step,
            "score": hit.score,
            "snippet": hit.snippet,
            "truncated": hit.truncated,
        }
        for hit in result.hits
    ]
    if args.json:
        print(
            json.dumps(
                {
                    "query": redact_text(query),
                    "trace_dir": str(trace_dir),
                    "traces": len(traces),
                    "indexed": indexed,
                    "skipped": skipped,
                    "truncated_traces": truncated,
                    "index_counts": counts,
                    "hits": hits,
                    "next_offset": result.next_offset,
                    "scan_truncated": result.scan_truncated,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(
        f"查询：{redact_text(query)}  "
        f"（trace {len(traces)} 个，索引 {indexed} 个，跳过 {skipped} 个）"
    )
    if not hits:
        print("未命中。")
        return 0
    for hit in hits:
        print(
            f"\n[{hit['score']}] {hit['source_trace'] or '?'} "
            f"event={hit['source_event_id']} role={hit['role']}"
        )
        print(hit["snippet"])
        if hit["truncated"]:
            print("…（片段已截断）")
    if result.next_offset is not None:
        print(f"\n下一页：--recall-offset {result.next_offset}")
    if result.scan_truncated or truncated:
        print("注意：索引或候选数量达到上限，结果可能不完整。")
    return 0


def _run_memory_command(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
    action = args.command_args[0] if args.command_args else "help"
    if action == "help":
        print(_MEMORY_HELP_TEXT)
        return 0
    if action not in {
        "path", "list", "pending", "show", "add", "approve", "reject",
        "reindex", "rebuild", "consolidate",
    }:
        parser.error(
            "memory 只支持 path / list / pending / show / add / approve / reject / "
            "reindex / rebuild / consolidate；直接运行 xi memory 查看帮助"
        )
    workspace = Path(args.workspace or Path.cwd()).expanduser().resolve()
    if not workspace.is_dir():
        parser.error(f"工作区不是目录: {workspace}")
    try:
        store = MemoryStore(workspace)
    except MemoryError as exc:
        _error_console.print(Text(f"工作区记忆不可用：{exc}", style="red"))
        return 1
    if store.in_workspace:
        print(
            "注意：记忆目录在工作区内，条目会按 source=repo 处理，"
            "不会注入模型；建议把 XI_MEMORY_DIR 指到工作区外。"
        )
    if action == "path":
        print(store.directory)
        print("topics/ 下编辑条目；改完运行：xi memory reindex")
        return 0
    if action == "list":
        lines = store.format_lines()
        if lines:
            print("\n".join(lines))
        else:
            print("没有会被注入的工作区记忆。用 xi memory add 添加，或 xi memory path 查看目录。")
        return 0
    if action == "pending":
        lines = store.pending_lines()
        if lines:
            print("\n".join(lines))
        else:
            print("没有待审的模型记忆候选。")
        return 0
    if action == "rebuild":
        try:
            report = store.rebuild(from_topics=args.memory_from_topics)
        except MemoryError as exc:
            _error_console.print(Text(f"重建失败：{exc}", style="red"))
            return 1
        print(
            f"重建完成：{report['items']} 条，{report['events']} 个事件，"
            f"删除孤儿 topic {report['removed']} 个，导入 {report['seeded']} 条。"
        )
        if report["unknown_events"]:
            print(f"忽略未知事件 {report['unknown_events']} 个。")
        return 0
    if action == "consolidate":
        try:
            report = store.consolidate(
                apply=args.memory_apply,
                older_than_days=args.memory_older_than_days,
                stale_days=args.memory_stale_days,
            )
        except MemoryError as exc:
            _error_console.print(Text(f"巩固失败：{exc}", style="red"))
            return 1
        mode = "已执行" if report["applied"] else "仅报告（加 --memory-apply 执行）"
        print(f"巩固检查：{mode}")
        print(
            f"过期候选：{', '.join(report['stale_candidates']) or '无'}\n"
            f"过期 active：{', '.join(report['stale_active']) or '无'}"
        )
        for group in report["duplicate_slots"]:
            print(f"重复 slot {group['slot']}: {', '.join(group['ids'])}")
        for group in report["duplicate_content"]:
            print(f"重复内容 {group['sha256'][:12]}: {', '.join(group['ids'])}")
        if report["rejected"]:
            print(f"已拒绝候选：{', '.join(report['rejected'])}")
        if report["marked_stale"]:
            print(f"已标记 stale：{', '.join(report['marked_stale'])}")
        return 0
    if action in {"approve", "reject"}:
        if len(args.command_args) != 2:
            parser.error(f"用法：xi memory {action} <id>")
        item_id = args.command_args[1]
        try:
            if action == "approve":
                item = store.approve(item_id)
                print(f"已批准 {item.id}：source=user / evidence=verified / status=active。")
            else:
                item = store.reject(item_id)
                print(f"已拒绝 {item.id}：status=revoked。")
        except MemoryError as exc:
            _error_console.print(Text(f"{action} 失败：{exc}", style="red"))
            return 1
        return 0
    if action == "show":
        if len(args.command_args) != 2:
            parser.error("用法：xi memory show <id>")
        item = store.get(args.command_args[1])
        if item is None:
            _error_console.print(Text(f"找不到记忆条目: {args.command_args[1]}", style="red"))
            return 1
        print(store.render_entry(item))
        return 0
    if action == "add":
        try:
            item = _memory_add_wizard(store)
        except (EOFError, KeyboardInterrupt):
            print("已取消。")
            return 1
        except MemoryError as exc:
            _error_console.print(Text(f"添加失败：{exc}", style="red"))
            return 1
        count = store.reindex()
        print(f"已添加 {item.id}；MEMORY.md 已重建（{count} 条 active 索引条目）。")
        return 0
    count = store.reindex()
    print(f"已重建 {store.directory / 'MEMORY.md'}（{count} 条 active 索引条目）")
    return 0


def _memory_add_wizard(store: MemoryStore) -> Any:
    print("添加一条工作区记忆（直接回车使用默认值）。")
    item_id = Prompt.ask("id（小写字母/数字/连字符）", console=_console).strip()
    kind = Prompt.ask(
        "kind（command / constraint / decision / pitfall / fact）",
        default="command",
        console=_console,
    ).strip()
    evidence = Prompt.ask(
        "evidence（verified / asserted）",
        default="asserted",
        console=_console,
    ).strip()
    text = Prompt.ask("正文（一行；之后可编辑 topics 文件）", console=_console).strip()
    paths = Prompt.ask("paths（逗号分隔，可空）", default="", console=_console).strip()
    applies_when = Prompt.ask("适用条件（可空）", default="", console=_console).strip()
    return store.create_topic(
        item_id=item_id,
        kind=kind,
        text=text,
        evidence=evidence,
        paths=[value.strip() for value in paths.split(",") if value.strip()],
        applies_when=applies_when,
    )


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
    selection = getattr(args, "_model_selection", None) or _resolve_model_selection(args)
    return selection.build_model()


def _resolve_model_selection(args: argparse.Namespace):
    return resolve_model_selection(
        config_path=args.model_config, profile=args.profile, failover=args.failover,
        fallback_profiles=args.fallback_profile, model=args.model,
        base_url=args.base_url, api_key=args.api_key,
        timeout_seconds=args.model_timeout, max_retries=args.model_max_retries,
        stream=getattr(args, "stream", None),
        connect_timeout_seconds=getattr(args, "model_connect_timeout", None),
        read_timeout_seconds=getattr(args, "model_read_timeout", None),
        total_timeout_seconds=getattr(args, "model_total_timeout", None),
    )


def _build_subagent_model_factory(args: argparse.Namespace):
    if not args.subagents:
        return None
    if args.subagent_script:
        path = Path(args.subagent_script).expanduser().resolve()
        responses = _load_script(path)
        return lambda: ScriptedModel(responses)
    # Each child receives a new adapter, with the same configured model.
    return lambda: _build_model(args)


def _build_context_builder(
    strategy: str, *, max_files: int = DEFAULT_MAX_FILES
) -> ContextBuilder:
    """Map the strategy name to a builder.

    All three strategies share the same Runtime, tools and Policy; only the
    pre-model context differs, which is what makes them comparable in the
    benchmark.
    """

    if strategy == "repo-graph":
        return RepoGraphContextBuilder(max_files=max_files)
    if strategy == "repo-map":
        return RepoMapContextBuilder(max_files=max_files)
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


def _render_model_routing_event(event) -> None:
    if event.type == "model_failover":
        payload = event.payload
        _error_console.print(Text(
            f"模型配置切换：{payload['from']['profile']} → {payload['to']['profile']}"
            f"（{payload['reason']}）", style="yellow",
        ))


class ModelStreamRenderer:
    """Show provisional text immediately, without printing the final answer twice."""

    def __init__(self, *, interactive=False) -> None:
        self.interactive = interactive
        self.parts: list[str] = []
        self.line_open = False
        self.final_received = False
        self.tool_notice = False
        self.thinking_steps: list[dict[str, Any]] = []
        self._current_step: dict[str, Any] | None = None

    def _begin_step(self, payload: Mapping[str, Any]) -> None:
        step = payload.get("step")
        current: dict[str, Any] = {
            "step": step,
            "started": time.monotonic(),
            "elapsed": None,
            "reasoning_characters": 0,
            "tools": [],
        }
        self.thinking_steps.append(current)
        self.thinking_steps = self.thinking_steps[-20:]
        self._current_step = current

    def _record_tool_start(self, payload: Mapping[str, Any]) -> None:
        if self._current_step is None:
            return
        self._current_step["tools"].append(
            {
                "name": str(payload.get("tool") or "tool"),
                "status": "running",
                "elapsed": None,
            }
        )

    def _record_tool_finish(self, payload: Mapping[str, Any]) -> None:
        if self._current_step is None:
            return
        name = str(payload.get("tool") or "tool")
        success = bool(payload.get("success"))
        tools = self._current_step["tools"]
        target = None
        for entry in reversed(tools):
            if entry.get("name") == name and entry.get("status") == "running":
                target = entry
                break
        if target is None:
            target = {"name": name, "elapsed": None}
            tools.append(target)
        target["status"] = "ok" if success else "error"
        elapsed = payload.get("elapsed_seconds")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            target["elapsed"] = float(elapsed)

    def _finish_step(self, payload: Mapping[str, Any]) -> None:
        if self._current_step is None:
            return
        elapsed = payload.get("elapsed_seconds")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            self._current_step["elapsed"] = float(elapsed)
        elif self._current_step["elapsed"] is None:
            self._current_step["elapsed"] = round(
                time.monotonic() - float(self._current_step["started"]),
                1,
            )
        reasoning = payload.get("reasoning_characters")
        if isinstance(reasoning, int) and not isinstance(reasoning, bool):
            self._current_step["reasoning_characters"] = reasoning

    def show_last_thinking(self) -> None:
        """Ctrl+T: print the current Run's recent process details."""

        if not self.thinking_steps:
            _console.print(Text("还没有可展开的思考过程。", style="dim"))
            return
        _console.print()
        _console.print(Text("▼ 思考过程", style="bold"))
        for step in self.thinking_steps[-8:]:
            line = Text(f"  第 {step.get('step')} 步", style="bold")
            elapsed = step.get("elapsed")
            if isinstance(elapsed, (int, float)):
                line.append(f" · {float(elapsed):.1f}s")
            tools = step.get("tools") or []
            if tools:
                line.append(f" · {len(tools)} 次工具")
            _console.print(line)
            for tool in tools:
                status = tool.get("status")
                symbol = "✓" if status == "ok" else ("✗" if status == "error" else "…")
                style = "green" if status == "ok" else ("red" if status == "error" else "dim")
                tool_line = Text(f"    {symbol} ", style=style)
                tool_line.append(str(tool.get("name")))
                elapsed = tool.get("elapsed")
                if isinstance(elapsed, (int, float)):
                    tool_line.append(f" {float(elapsed):.1f}s", style="dim")
                _console.print(tool_line)
            reasoning = step.get("reasoning_characters")
            if isinstance(reasoning, int) and reasoning > 0:
                _console.print(
                    Text(
                        f"    reasoning: {reasoning} 字符（不展示原文）",
                        style="dim",
                    )
                )

    def end_line(self) -> None:
        if self.line_open:
            _console.print()
            self.line_open = False

    def __call__(self, event) -> None:
        payload = event.payload
        if event.type == "run_started":
            self.thinking_steps = []
            self._current_step = None
        elif event.type == "model_requested":
            self._begin_step(payload)
        elif event.type == "tool_started":
            self._record_tool_start(payload)
        elif event.type == "tool_finished":
            self._record_tool_finish(payload)
        elif event.type == "model_stream_progress":
            if self._current_step is not None:
                reasoning = payload.get("reasoning_characters")
                if isinstance(reasoning, int) and not isinstance(reasoning, bool):
                    self._current_step["reasoning_characters"] = reasoning
        elif event.type in {"model_stream_finished", "model_responded"}:
            self._finish_step(payload)
        if event.type == "model_requested":
            self.end_line()
            self.parts, self.final_received, self.tool_notice = [], False, False
        elif event.type == "model_stream_delta":
            text = payload.get("text", "")
            if text:
                self.parts.append(text)
                _console.print(Text(text), end="", soft_wrap=True)
                self.line_open = True
            if payload.get("tool_arguments_characters") and not self.tool_notice:
                self.end_line()
                _error_console.print(Text("正在接收工具参数…", style="dim"))
                self.tool_notice = True
            return
        elif event.type == "model_stream_progress":
            if not self.parts:
                stage = "等待首个数据片段" if payload.get("first_chunk_seconds") is None else "模型正在生成"
                _error_console.print(Text(f"{stage}（{payload.get('elapsed_seconds', 0):.1f}s）…", style="dim"))
            return
        elif event.type == "model_stream_finished":
            self.end_line()
            _error_console.print(Text(f"模型响应完成：{payload.get('elapsed_seconds', 0):.1f}s", style="dim"))
            return
        elif event.type == "model_responded":
            self.final_received = bool(payload.get("timing", {}).get("stream")) and not payload.get("tool_calls")
        elif event.type == "model_request_failed":
            self.end_line()
            self.final_received = False
            if self.parts or self.tool_notice:
                _error_console.print(Text("响应未完整完成，未执行该响应中的工具调用。", style="yellow"))
        elif event.type == "subtask_model_progress":
            elapsed = payload.get("elapsed_seconds", 0)
            chunks = payload.get("chunks", 0)
            _error_console.print(Text(f"{payload.get('agent_type')} {str(payload.get('task_id', ''))[:8]}："
                                     f"收到 {chunks} 个片段，{elapsed:.1f}s", style="dim"))
            return
        if self.interactive:
            _render_interactive_event(event)
        else:
            _render_model_routing_event(event)

    def finish_result(self, result) -> None:
        self.end_line()
        if not (result.success and self.final_received and "".join(self.parts) == result.text):
            _console.print(Text(result.text, style=None if result.success else "red"))


def _render_interactive_event(event) -> None:
    _render_model_routing_event(event)
    payload = event.payload
    if event.type == "model_requested":
        _console.print(Text(f"思考中（第 {payload.get('step')} 步）…", style="dim"))
    elif event.type in {"subtask_submitted", "subtask_started", "subtask_finished", "subtask_review_invalidated",
                        "subtask_cancel_requested", "subtask_evidence_invalidated"}:
        state = str(payload.get("status", ""))
        label = str(payload.get("task_id", ""))[:8]
        role = str(payload.get("agent_type", "subagent"))
        if event.type in {"subtask_review_invalidated", "subtask_evidence_invalidated"}:
            state = "源码证据已过期"
        _console.print(Text(f"{role} {label}：{state}", style="cyan"))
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


def _interactive_memory_command(runtime: AgentRuntime, argument: str) -> None:
    store = getattr(runtime, "memory_store", None)
    if store is None:
        _console.print(
            "当前会话未开启工作区记忆。启动时加 [bold]--memory=read[/bold]，"
            "再输入 [bold]/memory[/bold] 管理。"
        )
        return
    action = argument.strip()
    if not action or action == "help":
        _console.print(_MEMORY_HELP_TEXT)
        return
    if action == "path":
        _console.print(str(store.directory))
        return
    if action == "list":
        lines = store.format_lines()
        _console.print("\n".join(lines) if lines else "没有会被注入的工作区记忆。")
        return
    if action == "pending":
        lines = store.pending_lines()
        _console.print("\n".join(lines) if lines else "没有待审的模型记忆候选。")
        return
    if action == "rebuild":
        try:
            report = store.rebuild()
        except MemoryError as exc:
            _console.print(f"重建失败：{exc}")
            return
        _console.print(
            f"重建完成：{report['items']} 条，{report['events']} 个事件，"
            f"删除孤儿 topic {report['removed']} 个。"
        )
        return
    if action == "consolidate":
        try:
            report = store.consolidate()
        except MemoryError as exc:
            _console.print(f"巩固检查失败：{exc}")
            return
        _console.print(
            f"过期候选：{', '.join(report['stale_candidates']) or '无'}；"
            f"过期 active：{', '.join(report['stale_active']) or '无'}。"
        )
        _console.print("要执行清理，请在命令行运行：xi memory consolidate --memory-apply")
        return
    if action.startswith("approve "):
        item_id = action[8:].strip()
        try:
            item = store.approve(item_id) if item_id else None
        except MemoryError as exc:
            _console.print(f"批准失败：{exc}")
            return
        if item is None:
            _console.print("用法：/memory approve <id>")
            return
        _console.print(f"已批准 {item.id}；新索引在下一个会话生效。")
        return
    if action.startswith("reject "):
        item_id = action[7:].strip()
        try:
            item = store.reject(item_id) if item_id else None
        except MemoryError as exc:
            _console.print(f"拒绝失败：{exc}")
            return
        if item is None:
            _console.print("用法：/memory reject <id>")
            return
        _console.print(f"已拒绝 {item.id}。")
        return
    if action == "reindex":
        count = store.reindex()
        _console.print(f"已重建 MEMORY.md（{count} 条 active 索引条目）。")
        return
    if action.startswith("show "):
        item_id = action[5:].strip()
        item = store.get(item_id) if item_id else None
        if item is None:
            _console.print(f"找不到记忆条目: {item_id or '(缺少 id)'}")
            return
        _console.print(store.render_entry(item))
        return
    if action == "add":
        try:
            item = _memory_add_wizard(store)
        except (EOFError, KeyboardInterrupt):
            _console.print("已取消。")
            return
        except MemoryError as exc:
            _console.print(f"添加失败：{exc}")
            return
        store.reindex()
        _console.print(f"已添加 {item.id}；新索引在下一个会话生效。")
        return
    _console.print(
        "用法：/memory [list|pending|path|reindex|rebuild|consolidate|"
        "show <id>|add|approve <id>|reject <id>]"
    )


def _interactive_loop(runtime: AgentRuntime, trace_path: Path, *, stream_renderer=None) -> int:
    store = getattr(runtime, "memory_store", None)
    if store is None:
        memory_hint = "记忆：未开启（启动时加 --memory=read）"
    else:
        memory_hint = f"记忆：{len(store.index_items())} 条 active；/memory 管理"
    completion_hint = (
        "输入 / 可补全命令；"
        if _PROMPT_TOOLKIT_AVAILABLE
        else "（安装 prompt_toolkit 后输入 / 可补全命令）"
    )
    prompt_session = _build_prompt_session(
        on_thinking=getattr(stream_renderer, "show_last_thinking", None),
    )
    if prompt_session is None:
        completion_hint = "（当前终端不支持 / 补全；安装 prompt_toolkit 后重试）"
        thinking_hint = "输入 [bold]/thinking[/bold] 展开最近一次思考过程。"
    else:
        thinking_hint = "按 [bold]Ctrl+T[/bold] 展开最近一次思考过程。"
    _console.print(
        Panel.fit(
            "输入任务开始；[bold]/help[/bold] 查看命令；"
            "[bold]/memory[/bold] 管理工作区记忆；[bold]/exit[/bold] 退出。\n"
            + completion_hint
            + "\n"
            + thinking_hint
            + "\n"
            + memory_hint,
            title="Xi Coding Agent",
            border_style="cyan",
        )
    )
    while True:
        try:
            if prompt_session is not None:
                task = prompt_session.prompt("你 > ").strip()
            else:
                task = Prompt.ask("\n[bold cyan]你[/bold cyan]", console=_console).strip()
        except EOFError:
            task = "/exit"
        except KeyboardInterrupt:
            _console.print()
            continue
        if not task:
            continue
        if task in {"/exit", "/quit", ":q"}:
            _console.print(Text(f"会话 trace: {trace_path}", style="dim"))
            return 0
        if task == "/help":
            shortcut = "Ctrl+T" if prompt_session is not None else "/thinking"
            _console.print(
                f"直接输入任务；[bold]{shortcut}[/bold] 展开最近一次思考过程；"
                "[bold]/memory[/bold] 管理工作区记忆；"
                "[bold]/reset[/bold] 清除对话上下文；[bold]/exit[/bold] 退出。"
            )
            continue
        if task == "/memory" or task.startswith("/memory "):
            _interactive_memory_command(runtime, task[len("/memory") :].strip())
            continue
        if task == "/thinking":
            if stream_renderer is not None and hasattr(stream_renderer, "show_last_thinking"):
                stream_renderer.show_last_thinking()
            else:
                _console.print("当前会话没有可展开的思考过程。")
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
        if stream_renderer is not None:
            stream_renderer.finish_result(result)
        else:
            _console.print(Text(result.text, style=None if result.success else "red"))


__all__ = ["build_parser", "main"]
