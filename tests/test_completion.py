"""严格完成契约与补丁审查的通用规则回归测试。

只覆盖三个通用行为，不针对具体仓库、题目或文件名：
- 只有未跟踪新文件（无 tracked 变更、未显式允许）时审查失败，
  且 ``require_tracked_change=True`` 时不能算作完成；
- 未跟踪文件匹配 ``allowed_untracked_patterns`` 时不被拦截；
- 有 tracked 源码变更且审查通过时契约通过。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from xi.completion import (
    StrictCompletionContract,
    ToolExecutionEvidence,
    WorkspacePatchReviewer,
    evidence_from_executions,
)


def _make_workspace(root: Path) -> tuple[Path, str]:
    source = root / "src"
    source.mkdir(parents=True)
    path = source / "mod.py"
    original = "def value():\n    return 1\n"
    path.write_text(original, encoding="utf-8")
    return path, original


def test_untracked_only_fails_review_and_tracked_gate(tmp_path: Path) -> None:
    _source, _original = _make_workspace(tmp_path)
    reviewer = WorkspacePatchReviewer(tmp_path)
    (tmp_path / "debug_repro.py").write_text("print('repro')\n", encoding="utf-8")

    review = reviewer.review()
    assert review.passed is False
    assert review.untracked_files == ("debug_repro.py",)
    assert review.tracked_changed_files == ()
    assert "debug_repro.py" in review.suspicious_files

    contract = StrictCompletionContract(
        require_file_change=False,
        allow_unverified_complete=True,
        require_tracked_change=True,
    )
    decision = contract.evaluate(evidence_from_executions([], patch_review=review))
    assert decision.status == "rejected_continue"
    assert any(
        "尚未修改任何受版本控制的源文件" in item for item in decision.missing
    )

    # review 缺失时反馈与现有逻辑一致：尚未完成最终补丁审查
    missing_review = contract.evaluate(evidence_from_executions([]))
    assert missing_review.status == "rejected_continue"
    assert "尚未完成最终补丁审查" in missing_review.missing

    # 不启用 tracked 修改门时，审查失败本身仍足以拒绝完成
    without_gate = StrictCompletionContract(
        require_file_change=False,
        allow_unverified_complete=True,
    )
    without_gate_decision = without_gate.evaluate(
        evidence_from_executions([], patch_review=review)
    )
    assert without_gate_decision.status == "rejected_continue"


def test_allowed_untracked_is_not_blocked(tmp_path: Path) -> None:
    _source, _original = _make_workspace(tmp_path)
    reviewer = WorkspacePatchReviewer(
        tmp_path,
        allowed_untracked_patterns=("debug_*.py",),
    )
    (tmp_path / "debug_repro.py").write_text("print('repro')\n", encoding="utf-8")

    review = reviewer.review()
    assert review.passed is True
    assert review.suspicious_files == ()
    assert review.untracked_files == ("debug_repro.py",)

    contract = StrictCompletionContract(
        require_file_change=False,
        allow_unverified_complete=True,
        require_tracked_change=True,
    )
    # 未跟踪文件不再被拦截，但 tracked 修改门仍要求真实的源码变更
    decision = contract.evaluate(evidence_from_executions([], patch_review=review))
    assert decision.status == "rejected_continue"
    assert any(
        "尚未修改任何受版本控制的源文件" in item for item in decision.missing
    )

    # 未启用 tracked 修改门时，显式允许 unverified_complete 可诚实结束
    permissive = StrictCompletionContract(
        require_file_change=False,
        allow_unverified_complete=True,
    )
    ok = permissive.evaluate(evidence_from_executions([], patch_review=review))
    assert ok.accepted is True
    assert ok.status == "unverified_complete"


def test_tracked_change_passes_strict_contract(tmp_path: Path) -> None:
    source, original = _make_workspace(tmp_path)
    reviewer = WorkspacePatchReviewer(tmp_path)
    source.write_text(original.replace("return 1", "return 2"), encoding="utf-8")
    execution = ToolExecutionEvidence(
        tool="apply_patch",
        arguments={"path": "src/mod.py"},
        success=True,
        files_changed=("src/mod.py",),
    )

    review = reviewer.review()
    assert review.passed is True
    assert review.tracked_changed_files == ("src/mod.py",)
    assert review.untracked_files == ()

    contract = StrictCompletionContract(
        require_file_change=True,
        allow_unverified_complete=True,
        require_tracked_change=True,
    )
    decision = contract.evaluate(
        evidence_from_executions([execution], patch_review=review)
    )
    assert decision.accepted is True
    assert decision.status == "unverified_complete"
    assert decision.patch_review is review


def test_untracked_rejection_feedback_gives_actionable_cleanup_guidance(
    tmp_path: Path,
) -> None:
    _source, _original = _make_workspace(tmp_path)
    reviewer = WorkspacePatchReviewer(tmp_path)
    (tmp_path / "repro_check.py").write_text("print('repro')\n", encoding="utf-8")

    review = reviewer.review()
    assert review.passed is False
    assert review.suspicious_files == ("repro_check.py",)

    contract = StrictCompletionContract(
        require_file_change=False,
        allow_unverified_complete=True,
    )
    decision = contract.evaluate(evidence_from_executions([], patch_review=review))
    assert decision.status == "rejected_continue"
    # missing 仍是结构化列表，且包含可行动的清理指引（删除 + 文件清单）
    cleanup = [item for item in decision.missing if "删除" in item]
    assert cleanup, "审查失败反馈应给出可行动的清理指引"
    assert "repro_check.py" in cleanup[0]
    # 指引应给出两条出路：删除临时文件，或确认正式产物后通过配置允许
    assert "允许" in cleanup[0]
    # feedback（回传给模型的文案）包含同一指引
    assert "删除" in decision.feedback
    assert "repro_check.py" in decision.feedback


def test_review_respects_caller_provided_git_ignored_files(
    tmp_path: Path,
) -> None:
    source, original = _make_workspace(tmp_path)
    baseline = {"src/mod.py": hashlib.sha256(source.read_bytes()).hexdigest()}
    # 模拟 pip install -e 一类构建产物：不在基线中、磁盘上出现、
    # 由调用方以 git 忽略文件集合形式提供（reviewer 自身不要求 Git）。
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.o").write_bytes(b"\x00\x01build")
    (tmp_path / "gen_header.h").write_bytes(b"#define VERSION 1\n")
    ignored = ("build/out.o", "gen_header.h")

    # 不传 git_ignored_files 时：产物算未跟踪可疑文件
    default_review = WorkspacePatchReviewer(tmp_path, baseline=baseline).review()
    assert default_review.untracked_files == ("build/out.o", "gen_header.h")
    assert default_review.passed is False

    # 传入 git 忽略集合后：产物不进 changed/untracked/suspicious，
    # tracked 修改仍被识别，审查可以通过
    source.write_bytes(original.replace("return 1", "return 2").encode("utf-8"))
    reviewer = WorkspacePatchReviewer(
        tmp_path, baseline=baseline, git_ignored_files=ignored
    )
    review = reviewer.review()
    assert review.changed_files == ("src/mod.py",)
    assert review.untracked_files == ()
    assert review.suspicious_files == ()
    assert review.tracked_changed_files == ("src/mod.py",)
    assert review.passed is True
    # 被忽略文件折叠进 excluded_files 便于审计
    assert set(review.excluded_files) == set(ignored)


def test_review_semantics_compare_exact_bytes_against_baseline(
    tmp_path: Path,
) -> None:
    source, _original = _make_workspace(tmp_path)
    disk_bytes = source.read_bytes()
    baseline_hash = hashlib.sha256(disk_bytes).hexdigest()

    # 基线取自显式注入的 baseline：磁盘字节与基线一致时不算 changed
    reviewer = WorkspacePatchReviewer(
        tmp_path,
        baseline={"src/mod.py": baseline_hash},
    )
    assert reviewer.review().changed_files == ()
    assert reviewer.review().tracked_changed_files == ()

    # 字节不一致（内容或行尾差异）才算 changed
    source.write_bytes(disk_bytes.replace(b"return 1", b"return 2"))
    review = reviewer.review()
    assert review.changed_files == ("src/mod.py",)
    assert review.tracked_changed_files == ("src/mod.py",)
