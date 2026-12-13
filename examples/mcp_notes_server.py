"""A tiny read-only MCP server for searching a user-selected notes folder."""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server import MCPServer


server = MCPServer(name="xi-personal-notes", version="1.0.0")


def _notes_root() -> Path:
    configured = os.environ.get("XI_MCP_NOTES_ROOT")
    root = Path(configured).expanduser() if configured else Path(__file__).with_name("personal_notes")
    return root.resolve()


@server.tool(name="search_notes", description="Search text notes by keyword.")
def search_notes(query: str, limit: int = 5) -> str:
    """Return matching lines from Markdown and text files under the configured notes root."""

    query = query.strip()
    if not query or len(query) > 200:
        return "Query must contain between 1 and 200 characters."
    if not 1 <= limit <= 10:
        return "Limit must be between 1 and 10."

    root = _notes_root()
    if not root.is_dir():
        return "The configured notes directory does not exist."

    matches: list[str] = []
    query_folded = query.casefold()
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file() and path.suffix.casefold() in {".md", ".txt"}
    )[:500]
    for path in files:
        try:
            resolved = path.resolve()
            relative = resolved.relative_to(root)
            if resolved.stat().st_size > 250_000:
                continue
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        for line_number, line in enumerate(text.splitlines(), 1):
            if query_folded in line.casefold():
                matches.append(f"{relative.as_posix()}:{line_number}: {line[:500]}")
                if len(matches) >= limit:
                    return "\n".join(matches)
    return "\n".join(matches) if matches else "No matching notes found."


if __name__ == "__main__":
    server.run("stdio")