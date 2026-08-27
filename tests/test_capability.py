"""Capability Gating v1 的授权边界回归。

这里只测"谁被允许产生副作用"这一件事，不重复 Policy 的危险命令、路径边界
或命令白名单检查（那些属于 test_runtime.py）。四个集成场景对应 README 承诺的
三条语义：Headless 拒绝、交互确认只在当前 Run 内有效、每个新 Run 从模式初始
能力重新开始。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Mapping

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from xi.capability import (
    AUTHORIZATION_EXPLICIT_MODE,
    AUTHORIZATION_NONE,
    AUTHORIZATION_USER_APPROVAL,
    READONLY_TOOLS,
    CapabilityState,
    RunCapability,
    TaskMode,
    normalize_mode,
    tool_filter_for_mode,
)
from xi.events import JsonlSessionStore
from xi.executor import RestrictedLocalExecutor
from xi.models import ScriptedModel
from xi.policy import DefaultPolicy
from xi.runtime import AgentRuntime

PATCH = (
    "*** Begin Patch\n"
    "*** Update File: calculator.py\n"
    "@@\n"
    " def add(a, b):\n"
    "-    return a - b\n"
    "+    return a + b\n"
    "*** End Patch"
)
BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"


def _patch_call(call_id: str) -> dict[str, Any]:
    return {"tool_calls": [{"id": call_id, "name": "apply_patch", "arguments": {"patch": PATCH}}]}


def _runtime(model, workspace: Path, store, **kwargs) -> AgentRuntime:
    return AgentRuntime(
        model,
        workspace=workspace,
        executor=RestrictedLocalExecutor(workspace),
        policy=DefaultPolicy(),
        session_store=store,
        max_steps=6,
        **kwargs,
    )


def test_headless_auto_denies_side_effect_and_leaves_file_untouched(tmp_path: Path) -> None:
    """Headless ``auto`` 没有 --mode implement 时，副作用直接被拒绝。

    关键断言是文件内容未变：门控必须在 Executor 之前生效，不能"先改了再报错"。
    """

    target = tmp_path / "calculator.py"
    target.write_text(BUGGY, encoding="utf-8")
    model = ScriptedModel([_patch_call("patch-1"), {"text": "我没有修改权限。"}])

    trace_path = tmp_path / ".xi" / "traces" / "headless-deny.jsonl"
    with JsonlSessionStore(trace_path) as store:
        runtime = _runtime(model, tmp_path, store)
        result = runtime.run("修复 add 的符号错误", interactive=False)
        events = store.events

    assert target.read_text(encoding="utf-8") == BUGGY
    assert result.success is True  # Run 正常结束，只是副作用没发生
    event_types = [event.type for event in events]
    assert "file_changed" not in event_types
    assert "tool_started" not in event_types  # 拒绝发生在工具启动之前

    gate = next(event for event in events if event.type == "capability_escalation_requested")
    assert gate.payload["decision"] == "deny"
    assert gate.payload["capability"] == "workspace_mutation"
    denied = next(event for event in events if event.type == "capability_escalation_denied")
    assert denied.payload["interactive"] is False
    assert "capability_escalated" not in event_types

    # 反馈必须告诉模型"没有执行"并给出下一步，而不是只回一句 policy reason。
    finished = next(event for event in events if event.type == "tool_finished")
    assert finished.payload["success"] is False
    assert "未执行 apply_patch" in finished.payload["output"]
    assert "--mode implement" in finished.payload["output"]


def test_interactive_confirmation_unlocks_rest_of_run_without_asking_again(
    tmp_path: Path,
) -> None:
    """一次确认解锁本 Run 剩余的副作用，但不绕过普通 Policy 检查。

    第二个副作用是 ``echo``（命中安全命令白名单）：它证明升级之后门控被跳过，
    而放行理由来自普通 Policy 而不是那次人工确认。
    """

    target = tmp_path / "calculator.py"
    target.write_text(BUGGY, encoding="utf-8")
    asked: list[str] = []

    def approve(tool: str, arguments: Mapping[str, Any], decision) -> bool:
        asked.append(f"{tool}:{decision.rule}")
        return True

    model = ScriptedModel(
        [
            _patch_call("patch-1"),
            {"tool_calls": [{"id": "cmd-1", "name": "run_command", "arguments": {"command": "echo ok"}}]},
            {"text": "已修改并执行。"},
        ]
    )

    trace_path = tmp_path / ".xi" / "traces" / "escalate.jsonl"
    with JsonlSessionStore(trace_path) as store:
        runtime = _runtime(model, tmp_path, store)
        result = runtime.run(
            "修复 add 并回显一行",
            interactive=True,
            approval_callback=approve,
        )
        events = store.events

    assert result.success is True
    assert target.read_text(encoding="utf-8") == FIXED
    # 只被问过一次，且那一次是能力门控而非普通命令确认。
    assert asked == ["apply_patch:capability_gate"]

    escalated = [event for event in events if event.type == "capability_escalated"]
    assert len(escalated) == 1
    assert escalated[0].payload["source"] == AUTHORIZATION_USER_APPROVAL
    assert escalated[0].payload["run_scoped"] is True
    # 第二个副作用没有再次触发门控。
    gates = [event for event in events if event.type == "capability_escalation_requested"]
    assert [gate.payload["tool"] for gate in gates] == ["apply_patch"]

    # echo 的放行理由来自普通 Policy 的安全命令白名单。
    allows = [
        event.payload
        for event in events
        if event.type == "policy_decided" and event.payload["tool"] == "run_command"
    ]
    assert [item["rule"] for item in allows] == ["safe_command"]


def test_next_run_in_same_session_does_not_inherit_escalation(tmp_path: Path) -> None:
    """同一 Session 的下一个 Run 从模式初始能力重新开始。

    这是 Resume/Fork 的安全语义：上一轮的人工确认不能静默延续。两轮都在交互
    模式下运行，唯一变量是确认结果，因此断言反映的是门控是否被重新武装，而不是
    交互/Headless 的差异。
    """

    first = tmp_path / "calculator.py"
    first.write_text(BUGGY, encoding="utf-8")
    second = tmp_path / "helper.py"
    second.write_text(BUGGY, encoding="utf-8")
    second_patch = PATCH.replace("calculator.py", "helper.py")

    model = ScriptedModel(
        [
            _patch_call("patch-1"),
            {"text": "第一轮已修改。"},
            {"tool_calls": [{"id": "patch-2", "name": "apply_patch", "arguments": {"patch": second_patch}}]},
            {"text": "第二轮没有获得授权。"},
        ]
    )

    trace_path = tmp_path / ".xi" / "traces" / "no-inherit.jsonl"
    with JsonlSessionStore(trace_path) as store:
        runtime = _runtime(model, tmp_path, store)
        first_result = runtime.run(
            "修复 calculator",
            interactive=True,
            approval_callback=lambda *_: True,
        )
        second_result = runtime.run(
            "顺手修一下 helper",
            interactive=True,
            continue_session=True,
            approval_callback=lambda *_: False,
        )
        events = store.events

    assert first_result.success is True
    assert first.read_text(encoding="utf-8") == FIXED
    assert second.read_text(encoding="utf-8") == BUGGY  # 第二轮没有落盘
    assert second_result.success is True

    # 同一 Session、两个不同 Run。
    starts = [event for event in events if event.type == "run_started"]
    assert len(starts) == 2
    assert len({event.payload.get("run_id", event.run_id) for event in starts}) == 2
    # 两轮的初始能力状态都是只读——第二轮没有继承第一轮的升级。
    for start in starts:
        assert start.payload["capability_state"] == CapabilityState.READONLY.value
        assert start.payload["side_effects_authorized"] is False
        assert start.payload["authorization_source"] == AUTHORIZATION_NONE

    # 门控在第二轮被重新武装：两轮各请求一次。
    gates = [event for event in events if event.type == "capability_escalation_requested"]
    assert len(gates) == 2
    escalated = [event for event in events if event.type == "capability_escalated"]
    assert len(escalated) == 1  # 只有第一轮升级成功
    denied = [event for event in events if event.type == "capability_escalation_denied"]
    assert len(denied) == 1


def test_plan_mode_refuses_hand_crafted_side_effect_even_when_interactive(
    tmp_path: Path,
) -> None:
    """工具过滤是纵深防御之一，不是唯一防线。

    ``plan`` 只发送只读工具定义，但模型仍可能手工构造 ``apply_patch``。这种调用
    必须在授权层被拒绝，而且交互模式下也不允许升级——``plan`` 是强制只读模式。
    """

    target = tmp_path / "calculator.py"
    target.write_text(BUGGY, encoding="utf-8")
    asked: list[str] = []
    model = ScriptedModel([_patch_call("patch-1"), {"text": "这是只读审查，我不做修改。"}])

    trace_path = tmp_path / ".xi" / "traces" / "plan-deny.jsonl"
    with JsonlSessionStore(trace_path) as store:
        runtime = _runtime(model, tmp_path, store, mode="plan")
        result = runtime.run(
            "审查 add 的实现",
            interactive=True,
            approval_callback=lambda *args: asked.append(args[0]) or True,
        )
        events = store.events

    assert result.success is True
    assert target.read_text(encoding="utf-8") == BUGGY
    assert asked == []  # plan 模式不给升级机会，用户根本没被问

    started = next(event for event in events if event.type == "run_started")
    assert started.payload["mode"] == TaskMode.PLAN.value
    requested = next(event for event in events if event.type == "model_requested")
    assert set(requested.payload["tools"]) == set(READONLY_TOOLS)

    gate = next(event for event in events if event.type == "capability_escalation_requested")
    assert gate.payload["decision"] == "deny"
    assert "capability_escalated" not in [event.type for event in events]


def test_answer_mode_sends_no_tools_and_refuses_hand_crafted_calls(tmp_path: Path) -> None:
    """``answer`` 不暴露任何工作区工具，手工构造的调用在白名单层被拒绝。"""

    target = tmp_path / "calculator.py"
    target.write_text(BUGGY, encoding="utf-8")
    model = ScriptedModel(
        [
            {"tool_calls": [{"id": "read-1", "name": "read_file", "arguments": {"path": "calculator.py"}}]},
            {"text": "两数相加的符号写反了。"},
        ]
    )

    trace_path = tmp_path / ".xi" / "traces" / "answer-deny.jsonl"
    with JsonlSessionStore(trace_path) as store:
        runtime = _runtime(model, tmp_path, store, mode="answer")
        result = runtime.run("解释一下加法函数应该怎么写", interactive=False)
        events = store.events

    assert result.success is True
    requested = next(event for event in events if event.type == "model_requested")
    assert requested.payload["tools"] == []

    # 连只读工具都被拒绝，理由是白名单而不是能力门控。
    policy = next(event for event in events if event.type == "policy_decided")
    assert policy.payload["decision"] == "deny"
    assert policy.payload["rule"] == "tool_allowlist"
    finished = next(event for event in events if event.type == "tool_finished")
    assert "answer 模式" in finished.payload["output"]
    assert "tool_started" not in [event.type for event in events]


def test_implement_mode_preauthorizes_side_effects_in_snapshot() -> None:
    """``implement`` 是唯一从一开始就带副作用授权的模式，来源必须可区分。"""

    implement = RunCapability.start("implement")
    assert implement.snapshot() == {
        "mode": "implement",
        "capability_state": CapabilityState.SIDE_EFFECTS_ALLOWED.value,
        "side_effects_authorized": True,
        "authorization_source": AUTHORIZATION_EXPLICIT_MODE,
    }

    # 其余三种模式一律从只读开始。
    for mode in ("auto", "plan", "answer"):
        snapshot = RunCapability.start(mode).snapshot()
        assert snapshot["capability_state"] == CapabilityState.READONLY.value
        assert snapshot["side_effects_authorized"] is False
        assert snapshot["authorization_source"] == AUTHORIZATION_NONE

    # 人工确认与显式模式在 Trace 中来源不同，事后审计能分辨是谁授权的。
    escalated = RunCapability.start("auto")
    escalated.escalate(AUTHORIZATION_USER_APPROVAL)
    assert escalated.snapshot()["authorization_source"] == AUTHORIZATION_USER_APPROVAL


def test_tool_exposure_matrix_matches_documented_modes() -> None:
    """暴露矩阵：只有 ``auto`` 的可见工具集随交互性变化。"""

    assert tool_filter_for_mode("answer", interactive=True) == frozenset()
    assert tool_filter_for_mode("answer", interactive=False) == frozenset()
    assert tool_filter_for_mode("plan", interactive=True) == READONLY_TOOLS
    assert tool_filter_for_mode("plan", interactive=False) == READONLY_TOOLS
    # auto 交互暴露全集（门控在 Runtime 层拦），Headless 只暴露只读。
    assert tool_filter_for_mode("auto", interactive=True) is None
    assert tool_filter_for_mode("auto", interactive=False) == READONLY_TOOLS
    assert tool_filter_for_mode("implement", interactive=False) is None


def test_normalize_mode_accepts_noisy_input_and_rejects_unknown() -> None:
    assert normalize_mode(None) is TaskMode.AUTO
    assert normalize_mode("  IMPLEMENT  ") is TaskMode.IMPLEMENT
    assert normalize_mode(TaskMode.PLAN) is TaskMode.PLAN

    try:
        normalize_mode("readonly")
    except ValueError as exc:
        assert "未知任务模式" in str(exc)
    else:  # pragma: no cover - 保护断言
        raise AssertionError("未知模式必须抛出 ValueError")
