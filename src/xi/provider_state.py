"""Authenticated, event-bound storage for opaque provider continuation fields.

Only encrypted blobs sit beside a trace. The key lives in the user's state
directory; neither keys nor continuation bodies enter Event payloads.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping, Sequence
from uuid import uuid4

from .events import Event
from .models import PROVIDER_CONTEXT_FIELDS
from .replay import _redact_value


MAX_STATE_BYTES = 8 * 1024 * 1024
_REFERENCE_RE = re.compile(r"[0-9a-f]{32}")


class ProviderStateError(RuntimeError):
    """A safe diagnostic without provider bodies or key material."""


def _crypto():
    # Read-only navigation/replay must still start in dependency-free installs.
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError:
        raise ProviderStateError("提供方续接状态需要 cryptography；请安装项目依赖后重试") from None
    return Fernet, InvalidToken


def _state_home() -> Path:
    override = os.environ.get("XI_STATE_HOME")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ProviderStateError("XI_STATE_HOME 必须是绝对路径")
        return path
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Xi" / "state"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if not base.is_absolute():
        base = Path.home() / ".local" / "state"
    return base / "xi"


def _regular_path(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if stat.S_ISLNK(info.st_mode) or reparse or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ProviderStateError("续接状态路径不是普通文件或目录，拒绝读取")
    return info


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private_directory(path)


def _check_private_directory(path: Path) -> None:
    info = _regular_path(path, directory=True)
    if os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise ProviderStateError("续接状态目录必须由当前用户拥有，且权限为 0700")


def _read_bytes(path: Path, limit: int, *, private: bool = False) -> bytes:
    info = _regular_path(path)
    if private and os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise ProviderStateError("续接密钥必须由当前用户拥有，且权限为 0600")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        value = handle.read(limit + 1)
    if len(value) > limit:
        raise ProviderStateError("续接状态文件超过大小上限")
    return value


def _publish(path: Path, value: bytes) -> bool:
    """Publish a fully flushed immutable file, without replacing an existing key.

    Hard-link publication is atomic on the supported local filesystems. A
    losing concurrent key creator reads the winner's complete file.
    """
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def _binding(event: Event) -> str:
    value = event.to_dict()
    value["payload"].pop("provider_state_ref", None)
    # Session projection consumes Replay's redacted Event representation.
    # Use that same canonical view, including redacted usage/key-env metadata.
    value["payload"] = _redact_value(value["payload"])
    if value.get("usage") is not None:
        value["usage"] = _redact_value(value["usage"])
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _contexts(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for index, message in enumerate(messages):
        fields = {key: message[key] for key in PROVIDER_CONTEXT_FIELDS if key in message}
        if not fields:
            continue
        if message.get("role") != "assistant" or any(not isinstance(value, str) for value in fields.values()):
            raise ProviderStateError("提供方续接字段必须是 assistant 消息中的文本字段")
        result.append({"index": index, "fields": fields})
    return result


class ProviderStateStore:
    """Save/restore only whitelisted fields, authenticated against their Event.

    Construction and restore never create keys. Save is lazy and completes
    before the referencing event may be appended to the ordinary Trace.
    """

    def __init__(self, trace_path: str | Path, *, key_home: str | Path | None = None) -> None:
        trace = Path(trace_path).expanduser().resolve()
        self.directory = trace.with_name(trace.name + ".provider-state")
        self.key_home = Path(key_home).expanduser().absolute() if key_home is not None else _state_home()

    def _cipher(self, *, create: bool) -> Any:
        Fernet, _ = _crypto()
        key_path = self.key_home / "provider-state.key"
        if create:
            _private_directory(self.key_home)
            if not key_path.exists():
                _publish(key_path, Fernet.generate_key())
        else:
            _check_private_directory(self.key_home)
        return Fernet(_read_bytes(key_path, 128, private=True))

    def save(self, event: Event, messages: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
        contexts = _contexts(messages)
        if not contexts:
            return None
        try:
            value = json.dumps({"version": 1, "binding": _binding(event), "contexts": contexts},
                               ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(value) > MAX_STATE_BYTES:
                raise ProviderStateError("提供方续接状态超过 8 MiB 上限，已停止执行")
            token = self._cipher(create=True).encrypt(value)
            _private_directory(self.directory)
            ident = uuid4().hex
            if not _publish(self.directory / f"{ident}.bin", token):
                raise ProviderStateError("续接状态引用冲突，已停止执行")
            return {"version": 1, "id": ident}
        except ProviderStateError:
            raise
        except (OSError, ValueError, TypeError):
            raise ProviderStateError("无法安全保存提供方续接状态，已停止执行；请检查本地状态目录") from None

    def restore(self, event: Event, messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        result = deepcopy(list(messages))
        reference = event.payload.get("provider_state_ref")
        required = bool(event.payload.get("provider_context_omitted") or event.payload.get("provider_context_keys"))
        if _contexts(result):
            raise ProviderStateError("Trace 包含未受保护的续接字段，拒绝恢复")
        if reference is None:
            if required:
                raise ProviderStateError("该检查点省略了提供方续接字段且缺少状态文件引用，无法保真恢复；Trace 仍可回放")
            return result
        if (not required or not isinstance(reference, dict) or set(reference) != {"version", "id"}
                or type(reference["version"]) is not int or reference["version"] != 1
                or not isinstance(reference["id"], str) or _REFERENCE_RE.fullmatch(reference["id"]) is None):
            raise ProviderStateError("提供方续接状态引用无效，拒绝恢复")
        _, InvalidToken = _crypto()
        try:
            _regular_path(self.directory, directory=True)
            token = _read_bytes(self.directory / f"{reference['id']}.bin", MAX_STATE_BYTES * 2)
            plaintext = self._cipher(create=False).decrypt(token)
            if len(plaintext) > MAX_STATE_BYTES:
                raise ProviderStateError("提供方续接状态超过大小上限，拒绝恢复")
            value = json.loads(plaintext)
            if (not isinstance(value, dict) or type(value.get("version")) is not int or value.get("version") != 1 or value.get("binding") != _binding(event)
                    or not isinstance(value.get("contexts"), list) or not value["contexts"]):
                raise ProviderStateError("提供方续接状态与 Trace 事件不匹配，拒绝恢复")
            seen = set()
            for item in value["contexts"]:
                if not isinstance(item, dict) or set(item) != {"index", "fields"}:
                    raise ProviderStateError("提供方续接状态格式无效，拒绝恢复")
                index, fields = item["index"], item["fields"]
                if (type(index) is not int or not 0 <= index < len(result) or index in seen
                        or result[index].get("role") != "assistant" or not isinstance(fields, dict) or not fields
                        or not set(fields) <= set(PROVIDER_CONTEXT_FIELDS) or any(not isinstance(field, str) for field in fields.values())):
                    raise ProviderStateError("提供方续接状态中的消息或字段无效，拒绝恢复")
                result[index].update(fields)
                seen.add(index)
            if event.type == "model_responded" and set(result[0]).intersection(PROVIDER_CONTEXT_FIELDS) != set(event.payload["provider_context_keys"]):
                raise ProviderStateError("提供方续接字段与响应标记不匹配，拒绝恢复")
            return result
        except ProviderStateError:
            raise
        except FileNotFoundError:
            raise ProviderStateError("提供方续接状态或本地密钥缺失，无法保真恢复；Trace 仍可回放") from None
        except (OSError, ValueError, TypeError, KeyError, InvalidToken):
            raise ProviderStateError("提供方续接状态损坏或密钥不匹配，拒绝恢复；Trace 仍可回放") from None
