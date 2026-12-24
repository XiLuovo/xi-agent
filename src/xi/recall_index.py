"""SQLite FTS5 trigram index for recall (M3).

The index is derived, never a source of truth.  It stores one row per
canonical Trace entry, keyed by the trace path, and can be rebuilt at any time
with :meth:`RecallIndex.sync_trace_file`.

Design choices:

* FTS5 ``trigram`` is the primary tokenizer because it supports substring
  matching for unsegmented Chinese text; ``unicode61`` would treat a whole
  Chinese paragraph as one token.
* Queries whose terms are all shorter than three characters (for example a
  two-character Chinese query) fall back to ``LIKE``; a trigram token cannot
  represent a two-character substring.
* The index is local to a workspace and lives under the memory root, not inside
  the repository by default.  Cross-session search is an explicit CLI action,
  not a model tool scope.
"""

from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
import time
from pathlib import Path
from typing import Iterable, Sequence

from .events import Event
from .memory import resolve_memory_dir, workspace_identity
from .recall import (
    MAX_ENTRIES,
    MAX_HITS,
    MAX_TOTAL_CHARS,
    QueryTerms,
    RecallEntry,
    RecallSearch,
    canonical_entries,
    canonical_entry,
    parse_query,
    search,
)


MAX_CANDIDATES = 20_000
INDEX_FILENAME = "index.db"


class RecallIndexError(RuntimeError):
    """The derived index could not be opened, read or written."""


def default_index_path(workspace: str | Path) -> Path:
    return (
        resolve_memory_dir(workspace)
        / workspace_identity(workspace)
        / INDEX_FILENAME
    )


class RecallIndex:
    """FTS5-backed candidate retrieval with the M1b scorer as final judge."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        index_path: str | Path | None = None,
        max_entries: int = MAX_ENTRIES,
    ) -> None:
        self.workspace = Path(workspace).expanduser().resolve()
        self.path = (
            Path(index_path).expanduser().resolve()
            if index_path is not None
            else default_index_path(self.workspace)
        )
        self.max_entries = max_entries
        self.error = ""
        self.available = False
        self._conn: sqlite3.Connection | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=5.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recall_traces (
                    trace TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    entries INTEGER NOT NULL,
                    truncated INTEGER NOT NULL,
                    indexed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS recall_entries USING fts5(
                    event_id UNINDEXED,
                    trace UNINDEXED,
                    event_type UNINDEXED,
                    step UNINDEXED,
                    role UNINDEXED,
                    group_no UNINDEXED,
                    observed UNINDEXED,
                    content_hash UNINDEXED,
                    order_no UNINDEXED,
                    text,
                    tokenize='trigram'
                )
                """
            )
            self._conn = conn
            self.available = True
        except (OSError, sqlite3.Error) as exc:
            self.error = str(exc)
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "RecallIndex":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def sync_trace_file(
        self,
        trace_path: str | Path,
        *,
        force: bool = False,
    ) -> dict[str, object]:
        """Index one JSONL trace if its mtime/size changed.

        The file is streamed; the index does not retain the whole trace in
        memory.  ``truncated`` is true when ``max_entries`` was reached.
        """

        if self._conn is None:
            raise RecallIndexError(self.error or "索引不可用")
        path = Path(trace_path).expanduser().resolve()
        try:
            stat = path.stat()
        except OSError as exc:
            raise RecallIndexError(f"读取 trace 失败: {exc}") from exc
        trace_key = str(path)
        row = self._conn.execute(
            "SELECT mtime_ns, size, entries, truncated FROM recall_traces "
            "WHERE trace = ?",
            (trace_key,),
        ).fetchone()
        if (
            not force
            and row is not None
            and int(row[0]) == stat.st_mtime_ns
            and int(row[1]) == stat.st_size
        ):
            return {
                "trace": trace_key,
                "indexed": False,
                "entries": int(row[2]),
                "truncated": bool(row[3]),
            }

        entries: list[RecallEntry] = []
        truncated = False
        order = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line_number, line in enumerate(handle, 1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        event = Event.from_dict(json.loads(stripped))
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        raise RecallIndexError(
                            f"trace 第 {line_number} 行无法解析: {exc}"
                        ) from exc
                    entry = canonical_entry(event, order=order)
                    if entry is None:
                        continue
                    entries.append(entry)
                    order += 1
                    if len(entries) >= self.max_entries:
                        truncated = True
                        break
        except OSError as exc:
            raise RecallIndexError(f"读取 trace 失败: {exc}") from exc

        assert self._conn is not None
        self._replace_trace(trace_key, stat, entries, truncated)
        return {
            "trace": trace_key,
            "indexed": True,
            "entries": len(entries),
            "truncated": truncated,
        }

    def index_events(
        self,
        trace_key: str,
        events: Sequence[Event],
    ) -> dict[str, object]:
        """Index already-loaded events (used by tests and small traces)."""

        if self._conn is None:
            raise RecallIndexError(self.error or "索引不可用")
        entries, truncated = canonical_entries(events, max_entries=self.max_entries)
        path = Path(trace_key).expanduser()
        try:
            stat = path.stat()
        except OSError:
            stat = None
        fake = (
            stat
            if stat is not None
            else type(
                "Stat",
                (),
                {"st_mtime_ns": 0, "st_size": 0},
            )()
        )
        self._replace_trace(str(path.resolve()), fake, entries, truncated)
        return {
            "trace": str(path.resolve()),
            "indexed": True,
            "entries": len(entries),
            "truncated": truncated,
        }

    def _replace_trace(
        self,
        trace_key: str,
        stat: object,
        entries: Sequence[RecallEntry],
        truncated: bool,
    ) -> None:
        assert self._conn is not None
        mtime_ns = int(getattr(stat, "st_mtime_ns", 0))
        size = int(getattr(stat, "st_size", 0))
        with self._conn:
            self._conn.execute(
                "DELETE FROM recall_entries WHERE trace = ?",
                (trace_key,),
            )
            self._conn.executemany(
                """
                INSERT INTO recall_entries (
                    event_id, trace, event_type, step, role, group_no,
                    observed, content_hash, order_no, text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        entry.event_id,
                        trace_key,
                        entry.event_type,
                        entry.step,
                        entry.role,
                        entry.group,
                        entry.observed_in_event_id,
                        entry.content_hash,
                        entry.order,
                        entry.text,
                    )
                    for entry in entries
                ],
            )
            self._conn.execute(
                """
                INSERT OR REPLACE INTO recall_traces (
                    trace, mtime_ns, size, entries, truncated, indexed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_key,
                    mtime_ns,
                    size,
                    len(entries),
                    1 if truncated else 0,
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                ),
            )

    def search(
        self,
        query: str,
        *,
        offset: int = 0,
        limit: int = MAX_HITS,
        max_chars: int = MAX_TOTAL_CHARS,
        exclude_event_ids: Iterable[str] = (),
        exclude_hashes: Iterable[str] = (),
        trace: str | Path | None = None,
        traces: Sequence[Path] | None = None,
    ) -> RecallSearch:
        """Retrieve candidates from FTS5, then rerank with M1b's scorer."""

        if self._conn is None:
            raise RecallIndexError(self.error or "索引不可用")
        terms = parse_query(query)
        trace_key = str(Path(trace).expanduser().resolve()) if trace else None
        rows, candidate_truncated = self._candidate_rows(terms, trace=trace_key, traces=traces)
        entries: list[RecallEntry] = []
        trace_by_event: dict[str, str] = {}
        for row in rows:
            entry = _row_to_entry(row)
            if entry is None:
                continue
            entries.append(entry)
            trace_by_event[entry.event_id] = str(row[1])
        result = search(
            entries,
            query,
            offset=offset,
            limit=limit,
            max_chars=max_chars,
            exclude_event_ids=exclude_event_ids,
            exclude_hashes=exclude_hashes,
            scan_truncated=candidate_truncated,
        )
        hits = tuple(
            replace(hit, source_trace=trace_by_event.get(hit.source_event_id))
            for hit in result.hits
        )
        return RecallSearch(
            hits=hits,
            total=result.total,
            next_offset=result.next_offset,
            truncated=result.truncated,
            scan_truncated=result.scan_truncated,
            terms=result.terms,
        )

    def _candidate_rows(
        self,
        terms: QueryTerms,
        *,
        trace: str | None,
        traces: Sequence[Path] | None = None,
    ) -> tuple[list[tuple[object, ...]], bool]:
        assert self._conn is not None
        all_terms = terms.all_terms
        fts_terms = [term for term in all_terms if len(term) >= 3]
        columns = (
            "event_id, trace, event_type, step, role, group_no, observed, "
            "content_hash, order_no, text"
        )
        if len(fts_terms) == len(all_terms):
            match = " OR ".join(_fts_literal(term) for term in fts_terms)
            sql = (
                f"SELECT {columns} FROM recall_entries "
                "WHERE recall_entries MATCH ?"
            )
            params: list[object] = [match]
            if trace is not None:
                sql += " AND trace = ?"
                params.append(trace)
        else:
            conditions = [
                "lower(text) LIKE lower(?) ESCAPE '\\'" for _term in all_terms
            ]
            sql = (
                f"SELECT {columns} FROM recall_entries WHERE ("
                + " OR ".join(conditions)
                + ")"
            )
            params = [f"%{_escape_like(term)}%" for term in all_terms]
            if trace is not None:
                sql += " AND trace = ?"
                params.append(trace)
        if traces is not None:
            # Filter before LIMIT so other directories cannot displace valid hits.
            sql += " AND trace IN (SELECT value FROM json_each(?))"
            params.append(json.dumps([str(p.resolve()) for p in traces]))
        sql += " LIMIT ?"
        params.append(MAX_CANDIDATES + 1)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise RecallIndexError(f"索引查询失败: {exc}") from exc
        truncated = len(rows) > MAX_CANDIDATES
        return rows[:MAX_CANDIDATES], truncated

    def refresh_trace(self, trace_path: str | Path) -> dict[str, object]:
        return self.sync_trace_file(trace_path, force=True)

    def index_counts(self) -> dict[str, int]:
        if self._conn is None:
            return {"traces": 0, "entries": 0}
        row = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(entries), 0) FROM recall_traces"
        ).fetchone()
        return {"traces": int(row[0] or 0), "entries": int(row[1] or 0)}


def _fts_literal(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _row_to_entry(row: Sequence[object]) -> RecallEntry | None:
    text = row[9]
    if not isinstance(text, str) or not text.strip():
        return None
    event_id = row[0]
    if not isinstance(event_id, str) or not event_id:
        return None
    return RecallEntry(
        event_id=event_id,
        event_type=str(row[2] or ""),
        step=_optional_int(row[3]),
        role=str(row[4] or "unknown"),
        text=text,
        content_hash=str(row[7] or ""),
        group=_optional_int(row[5]),
        observed_in_event_id=str(row[6]) if row[6] is not None else None,
        order=_optional_int(row[8]) or 0,
    )


def _optional_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "INDEX_FILENAME",
    "MAX_CANDIDATES",
    "RecallIndex",
    "RecallIndexError",
    "default_index_path",
]
