"""Fenêtre de code autour d'un sink : la route `/source` rend le fichier entier, jamais montré tel quel."""

from __future__ import annotations

from typing import Any

MAX_LINE_CHARS = 300


def window_source(body: Any, target_default: int | None, around: int) -> dict[str, Any]:
    """Cut the full-file payload of GET /api/source down to a readable window."""
    if not isinstance(body, dict) or "text" not in body:
        return {"unexpectedBody": body}
    text = body.get("text") or ""
    lines = text.split("\n")
    total = len(lines)
    target = body.get("targetLine") or target_default or 1
    try:
        target = int(target)
    except (TypeError, ValueError):
        target = 1
    target = max(1, min(target, total))
    first = max(1, target - around)
    last = min(total, target + around)
    truncated = False
    rendered = []
    width = len(str(last))
    for n in range(first, last + 1):
        line = lines[n - 1]
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " ...[truncated]"
            truncated = True
        marker = ">" if n == target else " "
        rendered.append(f"{marker}{str(n).rjust(width)}| {line}")
    return {
        "file": body.get("file"),
        "targetLine": target,
        "firstLine": first,
        "lastLine": last,
        "totalLines": total,
        "longLinesTruncated": truncated,
        "lines": "\n".join(rendered),
    }
