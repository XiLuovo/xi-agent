"""Git worktree lifecycle adapter for isolated Xi workspaces."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4


class WorktreeError(RuntimeError):
    """Raised when a detached worktree cannot be created or inspected."""


@dataclass(slots=True)
class WorktreeRecord:
    source_repo: Path
    worktree_path: Path
    base_revision: str
    cleanup_policy: str = "remove"
    state: str = "created"
    error: str | None = None
    git_config: dict[str, str] | None = None

    def summary(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "workspace_mode": "worktree",
            "source_repo": str(self.source_repo),
            "worktree_path": str(self.worktree_path),
            "base_revision": self.base_revision,
            "cleanup_policy": self.cleanup_policy,
            "state": self.state,
            "error": self.error,
        }
        if self.git_config:
            payload["git_config"] = dict(self.git_config)
        return payload


@dataclass(slots=True)
class WorktreeCleanup:
    removed: bool
    retained: bool
    state: str
    error: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "removed": self.removed,
            "retained": self.retained,
            "state": self.state,
            "error": self.error,
        }


class WorktreeManager:
    """Own Git commands and the safe lifecycle of one temporary worktree."""

    def __init__(
        self,
        source_repo: str | Path,
        *,
        root: str | Path | None = None,
        keep: bool = False,
        revision: str | None = None,
        git_binary: str = "git",
        local_git_config: Mapping[str, str] | None = None,
        remove_retry_delay_seconds: float = 1.5,
    ) -> None:
        self.source_repo = Path(source_repo).expanduser().resolve()
        self.root = (
            Path(root).expanduser().resolve()
            if root is not None
            else self.source_repo.parent / ".xi-worktrees"
        )
        self.keep = bool(keep)
        self.revision = str(revision).strip() if revision is not None else None
        self.git_binary = str(git_binary).strip() or "git"
        self.local_git_config = dict(local_git_config or {})
        try:
            self.remove_retry_delay_seconds = max(float(remove_retry_delay_seconds), 0.0)
        except (TypeError, ValueError):
            self.remove_retry_delay_seconds = 1.5
        self.record: WorktreeRecord | None = None

    def create(self) -> WorktreeRecord:
        if self.record is not None:
            raise WorktreeError("一个 WorktreeManager 只能创建一个 worktree")
        repo = self._repo_root()
        requested_revision = self.revision or "HEAD"
        base_revision = self._git(
            repo,
            "rev-parse",
            "--verify",
            f"{requested_revision}^{{commit}}",
        ).strip()
        if not base_revision:
            raise WorktreeError("源仓库没有可用 HEAD")
        self.root.mkdir(parents=True, exist_ok=True)
        root = self.root.resolve()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = (root / f"xi-{stamp}-{uuid4().hex[:8]}").resolve()
        self._ensure_under_root(path)
        if path.exists():
            raise WorktreeError(f"worktree 目标路径已存在: {path}")
        # 显式配置必须随 worktree add 的 checkout 一起生效（-c 作用于本次调用），
        # 事后再设 local 配置无法改写已经 checkout 出来的磁盘字节。
        config_args: list[str] = []
        for key, value in self.local_git_config.items():
            config_args.extend(["-c", f"{key}={value}"])
        try:
            self._git(repo, *config_args, "worktree", "add", "--detach", str(path), base_revision)
        except WorktreeError:
            if path.exists() and self._is_under_root(path):
                self._git_best_effort(repo, "worktree", "remove", "--force", str(path))
            raise
        self._apply_local_git_config(path)
        self.record = WorktreeRecord(
            source_repo=repo,
            worktree_path=path,
            base_revision=base_revision,
            cleanup_policy="keep" if self.keep else "remove",
            git_config=dict(self.local_git_config) or None,
        )
        return self.record

    def _apply_local_git_config(self, worktree_path: Path) -> None:
        """把显式配置的键值持久化到 worktree 本地 git 配置（不改源仓库/全局）。

        持久化是为了 worktree 生命周期内后续的 git 操作（Agent 自身、
        Adapter 的 diff/status）继续按同一字节语义工作。
        """

        for key, value in self.local_git_config.items():
            self._git(worktree_path, "config", "--local", str(key), str(value))

    def summary(self) -> dict[str, Any]:
        if self.record is None:
            return {
                "workspace_mode": "worktree",
                "source_repo": str(self.source_repo),
                "worktree_root": str(self.root),
                "state": "not_created",
            }
        return self.record.summary()

    def remove(self) -> WorktreeCleanup:
        if self.record is None:
            raise WorktreeError("尚未创建 worktree")
        record = self.record
        if record.cleanup_policy == "keep":
            record.state = "retained"
            return WorktreeCleanup(removed=False, retained=True, state=record.state)
        if not record.worktree_path.exists():
            record.state = "removed"
            return WorktreeCleanup(removed=True, retained=False, state=record.state)
        last_error: WorktreeError | None = None
        # 最多两次尝试（首次 + 一次带延迟的重试，不无限重试）。命令超时被
        # 终止后，进程树释放目录句柄可能有延迟，立即重试仍会 Permission
        # denied，因此重试前先等待并 prune 一次。
        for attempt in (1, 2):
            try:
                self._remove_worktree_once(record)
            except WorktreeError as exc:
                last_error = exc
                if not record.worktree_path.exists():
                    # git 报错但目录其实已被删除。
                    record.state = "removed"
                    return WorktreeCleanup(removed=True, retained=False, state=record.state)
                if attempt == 1 and self.remove_retry_delay_seconds > 0:
                    time.sleep(self.remove_retry_delay_seconds)
                    self._git_best_effort(record.source_repo, "worktree", "prune")
                continue
            # 成功
            record.state = "removed"
            return WorktreeCleanup(removed=True, retained=False, state=record.state)
        # 两次都失败：保持现有 cleanup_failed 语义，不吞掉错误。
        record.state = "cleanup_failed"
        suffix = (
            f"（已等待 {self.remove_retry_delay_seconds:g}s 重试一次仍失败）"
            if self.remove_retry_delay_seconds > 0
            else "（重试一次仍失败）"
        )
        record.error = f"{last_error}{suffix}"
        return WorktreeCleanup(
            removed=False,
            retained=False,
            state=record.state,
            error=record.error,
        )

    def _remove_worktree_once(self, record: WorktreeRecord) -> None:
        self._git(
            record.source_repo,
            "worktree",
            "remove",
            "--force",
            str(record.worktree_path),
        )

    def _repo_root(self) -> Path:
        if not self.source_repo.exists() or not self.source_repo.is_dir():
            raise WorktreeError(f"源仓库不是目录: {self.source_repo}")
        try:
            raw = self._git(self.source_repo, "rev-parse", "--show-toplevel")
        except WorktreeError as exc:
            raise WorktreeError(f"不是可用的 Git 仓库: {self.source_repo}; {exc}") from exc
        return Path(raw.strip()).resolve()

    def _ensure_under_root(self, path: Path) -> None:
        if not self._is_under_root(path):
            raise WorktreeError(f"worktree 路径超出显式 worktree root: {path}")

    def _is_under_root(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.root.resolve())
        except ValueError:
            return False
        return True

    def _git(self, cwd: Path, *arguments: str) -> str:
        command = [self.git_binary, "-C", str(cwd), *arguments]
        try:
            completed = subprocess.run(
                command,
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
        except OSError as exc:
            raise WorktreeError(f"Git 命令无法启动: {type(exc).__name__}: {exc}") from exc
        output = (completed.stdout or "").strip()
        error = (completed.stderr or "").strip()
        if completed.returncode != 0:
            detail = error or output or f"exit_code={completed.returncode}"
            raise WorktreeError(f"Git 命令失败 ({' '.join(arguments)}): {detail}")
        return output

    def _git_best_effort(self, cwd: Path, *arguments: str) -> None:
        try:
            self._git(cwd, *arguments)
        except WorktreeError:
            return


__all__ = ["WorktreeCleanup", "WorktreeError", "WorktreeManager", "WorktreeRecord"]
