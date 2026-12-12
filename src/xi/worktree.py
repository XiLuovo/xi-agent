"""Git worktree lifecycle adapter for isolated Xi workspaces."""

from __future__ import annotations

from dataclasses import dataclass
import json
from datetime import datetime, timezone
import re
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
            record.state = "removed"
            return WorktreeCleanup(removed=True, retained=False, state=record.state)
        # 两次都失败：错误必须保留，不能吞掉。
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


_GOAL_ID_PATTERN = re.compile(r"^g-[0-9a-f]{16}$")


@dataclass(frozen=True, slots=True)
class GoalWorktreeCleanup:
    removed: bool
    worktree_path: Path
    branch: str
    merged_into: str
    ignored_paths: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "removed": self.removed,
            "would_remove": not self.removed,
            "worktree_path": str(self.worktree_path),
            "branch": self.branch,
            "merged_into": self.merged_into,
            "ignored_paths": list(self.ignored_paths),
        }


@dataclass(frozen=True, slots=True)
class GoalWorktreeRecord:
    source_repo: Path
    worktree_path: Path
    branch: str
    base_revision: str
    state: str

    def summary(self) -> dict[str, Any]:
        return {
            "workspace_mode": "worktree",
            "workspace_lifecycle": "goal_persistent",
            "goal_id": self.branch.rsplit("/", 1)[-1],
            "source_repo": str(self.source_repo),
            "worktree_path": str(self.worktree_path),
            "branch": self.branch,
            "base_revision": self.base_revision,
            "cleanup_policy": "retain",
            "state": self.state,
        }


class GoalWorktreeManager:
    """Create or reopen one retained branch/worktree for a durable Goal.

    Unlike ``WorktreeManager``, this manager never removes its worktree. The
    stable path and branch let later Runs continue in the same filesystem.
    """

    def __init__(
        self,
        source_repo: str | Path,
        goal_id: str,
        *,
        root: str | Path | None = None,
        git_binary: str = "git",
    ) -> None:
        self.source_repo = Path(source_repo).expanduser().resolve()
        self.goal_id = str(goal_id)
        if not _GOAL_ID_PATTERN.fullmatch(self.goal_id):
            raise WorktreeError(f"Invalid Goal ID: {self.goal_id}")
        self.root = Path(root).expanduser().resolve() if root is not None else None
        self.git_binary = str(git_binary).strip() or "git"
        self.branch = f"xi/goal/{self.goal_id}"

    def ensure(
        self,
        *,
        worktree_path: str | Path | None = None,
        branch: str | None = None,
        base_revision: str | None = None,
    ) -> GoalWorktreeRecord:
        """Ensure and return the Goal's persistent worktree.

        If ledger metadata is supplied, a missing or unregistered workspace is
        reported rather than recreated; that protects changes that may have
        existed in the removed worktree. A path collision not registered by
        Git is likewise never overwritten.
        """

        repo = self._repo_root()
        saved_metadata = any(value is not None for value in (worktree_path, branch, base_revision))
        if saved_metadata and not all(
            value is not None for value in (worktree_path, branch, base_revision)
        ):
            raise WorktreeError("Goal worktree metadata is incomplete; refusing to guess or rebuild")
        if branch is not None and branch != self.branch:
            raise WorktreeError(f"Goal worktree branch does not match its Goal ID: {branch}")

        root = self.root or (repo.parent / ".xi-worktrees").resolve()
        requested_path = (
            Path(worktree_path).expanduser()
            if worktree_path is not None
            else root / self.goal_id
        )
        if requested_path.is_symlink():
            raise WorktreeError(f"Goal worktree path cannot be a symlink: {requested_path}")
        path = requested_path.resolve()
        self._ensure_external_path(path, repo)

        registered = self._registered_worktrees(repo)
        entry = next(
            (
                item
                for item in registered
                if Path(item["path"]).resolve() == path
            ),
            None,
        )

        if saved_metadata:
            if not path.is_dir() or entry is None:
                raise WorktreeError(
                    f"Persistent Goal worktree is missing or unregistered; refusing to recreate: {path}"
                )
            marker = self._read_marker(path)
            expected_marker = {
                "schema_version": 1,
                "goal_id": self.goal_id,
                "source_repo": str(repo),
                "branch": self.branch,
                "base_revision": str(base_revision),
            }
            if marker != expected_marker:
                raise WorktreeError("Persistent Goal worktree marker does not match its ledger")
            record = self._reopen(repo, path, entry, base_revision=str(base_revision))
            self._verify_record(record, branch=self.branch, base_revision=str(base_revision))
            self._verify_marker(record)
            return record

        if entry is not None:
            if not path.is_dir():
                raise WorktreeError(f"Git-registered Goal worktree directory is missing: {path}")
            marker = self._read_marker(path)
            if marker is not None and marker.get("goal_id") != self.goal_id:
                raise WorktreeError("Goal worktree marker belongs to a different Goal")
            if marker is None and entry.get("branch") != self.branch:
                raise WorktreeError(
                    "Existing Git worktree has no Goal marker or matching Goal branch; refusing to claim it"
                )
            record = self._reopen(
                repo,
                path,
                entry,
                base_revision=(
                    str(marker.get("base_revision"))
                    if marker is not None
                    else None
                ),
            )
            if marker is None:
                self._write_marker(record)
            else:
                self._verify_marker(record)
            return record
        if path.exists():
            raise WorktreeError(f"Goal worktree path exists but is not registered to this repository: {path}")
        if self._local_branch_exists(repo, self.branch):
            raise WorktreeError(
                f"Goal branch exists without a recoverable persistent worktree: {self.branch}"
            )

        revision = self._resolve_commit(repo, base_revision)
        root.mkdir(parents=True, exist_ok=True)
        self._ensure_external_path(path, repo)
        try:
            self._git(repo, "worktree", "add", "--detach", str(path), revision)
            self._git(path, "checkout", "-b", self.branch)
        except WorktreeError:
            # Keep any registered partial worktree. A later ensure() can safely
            # finish attaching the deterministic branch without deleting data.
            raise
        record = GoalWorktreeRecord(
            source_repo=repo,
            worktree_path=path,
            branch=self.branch,
            base_revision=revision,
            state="created",
        )
        self._write_marker(record)
        return record

    def diff(
        self,
        *,
        worktree_path: str | Path,
        branch: str | None,
        base_revision: str | None,
    ) -> str:
        """Return the complete uncommitted/committed delta from the saved base."""

        _repo, path, resolved_base = self._validated_worktree(
            worktree_path=worktree_path,
            branch=branch,
            base_revision=base_revision,
        )
        tracked = self._run(
            path,
            "diff",
            "--binary",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            resolved_base,
            "--",
        )
        if tracked.returncode != 0:
            detail = (tracked.stderr or tracked.stdout or str(tracked.returncode)).strip()
            raise WorktreeError(f"Could not create Goal diff: {detail}")
        patches = [tracked.stdout] if tracked.stdout else []

        untracked = self._run(path, "ls-files", "--others", "--exclude-standard", "-z")
        if untracked.returncode != 0:
            detail = (untracked.stderr or untracked.stdout or str(untracked.returncode)).strip()
            raise WorktreeError(f"Could not inspect untracked Goal files: {detail}")
        for relative_path in sorted(item for item in untracked.stdout.split("\0") if item):
            result = self._run(
                path,
                "diff",
                "--no-index",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                "--",
                "/dev/null",
                relative_path,
            )
            # git diff --no-index returns 1 when it found a difference.
            if result.returncode not in {0, 1}:
                detail = (result.stderr or result.stdout or str(result.returncode)).strip()
                raise WorktreeError(f"Could not render untracked Goal file {relative_path}: {detail}")
            if result.stdout:
                patches.append(result.stdout)

        return "".join(
            patch if patch.endswith("\n") else patch + "\n"
            for patch in patches
        )

    def cleanup(
        self,
        *,
        worktree_path: str | Path,
        branch: str | None,
        base_revision: str | None,
        execute: bool = False,
        include_ignored: bool = False,
    ) -> "GoalWorktreeCleanup":
        """Preview or remove a clean Goal worktree whose branch is merged.

        Removal is never forced. Non-ignored modifications and untracked files
        always block cleanup. Ignored files require the separate explicit
        ``include_ignored`` acknowledgement because Git would otherwise hide
        them from its normal clean-worktree check.
        """

        repo, path, _base = self._validated_worktree(
            worktree_path=worktree_path,
            branch=branch,
            base_revision=base_revision,
        )
        target_branch = self._git(repo, "branch", "--show-current").strip()
        merged = self._run(repo, "merge-base", "--is-ancestor", self.branch, "HEAD")
        if merged.returncode == 1:
            raise WorktreeError(
                f"Goal branch {self.branch} is not merged into {target_branch or 'current HEAD'}"
            )
        if merged.returncode != 0:
            detail = (merged.stderr or merged.stdout or str(merged.returncode)).strip()
            raise WorktreeError(f"Could not verify Goal branch merge status: {detail}")

        dirty = self._git(path, "status", "--porcelain", "--untracked-files=all").strip()
        if dirty:
            raise WorktreeError(
                f"Goal worktree has uncommitted or untracked changes; refusing cleanup: {dirty}"
            )
        ignored_status = self._git(
            path,
            "status",
            "--porcelain",
            "--ignored=matching",
            "--untracked-files=all",
        )
        ignored_paths = tuple(
            sorted(line[3:] for line in ignored_status.splitlines() if line.startswith("!! "))
        )
        if execute and ignored_paths and not include_ignored:
            raise WorktreeError(
                "Goal worktree contains Git-ignored files; rerun with --include-ignored "
                "to explicitly allow their deletion: " + ", ".join(ignored_paths[:10])
            )
        if not execute:
            return GoalWorktreeCleanup(
                removed=False,
                worktree_path=path,
                branch=self.branch,
                merged_into=target_branch or "HEAD",
                ignored_paths=ignored_paths,
            )

        # Deliberately omit --force. Git performs its own final dirty-worktree
        # check, protecting files changed between our preflight and removal.
        self._git(repo, "worktree", "remove", str(path))
        return GoalWorktreeCleanup(
            removed=True,
            worktree_path=path,
            branch=self.branch,
            merged_into=target_branch or "HEAD",
            ignored_paths=ignored_paths,
        )

    def _validated_worktree(
        self,
        *,
        worktree_path: str | Path,
        branch: str | None,
        base_revision: str | None,
    ) -> tuple[Path, Path, str]:
        if worktree_path is None or branch is None or base_revision is None:
            raise WorktreeError("Goal worktree metadata is incomplete")
        if branch != self.branch:
            raise WorktreeError(f"Goal worktree branch does not match its Goal ID: {branch}")

        repo = self._repo_root()
        requested_path = Path(worktree_path).expanduser()
        if requested_path.is_symlink():
            raise WorktreeError(f"Goal worktree path cannot be a symlink: {requested_path}")
        path = requested_path.resolve()
        self._ensure_external_path(path, repo)
        if not path.is_dir():
            raise WorktreeError(f"Persistent Goal worktree directory is missing: {path}")

        entry = next(
            (
                item
                for item in self._registered_worktrees(repo)
                if item.get("path") and Path(item["path"]).resolve() == path
            ),
            None,
        )
        if entry is None:
            raise WorktreeError(f"Persistent Goal worktree is not registered: {path}")
        if entry.get("branch") != self.branch:
            raise WorktreeError("Persistent Goal worktree is registered to a different branch")

        actual_root = Path(
            self._git(path, "rev-parse", "--show-toplevel").strip()
        ).resolve()
        if actual_root != path:
            raise WorktreeError("Persistent Goal worktree root does not match its ledger")
        current_branch = self._git(path, "branch", "--show-current").strip()
        if current_branch != self.branch:
            raise WorktreeError(
                f"Goal worktree branch mismatch: expected {self.branch}, found {current_branch or '(detached)'}"
            )

        resolved_base = self._resolve_commit(repo, base_revision)
        if resolved_base != base_revision:
            raise WorktreeError("Goal worktree base revision metadata is invalid")
        expected_marker = {
            "schema_version": 1,
            "goal_id": self.goal_id,
            "source_repo": str(repo),
            "branch": self.branch,
            "base_revision": str(base_revision),
        }
        if self._read_marker(path) != expected_marker:
            raise WorktreeError("Persistent Goal worktree marker does not match its ledger")
        return repo, path, resolved_base

    def _reopen(
        self,
        repo: Path,
        path: Path,
        entry: Mapping[str, str | None],
        *,
        base_revision: str | None,
    ) -> GoalWorktreeRecord:
        registered_branch = entry.get("branch")
        if registered_branch is not None and registered_branch != self.branch:
            raise WorktreeError(
                f"Goal worktree is registered to a different branch: {registered_branch}"
            )
        if registered_branch is None:
            if self._local_branch_exists(repo, self.branch):
                self._git(path, "checkout", self.branch)
            else:
                self._git(path, "checkout", "-b", self.branch)
        current_branch = self._git(path, "branch", "--show-current").strip()
        if current_branch != self.branch:
            raise WorktreeError(
                f"Goal worktree branch mismatch: expected {self.branch}, found {current_branch or '(detached)'}"
            )
        revision = self._resolve_commit(
            repo,
            base_revision if base_revision is not None else self._git(path, "rev-parse", "HEAD"),
        )
        return GoalWorktreeRecord(
            source_repo=repo,
            worktree_path=path,
            branch=self.branch,
            base_revision=revision,
            state="reused",
        )

    def _verify_record(
        self,
        record: GoalWorktreeRecord,
        *,
        branch: str,
        base_revision: str,
    ) -> None:
        if record.branch != branch:
            raise WorktreeError("Persistent Goal worktree branch metadata mismatch")
        expected_revision = self._resolve_commit(record.source_repo, base_revision)
        if record.base_revision != expected_revision:
            raise WorktreeError("Persistent Goal worktree base revision metadata is invalid")

    def _marker_path(self, worktree_path: Path) -> Path:
        raw = self._git(worktree_path, "rev-parse", "--git-path", "xi-goal-worktree.json").strip()
        marker = Path(raw)
        return marker.resolve() if marker.is_absolute() else (worktree_path / marker).resolve()

    def _read_marker(self, worktree_path: Path) -> dict[str, Any] | None:
        marker_path = self._marker_path(worktree_path)
        if not marker_path.is_file():
            return None
        try:
            value = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorktreeError(f"Goal worktree marker is unreadable: {exc}") from exc
        if not isinstance(value, dict):
            raise WorktreeError("Goal worktree marker must be a JSON object")
        return value

    def _write_marker(self, record: GoalWorktreeRecord) -> None:
        marker_path = self._marker_path(record.worktree_path)
        marker_path.parent.mkdir(parents=True, exist_ok=True)
        value = {
            "schema_version": 1,
            "goal_id": self.goal_id,
            "source_repo": str(record.source_repo),
            "branch": record.branch,
            "base_revision": record.base_revision,
        }
        temporary = marker_path.with_suffix(marker_path.suffix + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(marker_path)

    def _verify_marker(self, record: GoalWorktreeRecord) -> None:
        marker = self._read_marker(record.worktree_path)
        if marker is None:
            raise WorktreeError("Persistent Goal worktree marker is missing")
        expected = {
            "schema_version": 1,
            "goal_id": self.goal_id,
            "source_repo": str(record.source_repo),
            "branch": record.branch,
            "base_revision": record.base_revision,
        }
        if marker != expected:
            raise WorktreeError("Persistent Goal worktree marker does not match its ledger")

    def _registered_worktrees(self, repo: Path) -> list[dict[str, str | None]]:
        output = self._git(repo, "worktree", "list", "--porcelain")
        entries: list[dict[str, str | None]] = []
        current: dict[str, str | None] | None = None
        for line in output.splitlines() + [""]:
            if line.startswith("worktree "):
                if current is not None:
                    entries.append(current)
                current = {"path": line[len("worktree "):], "branch": None}
            elif line.startswith("branch ") and current is not None:
                current["branch"] = line[len("branch refs/heads/"):]
            elif line == "" and current is not None:
                entries.append(current)
                current = None
        return entries

    def _local_branch_exists(self, repo: Path, branch: str) -> bool:
        result = self._run(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
        if result.returncode not in {0, 1}:
            detail = (result.stderr or result.stdout or "").strip()
            raise WorktreeError(f"Could not inspect Goal branch: {detail or result.returncode}")
        return result.returncode == 0

    def _resolve_commit(self, repo: Path, revision: str | None) -> str:
        requested = revision or "HEAD"
        value = self._git(repo, "rev-parse", "--verify", f"{requested}^{{commit}}").strip()
        if not value:
            raise WorktreeError("Source repository has no usable base commit")
        return value

    def _repo_root(self) -> Path:
        if not self.source_repo.exists() or not self.source_repo.is_dir():
            raise WorktreeError(f"Source repository is not a directory: {self.source_repo}")
        try:
            return Path(self._git(self.source_repo, "rev-parse", "--show-toplevel").strip()).resolve()
        except WorktreeError as exc:
            raise WorktreeError(f"Not a usable Git repository: {self.source_repo}; {exc}") from exc

    @staticmethod
    def _ensure_external_path(path: Path, repo: Path) -> None:
        try:
            path.relative_to(repo)
        except ValueError:
            return
        raise WorktreeError(f"Goal worktree must be outside the source repository: {path}")

    def _git(self, cwd: Path, *arguments: str) -> str:
        result = self._run(cwd, *arguments)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or f"exit_code={result.returncode}").strip()
            raise WorktreeError(f"Git command failed ({' '.join(arguments)}): {detail}")
        return result.stdout or ""

    def _run(self, cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        command = [self.git_binary, "-C", str(cwd), *arguments]
        try:
            return subprocess.run(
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
        except subprocess.TimeoutExpired as exc:
            raise WorktreeError(f"Git command timed out: {' '.join(command)}") from exc
        except OSError as exc:
            raise WorktreeError(f"Could not start Git: {type(exc).__name__}: {exc}") from exc


__all__ = [
    "GoalWorktreeManager",
    "GoalWorktreeRecord",
    "WorktreeCleanup",
    "WorktreeError",
    "WorktreeManager",
    "WorktreeRecord",
]
