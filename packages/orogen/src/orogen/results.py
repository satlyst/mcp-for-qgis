# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Turn host tool results into MCP ``CallToolResult``s.

Warnings are put **first** in the text the model reads, so they cannot be skimmed past: the
stress benchmark showed that silently wrong results were the main failure mode.
"""

from __future__ import annotations

import json
from typing import Any

import mcp_types as types

#: Longest JSON text block returned to the model; longer results are cut with a notice.
MAX_TEXT_CHARS = 24_000

_SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def render_text(result: dict[str, Any]) -> str:
    """The text block an agent reads for a wire-form tool result."""
    activity = _activity(result)
    if result.get("is_error"):
        err = result.get("error", {})
        lines = [f"ERROR [{err.get('code', 'error')}]: {err.get('message', 'unknown error')}"]
        if err.get("hint"):
            lines.append(f"Hint: {err['hint']}")
        details = err.get("details")
        if details:
            lines.append("Details: " + _dump(details, MAX_TEXT_CHARS // 4))
        return "\n".join(lines + activity)

    parts: list[str] = list(activity)
    warnings = sorted(
        result.get("warnings") or [], key=lambda w: _SEVERITY_ORDER.get(w.get("severity"), 3)
    )
    if warnings:
        parts.append("WARNINGS (check these before using the result):")
        parts.extend(
            f"- [{w.get('severity', 'warning')}] {w.get('code')}: {w.get('message')}"
            for w in warnings
        )
    if result.get("complete") is False:
        parts.append("NOTE: this result is PARTIAL (complete=false); do not treat it as the whole.")
    if result.get("text"):
        parts.append(str(result["text"]))
    change = result.get("change")
    if isinstance(change, dict) and change.get("id"):
        how = "revert with changes_revert" if change.get("revertable") else "not revertable"
        parts.append(f"CHANGE {change['id']} ({how}): " + "; ".join(change.get("changes") or []))
    data = result.get("data")
    if data is not None or not parts:
        parts.append(_dump(data, MAX_TEXT_CHARS))
    return "\n".join(parts)


def _activity(result: dict[str, Any]) -> list[str]:
    """What the user did in QGIS Desktop since the agent's last call (live mode)."""
    notes = [str(n) for n in result.get("user_activity") or []]
    if not notes:
        return []
    return [
        "USER ACTIVITY since your last call (the user changed QGIS; your picture may be stale):",
        *(f"- the user {n}" for n in notes),
    ]


def _dump(value: Any, limit: int) -> str:
    text = json.dumps(value, indent=1, ensure_ascii=False, default=str)
    if len(text) > limit:
        cut = len(text) - limit
        text = text[:limit] + f"\n... [truncated {cut} characters; ask for less data]"
    return text


def to_call_result(result: dict[str, Any], *, structured: bool = True) -> types.CallToolResult:
    """Build the MCP result. ``structured`` adds ``structuredContent`` (the full envelope)."""
    content: list[types.ContentBlock] = [types.TextContent(text=render_text(result))]
    for image in result.get("images") or []:
        if isinstance(image, dict) and image.get("data"):
            content.append(
                types.ImageContent(
                    data=image["data"], mime_type=image.get("mime_type", "image/png")
                )
            )
    envelope = None
    if structured and not result.get("is_error"):
        envelope = {
            "data": result.get("data"),
            "warnings": result.get("warnings") or [],
            "complete": result.get("complete", True),
        }
        if isinstance(result.get("change"), dict):
            envelope["change"] = result["change"]
        if result.get("user_activity"):
            envelope["user_activity"] = [str(n) for n in result["user_activity"]]
    return types.CallToolResult(
        content=content, structured_content=envelope, is_error=bool(result.get("is_error"))
    )


def error_result(
    code: str, message: str, hint: str | None = None, **details: Any
) -> dict[str, Any]:
    """A wire-form error result produced by the server itself."""
    err: dict[str, Any] = {"code": code, "message": message}
    if hint:
        err["hint"] = hint
    if details:
        err["details"] = details
    return {"is_error": True, "error": err, "warnings": []}
