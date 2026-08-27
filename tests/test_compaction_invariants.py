"""DeterministicCompactor 自身的不变量。

现有 `test_context_compaction.py` 从 CLI/Runtime 打通了压缩 + Recovery 的集成
路径；这里补的是压缩器本身的四条契约，都是 README 明确承诺、且重构时会静默
回归的：分组原子性、system/当前任务必留、预算过小必须显式失败、确定性。

字符预算是稳定 JSON 字符数，不是 token；这些测试因此可以精确算预算。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

import pytest

from xi.compaction import (
    CompactionError,
    DeterministicCompactor,
    message_characters,
)


def _tool_group(call_id: str, name: str, payload: str) -> list[dict[str, Any]]:
    """一个 assistant tool_call 及其唯一 tool 结果，必须整组存活或整组消失。"""

    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": payload},
    ]


def _conversation() -> list[dict[str, Any]]:
    """system + 三轮工具往返 + 最新用户追问。"""

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "你是 Xi，一个受限工作区内的 Coding Agent。"},
        {"role": "user", "content": "修复 calculator.add 的符号错误"},
    ]
    for index in range(3):
        messages.extend(
            _tool_group(
                f"call-{index}",
                "read_file",
                f"第 {index} 次读取的文件内容 " + "填充" * 40,
            )
        )
        messages.append({"role": "assistant", "content": f"第 {index} 轮分析结论。"})
    messages.append({"role": "user", "content": "继续，顺便说明你改了什么"})
    return messages


def _roles(messages: tuple[dict[str, Any], ...]) -> list[str]:
    return [str(message.get("role")) for message in messages]


def test_under_budget_context_passes_through_untouched() -> None:
    """没超预算就不该动上下文——压缩必须是有条件发生的。"""

    messages = _conversation()
    budget = message_characters(messages) + 1

    result = DeterministicCompactor().compact(messages, budget)

    assert result.messages == tuple(messages)
    assert result.dropped_message_count == 0
    assert result.before_characters == result.after_characters
    assert result.before_message_count == result.after_message_count
    assert "无需压缩" in result.summary


def test_tool_call_groups_are_never_split_when_dropping() -> None:
    """assistant tool_call 与其 tool 结果同生共死。

    这是最容易回归的一条：按消息数截断会留下孤立的 tool 消息或缺结果的
    tool_call，两者都是模型 API 会拒绝的非法上下文。
    """

    messages = _conversation()
    # 预算取原文一半：必须既发生丢弃，又至少留下一个完整工具组。预算过小时
    # 所有工具组都会被丢掉，下面的结构循环就成了空转，测试会假通过。
    budget = message_characters(messages) // 2

    result = DeterministicCompactor().compact(messages, budget)

    assert result.dropped_message_count > 0, "该预算下必须发生实际丢弃"
    assert result.after_characters <= budget
    surviving_tools = [item for item in result.messages if item.get("role") == "tool"]
    assert surviving_tools, "预算须让至少一个工具组存活，否则本测试无法证伪"

    # 每个 tool 消息前面必须紧跟带 tool_calls 的 assistant，且 id 对应。
    for position, message in enumerate(result.messages):
        if message.get("role") != "tool":
            continue
        assert position > 0, "tool 消息不能出现在上下文开头"
        previous = result.messages[position - 1]
        assert previous.get("role") == "assistant"
        declared = {call["id"] for call in previous.get("tool_calls") or ()}
        assert message.get("tool_call_id") in declared

    # 反向：带 tool_calls 的 assistant 后面必须跟齐所有结果。
    for position, message in enumerate(result.messages):
        calls = message.get("tool_calls") or ()
        if not calls:
            continue
        followers = result.messages[position + 1 : position + 1 + len(calls)]
        assert [item.get("role") for item in followers] == ["tool"] * len(calls)
        assert {item.get("tool_call_id") for item in followers} == {
            call["id"] for call in calls
        }


def test_system_instruction_and_latest_task_always_survive() -> None:
    """首个 system 指令和最新用户意图属于必留组。"""

    messages = _conversation()
    budget = message_characters(messages) // 3

    result = DeterministicCompactor().compact(messages, budget)

    assert result.messages[0] == messages[0], "首个 system 必须原样保留在开头"
    users = [item for item in result.messages if item.get("role") == "user"]
    assert messages[-1] in users, "最新用户意图必须保留"
    # 被丢弃的历史必须留下明确标记，而不是静默消失。
    assert result.summary
    assert result.strategy == "deterministic-v1"
    assert any(result.summary in str(item.get("content") or "") for item in result.messages)


def test_budget_too_small_fails_loudly_instead_of_dropping_system() -> None:
    """预算小到放不下最小合法上下文时必须报错。

    README 承诺"不是静默丢弃 system 指令"——这条断言的是异常，不是降级。
    """

    messages = _conversation()
    compactor = DeterministicCompactor()

    with pytest.raises(CompactionError) as excinfo:
        compactor.compact(messages, 10)
    assert "预算过小" in str(excinfo.value)

    # 非正预算是参数错误，同样显式失败。
    for invalid in (0, -1):
        with pytest.raises(CompactionError):
            compactor.compact(messages, invalid)


def test_compaction_is_deterministic_for_identical_input() -> None:
    """同一输入两次压缩必须逐字节相同——可回放依赖这一点。"""

    messages = _conversation()
    budget = message_characters(messages) // 3
    compactor = DeterministicCompactor()

    first = compactor.compact(messages, budget)
    second = compactor.compact(messages, budget)

    assert first == second
    # 压缩不得就地修改调用方传入的消息。
    assert messages == _conversation()


def test_illegal_tool_message_structure_is_rejected() -> None:
    """缺结果或孤立的 tool 消息在入口就被拒绝，不会被压缩成"看起来合法"。"""

    compactor = DeterministicCompactor()
    system = {"role": "system", "content": "指令"}

    orphan = [system, {"role": "tool", "tool_call_id": "call-x", "content": "结果"}]
    with pytest.raises(CompactionError) as orphan_error:
        compactor.compact(orphan, 50)
    assert "没有对应 assistant tool_call" in str(orphan_error.value)

    incomplete = [
        system,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "b", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "a", "content": "只有一个结果"},
    ]
    with pytest.raises(CompactionError) as incomplete_error:
        compactor.compact(incomplete, 50)
    assert "缺少完整的 tool 结果" in str(incomplete_error.value)

    with pytest.raises(CompactionError):
        compactor.compact([], 50)
