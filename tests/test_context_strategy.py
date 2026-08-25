from __future__ import annotations

import json
from pathlib import Path

import pytest

from xi.cli import main
from xi.context import SearchContextBuilder


def test_repo_map_cli_records_bounded_safe_context(tmp_path: Path) -> None:
    """The repo-map strategy exposes an index without leaking ignored files."""

    (tmp_path / "app.py").write_text(
        "class Service:\n    def run(self, value):\n        return value\n",
        encoding="utf-8",
    )
    (tmp_path / "notes.txt").write_text("ordinary file\n", encoding="utf-8")
    (tmp_path / ".env").write_text("XI_API_KEY=must-not-appear\n", encoding="utf-8")
    hidden_dir = tmp_path / ".xi"
    hidden_dir.mkdir()
    (hidden_dir / "trace.jsonl").write_text("secret trace\n", encoding="utf-8")
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    (secret_dir / "credentials.py").write_text(
        "def private_token():\n    return 'hidden'\n", encoding="utf-8"
    )
    script_path = tmp_path / "responses.json"
    script_path.write_text(json.dumps([{"text": "已完成"}], ensure_ascii=False), encoding="utf-8")
    trace_path = tmp_path / "trace.jsonl"

    assert (
        main(
            [
                "-p",
                "请检查仓库结构",
                "--workspace",
                str(tmp_path),
                "--script",
                str(script_path),
                "--trace",
                str(trace_path),
                "--context-strategy",
                "repo-map",
            ]
        )
        == 0
    )

    events = [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    started = events[0]
    requested = next(event for event in events if event["type"] == "model_requested")
    system_context = requested["payload"]["messages"][0]["content"]

    assert started["type"] == "run_started"
    assert started["payload"]["context_strategy"] == "repo-map"
    assert started["payload"]["context_characters"] == len(system_context)
    assert "app.py" in system_context
    assert "class Service" in system_context
    assert ".env" not in system_context
    assert ".xi" not in system_context
    assert "credentials.py" not in system_context
    assert "must-not-appear" not in system_context


@pytest.mark.parametrize(
    ("task", "expect_direct_reply"),
    [
        # An unambiguous request for a plain answer skips the tool workflow.
        ("直接回答这道算法题的最优解法", True),
        # A matched marker is removed before the action check, so a marker
        # that itself contains an action word does not veto itself.
        ("不要修改文件，直接回答这个概念是什么", True),
        # The regression this rule exists for: an action request that merely
        # also asks for an explanation must keep the tool workflow, otherwise
        # the agent is silently told not to do the work.
        ("修复这个 bug 并回答我为什么会出错", False),
        ("只回答要点，但先修复失败的测试", False),
        # No marker at all stays on the default tool workflow.
        ("定位失败测试的根因", False),
    ],
)
def test_direct_reply_requires_marker_and_no_pending_action(
    tmp_path: Path,
    task: str,
    expect_direct_reply: bool,
) -> None:
    """Direct-reply mode needs an explicit marker and no requested action."""

    context = SearchContextBuilder().build(task, tmp_path)

    if expect_direct_reply:
        assert "只需要直接回答" in context
        assert "apply_patch" not in context
    else:
        assert "apply_patch" in context
        assert "只需要直接回答" not in context
