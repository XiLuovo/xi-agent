"""Context-building strategies for repository tasks."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover - import cycle guard
    from .repomap import MapSelection


# Limit local file discovery separately from the rendered map budget.
DEFAULT_MAX_FILES = 4_000


class ContextBuilder(Protocol):
    def build(self, task: str, workspace: Path) -> str:
        ...


@dataclass(frozen=True, slots=True)
class Experience:
    """一次 Run 注入的既往经验。

    经验是**线索不是事实**：它来自较早的任务，代码可能已经变了。因此注入文本
    自带一句「使用前用当前代码或测试核实」，并在 ``run_started`` 里记录来源与
    sha256，使「这次运行看到过哪份经验」可审计、可复现。

    只有显式传入 ``--experience`` 时才会出现；默认关闭，以免污染既有基线。
    """

    text: str
    source: str
    sha256: str

    @classmethod
    def from_path(cls, path: str | Path) -> "Experience":
        target = Path(path).expanduser().resolve()
        if not target.is_file():
            raise ValueError(f"经验文件不存在: {target}")
        try:
            raw = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(f"无法读取经验文件 {target}: {exc}") from exc
        text = raw.strip()
        if not text:
            raise ValueError(f"经验文件为空: {target}")
        return cls(
            text=text,
            source=str(target),
            sha256=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        )

    def render(self) -> str:
        return (
            "<system-reminder>\n"
            "以下经验来自同一仓库中较早的任务，只是线索不是事实；"
            "使用前必须用当前代码或测试核实，冲突时以当前代码为准。\n"
            f"经验来源：{self.source}（sha256 {self.sha256[:12]}）\n\n"
            f"{self.text}\n"
            "</system-reminder>"
        )

    def metadata(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "sha256": self.sha256,
            "chars": len(self.text),
        }


class SearchContextBuilder:
    """Build a compact system context and let the agent search on demand.

    Capability Gating v1: task understanding no longer lives in prompt
    keywords. The guidance is neutral about intent — the model may answer
    directly or use read-only tools as needed — while side effects stay under
    the runtime Capability Gate (see ``xi.capability``), not under string
    matching here.
    """

    strategy = "search"

    def __init__(
        self,
        *,
        max_instruction_chars: int = 12_000,
    ) -> None:
        self.max_instruction_chars = max_instruction_chars

    def build(self, task: str, workspace: Path) -> str:
        instructions = _load_instructions(workspace, self.max_instruction_chars)
        guidance = (
            "你是 Xi，一个在受限工作区内工作的 Python Coding Agent。"
            "如果任务是一个问题或解释请求，直接给出完整、清晰的答案，不必使用工具；"
            "如果需要了解工作区，可以先用只读工具搜索并读取相关代码。"
            "只有当用户明确要求修改项目时才产生副作用：先用 apply_patch 修改，"
            "再运行任务要求的测试；未经授权的修改请求会被拒绝。"
            "只通过提供的工具访问工作区，不要臆测文件内容。完成后给出简洁总结。"
        )
        if instructions:
            guidance += f"\n\n工作区规则（AGENTS.md）：\n{instructions}"
        if task:
            guidance += f"\n\n当前任务：{task}"
        return guidance


class RepoMapContextBuilder:
    """Build a bounded, deterministic repository map before model execution.

    The map is deliberately an index rather than a source-code dump. It lists
    safe workspace files and extracts lightweight module symbols from common
    source formats. Symlinks are never followed or read.
    """

    strategy = "repo-map"

    def __init__(
        self,
        *,
        max_instruction_chars: int = 12_000,
        max_map_chars: int = 16_000,
        max_files: int = DEFAULT_MAX_FILES,
        max_depth: int = 8,
        max_symbols_per_file: int = 20,
        max_source_bytes: int = 256_000,
    ) -> None:
        self.max_instruction_chars = max(0, int(max_instruction_chars))
        self.max_map_chars = max(512, int(max_map_chars))
        self.max_files = max(1, int(max_files))
        self.max_depth = max(0, int(max_depth))
        self.max_symbols_per_file = max(1, int(max_symbols_per_file))
        self.max_source_bytes = max(1_024, int(max_source_bytes))

    def build(self, task: str, workspace: Path) -> str:
        workspace = Path(workspace).expanduser().resolve()
        instructions = _load_instructions(workspace, self.max_instruction_chars)
        repository_map = _build_repository_map(
            workspace,
            max_chars=self.max_map_chars,
            max_files=self.max_files,
            max_depth=self.max_depth,
            max_symbols_per_file=self.max_symbols_per_file,
            max_source_bytes=self.max_source_bytes,
        )
        guidance = (
            "你是 Xi，一个在受限工作区内工作的 Python Coding Agent。"
            "下面的仓库地图仅用于定位，可能因预算而截断；修改前仍需用工具读取真实文件。"
            "结合地图理解模块和调用关系，再用 apply_patch 修改并运行任务要求的测试。"
            "只通过提供的工具访问工作区，不要臆测未读取的实现。完成后给出简洁总结。"
        )
        if instructions:
            guidance += f"\n\n工作区规则（AGENTS.md）：\n{instructions}"
        guidance += f"\n\n仓库地图（确定性、受限摘要）：\n{repository_map}"
        if task:
            guidance += f"\n\n当前任务：{task}"
        return guidance


class RepoGraphContextBuilder:
    """Build a dependency-ranked repository map before model execution.

    Unlike ``RepoMapContextBuilder``, which lists files and symbols in
    traversal order, this builder resolves Python imports into a graph, ranks
    files and definitions by task-biased relevance, and fills the character
    budget in rank order.

    Provenance: the architecture (symbol index, dependency-graph ranking,
    budgeted selection) comes from Aider's repo map; see
    ``docs/design/repo-graph-v1.md`` section 2.

    Two honest boundaries, both recorded in the returned selection:

    * The graph layer is Python-only. Other languages contribute no edges.
    * Identifier matching is ASCII, so a task written entirely in another
      script personalizes nothing and the ranking degrades to static
      centrality -- no better than the plain symbol map.
    """

    strategy = "repo-graph"

    def __init__(
        self,
        *,
        max_instruction_chars: int = 12_000,
        max_map_chars: int = 16_000,
        max_files: int = DEFAULT_MAX_FILES,
        max_depth: int = 8,
        max_symbols_per_file: int = 20,
        max_source_bytes: int = 256_000,
        max_parsed_files: int = 2_000,
        max_build_seconds: float = 5.0,
    ) -> None:
        self.max_instruction_chars = max(0, int(max_instruction_chars))
        self.max_map_chars = max(512, int(max_map_chars))
        self.max_files = max(1, int(max_files))
        self.max_depth = max(0, int(max_depth))
        self.max_symbols_per_file = max(1, int(max_symbols_per_file))
        self.max_source_bytes = max(1_024, int(max_source_bytes))
        self.max_parsed_files = max(1, int(max_parsed_files))
        self.max_build_seconds = max(0.0, float(max_build_seconds))
        # Imported lazily: repomap depends on this module's file-walk seams, so
        # a module-level import would be circular.
        from .repomap import ParseCache

        self._cache = ParseCache()
        self._last_selection: MapSelection | None = None
        self._last_full_ranking: tuple[tuple[str, float], ...] = ()

    @property
    def last_selection(self) -> MapSelection | None:
        """The most recent build's audit record, for Trace payloads."""

        return self._last_selection

    @property
    def last_full_ranking(self) -> tuple[tuple[str, float], ...]:
        """The complete file ranking, untruncated.

        ``MapSelection.files_ranked`` is deliberately capped so a Trace stays a
        reasonable size. Offline evaluation needs the whole ordering to tell a
        low rank apart from an absent one, so it is kept here rather than
        widening the Trace payload for every run.
        """

        return self._last_full_ranking

    def build(self, task: str, workspace: Path) -> str:
        workspace = Path(workspace).expanduser().resolve()
        instructions = _load_instructions(workspace, self.max_instruction_chars)
        repository_map, selection, full_ranking = self._build_map(task, workspace)
        self._last_selection = selection
        self._last_full_ranking = full_ranking

        guidance = (
            "你是 Xi，一个在受限工作区内工作的 Python Coding Agent。"
            "下面的仓库地图按依赖关系与当前任务的相关性排序，越靠前越可能相关，"
            "但排序只是启发式，不代表正确答案；修改前仍需用工具读取真实文件。"
            "地图可能因预算截断，未列出的文件仍然存在，可用搜索工具查找。"
            "只通过提供的工具访问工作区，不要臆测未读取的实现。完成后给出简洁总结。"
        )
        if instructions:
            guidance += f"\n\n工作区规则（AGENTS.md）：\n{instructions}"
        guidance += f"\n\n仓库地图（依赖排序、受限摘要）：\n{repository_map}"
        if task:
            guidance += f"\n\n当前任务：{task}"
        return guidance

    def _build_map(
        self,
        task: str,
        workspace: Path,
    ) -> tuple[str, MapSelection, tuple[tuple[str, float], ...]]:
        from .repomap import (
            MapSelection,
            build_import_graph,
            rank_graph,
            select_map_entries,
        )

        graph = build_import_graph(
            workspace,
            max_files=self.max_files,
            max_depth=self.max_depth,
            max_source_bytes=self.max_source_bytes,
            max_parsed_files=self.max_parsed_files,
            max_build_seconds=self.max_build_seconds,
            cache=self._cache,
        )
        if not graph.nodes:
            # No Python files: fall back to the plain symbol map rather than
            # emitting an empty graph-shaped map.
            fallback = _build_repository_map(
                workspace,
                max_chars=self.max_map_chars,
                max_files=self.max_files,
                max_depth=self.max_depth,
                max_symbols_per_file=self.max_symbols_per_file,
                max_source_bytes=self.max_source_bytes,
            )
            return (
                fallback,
                MapSelection.degraded_for(
                    graph,
                    budget_chars=self.max_map_chars,
                    used_chars=len(fallback),
                    reason="no_python_files",
                ),
                (),
            )

        ranked = rank_graph(graph, task=task)
        rendered, selection = select_map_entries(
            graph,
            ranked,
            budget_chars=self.max_map_chars,
        )
        return rendered, selection, ranked.files


_IGNORED_DIRECTORY_NAMES = {
    ".xi",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "node_modules",
    "site-packages",
}

_SENSITIVE_FILE_NAMES = {
    ".env",
    "credentials",
    "credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "secrets",
    "secrets.json",
}

_SENSITIVE_SUFFIXES = {
    ".der",
    ".jks",
    ".key",
    ".keystore",
    ".p12",
    ".pem",
    ".pfx",
}

_SENSITIVE_NAME_PATTERN = re.compile(
    r"(?:^|[._-])(?:"
    r"secrets?|credentials?|passwords?|passwd|private[_-]?keys?|"
    r"api[_-]?keys?|access[_-]?tokens?|refresh[_-]?tokens?"
    r")(?:[._-]|$)",
    re.IGNORECASE,
)

_GENERIC_SYMBOL_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".js": (
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
    ),
    ".jsx": (
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
    ),
    ".ts": (
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("type", re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
    ),
    ".tsx": (
        ("function", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("class", re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
        ("type", re.compile(r"^\s*(?:export\s+)?(?:interface|type|enum)\s+([A-Za-z_$][\w$]*)", re.MULTILINE)),
    ),
    ".go": (
        ("func", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", re.MULTILINE)),
        ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b", re.MULTILINE)),
    ),
    ".rs": (
        ("fn", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)", re.MULTILINE)),
        ("type", re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)", re.MULTILINE)),
    ),
    ".java": (
        ("type", re.compile(r"^\s*(?:public\s+|protected\s+|private\s+|abstract\s+|final\s+)*(?:class|interface|enum|record)\s+([A-Za-z_]\w*)", re.MULTILINE)),
    ),
    ".cs": (
        ("type", re.compile(r"^\s*(?:public\s+|protected\s+|private\s+|internal\s+|abstract\s+|sealed\s+|static\s+|partial\s+)*(?:class|interface|enum|record|struct)\s+([A-Za-z_]\w*)", re.MULTILINE)),
    ),
}


def _build_repository_map(
    workspace: Path,
    *,
    max_chars: int,
    max_files: int,
    max_depth: int,
    max_symbols_per_file: int,
    max_source_bytes: int,
) -> str:
    files, files_truncated = _collect_repository_files(
        workspace,
        max_files=max_files,
        max_depth=max_depth,
    )
    tree_lines = _render_file_tree(files)
    if files_truncated:
        tree_lines.append("- …（达到文件数量上限，后续路径已省略）")
    if not tree_lines:
        tree_lines.append("- （未发现可索引文件）")

    symbol_lines: list[str] = []
    for relative in files:
        symbols = _extract_symbols(
            workspace / relative,
            max_symbols=max_symbols_per_file,
            max_source_bytes=max_source_bytes,
        )
        if not symbols:
            continue
        symbol_lines.append(f"- {relative.as_posix()}")
        symbol_lines.extend(f"  - {symbol}" for symbol in symbols)
    if not symbol_lines:
        symbol_lines.append("- （未发现可提取的模块符号）")

    header_chars = len("文件树：\n\n\n模块符号：\n")
    content_budget = max(max_chars - header_chars, 1)
    tree_budget = max(content_budget * 2 // 5, 1)
    symbol_budget = max(content_budget - tree_budget, 1)
    tree = _clip_block("\n".join(tree_lines), tree_budget)
    symbols = _clip_block("\n".join(symbol_lines), symbol_budget)
    return _clip_block(f"文件树：\n{tree}\n\n模块符号：\n{symbols}", max_chars)


def _collect_repository_files(
    workspace: Path,
    *,
    max_files: int,
    max_depth: int,
) -> tuple[list[Path], bool]:
    files: list[Path] = []

    for root, directory_names, file_names in os.walk(
        workspace,
        topdown=True,
        onerror=lambda _error: None,
        followlinks=False,
    ):
        root_path = Path(root)
        try:
            relative_root = root_path.relative_to(workspace)
        except ValueError:
            directory_names[:] = []
            continue
        depth = 0 if relative_root == Path(".") else len(relative_root.parts)
        if depth >= max_depth:
            directory_names[:] = []
        else:
            directory_names[:] = sorted(
                (
                    name
                    for name in directory_names
                    if not _skip_directory(root_path / name)
                ),
                key=_sort_key,
            )

        for name in sorted(file_names, key=_sort_key):
            path = root_path / name
            if _skip_file(path):
                continue
            try:
                relative = path.relative_to(workspace)
            except ValueError:
                continue
            files.append(relative)
            if len(files) > max_files:
                return files[:max_files], True

    files.sort(key=lambda path: _sort_key(path.as_posix()))
    return files, False


def _skip_directory(path: Path) -> bool:
    name = path.name.casefold()
    return (
        name.startswith(".")
        or name in _IGNORED_DIRECTORY_NAMES
        or name in _SENSITIVE_FILE_NAMES
        or _SENSITIVE_NAME_PATTERN.search(name) is not None
        or path.is_symlink()
    )


def _skip_file(path: Path) -> bool:
    name = path.name.casefold()
    return (
        name.startswith(".")
        or path.is_symlink()
        or name in _SENSITIVE_FILE_NAMES
        or path.suffix.casefold() in _SENSITIVE_SUFFIXES
        or _SENSITIVE_NAME_PATTERN.search(name) is not None
    )


def _render_file_tree(files: list[Path]) -> list[str]:
    lines: list[str] = []
    seen_directories: set[tuple[str, ...]] = set()
    for relative in files:
        parts = relative.parts
        for index, directory in enumerate(parts[:-1]):
            key = tuple(parts[: index + 1])
            if key in seen_directories:
                continue
            seen_directories.add(key)
            lines.append(f"{'  ' * index}- {directory}/")
        lines.append(f"{'  ' * (len(parts) - 1)}- {parts[-1]}")
    return lines


def _extract_symbols(
    path: Path,
    *,
    max_symbols: int,
    max_source_bytes: int,
) -> list[str]:
    suffix = path.suffix.casefold()
    if suffix != ".py" and suffix not in _GENERIC_SYMBOL_PATTERNS:
        return []
    source = _read_source(path, max_source_bytes)
    if source is None:
        return []
    if suffix == ".py":
        return _extract_python_symbols(source, max_symbols)
    return _extract_generic_symbols(source, suffix, max_symbols)


def _read_source(path: Path, max_source_bytes: int) -> str | None:
    if path.is_symlink():
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read(max_source_bytes + 1)
    except OSError:
        return None
    if len(data) > max_source_bytes or b"\x00" in data:
        return None
    return data.decode("utf-8", errors="replace")


def _extract_python_symbols(source: str, limit: int) -> list[str]:
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return []

    imports: list[str] = []
    declarations: list[str] = []
    for node in module.body:
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            imports.append(prefix + (node.module or ""))
        elif isinstance(node, ast.ClassDef):
            bases = [name for base in node.bases if (name := _dotted_name(base))]
            suffix = f"({', '.join(bases)})" if bases else ""
            declarations.append(f"class {node.name}{suffix}")
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    declarations.append(_python_function_symbol(child, owner=node.name))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            declarations.append(_python_function_symbol(node))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            declarations.extend(f"constant {name}" for name in _assigned_constants(node))

    result: list[str] = []
    unique_imports = list(dict.fromkeys(value for value in imports if value))
    if unique_imports:
        shown = unique_imports[:8]
        import_text = ", ".join(shown)
        if len(unique_imports) > len(shown):
            import_text += ", …"
        result.append(f"imports: {import_text}")
    result.extend(declarations)
    if len(result) > limit:
        return [*result[:limit], "…（符号已截断）"]
    return result


def _python_function_symbol(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    owner: str | None = None,
) -> str:
    arguments: list[str] = []
    arguments.extend(argument.arg for argument in node.args.posonlyargs)
    arguments.extend(argument.arg for argument in node.args.args)
    if node.args.vararg is not None:
        arguments.append(f"*{node.args.vararg.arg}")
    elif node.args.kwonlyargs:
        arguments.append("*")
    arguments.extend(argument.arg for argument in node.args.kwonlyargs)
    if node.args.kwarg is not None:
        arguments.append(f"**{node.args.kwarg.arg}")
    qualified_name = f"{owner}.{node.name}" if owner else node.name
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {qualified_name}({', '.join(arguments)})"


def _assigned_constants(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    result: list[str] = []
    for target in targets:
        if isinstance(target, ast.Name) and target.id.isupper():
            result.append(target.id)
    return result


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


def _extract_generic_symbols(source: str, suffix: str, limit: int) -> list[str]:
    matches: list[tuple[int, str]] = []
    for kind, pattern in _GENERIC_SYMBOL_PATTERNS.get(suffix, ()):
        for match in pattern.finditer(source):
            matches.append((match.start(), f"{kind} {match.group(1)}"))
    matches.sort(key=lambda item: (item[0], item[1]))
    symbols = list(dict.fromkeys(value for _position, value in matches))
    if len(symbols) > limit:
        return [*symbols[:limit], "…（符号已截断）"]
    return symbols


def collect_repository_files(
    workspace: Path,
    *,
    max_files: int,
    max_depth: int,
) -> tuple[list[Path], bool]:
    """Public seam over the shared repository walk.

    ``repomap`` needs the exact same readable-file set as the symbol map, so
    the skip rules stay defined in one place.
    """

    return _collect_repository_files(
        workspace,
        max_files=max_files,
        max_depth=max_depth,
    )


def read_source(path: Path, max_source_bytes: int) -> str | None:
    """Public seam over the shared bounded source reader."""

    return _read_source(path, max_source_bytes)


def sort_key(value: str) -> tuple[str, str]:
    """Public seam over the shared deterministic sort key."""

    return _sort_key(value)


def _clip_block(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    marker = "\n…（已按字符预算截断）"
    if limit <= len(marker):
        return value[:limit]
    prefix = value[: limit - len(marker)]
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    return prefix + marker


def _sort_key(value: str) -> tuple[str, str]:
    return value.casefold(), value


def _load_instructions(workspace: Path, limit: int) -> str:
    levels: list[Path] = []
    current = workspace
    while True:
        levels.append(current)
        if current.parent == current:
            break
        current = current.parent
    chunks: list[str] = []
    remaining = limit
    if remaining <= 0:
        return ""
    for directory in reversed(levels):
        override = directory / "AGENTS.override.md"
        standard = directory / "AGENTS.md"
        if not override.is_symlink() and override.is_file():
            path = override
        elif not standard.is_symlink() and standard.is_file():
            path = standard
        else:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        chunks.append(f"[{path.name}]\n{text[:remaining]}")
        remaining -= len(text)
        if remaining <= 0:
            break
    return "\n\n".join(chunks)


__all__ = [
    "DEFAULT_MAX_FILES",
    "ContextBuilder",
    "Experience",
    "SearchContextBuilder",
    "RepoMapContextBuilder",
    "RepoGraphContextBuilder",
]
