# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The MCP for QGIS plugin: wires the server, live tools, activity tracker and panel together.

Reload-safe: :meth:`McpForQgisPlugin.unload` stops the server, removes the connection file,
disconnects every signal, removes highlights, the panel, the toolbar action and the MCP for QGIS
Processing provider, so Plugin Reloader (or disabling the plugin) leaves QGIS as it was.
"""

from __future__ import annotations

import contextlib
import logging
import os
from typing import Any

from mcp_for_qgis_protocol.tooling import CallContext

log = logging.getLogger(__name__)


class McpForQgisPlugin:
    """The plugin object QGIS creates through ``classFactory``."""

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        self.server: Any = None
        self.dock: Any = None
        self.action: Any = None
        self.state: Any = None
        self.activity: Any = None
        self.settings: Any = None
        self.registry: Any = None
        self._project_signals: list[Any] = []

    # ------------------------------------------------------------------ QGIS hooks

    def initGui(self) -> None:  # noqa: N802 - QGIS plugin API
        """Create the panel and the server; start it if the user chose auto-start."""
        from qgis.core import QgsProject

        try:
            from qgis.PyQt.QtWidgets import QAction
        except ImportError:  # Qt 6 moved QAction to QtGui
            from qgis.PyQt.QtGui import QAction  # type: ignore[no-redef, unused-ignore]

        from mcp_for_qgis_host import runtime, waiting
        from mcp_for_qgis_host.desktop.activity import UserActivity
        from mcp_for_qgis_host.desktop.live import LiveState
        from mcp_for_qgis_host.desktop.server import DesktopServer
        from mcp_for_qgis_host.desktop.settings import Settings

        runtime.start_qgis()  # adopts the running QGIS
        self.settings = Settings.load()
        self.activity = UserActivity(self.iface)
        self.activity.start()
        self.state = LiveState(self.iface, self.activity)
        self.state.log.start()
        self.state.abandoned = lambda: self.server is not None and self.server.current_abandoned()
        self.registry = self._build_registry()
        self.server = DesktopServer(
            self.registry,
            self._host_info(),
            instance_name=self.settings.instance_name,
            port=self.settings.port,
            base_policy=self._policy,
            approver=self._approve,
            confirm_destructive=lambda: self.settings.confirm_destructive,
            blocked=self._blocked,
            activity=self.activity,
        )
        self.state.instance = self.server.instance_name
        # Long work waits in an event loop instead of freezing the window (ADR-0027).
        waiting.enable(abandoned=self.server.current_abandoned)
        waiting.observe(self.server)
        self._make_dock()
        self.action = QAction("MCP for QGIS", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.setChecked(True)
        self.action.setToolTip("Show the MCP for QGIS panel")
        self.action.toggled.connect(self.dock.setVisible)
        self.iface.addPluginToMenu("&MCP for QGIS", self.action)
        self.iface.addToolBarIcon(self.action)
        project = QgsProject.instance()
        for signal in (project.readProject, project.projectSaved, project.cleared):
            signal.connect(self._republish)
            self._project_signals.append(signal)
        if self.settings.auto_start or os.environ.get("MCP_FOR_QGIS_DESKTOP_AUTOSTART") == "1":
            self.server.start()

    @staticmethod
    def _host_info() -> dict[str, Any]:
        from qgis.core import QgsProcessingUtils

        from mcp_for_qgis_host import runtime

        info = runtime.host_info("desktop")
        # Background jobs write here; QGIS deletes this folder when it exits (ADR-0027).
        info["temp_folder"] = QgsProcessingUtils.tempFolder()
        return info

    def unload(self) -> None:
        """Undo everything initGui did."""
        from mcp_for_qgis_host import waiting

        waiting.disable()  # also cancels a call that is waiting
        if self.server is not None:
            waiting.unobserve(self.server)
            self.server.stop()
        for signal in self._project_signals:
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(self._republish)
        self._project_signals.clear()
        if self.activity is not None:
            self.activity.stop()
        if self.state is not None:
            self.state.stop()
        if self.dock is not None:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        if self.action is not None:
            self.iface.removePluginMenu("&MCP for QGIS", self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None
        _remove_processing_provider()

    # ------------------------------------------------------------------ parts

    def _build_registry(self) -> Any:
        from mcp_for_qgis_host.desktop.host import build_registry

        return build_registry(self.state, python=self.settings.allow_python)

    def _make_dock(self) -> None:
        from qgis.PyQt.QtCore import Qt

        from mcp_for_qgis_host.compat import enum
        from mcp_for_qgis_host.desktop.dock import McpForQgisDock

        self.dock = McpForQgisDock(self.server, self.settings, revert=self._revert,
                               list_changes=self._list_changes, restart=self.restart,
                               parent=self.iface.mainWindow())  # fmt: skip
        self.iface.addDockWidget(enum(Qt, "DockWidgetArea", "RightDockWidgetArea"), self.dock)

    def restart(self) -> None:
        """Rebuild the tools and restart the server with the current settings."""
        was = self.server.listening
        self.server.stop()
        self.registry = self._build_registry()
        self.server.registry = self.registry
        self.server.requested_port = self.settings.port
        self.server.instance_name = self.settings.instance_name or f"qgis-{os.getpid()}"
        self.state.instance = self.server.instance_name
        if was:
            self.server.start()

    def _approve(self, tool: str, message: str, arguments: Any, conn: Any) -> tuple[bool, bool]:
        from mcp_for_qgis_host.desktop.approval import ask_user

        gone = lambda: bool(getattr(conn, "gone", False))  # noqa: E731 - the client left
        return ask_user(self.iface.mainWindow(), tool.replace(".", "_"), message, arguments,
                        conn.client, abandoned=gone)  # fmt: skip

    def _revert(self, change_id: str) -> dict[str, Any]:
        """Revert from the panel (the user's own action: no approval, not in activity)."""
        return dict(self.registry.call("changes.revert", {"change_id": change_id},
                                       CallContext(call_id="panel")))  # fmt: skip

    def _list_changes(self) -> list[dict[str, Any]]:
        result = self.registry.call("changes.list", {"limit": 100}, CallContext(call_id="panel"))
        if result.get("is_error"):
            return []
        return list((result.get("data") or {}).get("changes") or [])

    def _policy(self) -> Any:
        return self.settings.policy()  # settings may be replaced after a save

    def _blocked(self, name: str) -> str | None:
        return self.settings.blocked(name)

    def _republish(self, *_: Any) -> None:
        if self.server is not None:
            self.server.publish()


def _remove_processing_provider() -> None:
    """Take the MCP for QGIS Processing provider out of QGIS (it is added on first use)."""
    try:
        from qgis.core import QgsApplication

        from mcp_for_qgis_host.hydro.provider import PROVIDER_ID

        registry = QgsApplication.processingRegistry()
        provider = registry.providerById(PROVIDER_ID)
        if provider is not None:
            registry.removeProvider(provider)
        from mcp_for_qgis_host import runtime
        from mcp_for_qgis_host.hydro import provider as hydro

        hydro._PROVIDER.clear()
        runtime._PROCESSING_READY = False
    except Exception:  # pragma: no cover - best effort at unload
        log.exception("could not remove the MCP for QGIS Processing provider")


__all__ = ["McpForQgisPlugin"]
