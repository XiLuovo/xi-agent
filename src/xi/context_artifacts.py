"""Session-scoped, redacted tool bodies with bounded reads and literal recall."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Callable, Mapping
from uuid import uuid4

from .replay import _redact_text as redact_text
from .tools.base import ToolResult

ARTIFACT_ID = re.compile(r"ctx_[0-9a-f]{32}\Z")
ARTIFACT_REFS = re.compile(r"\bctx_[0-9a-f]{32}\b")
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
MAX_SESSION_BYTES = 100 * 1024 * 1024
MAX_READ_CHARS = 8_000
MAX_READ_CALLS = 3
MAX_RUN_READ_CHARS = 24_000


def redact_data(value: Any) -> Any:
    if isinstance(value, str):
        text = redact_text(value)
        if text.lstrip().startswith(("{", "[")):
            try:
                structured = json.loads(text)
                cleaned = redact_data(structured)
                if cleaned != structured:
                    text = json.dumps(cleaned, ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        for name, secret in os.environ.items():
            if len(secret) >= 8 and any(part in name.upper() for part in ("API_KEY", "TOKEN", "SECRET", "PASSWORD")):
                text = text.replace(secret, "<redacted>")
        return text
    if isinstance(value, Mapping):
        sensitive = {"api_key", "access_token", "refresh_token", "authorization", "bearer", "token", "secret", "password", "credential", "credentials", "apikey", "accesstoken", "refreshtoken"}
        return {key: "<redacted>" if str(key).lower().replace("-", "_") in sensitive else redact_data(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value


def artifact_references(value: Any) -> set[str]:
    return set(ARTIFACT_REFS.findall(json.dumps(value, ensure_ascii=False)))


class ContextArtifactError(ValueError):
    pass


class ContextArtifactStore:
    def __init__(self, trace_path: str | Path | None, session_id: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ContextArtifactError("无效 Session 标识")
        self.session_id = session_id
        self.root = None
        if trace_path is not None:
            trace = Path(trace_path).expanduser().absolute()
            self.root = trace.parent / (trace.name + ".context") / session_id
        self._bodies: dict[str, str] = {}
        self._memory_manifest: dict[str, dict[str, Any]] = {}
        self.last_search_scope: dict[str, Any] = {}

    def _path(self, name: str) -> Path:
        assert self.root is not None
        candidate = self.root / name
        for ancestor in (self.root.parent, self.root, candidate):
            try:
                info = ancestor.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ContextArtifactError("正文路径包含 symlink/reparse，拒绝访问")
        if candidate.resolve() != candidate.absolute():
            raise ContextArtifactError("正文路径逃逸，拒绝访问")
        return candidate

    def _manifest(self) -> dict[str, dict[str, Any]]:
        if self.root is None:
            return deepcopy(self._memory_manifest)
        manifest_path = self._path("manifest.json")
        if not manifest_path.exists():
            return {}
        with manifest_path.open("rb") as handle:
            encoded = handle.read(4 * 1024 * 1024 + 1)
        if len(encoded) > 4 * 1024 * 1024:
            raise ContextArtifactError("正文 manifest 过大")
        payload = json.loads(encoded)
        if not isinstance(payload, dict):
            raise ContextArtifactError("正文 manifest 损坏")
        if payload.get("version") != 1 or payload.get("session_id") != self.session_id:
            raise ContextArtifactError("正文 manifest 与 Session 不匹配")
        entries = payload.get("artifacts")
        if not isinstance(entries, dict):
            raise ContextArtifactError("正文 manifest 损坏")
        for identifier, entry in entries.items():
            if not ARTIFACT_ID.fullmatch(identifier) or not isinstance(entry, dict):
                raise ContextArtifactError("正文 manifest 包含无效标识")
            status = entry.get("status")
            if entry.get("artifact_id") != identifier or not isinstance(status, str) or status not in {"complete", "partial"}:
                raise ContextArtifactError("正文 manifest 包含无效元数据")
            if any(not isinstance(entry.get(field), str) or not entry[field] for field in ("source_event_id", "tool")):
                raise ContextArtifactError("正文 manifest 缺少有效来源")
            if not isinstance(entry.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]):
                raise ContextArtifactError("正文校验值无效")
            if entry.get("source_session_id") != self.session_id:
                raise ContextArtifactError("正文跨 Session 越权")
            size = entry.get("bytes")
            if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_ARTIFACT_BYTES:
                raise ContextArtifactError("正文 manifest 包含无效大小")
            chars = entry.get("chars")
            if isinstance(chars, bool) or not isinstance(chars, int) or not 0 <= chars <= size:
                raise ContextArtifactError("正文 manifest 包含无效字符数")
            if any(not isinstance(entry.get(field), bool) for field in ("upstream_truncated", "storage_truncated")):
                raise ContextArtifactError("正文 manifest 包含无效完整性")
            partial = entry["upstream_truncated"] or entry["storage_truncated"]
            if status != ("partial" if partial else "complete") or entry.get("saved_range") != [0, chars]:
                raise ContextArtifactError("正文 manifest 包含不一致范围")
            missing = entry.get("missing_range")
            if entry["upstream_truncated"]:
                if missing != "unknown":
                    raise ContextArtifactError("正文 manifest 缺少未知范围标记")
            elif not isinstance(missing, list) or len(missing) != 2 or any(
                isinstance(bound, bool) or not isinstance(bound, int) for bound in missing
            ) or missing[0] != chars or missing[1] < chars or entry["storage_truncated"] != (missing[1] > chars):
                raise ContextArtifactError("正文 manifest 包含无效缺失范围")
        if sum(entry["bytes"] for entry in entries.values()) > MAX_SESSION_BYTES:
            raise ContextArtifactError("正文 manifest 超出 Session 容量")
        return entries

    def _write(self, name: str, encoded: bytes) -> None:
        target = self._path(name)
        assert self.root is not None
        self.root.mkdir(parents=True, exist_ok=True)
        self._path(name)
        temporary = self._path("tmp_" + uuid4().hex)
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            self._path(name)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, text: str, *, source_event_id: str, tool: str, upstream_truncated: bool = False) -> dict[str, Any]:
        try:
            entries = self._manifest()
            clean = str(redact_data(text))
            original = clean.encode("utf-8")
            encoded = original[:MAX_ARTIFACT_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
            if sum(entry["bytes"] for entry in entries.values()) + len(encoded) > MAX_SESSION_BYTES:
                return {"status": "unavailable", "reason": "session_capacity", "source_session_id": self.session_id}
            identifier = "ctx_" + uuid4().hex
            stored_text = encoded.decode("utf-8")
            entry = {
                "artifact_id": identifier,
                "source_session_id": self.session_id,
                "source_event_id": source_event_id,
                "tool": tool,
                "bytes": len(encoded),
                "chars": len(stored_text),
                "sha256": hashlib.sha256(encoded).hexdigest(),
                "status": "partial" if upstream_truncated or len(encoded) < len(original) else "complete",
                "upstream_truncated": upstream_truncated,
                "storage_truncated": len(encoded) < len(original),
                "saved_range": [0, len(stored_text)],
                "missing_range": "unknown" if upstream_truncated else [len(stored_text), len(clean)],
            }
            entries[identifier] = entry
            manifest = {"version": 1, "session_id": self.session_id, "artifacts": entries}
            manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
            if len(manifest_bytes) > 4 * 1024 * 1024:
                return {"status": "unavailable", "reason": "manifest_capacity", "source_session_id": self.session_id}
            if self.root is None:
                self._bodies[identifier] = stored_text
                self._memory_manifest = entries
            else:
                self._write(identifier + ".txt", encoded)
                self._write("manifest.json", manifest_bytes)
            return deepcopy(entry)
        except (OSError, ValueError, TypeError) as exc:
            return {"status": "unavailable", "reason": type(exc).__name__, "source_session_id": self.session_id}

    def _load(self, identifier: str) -> tuple[str, dict[str, Any]]:
        if not isinstance(identifier, str) or not ARTIFACT_ID.fullmatch(identifier):
            raise ContextArtifactError("只接受合法 artifact_id，不接受路径")
        entry = self._manifest().get(identifier)
        if entry is None:
            raise ContextArtifactError("正文 unavailable：不在当前 Session manifest 中")
        if self.root is None:
            text = self._bodies.get(identifier)
            if text is None:
                raise ContextArtifactError("正文 unavailable")
            encoded = text.encode("utf-8")
        else:
            with self._path(identifier + ".txt").open("rb") as handle:
                encoded = handle.read(MAX_ARTIFACT_BYTES + 1)
        if len(encoded) != entry["bytes"] or hashlib.sha256(encoded).hexdigest() != entry.get("sha256"):
            raise ContextArtifactError("正文 unavailable：校验失败")
        text = encoded.decode("utf-8")
        if len(text) != entry["chars"]:
            raise ContextArtifactError("正文 unavailable：字符数校验失败")
        return text, deepcopy(entry)

    def validate(self, references: set[str]) -> None:
        for identifier in references:
            try:
                self._load(identifier)
            except (OSError, ValueError) as exc:
                raise ContextArtifactError("正文引用不可用：" + identifier) from exc

    def read(self, arguments: Mapping[str, Any], state: dict[str, int]) -> ToolResult:
        if set(arguments) - {"artifact_id", "offset", "max_chars"}:
            raise ValueError("read_context_artifact 包含未支持参数")
        offset = arguments.get("offset", 0)
        maximum = arguments.get("max_chars", MAX_READ_CHARS)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset 必须是非负整数")
        if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= MAX_READ_CHARS:
            raise ValueError("max_chars 必须在 1–8000 之间")
        remaining = min(MAX_READ_CHARS, MAX_RUN_READ_CHARS - state.get("chars", 0))
        if state.get("calls", 0) >= MAX_READ_CALLS or remaining <= 0:
            return ToolResult(output='{"status":"unavailable","reason":"read_budget_exhausted"}', success=False)
        state["calls"] = state.get("calls", 0) + 1
        try:
            text, entry = self._load(arguments.get("artifact_id"))
            if offset > len(text):
                raise ContextArtifactError("offset 超出已保存范围")
            lower = 0
            upper = min(maximum, len(text) - offset)
            output = None
            best_end = offset
            while lower <= upper:
                length = (lower + upper) // 2
                end = offset + length
                payload = {"source": entry, "offset": offset, "end_offset": end, "eof": end == len(text),
                           "next_offset": None if end == len(text) else end, "text": text[offset:end]}
                candidate = json.dumps(payload, ensure_ascii=False)
                if len(candidate) <= remaining:
                    output = candidate
                    best_end = end
                    lower = length + 1
                else:
                    upper = length - 1
            if output is None or (best_end == offset and offset < len(text)):
                raise ContextArtifactError("读取预算不足以推进分页")
            result = ToolResult(output=output, metadata={"artifact_id": entry["artifact_id"], "offset": offset})
        except (OSError, ValueError) as exc:
            result = ToolResult(output=json.dumps({"status": "unavailable", "reason": str(exc)}, ensure_ascii=False), success=False)
        state["chars"] = state.get("chars", 0) + len(result.output)
        return result

    def search(self, query: str, *, check_active: Callable[[], None] | None = None) -> tuple[list[dict[str, Any]], bool]:
        hits = []
        incomplete = False
        self.last_search_scope = {"session_id": self.session_id, "scanned_artifacts": 0, "total_artifacts": None, "hit_limit_reached": False}
        try:
            identifiers = list(self._manifest())
        except (OSError, ValueError):
            return [], True
        self.last_search_scope["total_artifacts"] = len(identifiers)
        for identifier in identifiers:
            self.last_search_scope["scanned_artifacts"] += 1
            if check_active is not None:
                check_active()
            try:
                text, entry = self._load(identifier)
            except (OSError, ValueError):
                incomplete = True
                continue
            incomplete = incomplete or entry["status"] != "complete"
            offset = text.find(query)
            while offset >= 0:
                hits.append({"artifact_id": identifier, "offset": offset,
                             "source_event_id": entry["source_event_id"], "source_session_id": self.session_id,
                             "snippet": text[max(0, offset - 80):offset + min(len(query), 80) + 80],
                             "status": entry["status"]})
                if len(hits) >= 200:
                    self.last_search_scope["hit_limit_reached"] = True
                    return hits, True
                offset = text.find(query, offset + max(1, len(query)))
        return hits, incomplete
