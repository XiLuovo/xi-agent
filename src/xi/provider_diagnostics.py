"""Bounded provider metadata for public Trace, without storing error text.

Only fixed labels and numeric HTTP error codes are emitted verbatim. All other
provider identifiers and messages are represented by length and a prefix hash.
Message hints describe recognized wording, not a verified root cause.
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping


_SAMPLE_CHARACTERS = 4096
_ERROR_LABELS = frozenset({
    "rate_limit_exceeded", "rate_limit_error", "too_many_requests", "insufficient_quota",
    "quota_exceeded", "credits_exhausted", "invalid_api_key", "authentication_error",
    "permission_denied", "access_denied", "model_not_found", "model_unavailable",
    "context_length_exceeded", "max_tokens_exceeded", "invalid_request_error", "invalid_request",
    "invalid_argument", "bad_request", "server_error", "internal_server_error", "internal_error",
    "upstream_error", "upstream_stream_error", "provider_error", "request_timeout", "timeout",
    "service_unavailable", "overloaded_error", "content_filter", "content_policy_violation",
    "tool_use_failed", "tool_call_error", "invalid_tool_calls", "invalid_json", "response_error",
})
_MESSAGE_HINTS = {
    "rate_limit": ("rate limit", "too many requests", "限流", "请求过于频繁"),
    "quota": ("insufficient quota", "quota exceeded", "insufficient balance", "余额不足", "配额不足"),
    "authentication": ("invalid api key", "unauthorized", "authentication", "鉴权失败"),
    "context_limit": ("context length", "context window", "maximum context", "上下文长度"),
    "upstream_timeout": ("timed out", "timeout", "超时"),
    "invalid_json": ("invalid json", "json decode", "json parsing", "json parse", "unterminated string", "expecting property name"),
    "tool_protocol": ("tool call", "tool_calls", "function call", "function_call", "tool_use", "工具调用"),
    "content_filter": ("content filter", "content policy", "safety policy", "内容过滤"),
    "upstream_unavailable": ("unavailable", "overloaded", "no available", "服务器繁忙", "无可用"),
}
_REQUEST_HEADERS = ("x-request-id", "request-id", "cf-ray", "x-amzn-requestid", "x-correlation-id")


def _kind(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        return "string"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, Mapping):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    return "other"


def _fingerprint(value: Any) -> dict:
    if not isinstance(value, str):
        return {"redacted": True, "kind": _kind(value)}
    sample = value[:_SAMPLE_CHARACTERS]
    return {"redacted": True, "characters": len(value), "sampled_characters": len(sample),
            "sha256": hashlib.sha256(sample.encode("utf-8", errors="replace")).hexdigest()}


def _label(value: Any) -> dict:
    if type(value) is int and 400 <= value <= 599:
        return {"value": value}
    if isinstance(value, str) and len(value) <= 128:
        normalized = value.strip().lower()
        if normalized in _ERROR_LABELS:
            return {"value": normalized}
        if len(normalized) == 3 and normalized.isascii() and normalized.isdecimal() and 400 <= int(normalized) <= 599:
            return {"value": int(normalized)}
    return _fingerprint(value)


def response_diagnostics(response: Any) -> dict:
    """Fingerprint correlation IDs; retain a bounded numeric Retry-After."""
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return {}
    result = {}
    identifiers = {name: _fingerprint(headers[name]) for name in _REQUEST_HEADERS if name in headers}
    if identifiers:
        result["request_ids"] = identifiers
    retry_after = headers.get("retry-after")
    if isinstance(retry_after, str) and 0 < len(retry_after) <= 5 and retry_after.isascii() and retry_after.isdecimal():
        seconds = int(retry_after)
        if seconds <= 86400:
            result["retry_after_seconds"] = seconds
    return result


def provider_error_diagnostics(error: Exception, *, response: Any = None) -> dict:
    """Handle SDK HTTP envelopes and the unwrapped error object used by SSE."""
    if response is None:
        response = getattr(error, "response", None)
    result = response_diagnostics(response)
    body = getattr(error, "body", None)
    if body is None:
        return result
    details = body
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        details = body["error"]
    fields = {"body_kind": _kind(body)}
    message = details if isinstance(details, str) else None
    if isinstance(details, Mapping):
        for name in ("code", "type"):
            if name in details:
                fields[name] = _label(details[name])
        message = details.get("message")
    if message is not None:
        fields["message"] = _fingerprint(message)
        if isinstance(message, str):
            sample = message[:_SAMPLE_CHARACTERS].lower()
            fields["message_hints"] = [hint for hint, phrases in _MESSAGE_HINTS.items() if any(phrase in sample for phrase in phrases)]
    # Preserve identifiers from both possible SDK body shapes, without copying
    # arbitrary metadata/raw payloads or relying on provider-controlled syntax.
    for owner in (details, body):
        if isinstance(owner, Mapping):
            for name in ("request_id", "requestId"):
                if name in owner:
                    result.setdefault("request_ids", {}).setdefault("body." + name, _fingerprint(owner[name]))
    result["error"] = fields
    return result
