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
        )
        record = manager.create()
        worktree_path = record.worktree_path
        result.worktree = {
            "workspace_mode": "worktree",
            "source_repo": str(record.source_repo),
            "worktree_path": str(record.worktree_path),
            "base_revision": record.base_revision,
            "cleanup_policy": record.cleanup_policy,
            "state": record.state,
        }
        result.attempted = True
        script_path = _prepare_script(script, output_dir) if mode == "scripted" else None
        command = _xi_command(
            instance,
            workspace=record.worktree_path,
            trace=trace_path,
            mode=mode,
            script=script_path,
            executor=executor,
            docker_image=docker_image,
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
        try:
            completed = subprocess.run(
                command,
                cwd=str(PROJECT_ROOT),
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max_duration_seconds + 30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            result.runner_exit_code = 124
            result.agent_completed = False
            result.error = _command_error(124, _timeout_text(exc.stdout), _timeout_text(exc.stderr))
        else:
            result.runner_exit_code = completed.returncode
            result.agent_completed = completed.returncode == 0
            result.error = (
                None
                if result.agent_completed
                else _command_error(completed.returncode, completed.stdout, completed.stderr)
            )
        patch = _git_patch(record.worktree_path, record.base_revision)
        result.patch = patch
        result.patch_bytes = len(patch.encode("utf-8"))
        result.patch_empty = not bool(patch.strip())
        if not result.agent_completed:
            result.failure_category = "agent_failure"
        elif result.patch_empty:
            result.failure_category = "empty_patch"
            result.error = "Agent 成功退出但没有产生非空 unified patch"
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
                if worktree_path is not None and worktree_path.exists() and not result.patch:
                    result.patch = _git_patch(worktree_path, manager.record.base_revision)
                    result.patch_bytes = len(result.patch.encode("utf-8"))
                    result.patch_empty = not bool(result.patch.strip())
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
        instance.problem_statement,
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
        "--auto-approve",
    ]
    if mode == "scripted" and script is not None:
        command.extend(["--script", str(script)])
    if docker_image is not None:
        command.extend(["--docker-image", docker_image])
    return command


def _git_patch(worktree: Path, base_revision: str) -> str:
    tracked = _git(worktree, "diff", "--binary", base_revision)
    untracked = _git(worktree, "ls-files", "--others", "--exclude-standard")
    pieces = [tracked] if tracked else []
    for relative in [item for item in untracked.splitlines() if item.strip()]:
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
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if completed.returncode not in {0, 1}:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise SWEbenchAdapterError(
                f"无法提取未跟踪文件 patch {relative}: {detail or completed.returncode}"
            )
        if completed.stdout:
            pieces.append(completed.stdout)
    return "\n".join(piece.rstrip("\n") for piece in pieces if piece)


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
    categories = {"infra_failure": 0, "agent_failure": 0, "empty_patch": 0}
    for result in results:
        if result.failure_category in categories:
            categories[result.failure_category] += 1
    attempted = sum(1 for result in results if result.attempted)
    completed = sum(1 for result in results if result.agent_completed)
    nonempty = sum(1 for result in results if not result.patch_empty)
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
