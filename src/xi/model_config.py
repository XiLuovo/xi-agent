"""Named model connections and bounded, opt-in failover.

Profiles bind an endpoint, model and credential variable together. Resolution
freezes that configuration for a CLI invocation; every parent/child adapter has
its own client. A failover never makes a request itself: AgentRuntime authorizes
and records the next attempt, so switching cannot hide calls from its budget.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from .models import ModelResponse, OpenAICompatibleModel, continuation_identity
from .budget import BudgetExceeded
from .chat_stream import StreamRequestError


DEFAULT_CONFIG_FILE = "xi-models.json"
_PROFILE_NAME = re.compile(r"\w[\w.-]{0,63}\Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def add_profile_arguments(parser: argparse.ArgumentParser, *, listing: bool = True) -> None:
    parser.add_argument("--profile", help="选择命名的中转站/模型配置；默认 XI_MODEL_PROFILE 或配置文件的 default_profile")
    parser.add_argument("--model-config", help="模型配置 JSON；默认 XI_MODEL_CONFIG 或当前目录 xi-models.json")
    parser.add_argument("--failover", action="store_true", help="连接/超时、408/409/429 或 5xx 失败后按顺序切换备用配置；默认关闭")
    parser.add_argument("--fallback-profile", action="append", default=[], help="覆盖备用配置顺序，可重复；需要 --failover")
    if listing:
        parser.add_argument("--list-profiles", action="store_true", help="列出模型配置与密钥是否已设置，不调用 API")


def add_stream_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--stream", action=argparse.BooleanOptionalAction, default=None,
                        help="流式接收并显示进度；默认 XI_MODEL_STREAM 或关闭")
    parser.add_argument("--model-connect-timeout", type=float, help="连接超时秒数；流式默认最多 10 秒")
    parser.add_argument("--model-read-timeout", type=float, help="等待网络数据的超时秒数；默认沿用 --model-timeout")
    parser.add_argument("--model-total-timeout", type=float, help="整次流式请求总时限；默认 180 秒")


@dataclass(frozen=True)
class EndpointConfig:
    profile: str | None
    model: str
    base_url: str | None
    api_key: str | None = field(repr=False)
    api_key_env: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "model": self.model,
            "endpoint_host": urlsplit(self.base_url).hostname if self.base_url else "api.openai.com",
            "api_key_env": self.api_key_env,
        }


@dataclass(frozen=True)
class ModelSelection:
    endpoints: tuple[EndpointConfig, ...]
    config_path: Path | None = None
    failover: bool = False
    timeout_seconds: float | None = None
    max_retries: int | None = None
    stream: bool = False
    connect_timeout_seconds: float | None = None
    read_timeout_seconds: float | None = None
    total_timeout_seconds: float | None = None

    def build_model(self):
        if self.endpoints[0].profile is None:
            return self.build_adapter(0)
        return ProfiledModel(self)

    def build_adapter(self, index: int) -> OpenAICompatibleModel:
        endpoint = self.endpoints[index]
        if endpoint.profile is not None and not endpoint.api_key:
            raise ValueError(f"配置 {endpoint.profile} 缺少密钥环境变量 {endpoint.api_key_env}")
        return OpenAICompatibleModel(
            model=endpoint.model, base_url=endpoint.base_url,
            api_key=endpoint.api_key, timeout_seconds=self.timeout_seconds,
            max_retries=self.max_retries,
            inherit_environment=False,
            stream=self.stream, connect_timeout_seconds=self.connect_timeout_seconds,
            read_timeout_seconds=self.read_timeout_seconds, total_timeout_seconds=self.total_timeout_seconds,
        )

    def public(self) -> dict[str, Any]:
        return {
            "config_path": str(self.config_path) if self.config_path else None,
            "selected_profile": self.endpoints[0].profile,
            "failover": self.failover,
            "connections": [endpoint.public() for endpoint in self.endpoints],
            "stream": self.stream,
            "stream_timeouts": {"connect": self.connect_timeout_seconds, "read": self.read_timeout_seconds,
                                "total": self.total_timeout_seconds},
        }


def _catalog(config_path, env: Mapping[str, str], root: Path) -> tuple[Path | None, dict[str, Any]]:
    explicit_path = config_path or env.get("XI_MODEL_CONFIG")
    path = Path(explicit_path or DEFAULT_CONFIG_FILE).expanduser()
    if not path.is_absolute():
        path = root / path
    path = path.resolve()
    if not path.is_file():
        if explicit_path:
            raise ValueError(f"模型配置文件不存在：{path}")
        return None, {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        # JSON errors may contain input text; never echo a misconfigured key.
        raise ValueError(f"无法读取模型配置 JSON：{path}") from None
    if not isinstance(data, dict) or set(data) - {"version", "default_profile", "fallback_profiles", "profiles"}:
        raise ValueError("模型配置只支持 version/default_profile/fallback_profiles/profiles 字段")
    if type(data.get("version", 1)) is not int or data.get("version", 1) != 1:
        raise ValueError("模型配置 version 必须为 1")
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("模型配置 profiles 必须是非空对象")
    for name, profile in profiles.items():
        if not _PROFILE_NAME.fullmatch(name):
            raise ValueError("配置名称须为 1–64 位文字、数字、下划线、点或连字符")
        if not isinstance(profile, dict) or set(profile) != {"model", "base_url", "api_key_env"}:
            raise ValueError(f"配置 {name} 需要 model/base_url/api_key_env 三个字段；密钥值只放环境变量")
        if not isinstance(profile["model"], str) or not profile["model"].strip():
            raise ValueError(f"配置 {name} 的 model 不能为空")
        base = profile["base_url"]
        try:
            parsed = urlsplit(base) if isinstance(base, str) else None
            valid_url = (
                parsed is not None and parsed.scheme in {"http", "https"} and parsed.hostname
                and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment
                and not any(character.isspace() for character in base)
            )
            if parsed is not None:
                parsed.port  # Validate an explicitly configured port as well.
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ValueError(f"配置 {name} 的 base_url 需要 HTTP(S) 地址，不能包含凭据、查询串或片段")
        key_env = profile["api_key_env"]
        if not isinstance(key_env, str) or not _ENV_NAME.fullmatch(key_env):
            raise ValueError(f"配置 {name} 的 api_key_env 必须是环境变量名")
    default = data.get("default_profile")
    if default is not None and (not isinstance(default, str) or default not in profiles):
        raise ValueError("default_profile 必须引用一个已定义的配置")
    fallbacks = data.get("fallback_profiles", [])
    if not isinstance(fallbacks, list) or any(not isinstance(name, str) or name not in profiles for name in fallbacks):
        raise ValueError("fallback_profiles 必须是已定义配置名称的数组")
    if len(set(fallbacks)) != len(fallbacks):
        raise ValueError("fallback_profiles 不能包含重复配置")
    return path, data


def list_profiles(*, config_path=None, environ=None, root=None) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    path, data = _catalog(config_path, env, Path(root or Path.cwd()))
    if path is None:
        return {"config_path": None, "default_profile": None, "profiles": []}
    return {
        "config_path": str(path),
        "default_profile": env.get("XI_MODEL_PROFILE") or data.get("default_profile"),
        "fallback_profiles": data.get("fallback_profiles", []),
        "profiles": [
            {
                "name": name, "model": profile["model"],
                "endpoint_host": urlsplit(profile["base_url"]).hostname,
                "api_key_env": profile["api_key_env"],
                "key_configured": bool(env.get(profile["api_key_env"], "").strip()),
            }
            for name, profile in data["profiles"].items()
        ],
    }


def resolve_model_selection(
    *, config_path=None, profile: str | None = None, failover: bool = False,
    fallback_profiles: Sequence[str] = (), model: str | None = None,
    base_url: str | None = None, api_key: str | None = None,
    timeout_seconds: float | None = None, max_retries: int | None = None,
    environ=None, root=None, require_credentials: bool = True,
    stream: bool | None = None, connect_timeout_seconds: float | None = None,
    read_timeout_seconds: float | None = None, total_timeout_seconds: float | None = None,
) -> ModelSelection:
    env = os.environ if environ is None else environ
    if stream is None:
        raw_stream = env.get("XI_MODEL_STREAM", "false").lower().strip()
        if raw_stream not in {"0", "1", "false", "true"}:
            raise ValueError("XI_MODEL_STREAM 必须是 true/false 或 1/0")
        stream = raw_stream in {"1", "true"}
    try:
        timeout_seconds = float(timeout_seconds if timeout_seconds is not None else env.get("XI_MODEL_TIMEOUT", "60"))
        configured_retries = max_retries
        max_retries = int(max_retries if max_retries is not None else ("0" if failover or stream else env.get("XI_MODEL_MAX_RETRIES", "2")))
        connect_timeout_seconds = float(connect_timeout_seconds if connect_timeout_seconds is not None else min(timeout_seconds, 10))
        read_timeout_seconds = float(read_timeout_seconds if read_timeout_seconds is not None else timeout_seconds)
        total_timeout_seconds = float(total_timeout_seconds if total_timeout_seconds is not None else 180)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("模型超时必须为有限正数，重试次数必须为非负整数") from None
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or max_retries < 0:
        raise ValueError("模型超时必须为有限正数，重试次数必须为非负整数")
    if any(not math.isfinite(value) or value <= 0 for value in (connect_timeout_seconds, read_timeout_seconds, total_timeout_seconds)):
        raise ValueError("模型分阶段超时必须是有限正数")
    if stream and max_retries:
        raise ValueError("流式模式要求 --model-max-retries 0，重试必须独立记账")
    transport = dict(stream=stream, connect_timeout_seconds=connect_timeout_seconds,
                     read_timeout_seconds=read_timeout_seconds, total_timeout_seconds=total_timeout_seconds)
    if fallback_profiles and not failover:
        raise ValueError("--fallback-profile 需要 --failover")
    path, data = _catalog(config_path, env, Path(root or Path.cwd()))
    selected = profile or env.get("XI_MODEL_PROFILE") or data.get("default_profile")
    if selected is None and data:
        raise ValueError("请用 --profile 选择配置，或设置 default_profile")
    if selected is None:
        if failover:
            raise ValueError("--failover 需要命名配置和至少一个备用配置")
        endpoint = EndpointConfig(
            profile=None,
            model=model or env.get("XI_MODEL") or env.get("OPENAI_MODEL") or "gpt-4o-mini",
            base_url=base_url or env.get("XI_BASE_URL") or env.get("OPENAI_BASE_URL"),
            api_key=api_key or env.get("XI_API_KEY") or env.get("OPENAI_API_KEY"),
        )
        return ModelSelection((endpoint,), timeout_seconds=timeout_seconds, max_retries=max_retries, **transport)
    profiles = data.get("profiles", {})
    if selected not in profiles:
        raise ValueError("选择的模型配置不存在；使用 --list-profiles 查看可用名称")
    if base_url is not None or api_key is not None:
        raise ValueError("命名配置不能与 --base-url/--api-key 混用；请在配置中绑定站点和 api_key_env")
    names = [selected]
    if failover:
        if configured_retries not in (None, 0):
            raise ValueError("--failover 使用独立计数的请求；--model-max-retries 必须为 0")
        requested = list(fallback_profiles) if fallback_profiles else data.get("fallback_profiles", [])
        if any(name not in profiles for name in requested):
            raise ValueError("备用模型配置不存在；使用 --list-profiles 查看可用名称")
        names.extend(name for name in dict.fromkeys(requested) if name != selected)
        if len(names) < 2:
            raise ValueError("--failover 至少需要一个不同于当前配置的备用配置")
        max_retries = 0
    endpoints = []
    for index, name in enumerate(names):
        entry = profiles[name]
        credential = env.get(entry["api_key_env"], "").strip()
        if not credential and require_credentials:
            raise ValueError(f"配置 {name} 缺少密钥环境变量 {entry['api_key_env']}；请写入本地 .env 或环境")
        endpoints.append(EndpointConfig(
            name, (model or entry["model"]) if index == 0 else entry["model"],
            entry["base_url"], credential or None, entry["api_key_env"],
        ))
    return ModelSelection(tuple(endpoints), path, failover, timeout_seconds, max_retries, **transport)


class ProfileRequestError(RuntimeError):
    """A safe transport error; gateway bodies and credentials stay out of Trace."""

    def __init__(self, profile: str, cause: Exception) -> None:
        import httpx
        from openai import APIConnectionError, APIStatusError

        stream_error = cause if isinstance(cause, StreamRequestError) else None
        self.timing = dict(getattr(cause, "timing", {}) or {})
        self.usage = dict(getattr(cause, "usage", {}) or {})
        if stream_error is not None:
            cause = stream_error.cause
        self.status_code = cause.status_code if isinstance(cause, APIStatusError) else None
        self.retryable = isinstance(cause, APIConnectionError) or (
            stream_error is not None and isinstance(cause, (httpx.TransportError, TimeoutError))
        ) or (
            self.status_code in {408, 409, 429}
            or self.status_code is not None and 500 <= self.status_code <= 599
        )
        self.reason = f"HTTP {self.status_code}" if self.status_code is not None else (
            stream_error.reason if stream_error is not None else type(cause).__name__)
        super().__init__(f"配置 {profile} 请求失败：{self.reason}")


class ProfiledModel:
    """One request per complete(); advance only after a retryable failure.

    The current connection is sticky for this adapter's lifetime. The list is
    finite and only moves forward, so an outage cannot create a retry cycle.
    """

    def __init__(self, selection: ModelSelection) -> None:
        self.selection = selection
        self._index = 0
        self._adapters: dict[int, OpenAICompatibleModel] = {}
        self._stream_observer = None
        self._stream_check_active = None

    def set_stream_observer(self, observer=None, *, check_active=None) -> None:
        self._stream_observer, self._stream_check_active = observer, check_active
        for adapter in self._adapters.values():
            adapter.set_stream_observer(observer, check_active=check_active)

    @property
    def trace_metadata(self) -> dict[str, Any]:
        return self.selection.endpoints[self._index].public()

    @property
    def provider_context_identity(self) -> str:
        endpoint = self.selection.endpoints[self._index]
        return continuation_identity(endpoint.model, endpoint.base_url)

    def complete(self, messages, tools) -> ModelResponse:
        try:
            if self._index not in self._adapters:
                self._adapters[self._index] = self.selection.build_adapter(self._index)
            self._adapters[self._index].set_stream_observer(self._stream_observer, check_active=self._stream_check_active)
            return self._adapters[self._index].complete(messages, tools)
        except BudgetExceeded:
            raise
        except Exception as exc:
            raise ProfileRequestError(self.selection.endpoints[self._index].profile, exc) from None

    def advance_after_error(self, error: Exception) -> dict[str, Any] | None:
        if not (
            self.selection.failover and isinstance(error, ProfileRequestError)
            and error.retryable and self._index + 1 < len(self.selection.endpoints)
        ):
            return None
        previous = self.trace_metadata
        self._index += 1
        return {"from": previous, "to": self.trace_metadata, "reason": error.reason}
