"""Dependency-aware repository graph primitives.

This module owns the first stage of the ``repo-graph`` context strategy: it
turns Python imports and relative JavaScript/TypeScript imports into a
deterministic, auditable graph over workspace files.

Provenance: the overall idea of ranking a repository map by a dependency graph
and selecting the most relevant parts inside a budget comes from Aider's repo
map (see ``docs/design/repo-graph-v1.md`` section 2). This module is an
independent implementation using Tree-sitter syntax facts.

Scope boundaries that callers may rely on:

* Only imports that resolve to a file inside the scanned workspace become
  edges. Standard library and third party imports are dropped on purpose,
  because otherwise ubiquitous modules such as ``decimal`` dominate every
  ranking.
* Edges are ``referencer -> definer``. Rank therefore flows towards the code
  that other code depends on.
* Import edges are facts that can be re-derived from the source. This module
  never claims to build a call graph.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
import posixpath
import re
import time

from .context import (
    collect_repository_files,
    read_source,
    sort_key,
)
from .syntax import ImportRef, ParsedModule, parse_source, parser_identity, parser_metadata, source_language

__all__ = [
    "ImportEdge",
    "ImportGraph",
    "ModuleIndex",
    "ParseCache",
    "ParsedModule",
    "MapSelection",
    "RankedMap",
    "build_import_graph",
    "build_module_index",
    "rank_graph",
    "select_map_entries",
]

# Directory names that commonly hold an importable package root, so that
# ``src/foo/bar.py`` is registered as both ``foo.bar`` and ``src.foo.bar``.
_SOURCE_ROOT_NAMES = ("src", "lib")

_IMPORT_EDGE_WEIGHT = 1.0

# Rank flows referencer -> definer. A weaker edge in the opposite direction is
# required, not optional: without it, two files imported once by the same
# module are structurally symmetric and can never be separated. See
# docs/design/repo-graph-v1.md section 7.1 for the measured numbers.
_BACK_EDGE_WEIGHT = 0.25

# Personalization weights (SPEC 7.3). The floor must stay non-zero so isolated
# nodes keep a defined rank and dangling mass has somewhere to go.
_PERSONALIZATION_PATH = 3.0
_PERSONALIZATION_SYMBOL = 2.0
_PERSONALIZATION_FLOOR = 0.05

_TASK_MATCH_SYMBOL_BOOST = 1.5

# Fixed so that identical inputs produce byte-identical output.
_DAMPING = 0.85
# The residual shrinks by roughly the damping factor per iteration regardless
# of graph size, so the bound follows from the tolerance rather than from node
# count: log(eps / delta0) / log(d) is about 142 for the worst-case delta0 of
# 1.0. Measured: 111 iterations on the 5-node fixture, 70 on Xi's own 59-node
# graph. A graph that still has not converged is reported, not silently capped.
_MAX_ITERATIONS = 200
_CONVERGENCE_EPSILON = 1e-10
_SCORE_PRECISION = 12

# Shortest file stem that may match task text on its own, so that a task
# mentioning "test" does not personalize every test_*.py file.
_MIN_STEM_MATCH_LENGTH = 4

# Symbol matching needs the same noise control as reference edges (SPEC 6.4).
# Without it, a long problem statement mentioning `data`, `table` or `u`
# personalizes a fifth of a real repository, the bias vector goes nearly
# uniform, and ranking collapses back to static centrality.
_MIN_SYMBOL_MATCH_LENGTH = 3
_MAX_DEFINERS_PER_SYMBOL = 3

# The skeleton is the rank-ordered path list that always survives clipping, so
# the model still knows the repository's shape when the symbol budget runs out.
_SKELETON_FILES = 40
_SKELETON_BUDGET_RATIO = 0.25

_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True, slots=True)
class ImportEdge:
    """A resolved ``referencer -> definer`` edge."""

    source: str
    target: str
    symbol: str | None
    weight: float = _IMPORT_EDGE_WEIGHT


@dataclass(frozen=True, slots=True)
class ModuleIndex:
    """Dotted module name -> workspace-relative path.

    ``ambiguous`` records names claimed by more than one file. The winner is
    the lexicographically first path so the index stays deterministic; the
    conflict is counted rather than silently dropped.
    """

    modules: dict[str, str] = field(default_factory=dict)
    packages: dict[str, str] = field(default_factory=dict)
    ambiguous: tuple[str, ...] = ()

    def lookup(self, dotted: str) -> str | None:
        return self.modules.get(dotted) or self.packages.get(dotted)


@dataclass(frozen=True, slots=True)
class ImportGraph:
    """Deterministic static import graph over supported workspace source files."""

    nodes: tuple[str, ...]
    edges: tuple[ImportEdge, ...]
    modules: tuple[ParsedModule, ...] = ()
    unresolved_imports: int = 0
    ambiguous_module_names: int = 0
    parse_failures: int = 0
    parsed_files: int = 0
    degraded: bool = False
    degrade_reason: str | None = None
    languages: tuple[str, ...] = ()
    parser: dict[str, object] = field(default_factory=dict)
    syntax_errors: int = 0


@dataclass(frozen=True, slots=True)
class RankedMap:
    """Deterministic relevance ranking over files and symbol definitions.

    ``files`` and ``symbols`` are ordered by descending score, with ties broken
    on path (then symbol name) so the ordering never depends on float
    accumulation order.

    A score expresses "given this task, how much does the rest of the
    repository depend on this", not correctness. Section 7.2 of the SPEC
    records a measured case where the structurally highest-ranked file is the
    wrong one.
    """

    files: tuple[tuple[str, float], ...]
    symbols: tuple[tuple[str, str, float], ...]
    personalization: tuple[tuple[str, float], ...]
    iterations: int
    converged: bool
    personalized_files: int = 0

    @property
    def has_task_signal(self) -> bool:
        """Whether any file was biased above the floor by the task text.

        When this is false the ranking is a static property of the repository:
        every node sits at the floor, so the result is the same for any task.
        Callers should record it, because a ranking with no task signal has no
        advantage over the plain symbol map and should not be presented as one.
        """

        return self.personalized_files > 0

    def top_files(self, limit: int) -> tuple[str, ...]:
        return tuple(path for path, _score in self.files[:limit])


@dataclass(frozen=True, slots=True)
class MapSelection:
    """What a map build actually included, and what it dropped.

    This is the audit record for the strategy: it answers "which files and
    symbols reached the model, in what order, and how much budget did that
    take" without duplicating the rendered map, which the Trace already holds
    inside ``model_requested.messages``.
    """

    strategy: str
    files_ranked: tuple[tuple[str, float], ...]
    skeleton_files: tuple[str, ...]
    symbols_included: int
    symbols_dropped: int
    budget_chars: int
    used_chars: int
    import_edges: int
    reference_edges: int
    unresolved_imports: int
    ambiguous_module_names: int
    parse_failures: int
    personalized_files: int
    rank_iterations: int
    rank_converged: bool
    degraded: bool
    degrade_reason: str | None
    languages: tuple[str, ...] = ()
    parser: dict[str, object] = field(default_factory=dict)
    syntax_errors: int = 0

    @property
    def has_task_signal(self) -> bool:
        return self.personalized_files > 0

    @classmethod
    def degraded_for(
        cls,
        graph: ImportGraph,
        *,
        budget_chars: int,
        used_chars: int,
        reason: str,
    ) -> MapSelection:
        """Record a build that fell back to the plain symbol map.

        A graph-level reason takes precedence over the caller's, because a
        parse or wall-clock budget overrun explains the fallback better than
        the symptom the caller observed.
        """

        return cls(
            strategy="repo-graph",
            files_ranked=(),
            skeleton_files=(),
            symbols_included=0,
            symbols_dropped=0,
            budget_chars=budget_chars,
            used_chars=used_chars,
            import_edges=len(graph.edges),
            reference_edges=0,
            unresolved_imports=graph.unresolved_imports,
            ambiguous_module_names=graph.ambiguous_module_names,
            parse_failures=graph.parse_failures,
            personalized_files=0,
            rank_iterations=0,
            rank_converged=False,
            degraded=True,
            degrade_reason=graph.degrade_reason or reason,
            languages=graph.languages,
            parser=dict(graph.parser),
            syntax_errors=graph.syntax_errors,
        )

    def to_dict(self) -> dict[str, object]:
        """Trace-ready payload. ``files_ranked`` is already truncated."""

        return {
            "strategy": self.strategy,
            "files_ranked": [[path, score] for path, score in self.files_ranked],
            "skeleton_files": list(self.skeleton_files),
            "symbols_included": self.symbols_included,
            "symbols_dropped": self.symbols_dropped,
            "budget_chars": self.budget_chars,
            "used_chars": self.used_chars,
            "import_edges": self.import_edges,
            "reference_edges": self.reference_edges,
            "unresolved_imports": self.unresolved_imports,
            "ambiguous_module_names": self.ambiguous_module_names,
            "parse_failures": self.parse_failures,
            "personalized_files": self.personalized_files,
            "has_task_signal": self.has_task_signal,
            "rank_iterations": self.rank_iterations,
            "rank_converged": self.rank_converged,
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "languages": list(self.languages),
            "parser": dict(self.parser),
            "syntax_errors": self.syntax_errors,
        }


class ParseCache:
    """Parse results keyed by workspace path, file version and parser identity.

    A full AST pass over a large checkout is far too slow to repeat on every
    run, and the key must not be the path alone: fixtures and worktrees reuse
    paths across runs while the content changes.
    """

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[tuple[str, int, int, str], ParsedModule] = {}

    def get(
        self,
        workspace: Path,
        relative: str,
        *,
        max_source_bytes: int,
    ) -> ParsedModule | None:
        """Return the parse result, using the cache when the file is unchanged.

        Returns ``None`` when the file cannot be stat'ed or read at all, which
        the caller treats as "not indexable" rather than as a parse failure.
        """

        path = workspace / relative
        try:
            stat = path.stat()
        except OSError:
            return None
        if stat.st_size > max_source_bytes:
            return None
        language = source_language(relative)
        if language is None:
            return None
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size, parser_identity(language))
        cached = self._entries.get(key)
        if cached is not None:
            return cached
        source = read_source(path, max_source_bytes)
        if source is None:
            return None
        parsed = parse_source(relative, source)
        self._entries[key] = parsed
        return parsed

    def __len__(self) -> int:
        return len(self._entries)


def parse_python_module(relative_path: str, source: str) -> ParsedModule:
    """Compatibility entry point backed by the shared Tree-sitter parser."""
    return parse_source(relative_path, source, language="python")


def build_module_index(python_files: list[str]) -> ModuleIndex:
    """Map dotted module names to workspace-relative paths.

    Registration follows SPEC 6.1: ``foo/bar.py`` becomes ``foo.bar``,
    ``foo/bar/__init__.py`` becomes the package ``foo.bar``, and files under a
    source root are registered both with and without that prefix so that both
    ``src`` layouts and flat layouts resolve.
    """

    modules: dict[str, str] = {}
    packages: dict[str, str] = {}
    ambiguous: set[str] = set()

    for relative in sorted(python_files, key=sort_key):
        parts = tuple(Path(relative).parts)
        if not parts:
            continue
        is_package = parts[-1] == "__init__.py"
        stem_parts = parts[:-1] if is_package else (*parts[:-1], parts[-1][:-3])
        if not stem_parts:
            continue
        target = packages if is_package else modules
        for candidate in _dotted_candidates(stem_parts):
            existing = target.get(candidate)
            if existing is None:
                target[candidate] = relative
            elif existing != relative:
                ambiguous.add(candidate)

    return ModuleIndex(
        modules=modules,
        packages=packages,
        ambiguous=tuple(sorted(ambiguous, key=sort_key)),
    )


def _dotted_candidates(stem_parts: tuple[str, ...]) -> list[str]:
    """Return the dotted names a file should be registered under.

    Files below a recognised source root get a second, prefix-stripped name so
    ``src/foo/bar.py`` resolves for ``import foo.bar`` as well as
    ``import src.foo.bar``.
    """

    candidates = [".".join(stem_parts)]
    if len(stem_parts) > 1 and stem_parts[0] in _SOURCE_ROOT_NAMES:
        stripped = ".".join(stem_parts[1:])
        if stripped:
            candidates.append(stripped)
    return candidates


def resolve_import(
    reference: ImportRef,
    *,
    importer: str,
    index: ModuleIndex,
) -> str | None:
    """Resolve one import to a workspace-relative path, or ``None``.

    ``None`` means the import does not name a file inside the scanned
    workspace: standard library, third party, or simply unresolvable. Those are
    dropped from the graph by design (SPEC 6.2).
    """

    if reference.level > 0:
        return _resolve_relative(reference, importer=importer, index=index)
    return _resolve_absolute(reference, index=index)


def _resolve_relative(
    reference: ImportRef,
    *,
    importer: str,
    index: ModuleIndex,
) -> str | None:
    importer_parts = tuple(Path(importer).parts)
    package_parts = importer_parts[:-1]
    if importer_parts and importer_parts[-1] == "__init__.py":
        package_parts = importer_parts[:-1]
    # level 1 means "this package"; each extra level walks one package up.
    ascend = reference.level - 1
    if ascend > len(package_parts):
        return None
    base_parts = package_parts[: len(package_parts) - ascend] if ascend else package_parts
    base = ".".join(base_parts)

    if reference.module:
        dotted = f"{base}.{reference.module}" if base else reference.module
    else:
        dotted = base
    if not dotted:
        return None
    return _resolve_with_attribute(dotted, reference.name, index)


def _resolve_absolute(reference: ImportRef, *, index: ModuleIndex) -> str | None:
    module = reference.module
    if not module:
        return None
    if reference.name is not None or reference.star:
        return _resolve_with_attribute(module, reference.name, index)
    # Plain ``import foo.bar``: try the full path, then its parent package.
    resolved = index.lookup(module)
    if resolved is not None:
        return resolved
    if "." in module:
        return index.lookup(module.rsplit(".", 1)[0])
    return None


def _resolve_with_attribute(
    dotted: str,
    name: str | None,
    index: ModuleIndex,
) -> str | None:
    """Resolve ``from <dotted> import <name>``.

    ``name`` may be a submodule or an attribute defined in the package, so the
    submodule is tried first and the package is the fallback (SPEC 6.2).
    """

    if name:
        submodule = index.lookup(f"{dotted}.{name}")
        if submodule is not None:
            return submodule
    return index.lookup(dotted)


def build_import_graph(
    workspace: Path,
    *,
    max_files: int = 240,
    max_depth: int = 8,
    max_source_bytes: int = 256_000,
    max_parsed_files: int = 2_000,
    max_build_seconds: float = 5.0,
    cache: ParseCache | None = None,
) -> ImportGraph:
    """Build the deterministic import graph for a workspace.

    Scanning reuses the existing repository walk, so the set of readable files
    is identical to the ``repo-map`` strategy: caches, virtual environments,
    hidden directories, sensitive names and symlinks stay excluded.

    Exceeding ``max_parsed_files`` or ``max_build_seconds`` degrades the graph
    instead of slowing down or truncating silently; the caller is expected to
    fall back to the plain symbol map and record the reason.
    """

    workspace = Path(workspace).expanduser().resolve()
    cache = cache if cache is not None else ParseCache()
    started = time.monotonic()

    files, _truncated = collect_repository_files(
        workspace,
        max_files=max_files,
        max_depth=max_depth,
    )
    source_files = [
        path.as_posix()
        for path in files
        if source_language(path) is not None
    ]
    python_files = [path for path in source_files if source_language(path) == "python"]
    index = build_module_index(python_files)
    languages = tuple(sorted({source_language(path) for path in source_files}))

    parsed: list[ParsedModule] = []
    parse_failures = 0
    degrade_reason: str | None = None
    for relative in source_files:
        if len(parsed) >= max_parsed_files:
            degrade_reason = "parse_budget_exceeded"
            break
        if time.monotonic() - started > max_build_seconds:
            degrade_reason = "wall_clock_exceeded"
            break
        module = cache.get(workspace, relative, max_source_bytes=max_source_bytes)
        if module is None:
            continue
        if module.parse_failed:
            parse_failures += 1
        parsed.append(module)

    edges, unresolved = _resolve_edges(parsed, index=index, source_files=frozenset(source_files))
    return ImportGraph(
        nodes=tuple(sorted(source_files, key=sort_key)),
        edges=edges,
        modules=tuple(sorted(parsed, key=lambda item: sort_key(item.relative_path))),
        unresolved_imports=unresolved,
        ambiguous_module_names=len(index.ambiguous),
        parse_failures=parse_failures,
        parsed_files=len(parsed),
        degraded=degrade_reason is not None,
        degrade_reason=degrade_reason,
        languages=languages,
        parser=parser_metadata(languages),
        syntax_errors=sum(module.syntax_errors for module in parsed),
    )


def _resolve_edges(
    parsed: list[ParsedModule],
    *,
    index: ModuleIndex,
    source_files: frozenset[str],
) -> tuple[tuple[ImportEdge, ...], int]:
    """Resolve every parsed import into deduplicated, sorted edges."""

    seen: dict[tuple[str, str, str | None], ImportEdge] = {}
    unresolved = 0
    for module in parsed:
        for reference in module.imports:
            if module.language == "python":
                target = resolve_import(reference, importer=module.relative_path, index=index)
            else:
                target = _resolve_ecmascript_import(reference.module, module.relative_path, source_files)
            if target is None:
                unresolved += 1
                continue
            if target == module.relative_path:
                # A module importing itself adds no information to the graph.
                continue
            symbol = None if reference.star else reference.name
            key = (module.relative_path, target, symbol)
            if key not in seen:
                seen[key] = ImportEdge(
                    source=module.relative_path,
                    target=target,
                    symbol=symbol,
                )
    ordered = tuple(
        seen[key]
        for key in sorted(
            seen,
            key=lambda item: (
                sort_key(item[0]),
                sort_key(item[1]),
                sort_key(item[2] or ""),
            ),
        )
    )
    return ordered, unresolved


def _resolve_ecmascript_import(specifier: str, importer: str, files: frozenset[str]) -> str | None:
    """Resolve relative source imports, without executing npm/tsconfig loaders."""
    if not specifier.startswith(("./", "../")):
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(importer), specifier))
    if target == ".." or target.startswith("../") or target.startswith("/"):
        return None
    is_code = lambda path: source_language(path) in {"javascript", "typescript", "tsx"}
    if target in files and is_code(target):
        return target
    suffix = posixpath.splitext(target)[1]
    substitutions = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
    if suffix in substitutions:
        candidates = [target[:-len(suffix)] + extension for extension in substitutions[suffix]]
    elif source_language(target) is not None or suffix in {".json", ".css", ".svg", ".png"}:
        candidates = []
    else:
        extensions = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
        if source_language(importer) == "javascript":
            extensions = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
        candidates = [target + extension for extension in extensions]
        candidates.extend(posixpath.join(target, "index" + extension) for extension in extensions)
    return next((path for path in candidates if path in files and is_code(path)), None)


def _task_tokens(task: str) -> tuple[set[str], str]:
    """Return lowercased identifiers in the task plus its normalized text.

    Paths are matched against the normalized text rather than the token set so
    that ``src/xi/context.py`` can match as a whole.
    """

    normalized = task.replace("\\", "/").casefold()
    tokens = {match.group(0).casefold() for match in _IDENTIFIER_PATTERN.finditer(task)}
    return tokens, normalized


def _path_matches_task(relative: str, tokens: set[str], normalized_task: str) -> bool:
    """Whether the task text names this file.

    Three shapes count: the full relative path, the bare file name, and the
    stem on its own. The stem needs a minimum length so that a task mentioning
    a common word does not personalize unrelated files.
    """

    lowered = relative.casefold()
    if lowered in normalized_task:
        return True
    name = Path(relative).name.casefold()
    if name in normalized_task:
        return True
    stem = Path(relative).stem.casefold()
    return len(stem) >= _MIN_STEM_MATCH_LENGTH and stem in tokens


def _build_personalization(graph: ImportGraph, *, task: str) -> dict[str, float]:
    """Build the task-relevance bias for personalized PageRank (SPEC 7.3).

    This is the only place task information enters the ranking. Without it the
    ranking would be a static property of the repository and would return the
    same answer for every task, which is exactly what the plain symbol map
    already does.
    """

    tokens, normalized = _task_tokens(task)
    defined_by_path = {module.relative_path: module.defined for module in graph.modules}
    discriminative = _discriminative_symbols(defined_by_path, tokens)

    weights: dict[str, float] = {}
    for node in graph.nodes:
        weight = _PERSONALIZATION_FLOOR
        if _path_matches_task(node, tokens, normalized):
            weight += _PERSONALIZATION_PATH
        if any(name in discriminative for name in defined_by_path.get(node, ())):
            weight += _PERSONALIZATION_SYMBOL
        weights[node] = weight
    return weights


def _discriminative_symbols(
    defined_by_path: Mapping[str, tuple[str, ...]],
    tokens: set[str],
) -> frozenset[str]:
    """Task-mentioned symbols that actually narrow the search.

    A name defined in many files carries no locating signal: matching it says
    only "this repository uses that word". Very short names are dropped for the
    same reason -- a statement containing ``u`` or ``a`` must not personalize
    every file that happens to define them.
    """

    counts: dict[str, int] = {}
    for names in defined_by_path.values():
        for name in names:
            if len(name) < _MIN_SYMBOL_MATCH_LENGTH:
                continue
            if name.casefold() not in tokens:
                continue
            counts[name] = counts.get(name, 0) + 1
    return frozenset(
        name
        for name, count in counts.items()
        if count <= _MAX_DEFINERS_PER_SYMBOL
    )


def _adjacency(
    graph: ImportGraph,
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Collapse symbol-level edges into a weighted file graph with back edges.

    Multiple imports between the same pair of files accumulate, so a module
    importing three names from another is a stronger edge than one importing a
    single name.
    """

    outgoing: dict[str, dict[str, float]] = {node: {} for node in graph.nodes}
    for edge in graph.edges:
        if edge.source not in outgoing or edge.target not in outgoing:
            continue
        forward = outgoing[edge.source]
        forward[edge.target] = forward.get(edge.target, 0.0) + edge.weight
        backward = outgoing[edge.target]
        backward[edge.source] = backward.get(edge.source, 0.0) + _BACK_EDGE_WEIGHT

    totals = {node: sum(targets.values()) for node, targets in outgoing.items()}
    return outgoing, totals


def _power_iteration(
    nodes: tuple[str, ...],
    outgoing: dict[str, dict[str, float]],
    totals: dict[str, float],
    personalization: dict[str, float],
) -> tuple[dict[str, float], int, bool]:
    """Run personalized PageRank to convergence.

    Dangling mass is redistributed through the personalization vector rather
    than uniformly; a uniform spread would dilute exactly the task signal the
    ranking exists to propagate.
    """

    total_weight = sum(personalization.values())
    if not nodes or total_weight <= 0.0:
        return {node: 0.0 for node in nodes}, 0, True

    bias = {node: personalization[node] / total_weight for node in nodes}
    ranks = dict(bias)
    incoming: dict[str, list[tuple[str, float]]] = {node: [] for node in nodes}
    for source in nodes:
        share_total = totals[source]
        if share_total <= 0.0:
            continue
        for target, weight in outgoing[source].items():
            incoming[target].append((source, weight / share_total))
    for node in nodes:
        incoming[node].sort(key=lambda item: sort_key(item[0]))
    dangling = tuple(node for node in nodes if totals[node] <= 0.0)

    iterations = 0
    converged = False
    for iterations in range(1, _MAX_ITERATIONS + 1):
        dangling_mass = sum(ranks[node] for node in dangling)
        updated: dict[str, float] = {}
        for node in nodes:
            inflow = sum(ranks[source] * share for source, share in incoming[node])
            updated[node] = (1.0 - _DAMPING) * bias[node] + _DAMPING * (
                inflow + dangling_mass * bias[node]
            )
        norm = sum(updated.values())
        if norm > 0.0:
            updated = {node: value / norm for node, value in updated.items()}
        delta = max(abs(updated[node] - ranks[node]) for node in nodes)
        ranks = updated
        if delta < _CONVERGENCE_EPSILON:
            converged = True
            break
    return ranks, iterations, converged


def _ordered_scores(scores: dict[str, float]) -> tuple[tuple[str, float], ...]:
    """Sort by rounded score, then path.

    Rounding before sorting is load-bearing: raw float accumulation order can
    differ between runs, which would make the ranking non-reproducible and
    break Replay and Benchmark comparability.
    """

    rounded = {key: round(value, _SCORE_PRECISION) for key, value in scores.items()}
    return tuple(
        (key, rounded[key])
        for key in sorted(rounded, key=lambda item: (-rounded[item], sort_key(item)))
    )


def _symbol_scores(
    graph: ImportGraph,
    ranks: dict[str, float],
    *,
    task_tokens: set[str],
) -> tuple[tuple[str, str, float], ...]:
    """Score every definition owned by a ranked file.

    Deviation from SPEC 7.6, deliberate: the SPEC describes inflow only, which
    would score every never-imported definition at zero and make leaf files
    invisible even when they rank highly. Each definition therefore starts from
    its owning file's rank and gains the inflow attributable to it, so files are
    grouped by relevance while imported symbols lead within a file.
    """

    scores: dict[tuple[str, str], float] = {}
    for module in graph.modules:
        owner_rank = ranks.get(module.relative_path, 0.0)
        for name in module.defined:
            scores[(module.relative_path, name)] = owner_rank

    for edge in graph.edges:
        if edge.symbol is None:
            continue
        key = (edge.target, edge.symbol)
        if key not in scores:
            # Imported name that is not a module-level definition (a re-export,
            # or a name defined inside a conditional block).
            continue
        scores[key] += ranks.get(edge.source, 0.0)

    boosted = {
        key: value * (_TASK_MATCH_SYMBOL_BOOST if key[1].casefold() in task_tokens else 1.0)
        for key, value in scores.items()
    }
    rounded = {key: round(value, _SCORE_PRECISION) for key, value in boosted.items()}
    return tuple(
        (path, name, rounded[(path, name)])
        for path, name in sorted(
            rounded,
            key=lambda item: (-rounded[item], sort_key(item[0]), sort_key(item[1])),
        )
    )


def rank_graph(graph: ImportGraph, *, task: str) -> RankedMap:
    """Rank files and symbol definitions by task-biased relevance.

    Determinism is a hard requirement here, not a nicety: Replay and the
    Benchmark comparison both assume the same workspace and task produce the
    same map. Node order, damping, iteration bounds and score rounding are all
    fixed (SPEC 7.5).
    """

    personalization = _build_personalization(graph, task=task)
    outgoing, totals = _adjacency(graph)
    ranks, iterations, converged = _power_iteration(
        graph.nodes,
        outgoing,
        totals,
        personalization,
    )
    task_tokens, _normalized = _task_tokens(task)
    return RankedMap(
        files=_ordered_scores(ranks),
        symbols=_symbol_scores(graph, ranks, task_tokens=task_tokens),
        personalization=_ordered_scores(personalization),
        iterations=iterations,
        converged=converged,
        personalized_files=sum(
            1 for weight in personalization.values() if weight > _PERSONALIZATION_FLOOR
        ),
    )


def _render_entries(
    skeleton: tuple[str, ...],
    grouped: dict[str, list[str]],
    rank_order: tuple[str, ...],
) -> str:
    """Render files in rank order with their selected symbols nested.

    Grouping by file is a presentation choice; the ordering is what carries the
    ranking. A skeleton file with no selected symbols still appears as a bare
    path so its existence is known, and a file pulled in by a high-ranking
    symbol appears at its own rank position rather than at the end.
    """

    shown = set(skeleton) | set(grouped)
    lines: list[str] = ["文件与符号（按相关性排序）："]
    for path in rank_order:
        if path not in shown:
            continue
        lines.append(f"- {path}")
        lines.extend(f"  - {symbol}" for symbol in grouped.get(path, ()))
    return "\n".join(lines)


def select_map_entries(
    graph: ImportGraph,
    ranked: RankedMap,
    *,
    budget_chars: int,
    measure: Callable[[str], int] = len,
    skeleton_files: int = _SKELETON_FILES,
) -> tuple[str, MapSelection]:
    """Fill the budget greedily in rank order (SPEC 8.2).

    Replaces the fixed tree/symbol split, where clipping happened on a string
    already assembled in traversal order and therefore dropped whatever sorted
    last rather than whatever mattered least.

    ``measure`` defaults to character count. It is injectable so a real
    tokenizer can replace it later without touching the selection logic; that
    does not make the current budget a token budget.
    """

    rank_order = tuple(path for path, _score in ranked.files)
    skeleton = ranked.top_files(skeleton_files)
    grouped: dict[str, list[str]] = {}
    rendered = _render_entries(skeleton, grouped, rank_order)

    # The skeleton is protected, but it must not consume the whole budget on a
    # large repository, or no symbol would ever be included.
    skeleton_cap = max(int(budget_chars * _SKELETON_BUDGET_RATIO), 1)
    while measure(rendered) > skeleton_cap and len(skeleton) > 1:
        skeleton = skeleton[:-1]
        rendered = _render_entries(skeleton, grouped, rank_order)

    # Symbols are not restricted to skeleton files: a high-ranking symbol pulls
    # its file into the map. Otherwise the skeleton size would cap coverage
    # even with budget left over.
    included = 0
    dropped = 0
    locations = {
        (module.relative_path, symbol.name): symbol.location
        for module in graph.modules for symbol in module.symbols if symbol.owner is None
    }
    for path, symbol, _score in ranked.symbols:
        candidate_group = grouped.setdefault(path, [])
        location = locations.get((path, symbol))
        candidate_group.append(f"{symbol} [{location}]" if location else symbol)
        candidate = _render_entries(skeleton, grouped, rank_order)
        if measure(candidate) > budget_chars:
            candidate_group.pop()
            if not candidate_group:
                grouped.pop(path)
            dropped += 1
            continue
        rendered = candidate
        included += 1

    selection = MapSelection(
        strategy="repo-graph",
        files_ranked=ranked.files[:skeleton_files],
        skeleton_files=skeleton,
        symbols_included=included,
        symbols_dropped=dropped,
        budget_chars=budget_chars,
        used_chars=measure(rendered),
        import_edges=len(graph.edges),
        reference_edges=0,
        unresolved_imports=graph.unresolved_imports,
        ambiguous_module_names=graph.ambiguous_module_names,
        parse_failures=graph.parse_failures,
        personalized_files=ranked.personalized_files,
        rank_iterations=ranked.iterations,
        rank_converged=ranked.converged,
        degraded=graph.degraded,
        degrade_reason=graph.degrade_reason,
        languages=graph.languages,
        parser=dict(graph.parser),
        syntax_errors=graph.syntax_errors,
    )
    return rendered, selection
