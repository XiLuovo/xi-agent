from __future__ import annotations

from typing import Any, Mapping

from xi.compaction import DeterministicCompactor, message_characters


def _meta(event_ids: list[str | None], steps: list[int | None]) -> list[dict[str, Any]]:
    roles = ["system", "user", "assistant", "tool", "assistant", "user"]
    return [
        {"role": roles[index], "event_id": event_ids[index], "step": steps[index], "type": None}
        for index in range(len(event_ids))
    ]

def _conversation() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    messages = [
        {"role": "system", "content": "你是 Xi。"},
        {"role": "user", "content": "修复 tests/test_x.py 的 ImportError，运行 python -m pytest -q tests/test_x.py"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "tests/test_x.py:409 ImportError in test_import_cycle\n" + "fill " * 200,
        },
        {"role": "assistant", "content": "先看这个 409。"},
        {"role": "user", "content": "继续，说明改了什么"},
    ]
    meta = _meta(
        ["evt-sys", "evt-user", "evt-a1", "evt-t1", "evt-a2", "evt-user2"],
        [None, 0, 1, 1, 2, 3],
    )
    return messages, meta

def test_compactor_manifest_records_dropped_groups_and_entities() -> None:
    messages, meta = _conversation()
    budget = message_characters(messages) // 2

    result = DeterministicCompactor().compact(
        messages, budget, message_meta=meta, recall_available=True
    )

    assert result.manifest is not None
    assert result.manifest["recall_available"] is True
    assert result.manifest["message_index_base"] == 0
    assert len(result.message_meta) == len(result.messages)

    tool_group = next(
        group
        for group in result.manifest["dropped_groups"]
        if group["roles"] == ["assistant", "tool"]
    )
    assert tool_group["group"] >= 1
    assert tool_group["message_indices"] == [2, 3]
    assert tool_group["event_ids"] == ["evt-a1", "evt-t1"]
    assert tool_group["step_range"] == [1, 1]
    assert "tests/test_x.py" in result.manifest["entity_index"]["paths"]
    assert "test_import_cycle" in result.manifest["entity_index"]["identifiers"]
    assert any(
        command.startswith("python -m pytest")
        for command in result.manifest["entity_index"]["commands"]
    )

    assert "recall(group=N)" in result.summary
    assert "已省略" in result.summary
    assert "已保留为历史" not in result.summary

def test_compactor_without_meta_keeps_manifest_shape_with_null_event_ids() -> None:
    messages, _meta_value = _conversation()
    result = DeterministicCompactor().compact(
        messages, message_characters(messages) // 2, recall_available=False
    )

    assert result.manifest is not None
    assert result.manifest["recall_available"] is False
    for group in result.manifest["dropped_groups"]:
        assert group["event_ids"] == [None] * len(group["event_ids"])
    assert "本次未启用回查" in result.summary
    assert len(result.message_meta) == len(result.messages)

def test_compactor_under_budget_has_no_manifest_and_meta_stays_aligned() -> None:
    messages, meta = _conversation()
    result = DeterministicCompactor().compact(
        messages, message_characters(messages) + 1, message_meta=meta
    )

    assert result.manifest is None
    assert result.messages == tuple(messages)
    assert result.message_meta == tuple(meta)

def test_compactor_manifest_is_deterministic() -> None:
    messages, meta = _conversation()
    budget = message_characters(messages) // 3
    compactor = DeterministicCompactor()

    first = compactor.compact(messages, budget, message_meta=meta, recall_available=True)
    second = compactor.compact(messages, budget, message_meta=meta, recall_available=True)

    assert first == second
    assert messages == _conversation()[0]
