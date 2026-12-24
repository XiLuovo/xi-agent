"""Redaction shared by local memory and trace recall."""

import re

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password)"
    r"\s*[:=]\s*['\"]?([^\s'\",;]{6,})"
)
_KNOWN_KEY_RE = re.compile(r"\b(?:sk|xai|rk|pk)-[A-Za-z0-9_-]{8,}\b")


def redact_text(value: str) -> str:
    """Redact the credential patterns that matter for a recall result."""

    redacted = _BEARER_RE.sub("Bearer <redacted>", value)
    redacted = _SECRET_ASSIGNMENT_RE.sub(
        lambda match: f"{match.group(1)}=<redacted>",
        redacted,
    )
    return _KNOWN_KEY_RE.sub("<redacted>", redacted)
