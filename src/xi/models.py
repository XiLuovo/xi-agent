"""Model adapters used by the Xi runtime.

The runtime only depends on the small :class:`Model` seam.  The production
adapter talks to any OpenAI-compatible Chat Completions endpoint; the scripted
adapter makes the same loop deterministic for tests and benchmark fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import urlsplit
from uuid import uuid4


PROVIDER_CONTEXT_FIELDS = ("reasoning", "reasoning_content")


def continuation_identity(model: str, base_url: str | None) -> str:
    """Bind opaque state to model/endpoint, independently of profile/key rotation."""
    value = [model, (base_url or "https://api.openai.com/v1").rstrip("/")]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


@dataclass(slots=True)
class ToolCall:
    """A normalized model-requested tool call."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: f"call_{uuid4().hex[:12]}")

    @classmethod
    def from_value(cls, value: Any) -> "ToolCall":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping) and hasattr(value, "model_dump"):
            value = value.model_dump()
        if not isinstance(value, Mapping):
            raise TypeError(f"unsupported tool call: {value!r}")

        function = value.get("function")
        if isinstance(function, Mapping):
            name = function.get("name") or value.get("name")
            raw_arguments = function.get("arguments", value.get("arguments", {}))
        else:
            name = value.get("name") or value.get("tool")
            raw_arguments = value.get("arguments", value.get("input", {}))

        if not name:
            raise ValueError("tool call is missing a name")
        if isinstance(raw_arguments, str):
            try:
                parsed_arguments = json.loads(raw_arguments) if raw_arguments.strip() else {}
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid JSON arguments for {name}: {exc}") from exc
            if not isinstance(parsed_arguments, Mapping):
                raise ValueError(f"tool arguments for {name} must decode to an object")
            arguments = dict(parsed_arguments)
        elif isinstance(raw_arguments, Mapping):
            arguments = dict(raw_arguments)
        else:
            raise TypeError(f"tool arguments for {name} must be an object")

        return cls(
            name=str(name),
            arguments=arguments,
            id=str(value.get("id") or value.get("call_id") or f"call_{uuid4().hex[:12]}"),
        )


@dataclass(slots=True)
class ModelResponse:
    """Normalized response returned by any model adapter."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    timing: dict[str, Any] = field(default_factory=dict)
    # Opaque provider continuation state; never display or persist its body.
    provider_context: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_value(cls, value: Any) -> "ModelResponse":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(text=value)
        if not isinstance(value, Mapping) and hasattr(value, "model_dump"):
            value = value.model_dump()
        if not isinstance(value, Mapping):
            raise TypeError(f"unsupported model response: {value!r}")

        raw_calls = value.get("tool_calls", value.get("calls", value.get("tool_call", []))) or []
        if not raw_calls and (value.get("name") or value.get("tool")):
            raw_calls = [value]
        if isinstance(raw_calls, Mapping):
            raw_calls = [raw_calls]
        calls = [ToolCall.from_value(item) for item in raw_calls]
        text = value.get("text", value.get("content", value.get("message", "")))
        if isinstance(text, Mapping):
            nested = text
            nested_calls = nested.get("tool_calls", nested.get("calls", [])) or []
            if nested_calls and not calls:
                calls = [ToolCall.from_value(item) for item in nested_calls]
            text = nested.get("text", nested.get("content", ""))
        if text is None:
            text = ""
        if isinstance(text, Sequence) and not isinstance(text, (str, bytes, bytearray)):
            parts: list[str] = []
            for part in text:
                if isinstance(part, Mapping):
                    part_text = part.get("text", "")
                else:
                    part_text = getattr(part, "text", part)
                if part_text:
                    parts.append(str(part_text))
            text = "".join(parts)
        elif not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        usage = value.get("usage", {}) or {}
        if not isinstance(usage, Mapping) and hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        return cls(
            text=text,
            tool_calls=calls,
            usage=dict(usage) if isinstance(usage, Mapping) else {},
            finish_reason=value.get("finish_reason"),
            timing=dict(value.get("timing") or {}),
            provider_context={key: item for key, item in (value.get("provider_context") or {}).items()
                              if key in PROVIDER_CONTEXT_FIELDS and isinstance(item, str)},
        )


class Model(Protocol):
    """The intentionally narrow model seam."""

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ModelResponse:
        ...


class ScriptedModel:
    """Deterministic model adapter.

    ``responses`` may contain :class:`ModelResponse`, strings, or dictionaries
    such as ``{"tool_calls": [{"name": "read_file", "arguments": ...}]}``.
    A callable can be supplied when a fixture needs to inspect the accumulated
    messages.  The call history is exposed for evaluation and assertions.
    """

    def __init__(
        self,
        responses: Sequence[Any]
        | Callable[[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], int], Any]
        | None = None,
        *,
        script: Sequence[Any] | None = None,
        repeat_last: bool = False,
    ) -> None:
        if isinstance(responses, (str, bytes)):
            responses = [responses]
        if isinstance(script, (str, bytes)):
            script = [script]
        if responses is not None and script is not None:
            raise ValueError("responses 与 script 不能同时提供")
        selected = script if script is not None else responses
        if selected is None:
            selected = []
        self._callable = selected if callable(selected) else None
        self._responses = list(selected) if not callable(selected) else []
        self.repeat_last = repeat_last
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ModelResponse:
        index = len(self.calls)
        self.calls.append({"messages": [dict(item) for item in messages], "tools": list(tools)})
        if self._callable is not None:
            value = self._callable(messages, tools, index)
        elif index < len(self._responses):
            value = self._responses[index]
        elif self.repeat_last and self._responses:
            value = self._responses[-1]
        else:
            return ModelResponse(text="脚本模型没有更多响应。")
        return ModelResponse.from_value(value)


class OpenAICompatibleModel:
    """Adapter for OpenAI-compatible Chat Completions APIs.

    Credentials and endpoint configuration are read from explicit arguments
    first, then ``XI_*``/``OPENAI_*`` environment variables.  The SDK import is
    lazy so ScriptedModel users do not need a configured network client.
    """

    def __init__(
        self,
        model: str | None = None,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        temperature: float | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        client: Any | None = None,
        inherit_environment: bool = True,
        stream: bool = False,
        connect_timeout_seconds: float | None = None,
        read_timeout_seconds: float | None = None,
        total_timeout_seconds: float | None = None,
        async_client_factory: Callable[..., Any] | None = None,
    ) -> None:
        env = os.environ if inherit_environment else {}
        self.model = model or env.get("XI_MODEL") or env.get("OPENAI_MODEL") or "gpt-4o-mini"
        self.api_key = api_key or env.get("XI_API_KEY") or env.get("OPENAI_API_KEY")
        self.base_url = base_url or env.get("XI_BASE_URL") or env.get("OPENAI_BASE_URL")
        self.temperature = temperature
        self.stream = stream
        self._stream_observer = None
        self._stream_check_active = None
        self._async_client_factory = async_client_factory
        if stream and client is not None:
            raise ValueError("流式模式使用 async_client_factory，不能复用同步 client")
        configured_timeout = timeout_seconds
        if configured_timeout is None:
            raw_timeout = env.get("XI_MODEL_TIMEOUT", "60")
            try:
                configured_timeout = float(raw_timeout)
            except ValueError as exc:
                raise ValueError("XI_MODEL_TIMEOUT 必须是数字") from exc
        self.timeout_seconds = max(float(configured_timeout), 0.1)
        configured_retries = max_retries
        if configured_retries is None:
            raw_retries = env.get("XI_MODEL_MAX_RETRIES", "0" if stream else "2")
            try:
                configured_retries = int(raw_retries)
            except ValueError as exc:
                raise ValueError("XI_MODEL_MAX_RETRIES 必须是整数") from exc
        self.max_retries = max(int(configured_retries), 0)
        if stream and self.max_retries:
            raise ValueError("流式模式不使用 SDK 隐式重试，请设置 max_retries=0")
        self.connect_timeout_seconds = float(connect_timeout_seconds if connect_timeout_seconds is not None else min(self.timeout_seconds, 10))
        self.read_timeout_seconds = float(read_timeout_seconds if read_timeout_seconds is not None else self.timeout_seconds)
        self.total_timeout_seconds = float(total_timeout_seconds if total_timeout_seconds is not None else 180)
        if any(not math.isfinite(value) or value <= 0 for value in (
            self.connect_timeout_seconds, self.read_timeout_seconds, self.total_timeout_seconds,
        )):
            raise ValueError("模型分阶段超时必须是有限正数")
        self._client = client

    def set_stream_observer(self, observer=None, *, check_active=None) -> None:
        self._stream_observer = observer
        self._stream_check_active = check_active

    @property
    def trace_metadata(self) -> dict[str, Any]:
        return {
            "profile": None, "model": self.model,
            "endpoint_host": urlsplit(self.base_url).hostname if self.base_url else "api.openai.com",
        }

    @property
    def provider_context_identity(self) -> str:
        return continuation_identity(self.model, self.base_url)

    @property
    def worst_case_seconds(self) -> float:
        """Streaming deadline, or the legacy timeout/retry estimate.

        Legacy HTTP timeouts apply per network operation, so callers still need
        an outer watchdog. Streaming uses an explicit whole-request deadline.
        """

        if self.stream:
            return self.total_timeout_seconds
        attempts = self.max_retries + 1
        backoff = 8.0 * self.max_retries
        return self.timeout_seconds * attempts + backoff

    @property
    def client(self) -> Any:
        if self._client is None:
            import httpx
            try:
                from openai import OpenAI
            except ImportError as exc:  # pragma: no cover - dependency is declared
                raise RuntimeError("OpenAI SDK 未安装，无法使用真实模型") from exc
            client_api_key = self.api_key or ("not-required" if self.base_url else None)
            if not client_api_key:
                raise RuntimeError("未找到 API key，请设置 XI_API_KEY 或 OPENAI_API_KEY")
            kwargs: dict[str, Any] = {
                "api_key": client_api_key,
                "timeout": httpx.Timeout(self.timeout_seconds, connect=self.connect_timeout_seconds,
                                         read=self.read_timeout_seconds),
                # Set explicitly: the SDK default is 2, which silently makes a
                # call take up to three times ``timeout_seconds``.
                "max_retries": self.max_retries,
                "default_headers": {"User-Agent": "xi-agent/0.1.0"},
            }
            if self.base_url:
                kwargs["base_url"] = self.base_url
            self._client = OpenAI(**kwargs)
        return self._client

    def complete(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ModelResponse:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(item) for item in messages],
        }
        if tools:
            kwargs["tools"] = [dict(item) for item in tools]
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        if self.stream:
            import httpx
            from .chat_stream import StreamRequestError, open_stream_client, receive_chat_stream

            factory = self._async_client_factory or open_stream_client
            client_kwargs = {"api_key": self.api_key or ("not-required" if self.base_url else None),
                             "timeout": httpx.Timeout(self.timeout_seconds, connect=self.connect_timeout_seconds,
                                                      read=self.read_timeout_seconds),
                             "max_retries": 0, "default_headers": {"User-Agent": "xi-agent/0.1.0"}}
            if self.base_url:
                client_kwargs["base_url"] = self.base_url
            timeouts = {"connect": self.connect_timeout_seconds, "read": self.read_timeout_seconds,
                        "total": self.total_timeout_seconds}
            try:
                payload = receive_chat_stream(lambda: factory(**client_kwargs), kwargs,
                    total_timeout=self.total_timeout_seconds, observer=self._stream_observer,
                    check_active=self._stream_check_active)
            except StreamRequestError as exc:
                exc.timing["timeouts"] = timeouts
                raise
            payload["timing"]["timeouts"] = timeouts
            return ModelResponse.from_value(payload)
        response = self.client.chat.completions.create(**kwargs)
        payload = _normalize_chat_completion(response)
        raw_text = payload["content"] or ""
        if isinstance(raw_text, str):
            text = raw_text
        elif isinstance(raw_text, Sequence) and not isinstance(raw_text, (bytes, bytearray)):
            parts: list[str] = []
            for part in raw_text:
                if isinstance(part, Mapping):
                    value = part.get("text", "")
                else:
                    value = getattr(part, "text", part)
                if value:
                    parts.append(str(value))
            text = "".join(parts)
        else:
            text = str(raw_text)
        calls: list[ToolCall] = []
        for call in payload["tool_calls"]:
            calls.append(
                ToolCall(
                    id=str(call["id"]),
                    name=str(call["name"]),
                    arguments=_parse_arguments(call["arguments"]),
                )
            )
        return ModelResponse(
            text=text,
            tool_calls=calls,
            usage=payload["usage"],
            finish_reason=payload["finish_reason"],
            provider_context=payload["provider_context"],
        )


def _normalize_chat_completion(value: Any) -> dict[str, Any]:
    """Normalize an OpenAI-compatible chat completion into plain data.

    Standard SDK responses expose ``choices`` directly.  Some compatible
    gateways wrap the payload in an envelope such as ``{"data": {...},
    "success": true}``, which leaves the SDK's ``choices`` attribute empty;
    fall back to that envelope payload and raise a clear error when no usable
    completion is present.
    """

    if getattr(value, "choices", None) is None:
        data = getattr(value, "data", None)
        if data is not None:
            value = data
    if not isinstance(value, Mapping):
        if hasattr(value, "model_dump"):
            value = value.model_dump()
        else:
            raise RuntimeError(f"模型端点返回无法识别的响应: {type(value).__name__}")
    raw_choices = value.get("choices")
    if not isinstance(raw_choices, (list, tuple)) or not raw_choices:
        raise RuntimeError("模型端点响应缺少 choices 列表")
    choice = raw_choices[0]
    if not isinstance(choice, Mapping):
        if not hasattr(choice, "model_dump"):
            raise RuntimeError("模型端点响应缺少 choices[0] 对象")
        choice = choice.model_dump()
    message = choice.get("message")
    if not isinstance(message, Mapping):
        if not hasattr(message, "model_dump"):
            raise RuntimeError("模型端点响应缺少 message 对象")
        message = message.model_dump()
    calls: list[dict[str, Any]] = []
    for call in list(message.get("tool_calls") or []):
        if not isinstance(call, Mapping):
            if not hasattr(call, "model_dump"):
                continue
            call = call.model_dump()
        function = call.get("function")
        if not isinstance(function, Mapping):
            if hasattr(function, "model_dump"):
                function = function.model_dump()
            else:
                function = None
        calls.append(
            {
                "id": call.get("id"),
                "name": (function or {}).get("name"),
                "arguments": (function or {}).get("arguments"),
            }
        )
    usage = value.get("usage")
    if usage is not None and not isinstance(usage, Mapping):
        if hasattr(usage, "model_dump"):
            usage = usage.model_dump()
        elif hasattr(usage, "__dict__"):
            usage = vars(usage)
    return {
        "content": message.get("content"),
        "tool_calls": calls,
        "usage": usage if isinstance(usage, Mapping) else {},
        "finish_reason": choice.get("finish_reason"),
        "provider_context": {key: message[key] for key in PROVIDER_CONTEXT_FIELDS if isinstance(message.get(key), str)},
    }


def _parse_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        parsed = json.loads(value)
        if not isinstance(parsed, Mapping):
            raise ValueError("model tool arguments must decode to an object")
        return dict(parsed)
    raise TypeError("model tool arguments must be an object or JSON string")


__all__ = [
    "Model",
    "ModelResponse",
    "ToolCall",
    "ScriptedModel",
    "OpenAICompatibleModel",
]
