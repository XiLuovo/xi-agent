"""Experimental Textual TUI for Xi.

This module is optional: ``xi`` and ``xi -p`` do not import it.  It exists so a
terminal can show clickable, collapsible thinking blocks instead of an
append-only log.  The Runtime remains the only owner of model/tool/storage
semantics; the TUI is a renderer plus an approval dialog.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import threading
from typing import Any, Mapping

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Footer, Header, Input, Markdown, Static

from .events import Event


@dataclass
class ApprovalRequest:
    tool: str
    arguments: Mapping[str, Any]
    decision: Any
    approved: bool = False
    resolved: threading.Event = field(default_factory=threading.Event)

    def resolve(self, approved: bool) -> None:
        self.approved = bool(approved)
        self.resolved.set()


class TuiBridge:
    """Thread-safe seam between Runtime events and the Textual UI."""

    def __init__(self) -> None:
        self.app: "XiTuiApp | None" = None

    def attach(self, app: "XiTuiApp | None") -> None:
        self.app = app

    def on_event(self, event: Event) -> None:
        app = self.app
        if app is None:
            return
        try:
            app.call_from_thread(app.handle_event, event)
        except Exception:
            # The app may be shutting down while a runtime worker still emits.
            return

    def approve(
        self,
        tool: str,
        arguments: Mapping[str, Any],
        decision: Any,
    ) -> bool:
        app = self.app
        if app is None:
            return False
        request = ApprovalRequest(tool, dict(arguments), decision)
        try:
            app.call_from_thread(app.request_approval, request)
        except Exception:
            return False
        if not request.resolved.wait(timeout=300):
            return False
        return request.approved


class ApprovalScreen(ModalScreen[bool]):
    """Small modal shown when Runtime's Policy returns ASK."""

    BINDINGS = [
        ("escape", "deny", "拒绝"),
        ("n", "deny", "拒绝"),
        ("y", "allow", "允许"),
    ]

    def __init__(self, tool: str, arguments: Mapping[str, Any]) -> None:
        super().__init__()
        self._tool = tool
        self._arguments = dict(arguments)

    def compose(self) -> ComposeResult:
        details = json.dumps(self._arguments, ensure_ascii=False, indent=2)
        with Vertical(classes="dialog"):
            yield Static(f"需要确认：{self._tool}", classes="dialog-title")
            yield Static(details, classes="dialog-details", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button("允许", variant="success", id="allow")
                yield Button("拒绝", variant="error", id="deny")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "allow")

    def action_allow(self) -> None:
        self.dismiss(True)

    def action_deny(self) -> None:
        self.dismiss(False)


class XiTuiApp(App[None]):
    """Minimal full-screen Xi UI with clickable thinking blocks."""

    TITLE = "Xi"
    SUB_TITLE = "Coding Agent"
    BINDINGS = [("ctrl+q", "quit", "退出")]

    CSS = """
    Screen { layout: vertical; }
    #transcript {
        height: 1fr;
        padding: 1 2;
        overflow-y: auto;
    }
    #prompt { dock: bottom; }
    .user {
        color: $accent;
        text-style: bold;
        margin-top: 1;
    }
    .assistant { margin: 1 0; }
    .thinking { margin: 0 0 1 0; }
    .thinking-body {
        padding: 0 2;
        color: $text-muted;
    }
    .hint { color: $text-muted; }
    .error { color: $error; }
    .result {
        border: round $success;
        padding: 1 2;
        margin-top: 1;
    }
    ApprovalScreen {
        align: center middle;
        background: $background;
    }
    .dialog {
        width: 80%;
        height: auto;
        border: thick $accent;
        background: $panel;
        padding: 1 2;
    }
    .dialog-title { text-style: bold; margin-bottom: 1; }
    .dialog-details {
        height: auto;
        max-height: 16;
        overflow-y: auto;
        margin-bottom: 1;
    }
    .dialog-buttons { height: auto; align-horizontal: right; }
    """

    def __init__(
        self,
        runtime: Any,
        trace_path: Any,
        bridge: TuiBridge,
    ) -> None:
        super().__init__()
        self.runtime = runtime
        self.trace_path = trace_path
        self.bridge = bridge
        self._task_running = False
        self._approval_open = False
        self._current_thinking: Collapsible | None = None
        self._current_body: Static | None = None
        self._current_step: Any | None = None
        self._current_finished = False
        self._thinking_lines: list[str] = []
        self._current_answer: Markdown | None = None
        self._answer_parts: list[str] = []
        self._all_answers: list[str] = []
        bridge.attach(self)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with VerticalScroll(id="transcript"):
            yield Static(
                "输入任务，Enter 发送。点击思考块左侧三角展开/收起；Ctrl+Q 退出。",
                classes="hint",
                markup=False,
            )
        yield Input(placeholder="输入任务…", id="prompt")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#prompt", Input).focus()

    def on_unmount(self) -> None:
        self.bridge.attach(None)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        task = str(event.value).strip()
        if not task:
            return
        event.input.value = ""
        if task in {"/exit", "/quit", "exit", "quit"}:
            self.exit()
            return
        if self._task_running:
            self._add_line("上一步还在运行，请稍等。", "hint")
            return
        self._task_running = True
        event.input.disabled = True
        self._add_line(f"你：{task}", "user")
        self._current_thinking = None
        self._current_body = None
        self._current_step = None
        self._thinking_lines = []
        self._current_answer = None
        self._answer_parts = []
        self._run_task(task)

    @work(thread=True)
    def _run_task(self, task: str) -> None:
        try:
            result = self.runtime.run(task, interactive=True, continue_session=True)
        except BaseException as exc:
            self.call_from_thread(self._task_failed, str(exc))
            return
        self.call_from_thread(self._task_done, result)

    def _task_done(self, result: Any) -> None:
        if result.text and "".join(self._answer_parts) != result.text:
            self._add_result(result.text, success=bool(result.success))
        elif not result.text:
            self._add_line("（没有返回文本）", "hint")
        if not result.success:
            self._add_line(f"任务未成功：{result.termination_reason or 'unknown'}", "error")
        self._add_line(f"trace: {self.trace_path}", "hint")
        self._finish_run()

    def _task_failed(self, message: str) -> None:
        self._add_line(f"运行失败：{message}", "error")
        self._finish_run()

    def _finish_run(self) -> None:
        self._task_running = False
        prompt = self.query_one("#prompt", Input)
        prompt.disabled = False
        prompt.focus()

    def request_approval(self, request: ApprovalRequest) -> None:
        if self._approval_open:
            request.resolve(False)
            return
        self._approval_open = True
        screen = ApprovalScreen(request.tool, request.arguments)

        def resolved(approved: bool | None) -> None:
            self._approval_open = False
            request.resolve(bool(approved))

        self.push_screen(screen, callback=resolved)

    def _transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    def _mount(self, widget: Any) -> None:
        self._transcript().mount(widget)
        self.call_after_refresh(
            lambda: self._transcript().scroll_end(animate=False)
        )

    def _add_line(self, text: str, css_class: str) -> None:
        widget = Static(text, classes=css_class, markup=False)
        self._mount(widget)

    def _add_result(self, text: str, *, success: bool) -> None:
        if success:
            widget: Any = Markdown(text, classes="result")
        else:
            widget = Static(text, classes="result error", markup=False)
        self._mount(widget)

    def _start_thinking(self, step: Any) -> None:
        body = Static("", classes="thinking-body", markup=False)
        block = Collapsible(
            body,
            title=f"思考过程 · 第 {step} 步",
            collapsed=True,
            classes="thinking",
        )
        self._current_thinking = block
        self._current_body = body
        self._current_step = step
        self._current_finished = False
        self._thinking_lines = []
        self._current_answer = None
        self._answer_parts = []
        self._mount(block)

    def _append_thinking(self, line: str) -> None:
        self._thinking_lines.append(line)
        if self._current_body is not None:
            self._current_body.update("\n".join(self._thinking_lines))

    def _answer_delta(self, text: str) -> None:
        if self._current_answer is None:
            self._current_answer = Markdown("", classes="assistant")
            self._mount(self._current_answer)
        self._answer_parts.append(text)
        self._current_answer.update("".join(self._answer_parts))

    def _finish_thinking(self, payload: Mapping[str, Any]) -> None:
        block = self._current_thinking
        if block is None or self._current_finished:
            return
        if not self._thinking_lines:
            self._append_thinking("直接回答，无工具调用。")
        self._current_finished = True
        elapsed = payload.get("elapsed_seconds")
        tools = sum(
            1 for line in self._thinking_lines if line.startswith(("→", "✓", "✗"))
        )
        title = f"思考过程 · 第 {self._current_step} 步"
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            title += f" · {float(elapsed):.1f}s"
        if tools:
            title += f" · {tools} 次工具"
        block.title = title

    def handle_event(self, event: Event) -> None:
        payload = event.payload
        if event.type == "run_started":
            self._current_thinking = None
            self._current_body = None
            self._current_step = None
            self._current_finished = False
            self._thinking_lines = []
            self._current_answer = None
            self._answer_parts = []
        elif event.type == "model_requested":
            self._start_thinking(payload.get("step"))
        elif event.type == "model_stream_delta":
            text = payload.get("text")
            if isinstance(text, str) and text:
                self._answer_delta(text)
            if payload.get("tool_arguments_characters"):
                self._append_thinking("正在接收工具参数…")
        elif event.type == "tool_started":
            self._append_thinking(f"→ {payload.get('tool')}")
        elif event.type == "tool_finished":
            symbol = "✓" if payload.get("success") else "✗"
            self._append_thinking(f"{symbol} {payload.get('tool')}")
        elif event.type == "model_stream_finished":
            self._finish_thinking(payload)
            if self._current_body is not None:
                reasoning = payload.get("reasoning_characters")
                if isinstance(reasoning, int) and reasoning > 0:
                    self._append_thinking(f"reasoning: {reasoning} 字符（不展示原文）")
        elif event.type == "model_responded":
            self._finish_thinking(payload)
        elif event.type in {"model_request_failed", "run_failed"}:
            self._add_line(f"运行事件：{event.type}", "error")
        elif event.type == "policy_decided" and payload.get("decision") == "deny":
            self._add_line(f"策略拒绝：{payload.get('reason')}", "error")
        elif event.type == "completion_decided" and payload.get("accepted") is False:
            missing = "；".join(str(item) for item in payload.get("missing") or [])
            self._add_line(f"完成契约要求继续：{missing}", "hint")

    def action_quit(self) -> None:
        self.exit()
