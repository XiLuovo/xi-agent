"""Budgeted static import navigation shared by the CLI and runtime tool."""

from __future__ import annotations

from pathlib import Path
from threading import RLock

from .context import DEFAULT_MAX_FILES
from .repomap import MapSelection, ParseCache, build_import_graph, rank_graph, select_map_entries
from .syntax import source_language


class RepositoryNavigator:
    """Keep the parse cache local to one workspace; re-rank for every query."""

    def __init__(self, workspace: Path, *, max_files: int = DEFAULT_MAX_FILES) -> None:
        self.workspace = workspace.expanduser().resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("workspace must be a directory")
        if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
            raise ValueError("max_files must be positive")
        self.max_files = max_files
        self._cache = ParseCache()
        self._lock = RLock()

    def query(self, task: str, *, budget_chars: int = 16_000) -> dict[str, object]:
        with self._lock:
            return self._query(task, budget_chars=budget_chars)

    def _query(self, task: str, *, budget_chars: int) -> dict[str, object]:
        if not isinstance(task, str) or not task.strip():
            raise ValueError("task must not be empty")
        if isinstance(budget_chars, bool) or not isinstance(budget_chars, int) or budget_chars < 512:
            raise ValueError("budget_chars must be at least 512")
        limits = {
            "max_files": self.max_files,
            "max_depth": 8,
            "max_source_bytes": 256_000,
            "max_parsed_files": 2_000,
            "max_build_seconds": 5.0,
        }
        graph = build_import_graph(self.workspace, cache=self._cache, **limits)
        if graph.nodes:
            ranked = rank_graph(graph, task=task)
            rendered, selection = select_map_entries(graph, ranked, budget_chars=budget_chars)
            if len(rendered) > budget_chars:
                raise ValueError("the minimum map entry exceeds --budget-chars; increase it")
        else:
            rendered = ""
            selection = MapSelection.degraded_for(
                graph, budget_chars=budget_chars, used_chars=0, reason="no_supported_files",
            )
        diagnostics = selection.to_dict()
        # Candidate paths belong only in the budgeted map, not in diagnostics.
        diagnostics.pop("files_ranked")
        diagnostics.pop("skeleton_files")
        diagnostics.update(
            python_files=sum(source_language(path) == "python" for path in graph.nodes),
            source_files=len(graph.nodes), parsed_files=graph.parsed_files, limits=limits,
        )
        return {
            "schema_version": 1,
            "scope": "python_imports" if graph.languages == ("python",) else "static_imports",
            "map": rendered,
            "diagnostics": diagnostics,
        }
