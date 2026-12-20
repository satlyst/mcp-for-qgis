# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The approval dialog: the user allows or denies one AI action, in QGIS.

Shown when the server runs in ``ask`` mode or the plugin setting asks before destructive
tools. Deny is the default button, Escape denies, and an unanswered dialog denies itself after
:data:`TIMEOUT_S`, so nothing runs without a deliberate "Allow".
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

#: Seconds before an unanswered approval is denied.
TIMEOUT_S = 300


def ask_user(
    parent: Any,
    tool: str,
    message: str,
    arguments: Any,
    client: str,
    *,
    abandoned: Callable[[], bool] | None = None,
) -> tuple[bool, bool]:
    """Show the dialog and wait; returns ``(approved, remember)``.

    The dialog closes as denied if ``abandoned`` turns true (the AI client disconnected).
    """
    from qgis.PyQt.QtCore import QTimer
    from qgis.PyQt.QtWidgets import (
        QCheckBox,
        QDialog,
        QHBoxLayout,
        QLabel,
        QPlainTextEdit,
        QPushButton,
        QVBoxLayout,
    )

    dialog = QDialog(parent)
    dialog.setObjectName("McpForQgisApproval")
    dialog.setWindowTitle("MCP for QGIS: allow this AI action?")
    dialog.setMinimumWidth(520)
    layout = QVBoxLayout(dialog)
    head = QLabel(f"<b>{_escape(client)}</b> wants to run <b>{_escape(tool)}</b>.")
    head.setWordWrap(True)
    layout.addWidget(head)
    text = QLabel(_escape(message))
    text.setWordWrap(True)
    layout.addWidget(text)
    shown = json.dumps(arguments, indent=2, default=str, ensure_ascii=False)
    if len(shown) > 4000:
        shown = shown[:4000] + "\n..."
    args_box = QPlainTextEdit(shown)
    args_box.setReadOnly(True)
    args_box.setMaximumHeight(180)
    layout.addWidget(args_box)
    note = QLabel("Changes are recorded in the MCP for QGIS panel and can be reverted there.")
    note.setWordWrap(True)
    layout.addWidget(note)
    remember = QCheckBox(
        "Don't ask again for this tool on the same target while this AI stays connected"
    )
    remember.setObjectName("remember")
    layout.addWidget(remember)
    buttons = QHBoxLayout()
    buttons.addStretch(1)
    deny = QPushButton("Deny")
    deny.setObjectName("deny")
    allow = QPushButton("Allow")
    allow.setObjectName("allow")
    deny.setDefault(True)
    deny.setAutoDefault(True)
    allow.setAutoDefault(False)
    deny.clicked.connect(dialog.reject)
    allow.clicked.connect(dialog.accept)
    buttons.addWidget(deny)
    buttons.addWidget(allow)
    layout.addLayout(buttons)
    QTimer.singleShot(TIMEOUT_S * 1000, dialog.reject)
    watch = QTimer(dialog)
    watch.timeout.connect(lambda: dialog.reject() if abandoned and abandoned() else None)
    watch.start(250)
    dialog.raise_()
    dialog.activateWindow()
    deny.setFocus()
    accepted = dialog.exec() == 1  # QDialog.Accepted, in Qt 5 and Qt 6
    return accepted, accepted and remember.isChecked()


def _escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


__all__ = ["TIMEOUT_S", "ask_user"]
