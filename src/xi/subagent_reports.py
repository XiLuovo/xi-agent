"""Validate role deliveries against source lines actually observed by a child."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, TYPE_CHECKING

from .subagent_review import ReviewSnapshot, relative_source_path

if TYPE_CHECKING:
    from .runtime import RunResult


def _report(result: RunResult, field: str) -> dict[str, Any]:
    text = result.text.strip()
    if len(text) > 32_000:
        raise ValueError("子任务结果超过长度限制")
    # Real responses can surround the report with prose. Accept exactly one
    # JSON (or unlabelled) fence, never guess between multiple candidate blocks.
    lines = text.split("\n")
    fences = [index for index, line in enumerate(lines) if line.lstrip().startswith("```")]
    if len(fences) == 2:
        first, last = fences
        if lines[first].strip().lower() in {"```", "```json"} and lines[last].strip() == "```":
            text = "\n".join(lines[first + 1:last])
    try:
        report = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"子任务必须返回包含 summary/{field}/open_questions 的 JSON 对象") from exc
    if not isinstance(report, dict) or not isinstance(report.get("summary"), str) or not report["summary"].strip():
        raise ValueError("子任务结果缺少非空 summary")
    if not isinstance(report.get(field), list) or len(report[field]) > 8:
        raise ValueError(f"{field} 必须是最多 8 项的列表")
    questions = report.get("open_questions")
    if not isinstance(questions, list) or len(questions) > 8 or any(not isinstance(x, str) for x in questions):
        raise ValueError("open_questions 必须是最多 8 项的文本列表")
    return report


def observed_source(result: RunResult, workspace: Path) -> tuple[dict[tuple[str, int], str], set[str]]:
    """Discard partial lines and preserve absolute line numbers across reads."""
    observed: dict[tuple[str, int], str] = {}
    read_paths: set[str] = set()
    read_arguments: dict[str, Mapping[str, Any]] = {}
    for event in result.trace_events:
        payload = event.payload
        if event.type == "tool_started" and payload.get("tool") == "read_file":
            read_arguments[payload.get("call_id", "")] = payload.get("arguments") or {}
        if event.type != "tool_finished" or payload.get("tool") != "read_file" or not payload.get("success"):
            continue
        metadata = payload.get("metadata") or {}
        path = relative_source_path(metadata.get("path"), workspace)
        read_paths.add(path)
        arguments = read_arguments.get(payload.get("call_id", ""), {})
        try:
            first_line = max(int(metadata.get("start_line", arguments.get("start_line", 1))), 1)
        except (ValueError, TypeError):
            first_line = 1
        lines = str(payload.get("output", "")).splitlines()
        if lines and lines[-1].endswith("…[已截断]"):
            lines = lines[:-1]
        elif metadata.get("truncated"):
            lines = lines[:-2]
        for offset, line in enumerate(lines):
            number = first_line + offset
            if metadata.get("line_numbers"):
                prefix = f"{number}: "
                if not line.startswith(prefix):
                    raise ValueError("read_file 行号输出与元数据不一致")
                line = line[len(prefix):]
            observed[(path, number)] = line
    return observed, read_paths


def _checked_evidence(items: list[Any], observed: Mapping[tuple[str, int], str], workspace: Path) -> list[dict[str, Any]]:
    checked = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("每条证据必须是对象")
        path = relative_source_path(item.get("path"), workspace)
        line = item.get("line")
        reason = item.get("reason")
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            raise ValueError("证据 line 必须是正整数")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("证据必须说明 reason")
        if (path, line) not in observed:
            raise ValueError(f"证据未被子任务实际读取：{path}:{line}")
        excerpt = item.get("excerpt")
        if not isinstance(excerpt, str) or not excerpt.strip() or "\n" in excerpt or "\r" in excerpt:
            raise ValueError("证据 excerpt 必须是该行非空的原始源码")
        if excerpt.strip() != observed[(path, line)].strip():
            raise ValueError(f"证据 excerpt 与实际读取的源码行不符：{path}:{line}")
        checked.append({"path": path, "line": line, "reason": reason[:500], "excerpt": observed[(path, line)][:500]})
    return checked


def checked_explorer_report(result: RunResult, workspace: Path, snapshot: ReviewSnapshot | None) -> dict[str, Any]:
    report = _report(result, "evidence")
    if not report["evidence"] and not any(question.strip() for question in report["open_questions"]):
        raise ValueError("没有源码证据时必须说明尚未解决的问题")
    observed, _ = observed_source(result, workspace)
    return {
        "summary": report["summary"][:2_000],
        "evidence": _checked_evidence(report["evidence"], observed, workspace),
        "open_questions": [question[:500] for question in report["open_questions"]],
    }


def checked_reviewer_report(result: RunResult, workspace: Path, snapshot: ReviewSnapshot | None) -> dict[str, Any]:
    if snapshot is None:
        raise ValueError("Reviewer 缺少运行时审查快照")
    report = _report(result, "findings")
    observed, read_paths = observed_source(result, workspace)
    findings = _checked_evidence(report["findings"], observed, workspace)
    for original, finding in zip(report["findings"], findings):
        if finding["path"] not in snapshot.paths:
            raise ValueError("审查问题必须定位在本次审查范围内")
        title, priority = original.get("title"), original.get("priority")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("审查问题必须包含非空 title")
        if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 3:
            raise ValueError("审查问题 priority 必须是 0–3 的整数")
        finding.update(title=title[:200], priority=priority)
    reviewed = [
        path for path, count in snapshot.line_counts
        if count is not None and path in read_paths
        and all((path, line) in observed for line in range(1, count + 1))
    ]
    incomplete = [path for path in snapshot.paths if path not in reviewed]
    questions = [question[:500] for question in report["open_questions"] if question.strip()]
    if incomplete:
        questions.append("未完整读取或已不存在的审查文件：" + ", ".join(incomplete))
    if snapshot.input_truncated:
        questions.append("审查输入超过上限，补丁或命令记录不完整。")
    return {
        "summary": report["summary"][:2_000],
        "findings": findings,
        "open_questions": questions,
        "reviewed_paths": reviewed,
        "unreviewed_paths": incomplete,
        "verdict": "findings" if findings else ("inconclusive" if questions else "no_findings"),
    }
