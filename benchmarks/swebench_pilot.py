"""SWE-bench Lite Pilot orchestration and evaluator-summary import.

This module is deliberately a deep adapter around ``swebench_adapter``:
selection, reproducibility metadata, evaluator normalization, and report
archival live here; worktrees, Xi invocation, and patch extraction remain in
the existing Adapter.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
import time
from typing import Any, Mapping, Sequence
from uuid import uuid4

try:
    from .swebench_adapter import (
        DEFAULT_MODEL_NAME,
        SWEbenchAdapterError,
        SWEbenchInstance,
        load_instances,
        run_adapter,
    )
except ImportError:  # Direct ``python benchmarks/swebench_pilot.py`` execution.
    from swebench_adapter import (
        DEFAULT_MODEL_NAME,
        SWEbenchAdapterError,
        SWEbenchInstance,
        load_instances,
        run_adapter,
    )


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_ROOT = PROJECT_ROOT / ".xi" / "swebench-pilot"


class PilotError(RuntimeError):
    """Raised when Pilot selection or evaluator input is invalid."""


@dataclass(frozen=True, slots=True)
class Selection:
    """A deterministic, auditable subset of instances."""

    instances: tuple[SWEbenchInstance, ...]
    rule: str
    source_path: str
    data_revision: str | None
    data_date: str | None
    manifest_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "source_path": self.source_path,
            "data_revision": self.data_revision,
            "data_date": self.data_date,
            "selection_rule": self.rule,
            "manifest_source": self.manifest_source,
            "instance_ids": [item.instance_id for item in self.instances],
            "instances": [
                {
                    "instance_id": item.instance_id,
                    "repo": item.repo,
                    "base_commit": item.base_commit,
                    "fail_to_pass": list(item.fail_to_pass),
                    "pass_to_pass": list(item.pass_to_pass),
                }
                for item in self.instances
            ],
        }


@dataclass(frozen=True, slots=True)
class EvaluationSummary:
    """Normalized official-evaluator outcome partition."""

    evaluated: int
    resolved: int
    patch_apply_failures: int
    test_failures: int
    infra_failures: int
    per_instance: tuple[Mapping[str, Any], ...] = ()

    @property
    def resolved_rate(self) -> float:
        if self.evaluated <= 0:
            raise PilotError("evaluated 必须大于 0 才能计算 pilot_resolved_rate")
        return round(self.resolved / self.evaluated, 6)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "evaluated": self.evaluated,
            "resolved": self.resolved,
            "patch_apply_failures": self.patch_apply_failures,
            "test_failures": self.test_failures,
            "infra_failures": self.infra_failures,
            "per_instance": [dict(item) for item in self.per_instance],
        }


def select_instances(
    instances: Sequence[SWEbenchInstance],
    *,
    source_path: str | Path,
    instance_ids: Sequence[str] | None = None,
    limit: int | None = None,
    selection_manifest: str | Path | None = None,
    data_revision: str | None = None,
    data_date: str | None = None,
) -> Selection:
    """Select a stable subset; require an explicit rule to avoid full-split runs."""

    if instance_ids and selection_manifest is not None:
        raise PilotError("--instance-id 不能与 --selection-manifest 同时使用")
    if instance_ids and limit is not None:
        raise PilotError("--instance-id 不能与 --limit 同时使用")
    if not instance_ids and selection_manifest is None and limit is None:
        raise PilotError("必须显式提供 --instance-id、--selection-manifest 或 --limit")
    by_id = {item.instance_id: item for item in instances}
    if len(by_id) != len(instances):
        raise PilotError("输入实例包含重复 instance_id")

    manifest_source: str | None = None
    if selection_manifest is not None:
        manifest_path = Path(selection_manifest).expanduser().resolve()
        manifest_source = str(manifest_path)
        value = _read_json_object(manifest_path, "selection manifest")
        raw_ids = value.get("instance_ids")
        if not isinstance(raw_ids, list) or not raw_ids or any(
            not isinstance(item, str) or not item.strip() for item in raw_ids
        ):
            raise PilotError("selection manifest 的 instance_ids 必须是非空字符串数组")
        requested = [item.strip() for item in raw_ids]
        rule = "selection-manifest-order"
        if data_revision is None:
            data_revision = _optional_text(value.get("data_revision"))
        if data_date is None:
            data_date = _optional_text(value.get("data_date"))
    elif instance_ids:
        requested = [str(item).strip() for item in instance_ids]
        if any(not item for item in requested):
            raise PilotError("--instance-id 不能包含空值")
        if len(set(requested)) != len(requested):
            raise PilotError("--instance-id 不能重复")
        rule = "explicit-instance-id-order"
    else:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise PilotError("--limit 必须是正整数")
        requested = sorted(by_id)[:limit]
        if not requested:
            raise PilotError("选择结果为空")
        rule = f"lexicographic-instance-id-first-{limit}"

    unknown = [item for item in requested if item not in by_id]
    if unknown:
        raise PilotError("未知 instance_id: " + ", ".join(unknown))
    if len(set(requested)) != len(requested):
        raise PilotError("selection manifest 不能包含重复 instance_id")
    selected = tuple(by_id[item] for item in requested)
    if not selected:
        raise PilotError("选择结果为空")
    return Selection(
        instances=selected,
        rule=rule,
        source_path=str(Path(source_path).expanduser().resolve()),
        data_revision=_optional_text(data_revision),
        data_date=_optional_text(data_date),
        manifest_source=manifest_source,
    )


def validate_evaluation_summary(
    value: Mapping[str, Any],
    *,
    selected_ids: Sequence[str] | None = None,
) -> EvaluationSummary:
    """Validate the explicit normalized evaluator partition.

    The required counts form an exhaustive partition:
    ``evaluated = resolved + patch_apply_failures + test_failures + infra_failures``.
    """

    if value.get("schema_version") != 1:
        raise PilotError("evaluator summary 必须包含 schema_version=1")
    counts: dict[str, int] = {}
    for key in (
        "evaluated",
        "resolved",
        "patch_apply_failures",
        "test_failures",
        "infra_failures",
    ):
        raw = value.get(key)
        if key == "evaluated" and raw is None and "total" in value:
            raw = value.get("total")
        if key == "evaluated" and raw is not None and "total" in value and value.get("total") != raw:
            raise PilotError("evaluator summary 的 total 与 evaluated 不一致")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise PilotError(f"evaluator summary 的 {key} 必须是非负整数")
        counts[key] = raw
    if counts["evaluated"] <= 0:
        raise PilotError("evaluator summary 的 evaluated 必须大于 0")
    if counts["resolved"] > counts["evaluated"]:
        raise PilotError("resolved 不能大于 evaluated")
    if sum(counts[key] for key in ("resolved", "patch_apply_failures", "test_failures", "infra_failures")) != counts["evaluated"]:
        raise PilotError("evaluator summary 计数不一致：失败分类与 resolved 必须完整覆盖 evaluated")
    per_instance = value.get("per_instance", [])
    if not isinstance(per_instance, list):
        raise PilotError("per_instance 必须是数组")
    normalized_rows: list[Mapping[str, Any]] = []
    if per_instance:
        if selected_ids is None:
            raise PilotError("提供 per_instance 时必须有选择实例集合")
        seen: set[str] = set()
        allowed = set(selected_ids)
        status_counts = {"resolved": 0, "patch_apply_failure": 0, "test_failure": 0, "infra_failure": 0}
        for row in per_instance:
            if not isinstance(row, Mapping):
                raise PilotError("per_instance 每项必须是对象")
            instance_id = row.get("instance_id")
            status = row.get("status")
            if not isinstance(instance_id, str) or not instance_id.strip() or instance_id in seen:
                raise PilotError("per_instance 的 instance_id 缺失或重复")
            if instance_id not in allowed:
                raise PilotError(f"per_instance 包含未选择实例: {instance_id}")
            if status not in status_counts:
                raise PilotError(f"不支持的 per_instance status: {status}")
            seen.add(instance_id)
            status_counts[str(status)] += 1
            normalized_rows.append(dict(row))
        if len(normalized_rows) != counts["evaluated"]:
            raise PilotError("per_instance 数量必须等于 evaluated")
        expected = {
            "resolved": counts["resolved"],
            "patch_apply_failure": counts["patch_apply_failures"],
            "test_failure": counts["test_failures"],
            "infra_failure": counts["infra_failures"],
        }
        if status_counts != expected:
            raise PilotError("per_instance status 计数与汇总计数不一致")
    return EvaluationSummary(
        evaluated=counts["evaluated"],
        resolved=counts["resolved"],
        patch_apply_failures=counts["patch_apply_failures"],
        test_failures=counts["test_failures"],
        infra_failures=counts["infra_failures"],
        per_instance=tuple(normalized_rows),
    )


def run_pilot(
    *,
    instances_path: str | Path,
    repo_root: str | Path,
    output_root: str | Path,
    instance_ids: Sequence[str] | None = None,
    limit: int | None = None,
    selection_manifest: str | Path | None = None,
    data_revision: str | None = None,
    data_date: str | None = None,
    mode: str = "scripted",
    script: str | Path | None = None,
    repo_map: Mapping[str, str | Path] | None = None,
    executor: str = "local",
    docker_image: str | None = None,
    model_name_or_path: str = DEFAULT_MODEL_NAME,
    prompt_profile: str = "swebench-lite-v1",
    budget: str | None = None,
    max_steps: int = 20,
    max_duration_seconds: float = 300.0,
    keep_worktree: bool = False,
    evaluation_summary: str | Path | None = None,
) -> dict[str, Any]:
    """Run a selected Pilot and optionally import a normalized evaluator summary."""

    output_root_path = Path(output_root).expanduser().resolve()
    output_root_path.mkdir(parents=True, exist_ok=True)
    pilot_id = _new_id()
    pilot_dir = output_root_path / pilot_id
    pilot_dir.mkdir(parents=True, exist_ok=False)
    selection_path = pilot_dir / "selection.json"
    predictions_path = pilot_dir / "predictions.jsonl"
    report_path = pilot_dir / "pilot-report.json"
    markdown_path = pilot_dir / "pilot-report.md"
    predictions_path.touch()
    base_report = _base_report(
        pilot_id=pilot_id,
        instances_path=instances_path,
        mode=mode,
        executor=executor,
        model_name_or_path=model_name_or_path,
        prompt_profile=prompt_profile,
        budget=budget,
        data_revision=data_revision,
        data_date=data_date,
        artifacts={
            "run_directory": str(pilot_dir),
            "selection": str(selection_path),
            "predictions": str(predictions_path),
            "report": str(report_path),
            "markdown": str(markdown_path),
        },
    )
    started_at = time.monotonic()
    selection: Selection | None = None
    adapter_report: Mapping[str, Any] | None = None
    try:
        instances = load_instances(instances_path)
        selection = select_instances(
            instances,
            source_path=instances_path,
            instance_ids=instance_ids,
            limit=limit,
            selection_manifest=selection_manifest,
            data_revision=data_revision,
            data_date=data_date,
        )
        _write_json(selection_path, selection.to_dict())
        adapter_dir = pilot_dir / "adapter"
        adapter_report = run_adapter(
            instances=selection.instances,
            repo_root=repo_root,
            output_root=adapter_dir,
            mode=mode,
            script=script,
            repo_map=repo_map,
            executor=executor,
            docker_image=docker_image,
            model_name_or_path=model_name_or_path,
            max_steps=max_steps,
            max_duration_seconds=max_duration_seconds,
            keep_worktree=keep_worktree,
            instances_path=instances_path,
        )
        adapter_predictions = Path(adapter_report["artifacts"]["predictions"])
        shutil.copyfile(adapter_predictions, predictions_path)
        report = _merge_adapter_report(
            base_report,
            selection=selection,
            adapter_report=adapter_report,
            adapter_predictions=adapter_predictions,
        )
        if evaluation_summary is not None:
            report = _import_into_report(report, evaluation_summary, selected_ids=selection.instances)
    except (PilotError, SWEbenchAdapterError, OSError, json.JSONDecodeError) as exc:
        report = dict(base_report)
        if selection is not None:
            report["selection"] = selection.to_dict()
            report["selection_valid"] = True
        else:
            _write_json(
                selection_path,
                {
                    "schema_version": 1,
                    "source_path": str(Path(instances_path).expanduser().resolve()),
                    "selection_rule": None,
                    "instance_ids": [],
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
        if adapter_report is not None:
            report["adapter_report"] = adapter_report.get("artifacts", {}).get("report")
            report["attempted"] = adapter_report.get("attempted", 0)
            report["agent_completed"] = adapter_report.get("agent_completed", 0)
            report["nonempty_patches"] = adapter_report.get("nonempty_patches", 0)
            report["instances"] = adapter_report.get("instances", [])
        report.update(
            {
                "passed": False,
                "preparation_passed": bool(adapter_report and adapter_report.get("passed")),
                "evaluation_status": "invalid" if evaluation_summary else "not_run",
                "error": f"{type(exc).__name__}: {exc}",
                "failure_categories": {
                    "selection": 1 if selection is None else 0,
                    "adapter": 1 if adapter_report is None and selection is not None else 0,
                    "evaluator": 1 if evaluation_summary and adapter_report is not None else 0,
                    "infra": 0,
                    "agent": 0,
                    "empty_patch": 0,
                    "patch_review_failure": 0,
                },
            }
        )
    report["duration_seconds"] = round(time.monotonic() - started_at, 3)
    _write_json(report_path, report)
    markdown_path.write_text(_render_markdown(report), encoding="utf-8", newline="\n")
    return report


def import_evaluation_summary(
    report_path: str | Path,
    summary_path: str | Path,
) -> dict[str, Any]:
    """Import and persist a validated evaluator summary into an existing Pilot report."""

    path = Path(report_path).expanduser().resolve()
    report = _read_json_object(path, "pilot report")
    selected_ids = _selected_ids_from_report(report)
    try:
        summary_value = _read_json_object(Path(summary_path).expanduser().resolve(), "evaluator summary")
        report = _import_into_report(report, summary_value, selected_ids=selected_ids)
    except (PilotError, OSError, json.JSONDecodeError) as exc:
        report["passed"] = False
        report["evaluation_status"] = "invalid"
        report["evaluation_summary"] = None
        report["evaluation_summary_source"] = None
        report["evaluated"] = None
        report["resolved"] = None
        report["pilot_resolved_rate"] = None
        report["evaluation_error"] = f"{type(exc).__name__}: {exc}"
        categories = dict(report.get("failure_categories", {}))
        categories["evaluator"] = 1
        report["failure_categories"] = categories
        _write_json(path, report)
        markdown_path = path.with_name("pilot-report.md")
        markdown_path.write_text(_render_markdown(report), encoding="utf-8", newline="\n")
        raise
    _write_json(path, report)
    markdown_path = path.with_name("pilot-report.md")
    markdown_path.write_text(_render_markdown(report), encoding="utf-8", newline="\n")
    return report


def _import_into_report(
    report: Mapping[str, Any],
    summary_source: str | Path | Mapping[str, Any],
    *,
    selected_ids: Sequence[str] | Sequence[SWEbenchInstance] | None,
) -> dict[str, Any]:
    if isinstance(summary_source, Mapping):
        value = summary_source
        source_name = None
    else:
        source_path = Path(summary_source).expanduser().resolve()
        value = _read_json_object(source_path, "evaluator summary")
        source_name = str(source_path)
    normalized_ids = [
        item.instance_id if isinstance(item, SWEbenchInstance) else str(item)
        for item in (selected_ids or [])
    ]
    summary = validate_evaluation_summary(value, selected_ids=normalized_ids)
    updated = dict(report)
    updated.update(
        {
            "evaluation_status": "imported",
            "evaluation_summary_source": source_name,
            "evaluation_summary": summary.to_dict(),
            "evaluated": summary.evaluated,
            "resolved": summary.resolved,
            "pilot_resolved_rate": summary.resolved_rate,
            "passed": bool(report.get("preparation_passed", report.get("passed", False))),
        }
    )
    return updated


def _merge_adapter_report(
    base_report: Mapping[str, Any],
    *,
    selection: Selection,
    adapter_report: Mapping[str, Any],
    adapter_predictions: Path,
) -> dict[str, Any]:
    adapter_passed = bool(adapter_report.get("passed"))
    categories = {
        "selection": 0,
        "adapter": 0 if adapter_passed else 1,
        "evaluator": 0,
        "infra": sum(
            1
            for item in adapter_report.get("instances", [])
            if isinstance(item, Mapping) and item.get("failure_category") == "infra_failure"
        ),
        "agent": sum(
            1
            for item in adapter_report.get("instances", [])
            if isinstance(item, Mapping) and item.get("failure_category") == "agent_failure"
        ),
        "empty_patch": sum(
            1
            for item in adapter_report.get("instances", [])
            if isinstance(item, Mapping) and item.get("failure_category") == "empty_patch"
        ),
        "patch_review_failure": sum(
            1
            for item in adapter_report.get("instances", [])
            if isinstance(item, Mapping)
            and item.get("failure_category") == "patch_review_failure"
        ),
    }
    updated = dict(base_report)
    updated.update(
        {
            "selection": selection.to_dict(),
            "selection_valid": True,
            "selection_rule": selection.rule,
            "data_revision": selection.data_revision,
            "data_date": selection.data_date,
            "preparation_passed": adapter_passed,
            "passed": adapter_passed,
            "evaluation_status": "not_run",
            "adapter_report": adapter_report.get("artifacts", {}).get("report"),
            "adapter_predictions": str(adapter_predictions),
            "attempted": adapter_report.get("attempted", 0),
            "agent_completed": adapter_report.get("agent_completed", 0),
            "nonempty_patches": adapter_report.get("nonempty_patches", 0),
            "failure_categories": categories,
            "instances": adapter_report.get("instances", []),
        }
    )
    return updated


def _base_report(
    *,
    pilot_id: str,
    instances_path: str | Path,
    mode: str,
    executor: str,
    model_name_or_path: str,
    prompt_profile: str,
    budget: str | None,
    data_revision: str | None,
    data_date: str | None,
    artifacts: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "pilot_id": pilot_id,
        "mode": mode,
        "executor": executor,
        "model_name_or_path": model_name_or_path,
        "prompt_profile": prompt_profile,
        "budget": budget,
        "instances_source": str(Path(instances_path).expanduser().resolve()),
        "data_revision": _optional_text(data_revision),
        "data_date": _optional_text(data_date),
        "selection_valid": False,
        "preparation_passed": False,
        "passed": False,
        "evaluation_status": "not_run",
        "pilot_resolved_rate": None,
        "evaluated": None,
        "resolved": None,
        "attempted": 0,
        "agent_completed": 0,
        "nonempty_patches": 0,
        "failure_categories": {"selection": 0, "adapter": 0, "evaluator": 0, "infra": 0, "agent": 0, "empty_patch": 0, "patch_review_failure": 0},
        "instances": [],
        "artifacts": dict(artifacts),
        "constraints": {
            "third_party_data_downloaded": False,
            "official_evaluator_auto_run": False,
            "selection_requires_explicit_rule": True,
        },
    }


def _selected_ids_from_report(report: Mapping[str, Any]) -> list[str]:
    selection = report.get("selection")
    if isinstance(selection, Mapping):
        values = selection.get("instance_ids")
        if isinstance(values, list) and all(isinstance(value, str) for value in values):
            return list(values)
    values = report.get("instances")
    if isinstance(values, list):
        return [str(item.get("instance_id")) for item in values if isinstance(item, Mapping) and item.get("instance_id")]
    return []


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise PilotError(f"{label} 不存在: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PilotError(f"无法读取 {label} {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PilotError(f"{label} 必须是 JSON 对象: {path}")
    return value


def _optional_text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _new_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:8]


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# SWE-bench Lite Pilot v1",
        "",
        f"- Pilot：`{report.get('pilot_id', '-')}`；模式：`{report.get('mode', '-')}`；执行器：`{report.get('executor', '-')}`",
        f"- 选择有效：{report.get('selection_valid')}；准备通过：{report.get('preparation_passed')}；总体：{report.get('passed')}",
        f"- evaluation_status：`{report.get('evaluation_status')}`",
        f"- pilot_resolved_rate：{report.get('pilot_resolved_rate') if report.get('pilot_resolved_rate') is not None else '未计算'}",
        "",
        "| instance_id | attempted | agent | patch bytes | empty | failure | trace |",
        "| --- | --- | --- | ---: | --- | --- | --- |",
    ]
    for item in report.get("instances", []):
        if not isinstance(item, Mapping):
            continue
        lines.append(
            f"| `{item.get('instance_id', '-')}` | {item.get('attempted')} | {item.get('agent_completed')} | "
            f"{item.get('patch_bytes', 0)} | {item.get('patch_empty')} | "
            f"{_cell(item.get('error') or item.get('failure_category') or '-')} | {_cell(item.get('trace') or '-')} |"
        )
    lines.extend(
        [
            "",
            "失败分类：" + json.dumps(report.get("failure_categories", {}), ensure_ascii=False),
            "",
            "> Pilot 只负责固定选择、Adapter 编排和 evaluator summary 归档；未导入 summary 时不猜测 resolved rate。",
            "",
        ]
    )
    return "\n".join(lines)


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SWE-bench Lite Pilot 编排器")
    parser.add_argument("--instances", required=True, help="SWE-bench 风格 JSONL")
    parser.add_argument("--repo-root", required=True, help="本地 checkout 根目录")
    parser.add_argument("--repo-map", help="repo slug 到本地路径的 JSON 映射")
    parser.add_argument("--selection-manifest", help="固定 selection.json/manifest")
    parser.add_argument("--instance-id", action="append", help="显式实例 ID，可重复")
    parser.add_argument("--limit", type=int, help="按 instance_id 排序后选择前 N 个")
    parser.add_argument("--data-revision", help="数据集/HF revision 或固定提交")
    parser.add_argument("--data-date", help="数据抓取/冻结日期")
    parser.add_argument("--mode", choices=("scripted", "live"), default="scripted")
    parser.add_argument("--script", help="ScriptedModel JSON/JSONL 响应文件")
    parser.add_argument("--executor", choices=("local", "docker"), default="local")
    parser.add_argument("--docker-image")
    parser.add_argument("--model-name-or-path", default=DEFAULT_MODEL_NAME)
    parser.add_argument("--prompt-profile", default="swebench-lite-v1")
    parser.add_argument("--budget")
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--max-duration", type=float, default=300.0)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--keep-worktree", action="store_true")
    parser.add_argument("--evaluation-summary", help="归一化 evaluator summary JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.mode == "live":
        print("警告：live Pilot 会调用真实模型并可能产生 API 费用。", file=sys.stderr)
    repo_map: dict[str, str] = {}
    if args.repo_map:
        try:
            value = _read_json_object(Path(args.repo_map).expanduser().resolve(), "repo map")
            repo_map = {str(key): str(path) for key, path in value.items()}
        except PilotError as exc:
            parser.error(str(exc))
    try:
        report = run_pilot(
            instances_path=args.instances,
            repo_root=args.repo_root,
            output_root=args.output_root,
            instance_ids=args.instance_id,
            limit=args.limit,
            selection_manifest=args.selection_manifest,
            data_revision=args.data_revision,
            data_date=args.data_date,
            mode=args.mode,
            script=args.script,
            repo_map=repo_map,
            executor=args.executor,
            docker_image=args.docker_image,
            model_name_or_path=args.model_name_or_path,
            prompt_profile=args.prompt_profile,
            budget=args.budget,
            max_steps=args.max_steps,
            max_duration_seconds=args.max_duration,
            keep_worktree=args.keep_worktree,
            evaluation_summary=args.evaluation_summary,
        )
    except (PilotError, SWEbenchAdapterError, OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    status = "PASS" if report.get("passed") else "FAIL"
    print(
        f"[{status}] SWE-bench Pilot {report.get('attempted', 0)} attempted; "
        f"evaluation_status={report.get('evaluation_status')} "
        f"pilot_resolved_rate={report.get('pilot_resolved_rate')}"
    )
    print(f"selection: {report['artifacts']['selection']}")
    print(f"predictions: {report['artifacts']['predictions']}")
    print(f"pilot report: {report['artifacts']['report']}")
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
