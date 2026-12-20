# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The MCP for QGIS host server inside QGIS Desktop (live mode, ADR-0027).

A ``QTcpServer`` on the GUI thread serves the MCP for QGIS Host Protocol on a loopback port. Every
connection must start with ``host.hello`` and the per-launch token from the connection file
(:mod:`mcp_for_qgis_protocol.discovery`). Calls are queued and run one at a time, on the GUI thread,
where QGIS objects must be used. A tool that opens a nested event loop (an approval dialog, an
"ask the user" wait, a long run waiting in :mod:`mcp_for_qgis_host.waiting`) can therefore never let
a second call slip in underneath it: messages that arrive meanwhile stay in the queue. The
one exception is ``tools.cancel``, which is handled at once: it stops the call that is
waiting, or takes a call that has not started out of the queue.

Around every tool call (``around_call``) the server:

1. refuses it if the user paused the agent;
2. asks the user in QGIS when the MCP for QGIS server or the plugin settings require approval;
3. applies the safety policy of that connection (plugin settings merged with the server's);
4. records the call for the activity panel, and attaches what the user did since the agent's
   last call, so the agent never works from a stale picture.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal
from qgis.PyQt.QtNetwork import QHostAddress, QTcpServer, QTcpSocket

from mcp_for_qgis_host import policy, waiting
from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_protocol import approval, discovery, framing, jsonrpc
from mcp_for_qgis_protocol.dispatcher import HostDispatcher
from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError
from mcp_for_qgis_protocol.registry import ToolRegistry

log = logging.getLogger(__name__)

#: Most AI clients connected at once.
MAX_CLIENTS = 4

#: approve(tool, message, arguments, connection) -> (approved, remember)
Approver = Callable[[str, str, Any, "Connection"], "tuple[bool, bool]"]


@dataclass
class CallRecord:
    """One agent call, for the activity panel."""

    seq: int
    tool: str
    arguments: Any
    client: str
    started: float
    seconds: float = 0.0
    status: str = "running"  # running | ok | error | refused | cancelled
    message: str = ""
    warnings: list[str] = field(default_factory=list)
    change: str = ""


class Connection:
    """One connected AI client."""

    def __init__(self, server: DesktopServer, socket: QTcpSocket, number: int) -> None:
        self.server = server
        self.socket = socket
        self.number = number
        self.buffer = framing.FrameBuffer()
        self.dispatcher = HostDispatcher(
            server.registry,
            server.host_info(),
            token=server.token,
            notify=self.send,
            around_call=server.around_call,
        )
        #: Tools the user allowed with "don't ask again" for this client.
        #: Each entry is one tool on one target (:func:`mcp_for_qgis_protocol.approval.scope`).
        self.remembered: set[str] = set()
        #: The run just approved as a plan, so it is not asked again when it runs here.
        self.approved_once: str | None = None
        self.connected_at = time.time()
        #: Set when the socket closes; a dialog or request still open for this client closes.
        self.gone = False

    @property
    def client(self) -> str:
        """The client's name from the handshake (``mcp-for-qgis 0.1``), or its number."""
        info = self.dispatcher.hello_params.get("client") or {}
        name = info.get("name") if isinstance(info, dict) else None
        return f"{name} {info.get('version', '')}".strip() if name else f"client {self.number}"

    @property
    def authenticated(self) -> bool:
        """True after a successful handshake."""
        return bool(self.dispatcher.hello_params)

    def policy(self) -> policy.HostPolicy:
        """This connection's policy: the plugin's settings merged with the server's."""
        base = self.server.base_policy()
        sent = self.dispatcher.hello_params.get("policy")
        if not isinstance(sent, dict):
            return base
        try:
            return base.merge(policy.HostPolicy.from_dict(sent))
        except (TypeError, ValueError, AttributeError):
            log.error("malformed policy from %s: refusing all writes", self.client)
            return policy.HostPolicy(write_roots=(), python=False)

    def send(self, message: dict[str, Any]) -> None:
        """Send a message to this client; does nothing once it has disconnected."""
        if self.gone:
            return  # the socket may already be deleted (deleteLater ran in a nested loop)
        try:
            if self.socket.state() == enum(QTcpSocket, "SocketState", "ConnectedState"):
                self.socket.write(framing.encode(message))
                self.socket.flush()
        except RuntimeError:  # deleted underneath us
            self.gone = True


class DesktopServer(QObject):  # type: ignore[misc]  # PyQt base class
    """Serves the host protocol to AI clients from inside QGIS.

    Args:
        registry: The tools (every headless toolset plus the live ones).
        info: Facts for ``host.hello``.
        instance_name: Name shown to the user and used by ``mcp-for-qgis serve --instance``.
        port: TCP port on 127.0.0.1; 0 picks a free one.
        base_policy: The plugin's own safety settings (called for each call, so changes in the
            settings apply at once).
        approver: Shows the approval dialog; returns ``(approved, remember)``.
        confirm_destructive: Plugin setting: ask before every destructive tool, whatever the
            server's permission mode.
        blocked: Plugin setting: the pattern blocking a tool name, or None.
        activity: Collects what the user does between agent calls (optional).
    """

    calls_changed = pyqtSignal(object)  # CallRecord
    #: A call started or stopped waiting in an event loop (the panel shows it, with Cancel).
    waiting_changed = pyqtSignal()
    clients_changed = pyqtSignal()
    state_changed = pyqtSignal()

    def __init__(
        self,
        registry: ToolRegistry,
        info: dict[str, Any],
        *,
        instance_name: str = "",
        port: int = 0,
        base_policy: Callable[[], policy.HostPolicy] | None = None,
        approver: Approver | None = None,
        confirm_destructive: Callable[[], bool] | None = None,
        blocked: Callable[[str], str | None] | None = None,
        activity: Any = None,
    ) -> None:
        super().__init__()
        self.registry = registry
        self._info = info
        self.instance_name = instance_name or f"qgis-{os.getpid()}"
        self.requested_port = port
        self.token = ""
        self.base_policy = base_policy or policy.current
        self.approver = approver
        self.confirm_destructive = confirm_destructive or (lambda: False)
        self.blocked = blocked or (lambda _name: None)
        self.activity = activity
        self.paused = False
        self.calls: deque[CallRecord] = deque(maxlen=500)
        self.connections: list[Connection] = []
        self._server: QTcpServer | None = None
        self._queue: deque[tuple[Connection, Any]] = deque()
        self._busy = False
        self._seq = 0
        self._numbers = 0
        self._current: Connection | None = None
        #: True while tool code runs (not during approval): then the activity tracker is off.
        self._in_tool = False
        self.error = ""

    # ------------------------------------------------------------------ lifecycle

    @property
    def listening(self) -> bool:
        """True while accepting connections."""
        return self._server is not None and self._server.isListening()

    @property
    def port(self) -> int:
        """The port listened on (0 when stopped)."""
        return int(self._server.serverPort()) if self.listening and self._server else 0

    @property
    def busy(self) -> bool:
        """True while an agent call runs."""
        return self._busy

    def host_info(self) -> dict[str, Any]:
        """``host.hello`` facts: the runtime's, plus live-mode capabilities."""
        return {**self._info, "mode": "desktop", "instance": self.instance_name,
                "confirm": True, "live": True, "cancel": True}  # fmt: skip

    def start(self) -> bool:
        """Listen and publish the connection file. Returns False (and sets ``error``) on failure."""
        if self.listening:
            return True
        self.token = secrets.token_urlsafe(32)
        server = QTcpServer(self)
        server.setMaxPendingConnections(MAX_CLIENTS)
        address = QHostAddress(enum(QHostAddress, "SpecialAddress", "LocalHost"))
        if not server.listen(address, self.requested_port):
            self.error = (f"Could not listen on 127.0.0.1:{self.requested_port}: "
                          f"{server.errorString()}")  # fmt: skip
            log.error(self.error)
            server.deleteLater()
            self.state_changed.emit()
            return False
        server.newConnection.connect(self._accept)
        self._server = server
        self.error = ""
        self.publish()
        log.info("MCP for QGIS listening on 127.0.0.1:%d as '%s'", self.port, self.instance_name)
        self.state_changed.emit()
        return True

    def publish(self, project: str = "") -> None:
        """(Re)write the connection file (also when the project or name changes)."""
        if not self.listening:
            return
        from qgis.core import Qgis, QgsProject

        discovery.write(discovery.Instance(
            name=self.instance_name, pid=os.getpid(), port=self.port, token=self.token,
            qgis_version=Qgis.version(), project=project or QgsProject.instance().fileName(),
        ))  # fmt: skip

    def stop(self) -> None:
        """Disconnect every client, stop listening and remove the connection file."""
        discovery.remove()
        for conn in list(self.connections):
            conn.socket.abort()
        self.connections.clear()
        self._queue.clear()
        if self._server is not None:
            self._server.close()
            self._server.deleteLater()
            self._server = None
        self.token = ""
        self.clients_changed.emit()
        self.state_changed.emit()

    def set_paused(self, paused: bool) -> None:
        """Pause or resume the agent: while paused every tool call is refused."""
        self.paused = paused
        self.state_changed.emit()

    # ------------------------------------------------------------------ connections

    def _accept(self) -> None:
        assert self._server is not None
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                break
            if not socket.peerAddress().isLoopback() or len(self.connections) >= MAX_CLIENTS:
                log.warning("refused a connection from %s", socket.peerAddress().toString())
                socket.abort()
                socket.deleteLater()
                continue
            self._numbers += 1
            conn = Connection(self, socket, self._numbers)
            self.connections.append(conn)
            socket.readyRead.connect(lambda c=conn: self._read(c))
            socket.disconnected.connect(lambda c=conn: self._drop(c))
            self.clients_changed.emit()

    def current_abandoned(self) -> bool:
        """True if the client whose call is running has disconnected."""
        return self._current is not None and self._current.gone

    def _drop(self, conn: Connection) -> None:
        conn.gone = True
        if conn in self.connections:
            self.connections.remove(conn)
            self._queue = deque(item for item in self._queue if item[0] is not conn)
            conn.socket.deleteLater()
            self.clients_changed.emit()

    def _read(self, conn: Connection) -> None:
        data = bytes(conn.socket.readAll())
        try:
            frames = conn.buffer.feed(data)
        except ProtocolError as exc:
            conn.send(jsonrpc.error_response(None, exc.code, exc.message))
            conn.socket.disconnectFromHost()
            return
        for frame in frames:
            if not frame.strip():
                continue
            try:
                message = framing.decode(frame)
            except ProtocolError as exc:
                conn.send(jsonrpc.error_response(None, exc.code, exc.message))
                continue
            if isinstance(message, dict) and message.get("method") == "tools.cancel":
                self._cancel_requested(conn, message)  # not queued: it is about a queued call
            else:
                self._queue.append((conn, message))
        self._schedule()

    def _cancel_requested(self, conn: Connection, message: dict[str, Any]) -> None:
        """``tools.cancel`` from a client: stop its running call, or drop its queued one."""
        params = message.get("params")
        call_id = str(params.get("call_id")) if isinstance(params, dict) else ""
        cancelled = False
        if conn.authenticated and call_id:
            if conn is self._current and conn.dispatcher.cancel(call_id):
                waiting.cancel_active("the AI client cancelled the call")
                cancelled = True
            else:
                cancelled = self._unqueue(conn, call_id)
        if message.get("id") is not None:
            conn.send(jsonrpc.response(message["id"], {"cancelled": cancelled}))

    def _unqueue(self, conn: Connection, call_id: str) -> bool:
        for item in list(self._queue):
            owner, queued = item
            params = queued.get("params") if isinstance(queued, dict) else None
            if (owner is conn and isinstance(params, dict) and queued.get("method") == "tools.call"
                    and str(params.get("call_id", queued.get("id"))) == call_id):  # fmt: skip
                self._queue.remove(item)
                if queued.get("id") is not None:
                    conn.send(jsonrpc.response(queued["id"], _refusal(
                        "cancelled", "The call was cancelled before it started.",
                        "Nothing was run.")))  # fmt: skip
                return True
        return False

    # ------------------------------------------------------------------ waiting calls

    @property
    def waiting_for(self) -> str:
        """What the running call is waiting for in an event loop ("" when it is not)."""
        wait = waiting.active()
        return wait.label if wait is not None and self._busy else ""

    def cancel_current(self, reason: str = "the user cancelled it in QGIS") -> bool:
        """Cancel the call that is waiting (the panel's Cancel button). False if none is."""
        return self._busy and waiting.cancel_active(reason)

    def wait_started(self, _wait: Any) -> None:
        """A call waits in an event loop: from here on, changes in QGIS are the user's."""
        if self.activity is not None and self._in_tool:
            self.activity.agent_running = False
        self.waiting_changed.emit()

    def wait_finished(self, _wait: Any) -> None:
        """The wait is over: the tool goes on working."""
        if self.activity is not None and self._in_tool and waiting.active() is None:
            self.activity.agent_running = True
        self.waiting_changed.emit()

    def _schedule(self) -> None:
        if self._queue and not self._busy:
            QTimer.singleShot(0, self._drain)

    def _drain(self) -> None:
        """Handle queued messages one at a time (re-entry safe).

        An error with one message never stops the queue: other clients would wait forever.
        """
        try:
            while self._queue and not self._busy:
                self._handle_next()
        finally:
            self._schedule()

    def _handle_next(self) -> None:
        conn, message = self._queue.popleft()
        if conn not in self.connections:
            return
        was = conn.authenticated
        self._busy = True
        self._current = conn
        try:
            reply = conn.dispatcher.handle(message)
        finally:
            self._busy = False
            self._current = None
        if reply is not None:
            conn.send(reply)
        if not was and conn.authenticated:
            self.clients_changed.emit()
        if conn.dispatcher.shutdown_requested and not conn.gone:
            # A desktop host is the user's QGIS: a client may disconnect, never close it.
            conn.dispatcher.shutdown_requested = False
            conn.socket.disconnectFromHost()

    # ------------------------------------------------------------------ the call wrapper

    def around_call(
        self, name: str, arguments: Any, params: dict[str, Any], run: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """Pause, approval, per-connection policy, activity notes (see the module docstring)."""
        conn = self._current
        self._seq += 1
        record = CallRecord(self._seq, name, arguments, conn.client if conn else "?", time.time())
        self.calls.append(record)
        self.calls_changed.emit(record)
        notes = self.activity.take() if self.activity is not None else []
        result = self._guarded(name, arguments, params, run, conn)
        record.seconds = time.time() - record.started
        error = result.get("error") or {}
        if result.get("is_error"):
            code = error.get("code")
            record.status = ("refused" if code in REFUSALS
                             else "cancelled" if code == "cancelled" else "error")  # fmt: skip
            record.message = str(error.get("message", ""))
        else:
            record.status = "ok"
        record.warnings = [str(w.get("code")) for w in result.get("warnings") or []]
        record.change = str((result.get("change") or {}).get("id", ""))
        if notes:
            result["user_activity"] = notes
        self.calls_changed.emit(record)
        return result

    def _guarded(
        self, name: str, arguments: Any, params: dict[str, Any],
        run: Callable[[], dict[str, Any]], conn: Connection | None,
    ) -> dict[str, Any]:  # fmt: skip
        if self.paused:
            return _refusal("paused_by_user", "The user paused the agent in QGIS.",
                            "Wait for the user to resume it from the MCP for QGIS panel in QGIS, "
                            "then continue. Do not retry in a loop.")  # fmt: skip
        try:
            spec = self.registry.resolve(name).spec
        except Exception:
            return run()  # unknown tool: the registry answers with did-you-mean
        # A background run reaches QGIS as processing.plan: blocking and approving follow
        # the tool the user knows, processing.run (audit 2026-12-12).
        known = approval.public_name(spec.qualified_name)
        pattern = self.blocked(known) or self.blocked(spec.qualified_name)
        if pattern is not None:
            return _refusal(
                "tool_blocked",
                f"{known} is blocked in the MCP for QGIS settings in QGIS (rule '{pattern}').",
                "Do this another way, or ask the user to change the blocked tools in the "
                "MCP for QGIS panel.",
            )
        confirm = params.get("confirm")
        given = arguments if isinstance(arguments, dict) else None
        wants = isinstance(confirm, dict) or (
            self.confirm_destructive() and approval.is_destructive(spec, given)
        )
        # "Don't ask again" covers this tool on this target only. A run the user approved as
        # a plan is not asked a second time when it then runs here.
        covered = approval.scope(spec, given)
        once = conn is not None and conn.approved_once == covered
        if conn is not None:
            conn.approved_once = None
        if wants and conn is not None and covered not in conn.remembered and not once:
            message = (confirm or {}).get("message") if isinstance(confirm, dict) else None
            if self.approver is None:
                return _refusal("approval_required", f"{known} needs the user's "
                                "approval, and QGIS cannot show the dialog.",
                                "Tell the user and stop.")  # fmt: skip
            approved, remember = self.approver(
                known, message or _describe(spec, arguments), arguments, conn
            )
            if not approved:
                return _refusal("not_approved", f"The user declined {known} in "
                                "QGIS.", "Do not retry it; ask the user what they want "
                                "instead.")  # fmt: skip
            if remember:
                conn.remembered.add(covered)
            if known != spec.qualified_name:
                conn.approved_once = covered
        before = policy.current()
        policy.set_current(conn.policy() if conn is not None else self.base_policy())
        if self.activity is not None:
            self.activity.agent_running = True
        self._in_tool = True
        try:
            return run()
        finally:
            self._in_tool = False
            policy.set_current(before)
            if self.activity is not None:
                self.activity.agent_running = False


#: Error codes that mean "not run" rather than "failed".
REFUSALS = frozenset({"paused_by_user", "not_approved", "approval_required", "protected_layer",
                      "path_not_allowed", "disabled", "tool_blocked"})  # fmt: skip


def _refusal(code: str, message: str, hint: str) -> dict[str, Any]:
    error = {"code": code, "message": message, "hint": hint, "details": {"refused_by": "qgis"}}
    return {"is_error": True, "error": error, "warnings": []}


def _describe(spec: Any, arguments: Any) -> str:
    summary = (spec.description or "").strip().splitlines()[0] if spec.description else ""
    known = approval.public_name(spec.qualified_name)
    if known != spec.qualified_name:
        summary = "run a QGIS Processing algorithm"
    why = approval.reason(spec, arguments if isinstance(arguments, dict) else None)
    return f"The AI wants to run {known}: {summary} ({why})."


__all__ = ["REFUSALS", "CallRecord", "Connection", "DesktopServer", "ErrorCode"]
