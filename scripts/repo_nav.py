"""Read-only, local repository navigation without starting the Xi agent.

Run this script by absolute path from any working directory. The existing AST,
ranking and selection implementations remain the single source of truth.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from xi.context import DEFAULT_MAX_FILES
from xi.navigation import RepositoryNavigator
from xi.syntax import ParserUnavailable


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _budget_chars(value: str) -> int:
    number = int(value)
    if number < 512:
        raise argparse.ArgumentTypeError("must be at least 512 characters")
    return number


def _task_text(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("task must not be empty")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace", required=True, type=Path, help="Repository directory to inspect"
    )
    parser.add_argument("--task", required=True, type=_task_text)
    parser.add_argument(
        "--budget-chars",
        type=_budget_chars,
        default=16_000,
        help="Character budget for map text, excluding JSON and diagnostics",
    )
    parser.add_argument(
        "--max-files",
        type=_positive_int,
        default=DEFAULT_MAX_FILES,
        help="Maximum files to scan before building the static import graph",
    )
    args = parser.parse_args(argv)

    try:
        workspace = args.workspace.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        parser.error(f"cannot resolve workspace: {exc}")
    if not workspace.is_dir():
        parser.error("workspace must be a directory")

    try:
        result = RepositoryNavigator(workspace, max_files=args.max_files).query(
            args.task, budget_chars=args.budget_chars,
        )
    except (ValueError, ParserUnavailable) as exc:
        parser.error(str(exc))
    # ASCII JSON also round-trips on Windows consoles with legacy encodings;
    # the map's budget measures decoded text, not JSON escape sequences.
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
