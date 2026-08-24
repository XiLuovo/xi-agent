"""Evidence-driven completion contracts and patch review adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
import fnmatch
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence


COMPLETION_STATUSES = (
    "verified_complete",
    "unverified_complete",
    "rejected_continue",
    "blocked",
)


@dataclass(frozen=True, slots=True)
class VerificationSpec:
    """Task-level description of acceptable verification evidence."""

    kind: str = "command"
    commands: tuple[str, ...] = ()
    scope: tuple[str, ...] = ()
    required: bool = True
    allow_unverified: bool = False

    def __post_init__(self) -> None:
        kind = str(self.kind).strip() or "command"
        commands = tuple(
            dict.fromkeys(
                str(command).strip()
                for command in self.commands
                if str(command).strip()
            )
        )
        scope = tuple(
            dict.fromkeys(
                str(path).strip().replace("\\", "/").strip("/")
                for path in self.scope
                if str(path).strip()
            )
        )
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "commands", commands)
        object.__setattr__(self, "scope", scope)

    @property
    def command(self) -> str | None:
        return self.commands[0] if self.commands else None


@dataclass(frozen=True, slots=True)
class ToolExecutionEvidence:
    """One completed tool attempt observed by the runtime."""

    tool: str
    arguments: Mapping[str, Any]
    success: bool
    files_changed: tuple[str, ...] = ()
    output: str = ""
    error: str | None = None
    step: int = 0
    sequence: int = 0


@dataclass(frozen=True, slots=True)
class VerificationEvidence:
    """One verification command observation."""

    kind: str
    command: str
    success: bool
    output: str = ""
    error: str | None = None
    step: int = 0
    sequence: int = 0
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        return json.dumps(
            {
                "kind": self.kind,
                "command": self.command,
                "success": self.success,
                "output": self.output,
                "error": self.error,
                "metadata": dict(self.metadata) if isinstance(self.metadata, Mapping) else {},
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True, slots=True)
class PatchReviewEvidence:
    """Final workspace hygiene result supplied to a completion contract."""

    passed: bool
    empty_patch: bool
    changed_files: tuple[str, ...] = ()
    tracked_changed_files: tuple[str, ...] = ()
    untracked_files: tuple[str, ...] = ()
    removed_files: tuple[str, ...] = ()
    suspicious_files: tuple[str, ...] = ()
    excluded_files: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "empty_patch": self.empty_patch,
            "changed_files": list(self.changed_files),
            "tracked_changed_files": list(self.tracked_changed_files),
            "untracked_files": list(self.untracked_files),
            "removed_files": list(self.removed_files),
            "suspicious_files": list(self.suspicious_files),
            "excluded_files": list(self.excluded_files),
            "reason": self.reason,
        }


class PatchReviewProvider(Protocol):
    """Small seam for a final workspace review."""

    def review(self) -> PatchReviewEvidence:
        ...


class WorkspacePatchReviewer:
    """Compare an initial workspace snapshot with its final state.

    The reviewer does not delete anything and does not require Git. Files that
    were absent from the initial snapshot are reported as untracked; callers
    may explicitly exclude generated paths with glob patterns. Callers that
    manage a Git workspace may additionally pass ``git_ignored_files`` (the
    ignored *untracked* files git reports, e.g. build artifacts) so that they
    are not counted as changed/untracked — the reviewer itself never invokes
    Git and keeps its default behaviour when the parameter is not provided.
    """

    default_ignored_parts = frozenset({".git", ".xi", "__pycache__", ".venv", "venv"})
    default_suspicious_patterns: tuple[str, ...] = ()

    def __init__(
        self,
        workspace: str | Path,
        *,
        exclude_patterns: Sequence[str] = (),
        exclude_dirs: Sequence[str] = (),
        suspicious_patterns: Sequence[str] | None = None,
        allowed_untracked_patterns: Sequence[str] = (),
        baseline: Mapping[str, str] | None = None,
        git_ignored_files: Sequence[str] = (),
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        if not self.workspace.is_dir():
            raise ValueError(f"补丁审查工作区不是目录: {self.workspace}")
        self.exclude_patterns = tuple(
            str(pattern).strip().replace("\\", "/")
            for pattern in exclude_patterns
            if str(pattern).strip()
        )
        self.exclude_dirs = frozenset(
            str(directory).strip().replace("\\", "/").strip("/")
            for directory in exclude_dirs
            if str(directory).strip()
        )
        self.suspicious_patterns = tuple(
            suspicious_patterns
            if suspicious_patterns is not None
            else self.default_suspicious_patterns
        )
        self.allowed_untracked_patterns = tuple(
            str(pattern).strip().replace("\\", "/")
            for pattern in allowed_untracked_patterns
            if str(pattern).strip()
        )
        # 调用方提供的 git 忽略文件集合（posix 相对路径）。语义与
        # ``git ls-files --others --exclude-standard`` 对齐：这些文件在
        # 磁盘上存在但被 .gitignore 忽略（例如 pip install -e 的构建产物），
        # 不算 changed/untracked，也不会进入 suspicious。
        self.git_ignored_files = frozenset(
            str(path).strip().replace("\\", "/")
            for path in git_ignored_files
            if str(path).strip()
        )
        self._baseline = dict(baseline) if baseline is not None else self._snapshot()

    def review(self) -> PatchReviewEvidence:
        try:
            current = self._snapshot()
        except OSError as exc:
            return PatchReviewEvidence(
                passed=False,
                empty_patch=True,
                reason=f"无法读取最终工作区: {exc}",
            )
        baseline_paths = set(self._baseline)
        current_paths = set(current)
        changed = sorted(
            path for path in baseline_paths | current_paths
            if self._baseline.get(path) != current.get(path)
        )
        excluded = sorted(path for path in changed if self._is_excluded(path))
        # 调用方提供的 git 忽略文件（构建产物等）：与 git 的 untracked 语义
        # 对齐，不算 changed/untracked/suspicious。只作用于基线中不存在的
        # 文件，不影响 tracked 变更判定；折叠进 excluded 便于审计。
        git_ignored = sorted(
            path
            for path in changed
            if path in self.git_ignored_files and path not in baseline_paths
        )
        excluded = sorted(dict.fromkeys([*excluded, *git_ignored]))
        effective = [path for path in changed if path not in excluded]
        untracked = sorted(path for path in effective if path not in baseline_paths)
        tracked_changed = sorted(path for path in effective if path in baseline_paths)
        removed = sorted(path for path in effective if path not in current_paths)
        suspicious = sorted(
            path for path in effective if self._matches(path, self.suspicious_patterns)
        )
        unexpected_untracked = [
            path
            for path in untracked
            if not self._matches(path, self.allowed_untracked_patterns)
        ]
        suspicious = sorted(dict.fromkeys([*suspicious, *unexpected_untracked]))
        empty = not effective
        if empty:
            reason = "没有检测到有效文件改动"
        elif unexpected_untracked:
            reason = "发现未配置允许的未跟踪文件: " + ", ".join(unexpected_untracked)
        elif suspicious:
            reason = "发现显式配置的疑似临时或调试文件: " + ", ".join(suspicious)
        else:
            reason = "补丁包含有效文件改动"
        return PatchReviewEvidence(
            passed=not empty and not suspicious,
            empty_patch=empty,
            changed_files=tuple(effective),
            tracked_changed_files=tuple(tracked_changed),
            untracked_files=tuple(untracked),
            removed_files=tuple(removed),
            suspicious_files=tuple(suspicious),
            excluded_files=tuple(excluded),
            reason=reason,
        )

    def _snapshot(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for path in self.workspace.rglob("*"):
            if not path.is_file():
                continue
            relative_path = path.relative_to(self.workspace)
            relative = relative_path.as_posix()
            if set(relative_path.parts) & self.default_ignored_parts:
                continue
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    def _is_excluded(self, path: str) -> bool:
        parts = set(Path(path).parts)
        return bool(parts & self.exclude_dirs) or self._matches(
            path,
            self.exclude_patterns,
        )

    @staticmethod
    def _matches(path: str, patterns: Sequence[str]) -> bool:
        return any(
            fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(Path(path).name, pattern)
            for pattern in patterns
        )


@dataclass(frozen=True, slots=True)
class CompletionEvidence:
    """Immutable evidence available when the model proposes completion."""

    executions: tuple[ToolExecutionEvidence, ...] = ()
    verifications: tuple[VerificationEvidence, ...] = ()
    patch_review: PatchReviewEvidence | None = None
    repeated_failure_count: int = 0

    @property
    def changed_files(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for execution in self.executions:
            if not execution.success:
                continue
            for path in execution.files_changed:
                seen.setdefault(path, None)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class CompletionDecision:
    """A completion decision and its explicit domain status."""

    accepted: bool
    reason: str
    missing: tuple[str, ...] = ()
    feedback: str = ""
    status: str = "verified_complete"
    termination_reason: str = "completed"
    verification_attempts: int = 0
    repeated_failure_count: int = 0
    patch_review: PatchReviewEvidence | None = None

    def __post_init__(self) -> None:
        if self.status not in COMPLETION_STATUSES:
            raise ValueError(f"未知完成状态: {self.status}")


class CompletionContract(Protocol):
    """Small seam used by the runtime before accepting a final response."""

    name: str

    def evaluate(self, evidence: CompletionEvidence) -> CompletionDecision:
        ...


class PermissiveCompletionContract:
    """Accept any final response, preserving ordinary Xi behaviour."""

    name = "permissive"
    patch_review_required = False
    verification_spec: VerificationSpec | None = None

    def evaluate(self, evidence: CompletionEvidence) -> CompletionDecision:
        return CompletionDecision(
            True,
            "未配置完成证据要求",
            status="unverified_complete",
            termination_reason="no_contract",
            patch_review=evidence.patch_review,
        )


class EvidenceCompletionContract:
    """Backward-compatible contract requiring edits and commands."""

    name = "evidence"
    patch_review_required = False
    verification_spec: VerificationSpec | None = None

    def __init__(
        self,
        *,
        require_file_change: bool = False,
        required_commands: Sequence[str] = (),
    ) -> None:
        self.require_file_change = bool(require_file_change)
        self.required_commands = tuple(
            dict.fromkeys(command.strip() for command in required_commands if command.strip())
        )
        if not self.require_file_change and not self.required_commands:
            raise ValueError("EvidenceCompletionContract 至少需要一项证据要求")

    def evaluate(self, evidence: CompletionEvidence) -> CompletionDecision:
        missing: list[str] = []
        change_indices = [
            index
            for index, execution in enumerate(evidence.executions)
            if execution.success and execution.files_changed
        ]
        last_change_index = max(change_indices, default=-1)
        if self.require_file_change and not change_indices:
            missing.append("尚未产生任何成功的文件修改")
        for command in self.required_commands:
            successful_indices = [
                index
                for index, execution in enumerate(evidence.executions)
                if execution.tool == "run_command"
                and execution.success
                and str(execution.arguments.get("command", "")).strip() == command
            ]
            if not successful_indices:
                missing.append(f"指定验证命令尚未成功执行：{command}")
            elif last_change_index >= 0 and max(successful_indices) <= last_change_index:
                missing.append(f"文件修改后尚未重新成功执行验证命令：{command}")
        if not missing:
            return CompletionDecision(True, "完成证据已满足", status="verified_complete")
        return CompletionDecision(
            False,
            "缺少完成证据",
            missing=tuple(missing),
            feedback=_feedback(missing),
            status="rejected_continue",
            termination_reason="missing_evidence",
        )


class StrictCompletionContract:
    """Configurable v2 completion gate for benchmark/external tasks."""

    name = "strict-v2"
    patch_review_required = True

    def __init__(
        self,
        *,
        require_file_change: bool = True,
        verification_spec: VerificationSpec | None = None,
        patch_review_required: bool = True,
        allow_unverified_complete: bool = False,
        repeated_failure_budget: int = 2,
        require_tracked_change: bool = False,
    ) -> None:
        self.require_file_change = bool(require_file_change)
        self.require_tracked_change = bool(require_tracked_change)
        self.verification_spec = verification_spec
        self.patch_review_required = bool(patch_review_required)
        self.allow_unverified_complete = bool(allow_unverified_complete)
        if verification_spec is not None and verification_spec.allow_unverified:
            self.allow_unverified_complete = True
        if isinstance(repeated_failure_budget, bool) or repeated_failure_budget < 1:
            raise ValueError("repeated_failure_budget 必须是正整数")
        self.repeated_failure_budget = int(repeated_failure_budget)

    def evaluate(self, evidence: CompletionEvidence) -> CompletionDecision:
        missing: list[str] = []
        change_indices = [
            index
            for index, execution in enumerate(evidence.executions)
            if execution.success and execution.files_changed
        ]
        last_change_index = max(change_indices, default=-1)
        if self.require_file_change and not change_indices:
            missing.append("尚未产生任何成功的文件修改")
        review = evidence.patch_review
        if self.patch_review_required:
            if review is None:
                missing.append("尚未完成最终补丁审查")
            elif not review.passed:
                missing.append(review.reason or "最终补丁审查未通过")
                if review.suspicious_files:
                    # 兜底指引：列出可疑（多为未配置允许的未跟踪）文件，
                    # 明确引导模型"删除临时/复现文件，或确认正式产物后允许"，
                    # 与任务提示词的工作流指引（源头）互为补充。
                    missing.append(
                        "请先清理工作区遗留的临时文件，再请求完成：删除以下未跟踪/复现文件 "
                        + ", ".join(review.suspicious_files)
                        + "，或确认它们属于正式交付产物并通过补丁审查配置允许"
                    )
        if self.require_tracked_change:
            if review is None:
                missing.append("尚未完成最终补丁审查")
            elif not review.tracked_changed_files:
                missing.append(
                    "尚未修改任何受版本控制的源文件；"
                    "只新增未跟踪文件（例如临时复现/调试脚本）不能算作完成"
                )
        missing = list(dict.fromkeys(missing))
        spec = self.verification_spec
        attempts = list(evidence.verifications)
        if spec is not None and spec.commands and spec.required:
            for command in spec.commands:
                successful = [
                    item
                    for item in attempts
                    if item.command == command
                    and item.success
                    and (last_change_index < 0 or item.sequence > last_change_index)
                ]
                if not successful:
                    missing.append(f"文件修改后尚未成功完成{spec.kind}验证：{command}")
            if spec.scope and not any(
                _path_in_scope(path, spec.scope) for path in evidence.changed_files
            ):
                missing.append("文件改动未落在验证 scope 内")
        elif spec is None or not spec.commands:
            if not self.allow_unverified_complete:
                missing.append("没有可用的验证命令；只能显式允许 unverified_complete")
        if missing:
            status = "rejected_continue"
            termination_reason = "verification_or_review_failed"
            latest_failed_verification = bool(attempts and not attempts[-1].success)
            if (
                latest_failed_verification
                and evidence.repeated_failure_count >= self.repeated_failure_budget
            ):
                status = "blocked"
                termination_reason = "repeated_verification_failure"
            return CompletionDecision(
                False,
                "严格完成契约未满足",
                missing=tuple(missing),
                feedback=_feedback(missing, blocked=status == "blocked"),
                status=status,
                termination_reason=termination_reason,
                verification_attempts=len(attempts),
                repeated_failure_count=evidence.repeated_failure_count,
                patch_review=review,
            )
        verified = bool(spec is not None and spec.commands and spec.required)
        return CompletionDecision(
            True,
            "验证与补丁审查证据已满足" if verified else "补丁审查通过但没有可用验证命令",
            status="verified_complete" if verified else "unverified_complete",
            termination_reason="verification_passed" if verified else "verification_unavailable",
            verification_attempts=len(attempts),
            repeated_failure_count=evidence.repeated_failure_count,
            patch_review=review,
        )


def evidence_from_executions(
    executions: Sequence[ToolExecutionEvidence],
    *,
    verifications: Sequence[VerificationEvidence] = (),
    patch_review: PatchReviewEvidence | None = None,
    repeated_failure_count: int = 0,
) -> CompletionEvidence:
    return CompletionEvidence(
        tuple(executions),
        tuple(verifications),
        patch_review,
        max(int(repeated_failure_count), 0),
    )


def _feedback(missing: Sequence[str], *, blocked: bool = False) -> str:
    prefix = (
        "完成契约已阻塞：重复验证失败达到预算。请改变验证策略或明确报告无法验证。"
        if blocked
        else "完成契约未满足，当前回答不会结束任务。"
    )
    return (
        prefix
        + "\n缺少证据：\n"
        + "\n".join(f"- {item}" for item in missing)
        + "\n请继续使用工具；验证失败时先修复问题或改变验证命令。"
    )


def _path_in_scope(path: str, scope: Sequence[str]) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    return any(
        normalized == item or normalized.startswith(item.rstrip("/") + "/")
        for item in scope
    )


__all__ = [
    "COMPLETION_STATUSES",
    "CompletionContract",
    "CompletionDecision",
    "CompletionEvidence",
    "EvidenceCompletionContract",
    "PermissiveCompletionContract",
    "PatchReviewEvidence",
    "PatchReviewProvider",
    "StrictCompletionContract",
    "ToolExecutionEvidence",
    "VerificationEvidence",
    "VerificationSpec",
    "WorkspacePatchReviewer",
    "evidence_from_executions",
]
