"""Benchmark v2 orchestration for localization and exploration metrics.

This module only schedules existing ``benchmarks/run.py`` invocations and
aggregates their JSON artifacts.  Case execution and scoring stay in the
existing Runner.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

try:
    from .metrics import read_result_metrics
except ImportError:  # Direct ``python benchmarks/benchmark_v2.py`` execution.
    from metrics import read_result_metrics


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = Path(__file__).resolve().parent / "run.py"
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / ".xi" / "benchmark-v2"
SUPPORTED_STRATEGIES = ("search", "repo-map")


class BenchmarkV2Error(RuntimeError):
    """Raised when a v2 invocation cannot produce an auditable artifact."""


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("必须是正整数") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return parsed


def _configure_windows_utf8_streams() -> None:
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8")
        except Exception:
            continue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="运行 Xi Benchmark v2：定位效率与探索成本实验"
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--suite", default="core", help="Benchmark Suite 名称，默认 core")
    target.add_argument("--case", help="只运行一个 Benchmark Case")
    parser.add_argument(
        "--mode",
        choices=("scripted", "live"),
        default="scripted",
        help="默认 scripted；live 会调用真实模型",
    )
    parser.add_argument(
        "--repeat",
        type=_positive_int,
        default=1,
        help="每种上下文策略运行次数，默认 1",
    )
    parser.add_argument(
        "--executor",
        choices=("local", "docker"),
        default="local",
        help="传给现有 Runner 的 Agent 执行后端，默认 local",
    )
    parser.add_argument("--docker-image", help="Docker 条件使用的镜像")
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help="报告和各次 Runner 产物根目录",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_windows_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.docker_image and args.executor != "docker":
        parser.error("--docker-image 仅用于 --executor docker")

    experiment_id = _new_id()
    experiment_dir = args.output_root.expanduser().resolve() / experiment_id
    experiment_dir.mkdir(parents=True, exist_ok=False)
    target_kind = "case" if args.case else "suite"
    target_name = args.case or args.suite
    report = _run_experiment(
        target_kind=target_kind,
        target_name=target_name,
        mode=args.mode,
        repeat=args.repeat,
        executor=args.executor,
        docker_image=args.docker_image,
        experiment_id=experiment_id,
        experiment_dir=experiment_dir,
    )
    json_path = experiment_dir / "report.json"
    markdown_path = experiment_dir / "report.md"
    report["artifacts"] = {
        "run_directory": str(experiment_dir),
        "runs_directory": str(experiment_dir / "runs"),
        "json_report": str(json_path),
        "markdown_report": str(markdown_path),
    }
    _write_json(json_path, report)
    markdown_path.write_text(_render_markdown(report), encoding="utf-8", newline="\n")
    status = "PASS" if report["passed"] else "FAIL"
    print(
        f"[{status}] benchmark-v2 target={target_kind}:{target_name} "
        f"mode={args.mode} invocations={report['completed_invocations']}/"
        f"{report['total_invocations']}"
    )
    for strategy in report["strategies"]:
        summary = report["strategies_summary"][strategy]
        print(
            f"  {strategy}: case_success={_format_rate(summary['case_success_rate'])} "
            f"first_correct_step={_format_number(summary['metrics']['first_correct_file_step']['mean'])} "
            f"invalid_reads={summary['metrics']['invalid_read_count']} "
            f"patch_bytes={summary['metrics']['patch_size_bytes']} "
            f"files={summary['metrics']['files_changed_count']}"
        )
    print(f"JSON 报告: {json_path}")
    print(f"Markdown 报告: {markdown_path}")
    return 0 if report["passed"] else 1


def _run_experiment(
    *,
    target_kind: str,
    target_name: str,
    mode: str,
    repeat: int,
    executor: str,
    docker_image: str | None,
    experiment_id: str,
    experiment_dir: Path,
) -> dict[str, Any]:
    started_at = time.monotonic()
    invocations: list[dict[str, Any]] = []
    runs_dir = experiment_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=False)
    for round_number in range(1, repeat + 1):
        for strategy in SUPPORTED_STRATEGIES:
            run_root = runs_dir / f"round-{round_number:03d}" / strategy
            invocations.append(
                _invoke_runner(
                    index=len(invocations) + 1,
                    round_number=round_number,
                    strategy=strategy,
                    target_kind=target_kind,
                    target_name=target_name,
                    mode=mode,
                    executor=executor,
                    docker_image=docker_image,
                    output_root=run_root,
                )
            )
    summaries = {
        strategy: _aggregate_strategy(strategy, invocations)
        for strategy in SUPPORTED_STRATEGIES
    }
    valid_invocations = [item for item in invocations if item["artifact_valid"]]
    completed_invocations = len(valid_invocations)
    all_runner_success = all(
        item["artifact_valid"] and item["runner_exit_code"] == 0
        for item in invocations
    )
    all_passed = all(
        item["artifact_valid"] and item["runner_exit_code"] == 0 and item["target_passed"]
        for item in invocations
    )
    return {
        "schema_version": 2,
        "experiment_id": experiment_id,
        "target_kind": target_kind,
        "target": target_name,
        "mode": mode,
        "executor": executor,
        "docker_image": docker_image if executor == "docker" else None,
        "strategies": list(SUPPORTED_STRATEGIES),
        "repeat": repeat,
        "total_invocations": len(invocations),
        "completed_invocations": completed_invocations,
        "failed_invocations": len(invocations) - completed_invocations,
        "all_runner_success": all_runner_success,
        "passed": all_passed,
        "duration_seconds": round(time.monotonic() - started_at, 3),
        "strategies_summary": summaries,
        "invocations": invocations,
        "limitations": [
            "指标来自固定 Trace 与本地 workspace 产物，不代表模型泛化能力。",
            "字符/字节与耗时受本机环境影响；token 仅在模型 usage 可用时记录。",
        ],
    }


def _invoke_runner(
    *,
    index: int,
    round_number: int,
    strategy: str,
    target_kind: str,
    target_name: str,
    mode: str,
    executor: str,
    docker_image: str | None,
    output_root: Path,
) -> dict[str, Any]:
    output_root.parent.mkdir(parents=True, exist_ok=True)
    target_flag = "--suite" if target_kind == "suite" else "--case"
    command = [
        sys.executable,
        str(RUNNER_PATH),
        target_flag,
        target_name,
        "--mode",
        mode,
        "--context-strategy",
        strategy,
        "--executor",
        executor,
        "--output-root",
        str(output_root),
        "--json",
    ]
    if docker_image is not None:
        command.extend(["--docker-image", docker_image])
    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        exit_code: int | None = completed.returncode
        stdout = completed.stdout.strip()
        stderr = completed.stderr.strip()
        launch_error = None
    except OSError as exc:
        exit_code = None
        stdout = ""
        stderr = f"无法启动 Runner: {type(exc).__name__}: {exc}"
        launch_error = stderr
    duration = round(time.monotonic() - started_at, 3)
    result_path = _locate_result(output_root, target_kind)
    result: dict[str, Any] | None = None
    artifact_error = launch_error
    if result_path is None and artifact_error is None:
        artifact_error = "Runner 未生成唯一 result.json"
    elif result_path is not None:
        try:
            result = _read_json_object(result_path)
        except BenchmarkV2Error as exc:
            artifact_error = str(exc)
    artifact_valid = result is not None and artifact_error is None
    target_passed = bool(result.get("passed")) if result else False
    return {
        "invocation": index,
        "round": round_number,
        "strategy": strategy,
        "runner_exit_code": exit_code,
        "runner_success": exit_code == 0,
        "artifact_valid": artifact_valid,
        "target_passed": target_passed,
        "duration_seconds": duration,
        "stdout": stdout,
        "stderr": stderr,
        "error": artifact_error,
        "runner_output_root": str(output_root),
        "result_path": str(result_path) if result_path else None,
        "result": result,
    }


def _locate_result(output_root: Path, target_kind: str) -> Path | None:
    if target_kind == "suite":
        pattern = "suites/*/*/result.json"
    else:
        pattern = "*/*/result.json"
    candidates = sorted(
        path for path in output_root.glob(pattern) if path.is_file()
    )
    if len(candidates) != 1:
        return None
    return candidates[0]


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkV2Error(f"无法读取 Runner 结果 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise BenchmarkV2Error(f"Runner 结果必须是 JSON 对象: {path}")
    return value


def _aggregate_strategy(
    strategy: str,
    invocations: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    selected = [item for item in invocations if item.get("strategy") == strategy]
    valid = [
        item
        for item in selected
        if item.get("artifact_valid") and isinstance(item.get("result"), Mapping)
    ]
    rows: list[Mapping[str, Any]] = []
    suite_passes = 0
    for invocation in valid:
        result = invocation["result"]
        if result.get("passed"):
            suite_passes += 1
        cases = result.get("cases")
        if isinstance(cases, list) and cases:
            rows.extend(item for item in cases if isinstance(item, Mapping))
        else:
            rows.append(result)
    metrics: dict[str, list[float]] = {
        "first_correct_file_step": [],
        "invalid_read_count": [],
        "patch_size_bytes": [],
        "files_changed_count": [],
        "steps": [],
        "tool_calls": [],
        "agent_duration_seconds": [],
        "duration_seconds": [],
        "total_tokens": [],
    }
    tool_calls: Counter[str] = Counter()
    agent_completed = 0
    verification_passed = 0
    passed_cases = 0
    docker_failures = 0
    fallback_count = 0
    for row in rows:
        if row.get("passed"):
            passed_cases += 1
        if row.get("agent_completed") or _mapping(row.get("criteria")).get("agent_completed"):
            agent_completed += 1
        if row.get("verification_passed") or _mapping(row.get("criteria")).get("verification_passed"):
            verification_passed += 1
        normalized = read_result_metrics(row)
        metrics["first_correct_file_step"].extend(
            [float(normalized.first_correct_file_step)]
            if normalized.first_correct_file_step is not None
            else []
        )
        metrics["invalid_read_count"].append(float(normalized.invalid_read_count))
        metrics["patch_size_bytes"].append(float(normalized.patch_size_bytes))
        metrics["files_changed_count"].append(float(normalized.files_changed_count))
        trace = _mapping(row.get("trace"))
        steps = _number(row.get("steps")) or _number(trace.get("steps"))
        if steps:
            metrics["steps"].append(steps)
        calls = _mapping(row.get("tool_calls")) or _mapping(trace.get("tool_calls"))
        tool_calls.update({str(name): int(_number(value)) for name, value in calls.items()})
        metrics["tool_calls"].append(sum(_number(value) for value in calls.values()))
        metrics["agent_duration_seconds"].append(_number(row.get("agent_duration_seconds")))
        metrics["duration_seconds"].append(_number(row.get("duration_seconds")))
        usage = _mapping(row.get("usage")) or _mapping(trace.get("usage"))
        token_value = usage.get("total_tokens")
        if _is_number(token_value):
            metrics["total_tokens"].append(float(token_value))
        docker_failures += int(_number(row.get("docker_failure_count")))
        fallback_count += int(_number(row.get("fallback_count")))
    total_cases = len(rows)
    return {
        "strategy": strategy,
        "requested_invocations": len(selected),
        "completed_invocations": len(valid),
        "failed_invocations": len(selected) - len(valid),
        "runner_successes": sum(1 for item in selected if item.get("runner_success")),
        "suite_pass_rate": _rate(suite_passes, len(valid)),
        "case_success_rate": _rate(passed_cases, total_cases),
        "agent_completed": {"passed": agent_completed, "total": total_cases},
        "verification_passed": {"passed": verification_passed, "total": total_cases},
        "docker_failure_count": docker_failures,
        "fallback_count": fallback_count,
        "tool_calls_total": dict(sorted(tool_calls.items())),
        "metrics": {
            key: _describe(values) for key, values in metrics.items()
        },
        "raw_case_count": total_cases,
    }


def _describe(values: Iterable[float]) -> dict[str, Any]:
    normalized = [float(value) for value in values if _is_number(value)]
    if not normalized:
        return {"count": 0, "mean": None, "median": None, "min": None, "max": None}
    normalized.sort()
    return {
        "count": len(normalized),
        "mean": round(sum(normalized) / len(normalized), 4),
        "median": round(normalized[len(normalized) // 2], 4)
        if len(normalized) % 2
        else round((normalized[len(normalized) // 2 - 1] + normalized[len(normalized) // 2]) / 2, 4),
        "min": round(normalized[0], 4),
        "max": round(normalized[-1], 4),
    }


def _rate(numerator: int, denominator: int) -> dict[str, Any]:
    if denominator <= 0:
        return {"passed": numerator, "total": denominator, "rate": None, "percent": None}
    rate = numerator / denominator
    return {"passed": numerator, "total": denominator, "rate": round(rate, 6), "percent": round(rate * 100, 2)}


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Xi Benchmark v2：{report['target_kind']} `{report['target']}`",
        "",
        f"- 模式：`{report['mode']}`；执行后端：`{report['executor']}`；重复：{report['repeat']}",
        f"- 调用产物可读：{report['completed_invocations']}/{report['total_invocations']}",
        f"- 总体判定：{'通过' if report['passed'] else '失败'}",
        "",
        "指标来自 Trace 与最终 workspace，不读取模型自然语言总结来判断定位。",
        "`first_correct_file_step` 的定义是：首次成功的 search/read/apply_patch 事件明确命中 manifest 的正确路径；",
        "`patch_size_bytes` 是 fixture 与最终 workspace 的逐文件 unified diff UTF-8 字节数（含 diff 头）；",
        "`files_changed_count` 是最终快照发生变化的文件数，缓存文件已由 Runner 排除。",
        "",
        "## search / repo-map 汇总",
        "",
        "| 策略 | Case 成功率 | Suite 通过率 | 首次正确文件步骤 mean | 无效读取 | 补丁 bytes | 改动文件数 | 步骤 mean | 工具调用 mean | 总耗时 mean(s) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    summaries = _mapping(report.get("strategies_summary"))
    for strategy in report["strategies"]:
        summary = _mapping(summaries.get(strategy))
        metrics = _mapping(summary.get("metrics"))
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{strategy}`",
                    _format_rate(summary.get("case_success_rate")),
                    _format_rate(summary.get("suite_pass_rate")),
                    _format_stat(metrics.get("first_correct_file_step")),
                    _format_stat(metrics.get("invalid_read_count")),
                    _format_stat(metrics.get("patch_size_bytes")),
                    _format_stat(metrics.get("files_changed_count")),
                    _format_stat(metrics.get("steps")),
                    _format_stat(metrics.get("tool_calls")),
                    _format_stat(metrics.get("duration_seconds")),
                ]
            )
            + " |"
        )
    lines.extend(["", "## 调用明细", "", "| # | 轮次 | 策略 | Runner | 结果 | 产物/错误 |", "| ---: | ---: | --- | ---: | --- | --- |"])
    for item in report["invocations"]:
        lines.append(
            f"| {item['invocation']} | {item['round']} | `{item['strategy']}` | "
            f"{item['runner_exit_code'] if item['runner_exit_code'] is not None else '-'} | "
            f"{'通过' if item['target_passed'] and item['runner_success'] else '失败'} | "
            f"{_markdown_cell(item.get('result_path') or item.get('error') or '-')} |"
        )
    lines.extend([
        "",
        "> 这是固定评测集上的定位效率实验，不代表 Agent 的泛化能力；live 结果需单独运行并记录。",
        "",
    ])
    return "\n".join(lines)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(value: Any) -> float:
    return float(value) if _is_number(value) else 0.0


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _format_rate(value: Any) -> str:
    mapping = _mapping(value)
    percent = mapping.get("percent")
    return "-" if percent is None else f"{percent:.2f}% ({mapping.get('passed', 0)}/{mapping.get('total', 0)})"


def _format_stat(value: Any) -> str:
    mapping = _mapping(value)
    return _format_number(mapping.get("mean")) if mapping.get("count", 0) else "-"


def _format_number(value: Any) -> str:
    if not _is_number(value):
        return "-"
    numeric = float(value)
    return str(int(numeric)) if numeric.is_integer() else f"{numeric:.4f}".rstrip("0").rstrip(".")


def _markdown_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    raise SystemExit(main())
