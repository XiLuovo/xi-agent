"""Offline SWE-bench-shaped instance adapter for Xi.

The adapter is intentionally a deep orchestration module: callers provide a
JSONL instance file and an explicit local repository mapping, while checkout,
worktree lifecycle, Xi invocation, patch extraction, prediction writing, and
failure classification stay here.  It never clones or downloads repositories.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

try:
    from ..src.xi.worktree import WorktreeError, WorktreeManager
except ImportError:
    # ``python benchmarks/swebench_adapter.py`` from the repository root.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from xi.worktree import WorktreeError, WorktreeManager

from xi.completion import WorkspacePatchReviewer
from xi.process_tree import run_with_tree_cleanup


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / ".xi" / "swebench-lite"
DEFAULT_MODEL_NAME = "xi-agent"
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]+")


class SWEbenchAdapterError(RuntimeError):
    """Raised for invalid input or an unrecoverable adapter configuration."""


@dataclass(frozen=True, slots=True)
class SWEbenchInstance:
    """Validated, minimally projected SWE-bench instance metadata."""

    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    fail_to_pass: tuple[str, ...] = ()
    pass_to_pass: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class InstanceResult:
    """Audit record for one attempted instance."""

    instance: SWEbenchInstance
    attempted: bool = False
    agent_completed: bool = False
    patch: str = ""
    patch_bytes: int = 0
    patch_empty: bool = True
    trace_path: str | None = None
    worktree: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    failure_category: str | None = None
    runner_exit_code: int | None = None
    duration_seconds: float = 0.0
    completion_status: str | None = None
    termination_reason: str | None = None
    steps_used: int | None = None
    completion_rejections: int = 0
    verification_attempts: int = 0
    repeated_failure_count: int = 0
    no_progress_steps: int = 0
    repeated_tool_failure_count: int = 0
    patch_review: dict[str, Any] = field(default_factory=dict)
    verification_environment: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance.instance_id,
            "repo": self.instance.repo,
            "base_commit": self.instance.base_commit,
            "attempted": self.attempted,
            "agent_completed": self.agent_completed,
            "patch_bytes": self.patch_bytes,
            "patch_empty": self.patch_empty,
            "trace": self.trace_path,
            "worktree": self.worktree,
            "runner_exit_code": self.runner_exit_code,
            "duration_seconds": self.duration_seconds,
            "completion_status": self.completion_status,
            "termination_reason": self.termination_reason,
            "steps_used": self.steps_used,
            "completion_rejections": self.completion_rejections,
            "verification_attempts": self.verification_attempts,
            "repeated_failure_count": self.repeated_failure_count,
            "no_progress_steps": self.no_progress_steps,
            "repeated_tool_failure_count": self.repeated_tool_failure_count,
            "patch_review": self.patch_review,
            "verification_environment": self.verification_environment,
            "failure_category": self.failure_category,
            "error": self.error,
            "fail_to_pass": list(self.instance.fail_to_pass),
            "pass_to_pass": list(self.instance.pass_to_pass),
            "metadata": _report_metadata(self.instance.metadata),
        }


def load_instances(path: str | Path) -> list[SWEbenchInstance]:
    """Read and validate a standard SWE-bench-style JSONL file."""

    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise SWEbenchAdapterError(f"实例 JSONL 不存在: {source}")
    instances: list[SWEbenchInstance] = []
    seen: set[str] = set()
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise SWEbenchAdapterError(f"无法读取实例 JSONL {source}: {exc}") from exc
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SWEbenchAdapterError(
                f"实例 JSONL 第 {line_number} 行不是合法 JSON: {exc}"
            ) from exc
        if not isinstance(value, Mapping):
            raise SWEbenchAdapterError(f"实例 JSONL 第 {line_number} 行必须是 JSON 对象")
        instance = _parse_instance(value, line_number)
        if instance.instance_id in seen:
            raise SWEbenchAdapterError(f"重复的 instance_id: {instance.instance_id}")
        seen.add(instance.instance_id)
        instances.append(instance)
    if not instances:
        raise SWEbenchAdapterError(f"实例 JSONL 为空: {source}")
    return instances


def run_adapter(
    *,
    instances: Sequence[SWEbenchInstance],
    repo_root: str | Path,
    output_root: str | Path,
    mode: str = "scripted",
    script: str | Path | None = None,
    repo_map: Mapping[str, str | Path] | None = None,
    executor: str = "local",
    docker_image: str | None = None,
    model_name_or_path: str = DEFAULT_MODEL_NAME,
    max_steps: int = 20,
    max_duration_seconds: float = 300.0,
    keep_worktree: bool = False,
    instances_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run validated instances against explicit local repositories."""

    if mode not in {"scripted", "live"}:
        raise SWEbenchAdapterError(f"不支持的 mode: {mode}")
    if executor not in {"local", "docker"}:
        raise SWEbenchAdapterError(f"不支持的 executor: {executor}")
    if mode == "scripted" and script is None:
        raise SWEbenchAdapterError("scripted 模式必须提供 --script")
    if docker_image and executor != "docker":
        raise SWEbenchAdapterError("--docker-image 仅用于 --executor docker")
    if max_steps <= 0 or max_duration_seconds <= 0:
        raise SWEbenchAdapterError("步数和时长限制必须为正数")

    repo_root_path = Path(repo_root).expanduser().resolve()
    output_root_path = Path(output_root).expanduser().resolve()
    if not repo_root_path.is_dir():
        raise SWEbenchAdapterError(f"本地 checkout 根目录不存在: {repo_root_path}")
    output_root_path.mkdir(parents=True, exist_ok=True)
    experiment_id = _new_id()
    experiment_dir = output_root_path / experiment_id
    experiment_dir.mkdir(parents=True, exist_ok=False)
    results: list[InstanceResult] = []
    started_at = time.monotonic()

    for instance in instances:
        instance_dir = experiment_dir / "instances" / _safe_name(instance.instance_id)
        result = _run_instance(
            instance,
            repo_root=repo_root_path,
            repo_map=repo_map or {},
            output_dir=instance_dir,
            mode=mode,
            script=script,
            executor=executor,
            docker_image=docker_image,
            max_steps=max_steps,
            max_duration_seconds=max_duration_seconds,
            keep_worktree=keep_worktree,
        )
        results.append(result)

    predictions_path = experiment_dir / "predictions.jsonl"
    report_path = experiment_dir / "report.json"
    markdown_path = experiment_dir / "report.md"
    _write_predictions(predictions_path, results, model_name_or_path)
    report = _build_report(
        experiment_id=experiment_id,
        instances_path=str(instances_path) if instances_path is not None else None,
        mode=mode,
        executor=executor,
        model_name_or_path=model_name_or_path,
        results=results,
        duration_seconds=round(time.monotonic() - started_at, 3),
        artifacts={
            "run_directory": str(experiment_dir),
            "predictions": str(predictions_path),
            "report": str(report_path),
            "markdown": str(markdown_path),
        },
    )
    _write_json(report_path, report)
    markdown_path.write_text(_render_markdown(report), encoding="utf-8", newline="\n")
    return report


def _run_instance(
    instance: SWEbenchInstance,
    *,
    repo_root: Path,
    repo_map: Mapping[str, str | Path],
    output_dir: Path,
    mode: str,
    script: str | Path | None,
    executor: str,
    docker_image: str | None,
    max_steps: int,
    max_duration_seconds: float,
    keep_worktree: bool,
) -> InstanceResult:
    result = InstanceResult(instance=instance)
    started_at = time.monotonic()
    output_dir.mkdir(parents=True, exist_ok=True)
    trace_path = output_dir / "trace.jsonl"
    result.trace_path = str(trace_path)
    manager: WorktreeManager | None = None
    source_repo: Path | None = None
    worktree_path: Path | None = None
    cleanup_done = False
    try:
        source_repo = _resolve_repo(instance.repo, repo_root, repo_map)
        manager = WorktreeManager(
            source_repo,
            root=output_dir / "worktrees",
            keep=keep_worktree,
            revision=instance.base_commit,
            # 通用规则：worktree 字节必须与 git blob 一致，否则 Windows 全局
            # core.autocrlf=true 会把整个仓库误判为已修改并撑爆 git diff 命令行。
            local_git_config={
                "core.autocrlf": "false",
                "core.fileMode": "false",
            },
        )
        record = manager.create()
        worktree_path = record.worktree_path
        result.worktree = record.summary()
        result.attempted = True
        script_path = _prepare_script(script, output_dir) if mode == "scripted" else None
        # 实例级镜像优先（官方 swebench 镜像按 base_commit 编译，每实例专用），
        # 未提供时回退到全局 --docker-image。只作用于 docker executor。
        effective_docker_image = docker_image
        if executor == "docker":
            effective_docker_image = _instance_image(instance) or docker_image
        command = _xi_command(
            instance,
            workspace=record.worktree_path,
            trace=trace_path,
            mode=mode,
            script=script_path,
            executor=executor,
            docker_image=effective_docker_image,
            max_steps=max_steps,
            max_duration_seconds=max_duration_seconds,
        )
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        environment["PYTHONUTF8"] = "1"
        source_root = str(PROJECT_ROOT / "src")
        existing_pythonpath = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            source_root + os.pathsep + existing_pythonpath
            if existing_pythonpath
            else source_root
        )
        source_path = record.source_repo
        source_before = _git_status(source_path)
        # run_with_tree_cleanup：超时/异常时终止整个进程树（Windows 上模型
        # spawn 的 pip/python 孙进程不会变孤儿占用 worktree，否则回收时
        # git worktree remove 会因目录被占用而 Permission denied）。
        completed, timed_out = run_with_tree_cleanup(
            command,
            cwd=str(PROJECT_ROOT),
            env=environment,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max_duration_seconds + 30,
        )
        if timed_out:
            result.runner_exit_code = 124
            result.agent_completed = False
            result.error = _command_error(124, _timeout_text(completed.stdout), _timeout_text(completed.stderr))
        else:
            result.runner_exit_code = completed.returncode
            result.agent_completed = completed.returncode == 0
            result.error = (
                None
                if result.agent_completed
                else _command_error(completed.returncode, completed.stdout, completed.stderr)
            )
        completion_summary = _trace_completion_summary(trace_path)
        result.completion_status = completion_summary["completion_status"]
        result.termination_reason = completion_summary["termination_reason"]
        result.steps_used = completion_summary["steps_used"]
        result.completion_rejections = completion_summary["completion_rejections"]
        result.verification_attempts = completion_summary["verification_attempts"]
        result.repeated_failure_count = completion_summary["repeated_failure_count"]
        result.no_progress_steps = completion_summary["no_progress_steps"]
        result.repeated_tool_failure_count = completion_summary["repeated_tool_failure_count"]
        result.verification_environment = completion_summary["verification_environment"]
        review_config = _instance_patch_review_config(instance)
        export_review = WorkspacePatchReviewer(
            record.worktree_path,
            exclude_patterns=review_config["exclude"],
            exclude_dirs=review_config["exclude_dirs"],
            suspicious_patterns=review_config["suspicious"],
            allowed_untracked_patterns=review_config["allow_untracked"],
            baseline=_git_base_snapshot(record.worktree_path, record.base_revision),
            # 与 _git_patch 的 untracked 语义对齐：被 .gitignore 忽略的
            # untracked 文件（如 pip install -e 的构建产物）不算可疑文件。
            git_ignored_files=_git_ignored_untracked_files(record.worktree_path),
        )
        review = export_review.review()
        result.patch_review = review.to_dict()
        export_paths = tuple(
            path
            for path in review.changed_files
            if path not in review.suspicious_files
        )
        patch = _git_patch(
            record.worktree_path,
            record.base_revision,
            include_paths=export_paths,
        )
        result.patch = patch
        result.patch_bytes = len(patch.encode("utf-8"))
        result.patch_empty = not bool(patch.strip())
        if not review.passed:
            result.failure_category = "patch_review_failure"
            result.error = review.reason or "导出前补丁审查失败"
        elif not _patch_is_well_formed(patch):
            result.failure_category = "patch_review_failure"
            result.error = "导出 patch 为空或格式不完整"
        elif not result.agent_completed:
            result.failure_category = "agent_failure"
        if _git_status(source_repo) != source_before:
            result.failure_category = "infra_failure"
            result.error = "源仓库状态在 Agent 执行期间发生变化"
    except (SWEbenchAdapterError, WorktreeError, OSError, subprocess.TimeoutExpired) as exc:
        result.failure_category = "infra_failure" if not result.attempted else "agent_failure"
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        if manager is not None and manager.record is not None and not cleanup_done:
            try:
                # Preserve any patch produced before an exception (for example
                # a timeout) before the worktree is removed.
                cleanup = manager.remove()
                result.worktree.update({"cleanup": cleanup.summary(), "state": cleanup.state})
                cleanup_done = True
                if cleanup.error:
                    result.failure_category = "infra_failure"
                    result.error = f"worktree 回收失败: {cleanup.error}"
                if not keep_worktree and worktree_path is not None and worktree_path.exists():
                    result.failure_category = "infra_failure"
                    result.error = "默认 cleanup 后 worktree 仍存在"
            except (SWEbenchAdapterError, WorktreeError, OSError) as exc:
                result.failure_category = "infra_failure"
                result.error = f"worktree cleanup 失败: {type(exc).__name__}: {exc}"
        result.duration_seconds = round(time.monotonic() - started_at, 3)
    return result


def _resolve_repo(
    repo: str,
    repo_root: Path,
    repo_map: Mapping[str, str | Path],
) -> Path:
    candidate_value = repo_map.get(repo)
    candidate = (
        Path(candidate_value).expanduser().resolve()
        if candidate_value is not None
        else (repo_root / repo).resolve()
    )
    if candidate_value is None:
        try:
            candidate.relative_to(repo_root)
        except ValueError as exc:
            raise SWEbenchAdapterError(
                f"仓库路径超出 repo-root: {repo} -> {candidate}"
            ) from exc
    if not candidate.is_dir():
        raise SWEbenchAdapterError(
            f"缺少本地仓库映射: {repo}；不会隐式 clone，请提供 --repo-root 或 --repo-map"
        )
    _git(candidate, "rev-parse", "--show-toplevel")
    return candidate


def _parse_instance(value: Mapping[str, Any], line_number: int) -> SWEbenchInstance:
    required: dict[str, str] = {}
    for key in ("instance_id", "repo", "base_commit", "problem_statement"):
        raw = value.get(key)
        if not isinstance(raw, str) or not raw.strip():
            raise SWEbenchAdapterError(f"实例第 {line_number} 行缺少有效字段: {key}")
        required[key] = raw.strip()
    if any(char.isspace() for char in required["base_commit"]) or required["base_commit"].startswith("-"):
        raise SWEbenchAdapterError(f"实例第 {line_number} 行 base_commit 格式无效")
    return SWEbenchInstance(
        instance_id=required["instance_id"],
        repo=required["repo"],
        base_commit=required["base_commit"],
        problem_statement=required["problem_statement"],
        fail_to_pass=_string_tuple(value.get("FAIL_TO_PASS", value.get("fail_to_pass", [])), "FAIL_TO_PASS", line_number),
        pass_to_pass=_string_tuple(value.get("PASS_TO_PASS", value.get("pass_to_pass", [])), "PASS_TO_PASS", line_number),
        metadata=dict(value),
    )


def _string_tuple(value: Any, field_name: str, line_number: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise SWEbenchAdapterError(
                f"实例第 {line_number} 行 {field_name} 不是合法 JSON 数组字符串"
            ) from exc
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise SWEbenchAdapterError(f"实例第 {line_number} 行 {field_name} 必须是字符串数组")
    return tuple(item for item in value if item.strip())


def _prepare_script(script: str | Path | None, output_dir: Path) -> Path:
    if script is None:
        raise SWEbenchAdapterError("scripted 模式必须提供脚本")
    source = Path(script).expanduser().resolve()
    if not source.is_file():
        raise SWEbenchAdapterError(f"ScriptedModel 脚本不存在: {source}")
    destination = output_dir / "scripted_responses.json"
    destination.write_bytes(source.read_bytes())
    return destination


# 通用工作流指引：追加到任务提示词尾部，引导模型在验证后清理自建临时文件。
# 不针对任何具体仓库、题目、文件名或答案。
_TASK_WORKFLOW_NOTE = (
    "\n\n## 提交前工作流要求（通用）\n"
    "1. 你可以自建临时的复现/验证脚本来确认修复效果；它们只是临时验证工具，"
    "不是交付物。\n"
    "2. 验证完成后必须删除这些自建临时文件（或把它们移到工作区内的临时目录，"
    "如 .xi/tmp/，并确保其被忽略规则覆盖），不能留在工作区、不能进入最终补丁。"
    "\n"
    "3. 最终补丁应只包含为完成任务而对受版本控制源码的真实修改；提交前请确认"
    "工作区没有遗留任何自建临时/调试文件。\n"
    "\n"
    "## 容器内运行验证命令（Docker 执行器）\n"
    "工作区源码挂载在 /workspace（即当前工作目录）。测试环境是 SWE-bench 官方"
    "镜像内的 conda 环境 testbed（Python 3.9，依赖已安装、项目已编译）。容器默认"
    "shell 是 dash（不支持 source/conda activate），请直接使用 testbed 的 Python："
    "`/opt/miniconda3/envs/testbed/bin/python -m pytest <test_file> -q`"
    "（工作目录已经是 /workspace，无需 cd）。不要用未激活的 base 环境"
    "（缺少项目依赖）。"
)


def _task_prompt(instance: SWEbenchInstance) -> str:
    """任务提示词 = 原始问题陈述 + 通用工作流指引（不针对具体题目）。"""

    return f"{instance.problem_statement.rstrip()}{_TASK_WORKFLOW_NOTE}"


def _xi_command(
    instance: SWEbenchInstance,
    *,
    workspace: Path,
    trace: Path,
    mode: str,
    script: Path | None,
    executor: str,
    docker_image: str | None,
    max_steps: int,
    max_duration_seconds: float,
) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "xi",
        "-p",
        _task_prompt(instance),
        "--workspace",
        str(workspace),
        "--trace",
        str(trace),
        "--executor",
        executor,
        "--max-steps",
        str(max_steps),
        "--max-duration",
        str(max_duration_seconds),
        "--require-file-change",
        "--patch-review",
        "--allow-unverified-complete",
    ]
    # 默认要求最终补丁包含 tracked 源码修改（通用门，非针对具体题目）；
    # 实例元数据 require_tracked_change 可显式覆盖（false 关闭）。
    if _instance_require_tracked_change(instance):
        command.append("--require-tracked-change")
    command.extend(
        [
            "--no-progress-step-budget",
            str(_metadata_positive_int(instance.metadata.get("no_progress_step_budget"), 8)),
            "--repeated-tool-failure-budget",
            str(_metadata_positive_int(instance.metadata.get("repeated_tool_failure_budget"), 2)),
            "--auto-approve",
        ]
    )
    verification = _instance_verification_config(instance)
    verification_image = _instance_image(instance)
    if verification_image:
        command.extend(["--verification-image", verification_image])
    if verification["command"]:
        command.extend(
            [
                "--require-verification",
                "--verification-kind",
                verification["kind"],
                "--verification-command",
                verification["command"],
            ]
        )
    for scope in verification["scope"]:
        command.extend(["--verification-scope", scope])
    for pattern in verification["exclude"]:
        command.extend(["--patch-review-exclude", pattern])
    if mode == "scripted" and script is not None:
        command.extend(["--script", str(script)])
    if docker_image is not None:
        command.extend(["--docker-image", docker_image])
    return command


def _instance_verification_config(instance: SWEbenchInstance) -> dict[str, Any]:
    """Read optional task-provided verification metadata without hard-coding tests."""

    metadata = instance.metadata
    command = ""
    for key in ("verification_command", "test_command", "test_cmd"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            command = value.strip()
            break
    kind_value = metadata.get("verification_kind", "command")
    kind = str(kind_value).strip() or "command"
    raw_scope = metadata.get("verification_scope", ())
    if isinstance(raw_scope, str):
        scope = (raw_scope.strip(),) if raw_scope.strip() else ()
    elif isinstance(raw_scope, list):
        scope = tuple(str(item).strip() for item in raw_scope if str(item).strip())
    else:
        scope = ()
    raw_exclude = metadata.get("patch_review_exclude", ())
    if isinstance(raw_exclude, str):
        exclude = (raw_exclude.strip(),) if raw_exclude.strip() else ()
    elif isinstance(raw_exclude, list):
        exclude = tuple(str(item).strip() for item in raw_exclude if str(item).strip())
    else:
        exclude = ()
    return {"command": command, "kind": kind, "scope": scope, "exclude": exclude}


def _instance_patch_review_config(instance: SWEbenchInstance) -> dict[str, tuple[str, ...]]:
    metadata = instance.metadata
    return {
        "exclude": _metadata_strings(metadata.get("patch_review_exclude")),
        "exclude_dirs": _metadata_strings(metadata.get("patch_review_exclude_dirs")),
        "allow_untracked": _metadata_strings(metadata.get("patch_review_allow_untracked")),
        "suspicious": _metadata_strings(metadata.get("patch_review_suspicious")),
    }


def _metadata_strings(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value.strip(),) if value.strip() else ()
    if isinstance(value, list):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return ()


def _instance_require_tracked_change(instance: SWEbenchInstance) -> bool:
    """默认启用 tracked 源码修改门；实例元数据可显式覆盖（false 关闭）。"""

    value = instance.metadata.get("require_tracked_change", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def _metadata_positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _instance_image(instance: SWEbenchInstance) -> str | None:
    for key in ("image", "docker_image", "task_image", "instance_image"):
        value = instance.metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


# 单条 git diff 最多携带的路径数：即使模型修改了大量文件，也不会让单条
# 命令行超过平台长度上限（例如 Windows 的 CreateProcess 约 32KB 限制）。
_GIT_DIFF_PATHS_PER_BATCH = 50


def _path_batches(paths: Sequence[str], size: int = _GIT_DIFF_PATHS_PER_BATCH) -> list[list[str]]:
    """把路径切成固定大小的批次并保持原顺序（纯函数，供 git 分批调用）。"""

    if isinstance(size, bool) or size < 1:
        raise ValueError("分批大小必须是正整数")
    items = tuple(paths)
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def _git_patch(
    worktree: Path,
    base_revision: str,
    *,
    include_paths: Sequence[str] | None = None,
) -> str:
    # 统一为 posix 分隔符：reviewer 产出的路径与 git 输出都是 posix 形式，
    # 成员判断不受平台影响（Windows 下反斜杠路径不会漏掉放行或误放行）。
    selected = (
        [str(path).strip().replace("\\", "/") for path in include_paths if str(path).strip()]
        if include_paths is not None
        else None
    )
    if selected == []:
        return ""
    pieces: list[str] = []
    if selected is None:
        tracked = _git_diff_text(worktree, "diff", "--binary", base_revision)
        if tracked:
            pieces.append(tracked)
    else:
        # 分批执行 tracked diff 再拼接：路径很多时单条命令不会超长，
        # 批次顺序与 include_paths 顺序一致，导出内容与单次调用等价。
        for batch in _path_batches(selected):
            batch_diff = _git_diff_text(
                worktree, "diff", "--binary", base_revision, "--", *batch
            )
            if batch_diff:
                pieces.append(batch_diff)
    untracked = _git(worktree, "ls-files", "--others", "--exclude-standard")
    selected_set = set(selected) if selected is not None else None
    for relative in [
        item.strip().replace("\\", "/")
        for item in untracked.splitlines()
        if item.strip()
    ]:
        if selected_set is not None and relative not in selected_set:
            continue
        path = (worktree / relative).resolve()
        try:
            path.relative_to(worktree.resolve())
        except ValueError as exc:
            raise SWEbenchAdapterError(f"未跟踪文件超出 worktree: {relative}") from exc
        if not path.is_file():
            continue
        completed = subprocess.run(
            ["git", "-C", str(worktree), "diff", "--no-index", "--binary", "--", "/dev/null", relative],
            cwd=str(worktree),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if completed.returncode not in {0, 1}:
            detail = (completed.stderr or completed.stdout or b"").decode(
                "utf-8", "replace"
            ).strip()
            raise SWEbenchAdapterError(
                f"无法提取未跟踪文件 patch {relative}: {detail or completed.returncode}"
            )
        if completed.stdout:
            pieces.append(completed.stdout.decode("utf-8", "replace"))
    # diff 正文里的 CRLF 与末行空白都是补丁内容。不要 rstrip 后重组，
    # 否则 CRLF 文件会被改成 LF，甚至生成 git apply 无法识别的补丁。
    return "".join(
        piece if piece.endswith("\n") else piece + "\n"
        for piece in pieces
        if piece
    )


def _patch_is_well_formed(patch: str) -> bool:
    text = patch.strip()
    if not text:
        return False
    return text.startswith("diff --git ")


def _git_ignored_untracked_files(worktree: Path) -> tuple[str, ...]:
    """列出被 .gitignore 忽略的 untracked 文件（posix 相对路径）。

    用 ``git ls-files --others --ignored --exclude-standard``：与 ``_git_patch``
    导出时用的 untracked 枚举语义对齐，保证被忽略文件（如 pip install -e 的
    构建产物）既不进 patch 也不算 review 可疑文件。只返回被忽略的 untracked
    文件，不影响 tracked 变更判定。任何失败（git 缺失/命令失败/超时）都降级
    为空集合，即回到不传该参数时的旧行为。
    """

    try:
        out = _git(worktree, "ls-files", "--others", "--ignored", "--exclude-standard")
    except Exception:
        return ()
    return tuple(
        dict.fromkeys(
            line.strip().replace("\\", "/")
            for line in out.splitlines()
            if line.strip()
        )
    )


def _git_base_snapshot(worktree: Path, base_revision: str) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    files = _git(worktree, "ls-tree", "-r", "--name-only", base_revision)
    for relative in [item for item in files.splitlines() if item.strip()]:
        completed = subprocess.run(
            ["git", "-C", str(worktree), "show", f"{base_revision}:{relative}"],
            cwd=str(worktree),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if completed.returncode != 0:
            continue
        snapshot[relative.replace("\\", "/")] = hashlib.sha256(completed.stdout).hexdigest()
    return snapshot


def _git_diff_text(cwd: Path, *arguments: str) -> str:
    """Run a diff-producing Git command without universal-newline conversion.

    ``text=True`` turns CRLF lines inside a patch into LF. For CRLF files this
    changes patch content and can make ``git apply`` fail or write wrong bytes.
    Decode explicitly, preserving every newline and trailing character.
    """

    completed = subprocess.run(
        ["git", "-C", str(cwd), *arguments],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    if completed.returncode not in {0, 1}:
        detail = (completed.stderr or completed.stdout or b"").decode(
            "utf-8", "replace"
        ).strip()
        raise SWEbenchAdapterError(
            f"Git 命令失败 ({' '.join(arguments)}): {detail or completed.returncode}"
        )
    return (completed.stdout or b"").decode("utf-8", "replace")


def _git_status(repo: Path) -> str:
    return _git(repo, "status", "--porcelain")


def _git(cwd: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *arguments],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise SWEbenchAdapterError(
            f"Git 命令失败 ({' '.join(arguments)}): {detail or completed.returncode}"
        )
    return (completed.stdout or "").strip()


def _command_error(code: int, stdout: str, stderr: str) -> str:
    detail = (stderr or stdout or "").strip()
    return f"Agent exit_code={code}" + (f": {detail[-2000:]}" if detail else "")


def _trace_completion_summary(path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "completion_status": None,
        "termination_reason": None,
        "steps_used": None,
        "completion_rejections": 0,
        "verification_attempts": 0,
        "repeated_failure_count": 0,
        "no_progress_steps": 0,
        "repeated_tool_failure_count": 0,
        "verification_environment": {},
    }
    if not path.is_file():
        return summary
    try:
        events = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, json.JSONDecodeError):
        return summary
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if event.get("type") == "run_started":
            payload = event.get("payload")
            if isinstance(payload, Mapping) and isinstance(
                payload.get("verification_environment"), Mapping
            ):
                summary["verification_environment"] = dict(
                    payload["verification_environment"]
                )
            continue
        if event.get("type") not in {"run_finished", "run_failed", "completion_decided"}:
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        for key in summary:
            if key in payload:
                summary[key] = payload[key]
    for key in (
        "steps_used",
        "completion_rejections",
        "verification_attempts",
        "repeated_failure_count",
        "no_progress_steps",
        "repeated_tool_failure_count",
    ):
        value = summary[key]
        if value is not None:
            try:
                summary[key] = max(int(value), 0)
            except (TypeError, ValueError):
                summary[key] = 0 if key != "steps_used" else None
    return summary


def _timeout_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace").strip()
    return str(value).strip()


def _write_predictions(path: Path, results: Sequence[InstanceResult], model_name: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for result in results:
            value = {
                "instance_id": result.instance.instance_id,
                "model_name_or_path": model_name,
                "model_patch": result.patch,
            }
            handle.write(json.dumps(value, ensure_ascii=False) + "\n")


def _build_report(
    *,
    experiment_id: str,
    instances_path: str | None,
    mode: str,
    executor: str,
    model_name_or_path: str,
    results: Sequence[InstanceResult],
    duration_seconds: float,
    artifacts: Mapping[str, str],
) -> dict[str, Any]:
    categories = {
        "infra_failure": 0,
        "agent_failure": 0,
        "empty_patch": 0,
        "patch_review_failure": 0,
    }
    for result in results:
        if result.failure_category in categories:
            categories[result.failure_category] += 1
    attempted = sum(1 for result in results if result.attempted)
    completed = sum(1 for result in results if result.agent_completed)
    nonempty = sum(1 for result in results if not result.patch_empty)
    status_counts: dict[str, int] = {}
    completion_rejections = 0
    verification_attempts = 0
    repeated_failure_count = 0
    no_progress_steps = 0
    repeated_tool_failure_count = 0
    for result in results:
        if result.completion_status:
            status_counts[result.completion_status] = status_counts.get(result.completion_status, 0) + 1
        completion_rejections += result.completion_rejections
        verification_attempts += result.verification_attempts
        repeated_failure_count += result.repeated_failure_count
        no_progress_steps += result.no_progress_steps
        repeated_tool_failure_count += result.repeated_tool_failure_count
    return {
        "schema_version": 1,
        "experiment_id": experiment_id,
        "instances_source": instances_path,
        "mode": mode,
        "executor": executor,
        "model_name_or_path": model_name_or_path,
        "total_instances": len(results),
        "attempted": attempted,
        "agent_completed": completed,
        "nonempty_patches": nonempty,
        "completion_statuses": status_counts,
        "completion_rejections": completion_rejections,
        "verification_attempts": verification_attempts,
        "repeated_failure_count": repeated_failure_count,
        "no_progress_steps": no_progress_steps,
        "repeated_tool_failure_count": repeated_tool_failure_count,
        "passed": all(
            result.attempted and result.agent_completed and not result.patch_empty
            and result.failure_category is None
            for result in results
        ),
        "evaluation_status": "not_run",
        "failure_categories": categories,
        "duration_seconds": duration_seconds,
        "instances": [result.to_dict() for result in results],
        "artifacts": dict(artifacts),
        "official_evaluator": {
            "status": "not_run",
            "predictions_schema": ["instance_id", "model_name_or_path", "model_patch"],
        },
        "constraints": {
            "repository_source": "explicit local checkout only",
            "implicit_clone": False,
            "third_party_data_downloaded": False,
        },
    }


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# SWE-bench Lite Adapter v1",
        "",
        f"- 实例：{report.get('total_instances', 0)}；attempted：{report.get('attempted', 0)}",
        f"- Agent 完成：{report.get('agent_completed', 0)}；非空 patch：{report.get('nonempty_patches', 0)}",
        f"- evaluation_status：`{report.get('evaluation_status')}`（本轮不运行官方 evaluator）",
        f"- 总体判定：{'通过' if report.get('passed') else '失败'}",
        "",
        "| instance_id | attempted | agent_completed | patch bytes | empty | failure | trace | worktree |",
        "| --- | --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for item in report.get("instances", []):
        lines.append(
            f"| `{item.get('instance_id')}` | {item.get('attempted')} | "
            f"{item.get('agent_completed')} | {item.get('patch_bytes', 0)} | "
            f"{item.get('patch_empty')} | {_markdown_cell(item.get('error') or item.get('failure_category') or '-')} | "
            f"{_markdown_cell(item.get('trace') or '-')} | "
            f"{_markdown_cell(_mapping(item.get('worktree')).get('worktree_path') or '-')} |"
        )
    lines.extend(
        [
            "",
            "失败分类：" + json.dumps(report.get("failure_categories", {}), ensure_ascii=False),
            "",
            "> 该适配层只负责本地实例准备、Xi patch 导出和审计；官方 SWE-bench 测试评分未运行。",
            "> 不会隐式 clone，也不把 Lite、Verified 或本地 probe 结果互相替代。",
            "",
        ]
    )
    return "\n".join(lines)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _report_metadata(value: Mapping[str, Any]) -> dict[str, Any]:
    """Keep instance metadata while avoiding accidental non-JSON values."""

    try:
        json.dumps(value, ensure_ascii=False)
        return dict(value)
    except (TypeError, ValueError):
        return {str(key): _json_safe(item) for key, item in value.items()}


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(item) for item in value]
        return str(value)


def _safe_name(value: str) -> str:
    name = _SAFE_ID.sub("_", value).strip("._")
    return name or "instance"


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]


def _markdown_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Xi 的离线 SWE-bench Lite prediction adapter")
    parser.add_argument("--instances", required=True, help="SWE-bench 风格 JSONL 实例文件")
    parser.add_argument("--repo-root", required=True, help="已存在的本地 checkout 根目录")
    parser.add_argument("--repo-map", help="可选 JSON 文件：repo slug 到本地路径的显式映射")
    parser.add_argument(
        "--mode",
        choices=("scripted", "live"),
        default="scripted",
        help="scripted 离线固定响应；live 会调用真实模型并可能产生 API 费用",
    )
    parser.add_argument("--script", help="ScriptedModel JSON/JSONL 响应文件")
    parser.add_argument("--executor", choices=("local", "docker"), default="local")
    parser.add_argument("--docker-image")
    parser.add_argument("--model-name-or-path", default=DEFAULT_MODEL_NAME)
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--max-duration", type=float, default=300.0)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--keep-worktree", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        instances = load_instances(args.instances)
        repo_map: dict[str, str] = {}
        if args.repo_map:
            value = json.loads(Path(args.repo_map).expanduser().read_text(encoding="utf-8"))
            if not isinstance(value, Mapping):
                raise SWEbenchAdapterError("--repo-map 必须是 JSON 对象")
            repo_map = {str(key): str(path) for key, path in value.items()}
        report = run_adapter(
            instances=instances,
            repo_root=args.repo_root,
            output_root=args.output_root,
            mode=args.mode,
            script=args.script,
            repo_map=repo_map,
            executor=args.executor,
            docker_image=args.docker_image,
            model_name_or_path=args.model_name_or_path,
            max_steps=args.max_steps,
            max_duration_seconds=args.max_duration,
            keep_worktree=args.keep_worktree,
            instances_path=args.instances,
        )
    except (SWEbenchAdapterError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    if args.mode == "live":
        print("警告：live 模式会调用真实模型并可能产生 API 费用。", file=sys.stderr)
    print(
        f"[{'PASS' if report['passed'] else 'FAIL'}] SWE-bench adapter "
        f"{report['agent_completed']}/{report['total_instances']} Agent completed; "
        f"evaluation_status={report['evaluation_status']}"
    )
    print(f"predictions: {report['artifacts']['predictions']}")
    print(f"report: {report['artifacts']['report']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
