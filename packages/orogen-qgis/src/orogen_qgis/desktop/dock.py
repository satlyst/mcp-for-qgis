# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The Orogen panel in QGIS: server status, what the AI is doing, its changes, settings.

- **Status**: listening or stopped, port, instance name, connected AI clients; Start/Stop and
  Pause (while paused every AI call is refused, so the user can take over at once).
- **Activity**: every AI call as it happens: tool, outcome, time, and the change it made.
- **Changes**: the changes log; the user can revert any AI change from here.
- **Settings**: auto-start, port, name, approvals, protected layers, folders, blocked tools.
- **Connect an AI client**: runs ``orogen install --desktop`` for a chosen client.
"""

from __future__ import annotations

import html
import json
import shutil
import time
from datetime import datetime
from typing import Any

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDockWidget,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from orogen_qgis.compat import enum
from orogen_qgis.desktop.server import CallRecord, DesktopServer
from orogen_qgis.desktop.settings import Settings

CLIENTS = (("Claude Code", "claude-code"), ("Cursor", "cursor"), ("VS Code", "vscode"),
           ("Codex", "codex"), ("Gemini CLI", "gemini"))  # fmt: skip
_STATUS_MARK = {"running": "…", "ok": "✓", "error": "✗", "refused": "⊘"}


class OrogenDock(QDockWidget):  # type: ignore[misc]  # PyQt base class
    """The Orogen panel.

    Args:
        server: The host server.
        settings: The plugin settings (edited in place and saved).
        revert: Reverts a change by id; returns the wire result.
        list_changes: Returns the changes log rows (newest first).
        restart: Restarts the server (after settings that need it).
        parent: The QGIS main window.
    """

    def __init__(self, server: DesktopServer, settings: Settings, *, revert: Any,
                 list_changes: Any, restart: Any, parent: Any = None) -> None:  # fmt: skip
        super().__init__("Orogen AI", parent)
        self.setObjectName("OrogenDock")
        self.server = server
        self.settings = settings
        self._revert = revert
        self._list_changes = list_changes
        self._restart = restart
        self._rows: dict[int, QTreeWidgetItem] = {}

        body = QWidget()
        layout = QVBoxLayout(body)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(
            enum(Qt, "TextInteractionFlag", "TextSelectableByMouse")
        )
        layout.addWidget(self.status)
        row = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.start_button.clicked.connect(self._toggle_server)
        self.pause_button = QPushButton("Pause AI")
        self.pause_button.setCheckable(True)
        self.pause_button.setToolTip("While paused, every AI action is refused.")
        self.pause_button.toggled.connect(self._toggle_pause)
        connect = QPushButton("Connect an AI client…")
        connect.clicked.connect(self._connect_client)
        for button in (self.start_button, self.pause_button, connect):
            row.addWidget(button)
        layout.addLayout(row)

        self.tabs = QTabWidget()
        self.activity = QTreeWidget()
        self.activity.setHeaderLabels(["Time", "Tool", "Result", "Seconds", "Change"])
        self.activity.setRootIsDecorated(False)
        _fit_columns(self.activity, stretch=1)
        self.tabs.addTab(self.activity, "Activity")
        self.tabs.addTab(self._changes_tab(), "Changes")
        self.tabs.addTab(self._settings_tab(), "Settings")
        layout.addWidget(self.tabs)
        self.setWidget(body)

        server.calls_changed.connect(self._call_changed)
        server.clients_changed.connect(self.refresh_status)
        server.state_changed.connect(self.refresh_status)
        self.refresh_status()

    # ------------------------------------------------------------------ status

    def refresh_status(self) -> None:
        """Redraw the status line and buttons."""
        server = self.server
        self.status.setText(status_html(server))
        self.start_button.setText("Stop" if server.listening else "Start")
        self.pause_button.setEnabled(server.listening)

    def _toggle_server(self) -> None:
        if self.server.listening:
            self.server.stop()
        else:
            self.server.start()
        self.refresh_status()

    def _toggle_pause(self, paused: bool) -> None:
        self.server.set_paused(paused)
        self.pause_button.setText("Resume AI" if paused else "Pause AI")

    # ------------------------------------------------------------------ activity

    def _call_changed(self, record: CallRecord) -> None:
        item = self._rows.get(record.seq)
        if item is None:
            item = QTreeWidgetItem()
            self.activity.insertTopLevelItem(0, item)
            self._rows[record.seq] = item
            while self.activity.topLevelItemCount() > 300:
                old = self.activity.takeTopLevelItem(self.activity.topLevelItemCount() - 1)
                self._rows = {k: v for k, v in self._rows.items() if v is not old}
        item.setText(0, time.strftime("%H:%M:%S", time.localtime(record.started)))
        item.setText(1, record.tool.replace(".", "_"))
        item.setText(2, f"{_STATUS_MARK.get(record.status, '')} {record.status}")
        item.setText(3, f"{record.seconds:.1f}" if record.status != "running" else "")
        item.setText(4, record.change)
        tip = json.dumps(record.arguments, indent=1, default=str)[:2000]
        if record.message:
            tip += f"\n\n{record.message}"
        if record.warnings:
            tip += "\n\nwarnings: " + ", ".join(record.warnings)
        for col in range(5):
            item.setToolTip(col, tip)
        if record.change:
            self.refresh_changes()

    # ------------------------------------------------------------------ changes

    def _changes_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.changes = QTreeWidget()
        self.changes.setHeaderLabels(["Change", "Time", "Tool", "What", "Status"])
        self.changes.setRootIsDecorated(False)
        _fit_columns(self.changes, stretch=3)
        layout.addWidget(self.changes)
        row = QHBoxLayout()
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_changes)
        self.revert_button = QPushButton("Revert selected change")
        self.revert_button.clicked.connect(self._revert_selected)
        row.addWidget(refresh)
        row.addStretch(1)
        row.addWidget(self.revert_button)
        layout.addLayout(row)
        self.revert_message = QLabel()
        self.revert_message.setWordWrap(True)
        layout.addWidget(self.revert_message)
        return tab

    def refresh_changes(self) -> None:
        """Reload the changes log."""
        self.changes.clear()
        for row in self._list_changes():
            cells = change_cells(row)
            item = QTreeWidgetItem(cells)
            item.setToolTip(3, "\n".join(str(x) for x in row.get("changes") or []))
            self.changes.addTopLevelItem(item)

    def _revert_selected(self) -> None:
        item = self.changes.currentItem()
        if item is None:
            self.revert_message.setText("Select a change first.")
            return
        if self.server.busy:
            self.revert_message.setText("The AI is running a tool; try again in a moment.")
            return
        result = self._revert(item.text(0))
        if result.get("is_error"):
            error = result.get("error") or {}
            self.revert_message.setText(f"Not reverted: {error.get('message')}\n"
                                        f"{error.get('hint') or ''}")  # fmt: skip
        else:
            self.revert_message.setText(f"Reverted {item.text(0)}.")
        self.refresh_changes()

    # ------------------------------------------------------------------ settings

    def _settings_tab(self) -> QWidget:
        tab = QWidget()
        form = QFormLayout(tab)
        s = self.settings
        self.auto_start = QCheckBox("Start the server when QGIS starts")
        self.auto_start.setChecked(s.auto_start)
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setValue(s.port)
        self.port.setSpecialValueText("any free port")
        self.instance = QLineEdit(s.instance_name)
        self.instance.setPlaceholderText("qgis-<process id>")
        self.confirm = QCheckBox("Ask me before the AI deletes or overwrites anything")
        self.confirm.setChecked(s.confirm_destructive)
        self.protected = QPlainTextEdit(s.protected_layers)
        self.protected.setPlaceholderText("Layers the AI may not change, one per line "
                                          "(names, ids or file patterns)")  # fmt: skip
        self.protected.setMaximumHeight(60)
        self.folders = QPlainTextEdit(s.allowed_folders)
        self.folders.setPlaceholderText("Folders the AI may write files to, one per line "
                                        "(empty: anywhere)")  # fmt: skip
        self.folders.setMaximumHeight(60)
        self.blocked = QPlainTextEdit(s.blocked_tools)
        self.blocked.setPlaceholderText("Tools the AI may not use, one per line (e.g. "
                                        "layers_remove, python_*)")  # fmt: skip
        self.blocked.setMaximumHeight(60)
        self.python = QCheckBox("Let the AI run Python code in QGIS (needs a server restart)")
        self.python.setChecked(s.allow_python)
        self.network = QCheckBox("Let the AI use internet services")
        self.network.setChecked(s.allow_network)
        form.addRow(self.auto_start)
        form.addRow("Port", self.port)
        form.addRow("Instance name", self.instance)
        form.addRow(self.confirm)
        form.addRow("Protected layers", self.protected)
        form.addRow("Allowed folders", self.folders)
        form.addRow("Blocked tools", self.blocked)
        form.addRow(self.python)
        form.addRow(self.network)
        save = QPushButton("Save settings")
        save.clicked.connect(self.save_settings)
        self.settings_message = QLabel()
        form.addRow(save, self.settings_message)
        return tab

    def save_settings(self) -> None:
        """Apply and store the settings; restart the server if the port, name or Python changed."""
        s = self.settings
        restart = (self.port.value() != s.port or self.instance.text().strip() != s.instance_name
                   or self.python.isChecked() != s.allow_python)  # fmt: skip
        s.auto_start = self.auto_start.isChecked()
        s.port = self.port.value()
        s.instance_name = self.instance.text().strip()
        s.confirm_destructive = self.confirm.isChecked()
        s.protected_layers = self.protected.toPlainText()
        s.allowed_folders = self.folders.toPlainText()
        s.blocked_tools = self.blocked.toPlainText()
        s.allow_python = self.python.isChecked()
        s.allow_network = self.network.isChecked()
        s.save()
        if restart and self.server.listening:
            self._restart()
            self.settings_message.setText("Saved; the server restarted (clients reconnect).")
        else:
            self.settings_message.setText("Saved.")
        self.refresh_status()

    # ------------------------------------------------------------------ connect

    def _connect_client(self) -> None:
        ConnectDialog(self.server, self).exec()


def status_html(server: Any) -> str:
    """The status line as rich text.

    Client names come from whoever connects and the instance name from the settings: both
    are escaped, so they show as typed and cannot add markup (links, images) to the panel.
    """
    if not server.listening:
        error = html.escape(str(server.error)) if server.error else ""
        shown = f"<br><span style='color:#cf222e'>{error}</span>" if error else ""
        return f"<b>Stopped</b>: AI clients cannot reach this QGIS.{shown}"
    clients = [html.escape(str(c.client)) for c in server.connections if c.authenticated]
    who = ", ".join(clients) if clients else "no AI client connected"
    state = "<b style='color:#b26b00'>Paused</b>" if server.paused else (
        "<b style='color:#1a7f37'>Listening</b>")  # fmt: skip
    name = html.escape(str(server.instance_name))
    return f"{state} as <b>{name}</b> on 127.0.0.1:{server.port}<br>{who}"


def change_cells(row: dict[str, Any]) -> list[str]:
    """One changes-log entry as the panel's columns: id, local time, tool, what, status."""
    stamp = str(row.get("time", ""))
    try:
        shown = datetime.fromisoformat(stamp).astimezone().strftime("%H:%M:%S")
    except ValueError:
        shown = stamp[11:19]
    what = "; ".join(str(x) for x in row.get("changes") or [])
    if len(what) > 200:
        what = what[:199] + "\u2026"
    tool = str(row.get("tool", "")).replace(".", "_")
    return [str(row.get("id", "")), shown, tool, what, str(row.get("status", ""))]


def _fit_columns(tree: QTreeWidget, *, stretch: int) -> None:
    """Size columns to their contents; column ``stretch`` takes the remaining width."""
    from qgis.PyQt.QtWidgets import QHeaderView

    header = tree.header()
    header.setStretchLastSection(False)
    for col in range(tree.columnCount()):
        mode = "Stretch" if col == stretch else "ResizeToContents"
        header.setSectionResizeMode(col, enum(QHeaderView, "ResizeMode", mode))


class ConnectDialog(QDialog):  # type: ignore[misc]  # PyQt base class
    """Adds Orogen (attached to this QGIS) to an AI client's configuration."""

    def __init__(self, server: DesktopServer, parent: Any = None) -> None:
        super().__init__(parent)
        self.server = server
        self.setWindowTitle("Connect an AI client to this QGIS")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "This adds an <b>orogen-desktop</b> server to the AI client's settings. When the "
            "client starts it, Orogen attaches to the QGIS that is running with this plugin."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        self.client = QComboBox()
        for label, key in CLIENTS:
            self.client.addItem(label, key)
        self.scope = QComboBox()
        self.scope.addItem("All my projects (user settings)", "user")
        self.scope.addItem("One project folder", "project")
        self.folder = QLineEdit()
        self.folder.setPlaceholderText("Project folder (for 'One project folder')")
        self.command = QLineEdit(shutil.which("orogen") or "")
        self.command.setPlaceholderText("Path to the orogen command")
        form.addRow("Client", self.client)
        form.addRow("Where", self.scope)
        form.addRow("Folder", self.folder)
        form.addRow("orogen command", self.command)
        layout.addLayout(form)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumHeight(160)
        layout.addWidget(self.output)
        row = QHBoxLayout()
        show = QPushButton("Show command")
        show.clicked.connect(lambda: self.output.setPlainText(" ".join(self.arguments())))
        run = QPushButton("Connect")
        run.clicked.connect(self.run)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(show)
        row.addStretch(1)
        row.addWidget(run)
        row.addWidget(close)
        layout.addLayout(row)

    def arguments(self) -> list[str]:
        """The ``orogen install`` command for the choices made."""
        command = self.command.text().strip() or "orogen"
        args = [command, "install", "--client", str(self.client.currentData()), "--desktop",
                "--scope", str(self.scope.currentData())]  # fmt: skip
        if self.scope.currentData() == "project" and self.folder.text().strip():
            args += ["--project-dir", self.folder.text().strip()]
        if self.server.instance_name and not self.server.instance_name.startswith("qgis-"):
            args += ["--instance", self.server.instance_name]
        return args

    def run(self) -> None:
        """Run the install command and show what it printed."""
        import subprocess

        args = self.arguments()
        if not shutil.which(args[0]):
            self.output.setPlainText(
                "The orogen command was not found. Install the Orogen server (pip install "
                "orogen), then fill in its path above, or run this in a terminal:\n\n"
                + " ".join(args)
            )
            return
        try:
            done = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603 - orogen install, argv built from fixed choices
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.output.setPlainText(f"Could not run orogen: {exc}")
            return
        text = (done.stdout + "\n" + done.stderr).strip()
        verdict = "Connected." if done.returncode == 0 else "Failed."
        self.output.setPlainText(f"{verdict}\n\n{text}")


__all__ = ["ConnectDialog", "OrogenDock", "change_cells", "status_html"]
