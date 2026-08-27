from __future__ import annotations

import json
from pathlib import Path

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


def test_context_guidance_is_neutral_about_task_intent(tmp_path: Path) -> None:
    """Capability Gating v1：上下文提示不再按关键词分支任务意图。

    问题类和修改类任务得到同一段中性指导——模型可以直接回答，也可以按需
    使用只读工具；副作用由 Runtime 能力门控决定，而不是字符串匹配。
    """

    builder = SearchContextBuilder()
    question = builder.build("请讲解 LeetCode 1872，并给出 Python 解法", tmp_path)
    action = builder.build("修复这个 bug 并解释原因", tmp_path)

    # 中性提示：不再出现关键词路由产生的“只需要直接回答”专用分支。
    assert "只需要直接回答" not in question
    assert "只需要直接回答" not in action
    # 两类任务得到完全相同的中性指导（差异只有附加的任务文本本身）。
    def _guidance(context: str) -> str:
        return context.split("\n\n当前任务：", 1)[0]

    assert _guidance(question) == _guidance(action)
    # 指导同时允许直接回答与按需只读探索，并把副作用留给能力门控。
    for fragment in (
        "直接给出完整、清晰的答案",
        "只读工具",
        "apply_patch",
        "未经授权的修改请求会被拒绝",
    ):
        assert fragment in question
