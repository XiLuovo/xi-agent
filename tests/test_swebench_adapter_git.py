"""SWE-bench Adapter 的 git 辅助函数回归测试（通用规则，无具体题目）。

覆盖：
- ``_path_batches`` 纯函数的分批正确性（含大量路径不丢失）；
- 真实 git 仓库（tmp_path 内自建，用 ``GIT_CONFIG_GLOBAL`` 隔离宿主配置）中：
  全局 ``core.autocrlf=true`` 下，未修复的 worktree checkout 字节会被 CRLF
  污染（根因复现），而 Adapter 注入的 ``local_git_config`` 使 worktree 字节
  与 git blob 一致（根因修复）；
- 大批量 include_paths 的分批 tracked diff 导出等价于单次全量调用，
  被拒 untracked 文件不进 patch、显式允许的可以进。
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.swebench_adapter import (  # noqa: E402
    _GIT_DIFF_PATHS_PER_BATCH,
    _git_base_snapshot,
    _git_ignored_untracked_files,
    _git_patch,
    _path_batches,
)
from xi.completion import WorkspacePatchReviewer  # noqa: E402
from xi.worktree import WorktreeManager  # noqa: E402

_TEST_CONFIG_TEMPLATE = (
    "[user]\n"
    "\tname = XI Test\n"
    "\temail = xi-test@example.invalid\n"
    "[commit]\n"
    "\tgpgsign = false\n"
    "[core]\n"
    "\tautocrlf = {autocrlf}\n"
)


def _git(repo: Path, *arguments: str) -> str:
    command = [
        "git",
        "-c",
        "user.name=XI Test",
        "-c",
        "user.email=xi-test@example.invalid",
        "-C",
        str(repo),
        *arguments,
    ]
    completed = subprocess.run(
        command,
        cwd=str(repo),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"git {' '.join(arguments)} 失败: {completed.stderr or completed.stdout}"
        )
    return (completed.stdout or "").strip()


def _git_show_bytes(repo: Path, spec: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(repo), "show", spec],
        cwd=str(repo),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=False,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    return completed.stdout


def _isolate_git_environment(
    monkeypatch, root: Path, autocrlf: str = "false"
) -> None:
    """用 GIT_CONFIG_GLOBAL/GIT_CONFIG_SYSTEM 隔离宿主配置，精确控制场景。

    配置目录放在 root（仓库外），避免被当成 untracked 文件混入 patch。
    monkeypatch 保证 WorktreeManager / adapter 的子进程也继承同一环境。
    """

    config_dir = root / ".git-env"
    config_dir.mkdir(exist_ok=True)
    # 二进制写入 LF 行尾：Windows 文本写入会转 CRLF，git 会报 bad config line。
    (config_dir / "config").write_bytes(
        _TEST_CONFIG_TEMPLATE.format(autocrlf=autocrlf).encode("ascii")
    )
    (config_dir / "empty").write_bytes(b"")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config_dir / "config"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(config_dir / "empty"))
    for variable in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(variable, raising=False)


def test_path_batches_keeps_all_paths_in_order() -> None:
    paths = [f"src/module_{index:03d}.py" for index in range(123)]
    batches = _path_batches(paths, _GIT_DIFF_PATHS_PER_BATCH)

    assert [len(batch) for batch in batches] == [50, 50, 23]
    assert [path for batch in batches for path in batch] == paths
    assert _path_batches([], 50) == []
    assert _path_batches(["only.py"], 50) == [["only.py"]]
    try:
        _path_batches(["x"], 0)
        raise AssertionError("分批大小非法时应当报错")
    except ValueError:
        pass


def test_autocrlf_worktree_keeps_blob_bytes(tmp_path: Path, monkeypatch) -> None:
    source = b"def value():\n    return 1\n"
    repo = tmp_path / "repo"
    repo.mkdir()
    # 场景：宿主全局 core.autocrlf=true（Windows 常见），精确复现生产失败。
    _isolate_git_environment(monkeypatch, tmp_path, autocrlf="true")
    _git(repo, "init", "-b", "main")
    (repo / "mod.py").write_bytes(source)
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    blob = _git_show_bytes(repo, f"{base}:mod.py")
    assert blob == source  # blob 恒为 LF

    # 根因复现：不注入 local 配置的 worktree，checkout 被全局 autocrlf=true
    # 写成 CRLF，与 blob 基线哈希不一致 → 整个仓库会被误判为已修改。
    plain = WorktreeManager(repo, root=tmp_path / "worktrees", revision=base)
    plain_record = plain.create()
    try:
        plain_disk = (plain_record.worktree_path / "mod.py").read_bytes()
        assert plain_disk == source.replace(b"\n", b"\r\n")
        assert hashlib.sha256(plain_disk).hexdigest() != hashlib.sha256(blob).hexdigest()
    finally:
        plain.remove()

    # 根因修复：注入 local 配置后，checkout 字节与 blob 一致，
    # _git_base_snapshot 与磁盘哈希比较语义一致。
    manager = WorktreeManager(
        repo,
        root=tmp_path / "worktrees",
        local_git_config={"core.autocrlf": "false", "core.fileMode": "false"},
        revision=base,
    )
    record = manager.create()
    try:
        disk = (record.worktree_path / "mod.py").read_bytes()
        assert disk == blob, "worktree 字节必须与 git blob 一致（autocrlf 影响被中和）"
        assert record.summary()["git_config"] == {
            "core.autocrlf": "false",
            "core.fileMode": "false",
        }
        snapshot = _git_base_snapshot(record.worktree_path, base)
        assert snapshot["mod.py"] == hashlib.sha256(disk).hexdigest()
    finally:
        manager.remove()


def test_git_patch_batches_many_paths_equivalently(tmp_path: Path, monkeypatch) -> None:
    _isolate_git_environment(monkeypatch, tmp_path, autocrlf="false")
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    files = {f"pkg/mod_{index:03d}.py": f"VALUE = {index}\n" for index in range(120)}
    _git(repo_dir, "init", "-b", "main")
    for name, content in files.items():
        path = repo_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
    (repo_dir / "main.py").write_bytes(b"print('main')\n")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base")
    base = _git(repo_dir, "rev-parse", "HEAD")

    manager = WorktreeManager(repo_dir, root=tmp_path / "worktrees", revision=base)
    record = manager.create()
    try:
        # 修改全部 120 个 tracked 文件（超过单批 50 个，触发分批）。
        for index, name in enumerate(sorted(files)):
            (record.worktree_path / name).write_bytes(
                f"VALUE = {index + 1000}\n".encode("utf-8")
            )
        include = sorted(files)
        batched = _git_patch(record.worktree_path, base, include_paths=include)
        full = _git_patch(record.worktree_path, base)
        assert batched, "应当导出非空 tracked diff"
        assert batched == full, "分批导出必须等价于单次全量导出"
        assert batched.count("diff --git") == 120

        # 被显式拒绝的 untracked 文件必须不进 patch。
        (record.worktree_path / "tmp_debug.py").write_bytes(b"print('dbg')\n")
        excluded = _git_patch(record.worktree_path, base, include_paths=include)
        assert "tmp_debug" not in excluded

        # 显式允许的 untracked 文件可以进入 patch。
        allowed = _git_patch(
            record.worktree_path, base, include_paths=[*include, "tmp_debug.py"]
        )
        assert "tmp_debug" in allowed

        # 部分路径：被排除路径不出现。
        subset = include[:7]
        partial = _git_patch(record.worktree_path, base, include_paths=subset)
        assert partial.count("diff --git") == 7
        for name in include[7:]:
            assert f"a/{name}" not in partial
    finally:
        manager.remove()


def test_review_and_patch_ignore_gitignored_build_artifacts(
    tmp_path: Path, monkeypatch
) -> None:
    """review 的 untracked 判定与 git 的 .gitignore 语义对齐（通用，无具体仓库）。

    模拟 pip install -e 一类场景：worktree 内出现 .gitignore 忽略的构建产物
    （build/ 目录、gen_*.h），同时有一个未被忽略的 untracked 复现脚本与一处
    tracked 源码修改。被忽略文件必须不被 review 当作可疑文件，也绝不进 patch；
    未被忽略的 untracked 仍被拦截；tracked 修改仍被识别。
    """

    _isolate_git_environment(monkeypatch, tmp_path, autocrlf="false")
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init", "-b", "main")
    (repo_dir / ".gitignore").write_bytes(b"build/\ngen_*.h\n")
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "mod.py").write_bytes(b"def value():\n    return 1\n")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base")
    base = _git(repo_dir, "rev-parse", "HEAD")

    manager = WorktreeManager(
        repo_dir,
        root=tmp_path / "worktrees",
        local_git_config={"core.autocrlf": "false", "core.fileMode": "false"},
        revision=base,
    )
    record = manager.create()
    try:
        wt = record.worktree_path
        # 修改 tracked 源码
        (wt / "src" / "mod.py").write_bytes(b"def value():\n    return 2\n")
        # .gitignore 忽略的构建产物（模拟 pip install -e 输出）
        (wt / "build").mkdir()
        (wt / "build" / "out.o").write_bytes(b"\x00\x01\x02")
        (wt / "gen_header.h").write_bytes(b"#define VERSION 1\n")
        # 未被忽略的 untracked 文件
        (wt / "tmp_check.py").write_bytes(b"print('check')\n")

        # Adapter 的忽略集合：应含被忽略文件、不含未忽略的 untracked。
        ignored = _git_ignored_untracked_files(wt)
        assert "build/out.o" in ignored
        assert "gen_header.h" in ignored
        assert "tmp_check.py" not in ignored

        # 与 _git_patch 导出前审查一致的调用方式。
        reviewer = WorkspacePatchReviewer(
            wt,
            baseline=_git_base_snapshot(wt, base),
            git_ignored_files=ignored,
        )
        review = reviewer.review()
        # 被忽略的构建产物：不进 untracked / suspicious / changed
        assert "build/out.o" not in review.changed_files
        assert "gen_header.h" not in review.changed_files
        assert "build/out.o" not in review.untracked_files
        assert "gen_header.h" not in review.untracked_files
        assert "build/out.o" not in review.suspicious_files
        assert "gen_header.h" not in review.suspicious_files
        # 未被忽略的 untracked 仍被拦截
        assert review.untracked_files == ("tmp_check.py",)
        assert review.suspicious_files == ("tmp_check.py",)
        assert review.passed is False
        # tracked 修改仍被正确识别
        assert review.tracked_changed_files == ("src/mod.py",)

        # 允许 tmp_check.py 后只剩 tracked 修改，审查通过
        allowed_reviewer = WorkspacePatchReviewer(
            wt,
            baseline=_git_base_snapshot(wt, base),
            git_ignored_files=ignored,
            allowed_untracked_patterns=("tmp_*.py",),
        )
        ok = allowed_reviewer.review()
        assert ok.passed is True
        # 既有语义：显式允许的 untracked 仍算 changed/untracked，只是不算
        # suspicious（允许它进入 patch）；被忽略的构建产物完全不出现在 changed
        assert ok.changed_files == ("src/mod.py", "tmp_check.py")
        assert ok.untracked_files == ("tmp_check.py",)
        assert ok.suspicious_files == ()

        # 导出语义一致：被忽略的构建产物绝不进 patch；tracked 修改与显式
        # 允许的 untracked 进 patch
        export_paths = tuple(
            p for p in ok.changed_files if p not in ok.suspicious_files
        )
        patch = _git_patch(wt, base, include_paths=export_paths)
        assert "build/out.o" not in patch
        assert "gen_header.h" not in patch
        assert "tmp_check.py" in patch
        assert "src/mod.py" in patch
    finally:
        manager.remove()


def test_git_patch_preserves_crlf_bytes_for_tracked_and_untracked_files(
    tmp_path: Path, monkeypatch
) -> None:
    _isolate_git_environment(monkeypatch, tmp_path, autocrlf="false")

    for kind in ("tracked", "untracked"):
        repo = tmp_path / kind / "repo"
        target = tmp_path / kind / "target"
        repo.mkdir(parents=True)
        _git(repo, "init", "-b", "main")
        _git(repo, "config", "core.autocrlf", "false")
        (repo / ".gitattributes").write_bytes(b"*.txt -text\n")
        if kind == "tracked":
            (repo / "file.txt").write_bytes(b"alpha\r\nbeta\r\n")
        else:
            (repo / "seed.txt").write_bytes(b"seed\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "base")
        base = _git(repo, "rev-parse", "HEAD")

        cloned = subprocess.run(
            ["git", "clone", "--quiet", str(repo), str(target)],
            cwd=str(tmp_path),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert cloned.returncode == 0, cloned.stderr.decode(errors="replace")
        _git(target, "config", "core.autocrlf", "false")

        if kind == "tracked":
            relative = "file.txt"
            expected = b"alpha\r\nBETA\r\n"
            (repo / relative).write_bytes(expected)
        else:
            relative = "new.txt"
            expected = b"first\r\nsecond\r\n"
            (repo / relative).write_bytes(expected)

        patch = _git_patch(repo, base)
        applied = subprocess.run(
            ["git", "-C", str(target), "apply", "--binary", "-"],
            input=patch.encode("utf-8"),
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert applied.returncode == 0, applied.stderr.decode(errors="replace")
        assert (target / relative).read_bytes() == expected
