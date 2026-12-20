# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The AI changes log: what each tool call changed, and reverting it (ADR-0026).

Entries are made by :mod:`mcp_for_qgis_host.journal` for every call that changed the project, a
layer or a file. A revert is itself a change (and can be reverted).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host.journal import JOURNAL, MAX_ENTRIES
from mcp_for_qgis_protocol import Severity, ToolResult, Toolset, tool


@dataclass
class ChangeLog:
    """The changes log, newest first.

    Args:
        changes: Entries: id, time, tool, arguments, status (applied or reverted), revertable,
            changes (what changed), layers, files written, problems (why not revertable),
            reverts / reverted_by.
        total: Entries kept (at most the last 100 calls that changed something).
        revertable: Entries that can be reverted now.
    """

    changes: list[dict[str, Any]]
    total: int
    revertable: int


@dataclass
class Reverted:
    """What a revert undid.

    Args:
        reverted: Change ids undone (newest first).
        problems: Parts that could not be undone.
        files_deleted: Files deleted (with delete_files).
    """

    reverted: list[str]
    problems: list[str] = field(default_factory=list)
    files_deleted: list[str] = field(default_factory=list)


class ChangesToolset(Toolset):
    """The log of changes made through MCP for QGIS, and reverting them."""

    name = "changes"
    description = (
        "The AI changes log: every tool call that changed the project, layers or files, with "
        "what it changed; revert any of them (checked for later conflicting edits)."
    )

    @tool(name="list", read_only=True)
    def list_changes(
        self, *, limit: int = 20, include_reverted: bool = True, layer: str | None = None
    ) -> ChangeLog:
        """List recent changes made by tool calls, newest first.

        Args:
            limit: Most entries returned.
            include_reverted: Include entries already reverted.
            layer: Only changes to this layer, by name (it may have been removed since).
        """
        entries = list(reversed(JOURNAL.entries))
        if not include_reverted:
            entries = [e for e in entries if e.status == "applied"]
        rows = [e.summary() for e in entries]
        if layer is not None:
            rows = [r for r in rows if any(n.lower() == layer.lower() for n in r["layers"])]
        return ChangeLog(
            changes=rows[: max(1, min(limit, MAX_ENTRIES))],
            total=len(JOURNAL.entries),
            revertable=sum(1 for e in JOURNAL.entries if e.revertable),
        )

    @tool(destructive=True)
    def revert(
        self,
        change_id: str,
        *,
        cascade: bool = False,
        force: bool = False,
        delete_files: bool = False,
    ) -> ToolResult[Reverted]:
        """Undo a change from the changes log.

        Data edits are inverted, styles and layer settings restored, removed layers re-added
        (with their ids) and added layers removed. Only what that call changed is put back:
        other bookmarks, layouts, themes and settings stay as they are. Refused if a later
        change touched the same things (use cascade), or if the features, style, layout,
        bookmark or theme were changed again since, for example by the user (use force).

        Args:
            change_id: The change id from changes_list (e.g. c12).
            cascade: Also revert later changes that touched the same things, newest first.
            force: Revert even if what the call changed was changed again since (those
                later changes are lost).
            delete_files: Also delete files the change created (they cannot be restored).
        """
        outcome = JOURNAL.revert(change_id, cascade=cascade, force=force,
                                 delete_files=delete_files)  # fmt: skip
        result = ToolResult(data=Reverted(**outcome))
        if outcome["problems"]:
            result.warn("revert_incomplete", "Some parts could not be undone: "
                        + "; ".join(outcome["problems"][:5]), Severity.WARNING)  # fmt: skip
        return result


__all__ = ["ChangesToolset"]
