# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Waiting for long work without freezing the QGIS window (ADR-0009, ADR-0027).

In QGIS Desktop every tool call runs on the GUI thread. Work that QGIS can do off that thread
(a Processing algorithm in a ``QgsTask``, a map render job, a child process, a download in a
plain Python thread) is started there, and the tool then waits in a :class:`Wait`: a nested
event loop, so the window keeps painting and the user keeps working.

A nested event loop lets other things happen while the call waits. A ``Wait`` deals with each:

- **Another request arrives.** The desktop server queues it; it runs when this call returns.
- **The user removes a layer the call uses.** The layer is kept alive until the work has
  stopped (it is taken out of the project, but not deleted), the work is cancelled and the
  call fails with ``layer_removed``.
- **The user closes or replaces the project.** The work is cancelled and the call fails with
  ``project_closed``.
- **The user or the AI client cancels**, or the client disconnects: the work is cancelled and
  the call fails with ``cancelled``.
- **QGIS quits.** The work is cancelled and waited for.

Observers (the change journal, the desktop server) are told when a wait starts and ends, so
what the user does meanwhile is not taken for the agent's work.

Headless hosts have no event loop on their main thread: :func:`responsive` is False there and
tools keep their blocking path.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from types import TracebackType
from typing import Any, TypeVar

from mcp_for_qgis_protocol import ToolError

log = logging.getLogger(__name__)

T = TypeVar("T")

#: Milliseconds between checks of the client and the tool's own ``poll``.
WATCH_MS = 50
#: The same while waiting for a plain thread, whose end only a check notices.
THREAD_WATCH_MS = 10

_enabled = False
_abandoned: Callable[[], bool] | None = None
_observers: list[Any] = []
_active: list[Wait] = []


def enable(abandoned: Callable[[], bool] | None = None) -> None:
    """Let tools wait in an event loop: the caller runs one on this (the GUI) thread.

    Args:
        abandoned: Returns True once nobody will read the running call's answer (the client
            disconnected); a wait is then cancelled.
    """
    global _enabled, _abandoned  # noqa: PLW0603 - one GUI thread per process
    _enabled = True
    _abandoned = abandoned


def disable() -> None:
    """Back to blocking waits (plugin unload). A wait in progress is cancelled."""
    global _enabled, _abandoned  # noqa: PLW0603
    _enabled = False
    _abandoned = None
    cancel_active("MCP for QGIS was stopped in QGIS")


def responsive() -> bool:
    """True when tools should wait in an event loop instead of blocking."""
    return _enabled and threading.current_thread() is threading.main_thread()


def observe(observer: Any) -> None:
    """Tell ``observer.wait_started(wait)`` / ``observer.wait_finished(wait)`` about waits."""
    if observer not in _observers:
        _observers.append(observer)


def unobserve(observer: Any) -> None:
    """Stop telling ``observer`` about waits."""
    with contextlib.suppress(ValueError):
        _observers.remove(observer)


def active() -> Wait | None:
    """The wait in progress (the innermost one), if any."""
    return _active[-1] if _active else None


def cancel_active(reason: str) -> bool:
    """Cancel the wait in progress. Returns False when no call is waiting."""
    wait = active()
    if wait is None:
        return False
    wait.cancel(reason)
    return True


class Wait:
    """One wait in a nested event loop; use as a context manager.

    ::

        with Wait(
            "native:buffer", layers=inputs, cancel=task.cancel, block=task.waitForFinished
        ) as wait:
            task.executed.connect(wait.done)
            manager.addTask(task)
            wait.run()

    Leaving the block raises ``ToolError`` if a layer was removed, the project was closed or
    the wait was cancelled; otherwise the work finished normally.

    Args:
        label: What is running, for messages and the MCP for QGIS panel (``native:buffer``,
            ``the map render``).
        layers: Project layers the work reads. Each is kept alive if the user removes it.
        cancel: Asks the work to stop soon; must not block.
        block: Waits for the work to stop without an event loop (used when QGIS quits).
    """

    def __init__(
        self,
        label: str,
        *,
        layers: Iterable[Any] = (),
        cancel: Callable[[], Any] | None = None,
        block: Callable[[], Any] | None = None,
    ) -> None:
        self.label = label
        self.cancel_reason: str | None = None
        self.removed: list[str] = []
        self.project_closed = False
        self.finished = False
        self.started = time.monotonic()
        self._layers = {layer.id(): layer for layer in layers if layer is not None}
        self._cancel = cancel
        self._block = block
        self._pinned: list[Any] = []
        self._loop: Any = None
        self._connections: list[tuple[Any, Any]] = []
        self._quit = False

    @property
    def cancellable(self) -> bool:
        """True if the work can be asked to stop."""
        return self._cancel is not None

    # ------------------------------------------------------------------ context manager

    def __enter__(self) -> Wait:
        from qgis.core import QgsApplication, QgsProject

        project = QgsProject.instance()
        self._connect(project.layersWillBeRemoved, self._layers_removed)
        self._connect(project.cleared, self._project_cleared)
        self._connect(QgsApplication.instance().aboutToQuit, self._quitting)
        _active.append(self)
        for observer in list(_observers):
            _tell(observer, "wait_started", self)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        for signal, slot in self._connections:
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(slot)
        self._connections.clear()
        with contextlib.suppress(ValueError):
            _active.remove(self)
        for observer in list(_observers):
            _tell(observer, "wait_finished", self)
        for layer in self._pinned:
            # Removed by the user while in use: nothing owns it now. Deleted once this call
            # has returned to the event loop, when nothing of the call refers to it.
            with contextlib.suppress(RuntimeError):
                layer.deleteLater()
        self._pinned.clear()
        if exc is None or isinstance(exc, ToolError):
            self.check()  # why the work stopped beats the work's own "it failed"

    def check(self) -> None:
        """Raise if the wait was interrupted.

        Raises:
            ToolError: ``project_closed``, ``layer_removed`` or ``cancelled``.
        """
        if self.project_closed:
            raise ToolError(
                f"The project was closed or replaced while {self.label} was running, so the "
                "call was stopped.",
                code="project_closed",
                hint="Nothing was added by this call. Look at the project that is open now "
                "(project_info) and ask the user before repeating it.",
            )
        if self.removed:
            names = ", ".join(f"'{name}'" for name in self.removed)
            raise ToolError(
                f"Layer {names} was removed from the project while {self.label} was running, "
                "so the call was stopped.",
                code="layer_removed",
                hint="Nothing was added by this call. The user is working in the same "
                "project: check layers_list before repeating it.",
                details={"layers": list(self.removed)},
            )
        if self.cancel_reason is not None:
            raise ToolError(
                f"{self.label[:1].upper()}{self.label[1:]} was cancelled: {self.cancel_reason}.",
                code="cancelled",
                hint="Nothing was added by this call. Do not repeat it unless the user asks.",
            )

    # ------------------------------------------------------------------ waiting

    def done(self, *_: Any) -> None:
        """The work has finished (connect this to its ``finished`` signal)."""
        self.finished = True
        if self._loop is not None:
            self._loop.quit()

    def run(self, poll: Callable[[], Any] | None = None, interval_ms: int = WATCH_MS) -> None:
        """Wait until :meth:`done` is called, keeping QGIS responsive.

        Args:
            poll: Called every ``interval_ms``; it may call :meth:`done` or :meth:`cancel`.
            interval_ms: Milliseconds between checks of the client and ``poll``.
        """
        from qgis.PyQt.QtCore import QEventLoop, QTimer

        if self.finished:
            return
        loop = QEventLoop()
        watch = QTimer()

        def tick() -> None:
            if _abandoned is not None and _abandoned():
                self.cancel("the AI client disconnected")
            if poll is not None:
                poll()

        watch.timeout.connect(tick)
        watch.start(interval_ms)
        self._loop = loop
        try:
            while not self.finished:
                loop.exec()
                if not self.finished and self._quit:
                    # QGIS is closing: every event loop was told to end. Stop the work and
                    # wait for it the blocking way, so nothing is left running on a thread.
                    self.cancel("QGIS is closing")
                    if self._block is not None:
                        self._block()
                    self.finished = True
        finally:
            watch.stop()
            self._loop = None

    def cancel(self, reason: str) -> None:
        """Ask the work to stop; the wait still lasts until it has stopped."""
        if self.cancel_reason is not None or self.finished:
            return
        self.cancel_reason = reason
        if self._cancel is not None:
            try:
                self._cancel()
            except Exception:  # a cancel that fails must not break the user's action
                log.exception("could not cancel %s", self.label)

    # ------------------------------------------------------------------ what the user does

    def _connect(self, signal: Any, slot: Any) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot))

    def _layers_removed(self, layer_ids: list[str]) -> None:
        for layer_id in layer_ids:
            layer = self._layers.pop(layer_id, None)
            if layer is None:
                continue
            try:
                self.removed.append(layer.name())
                # The project deletes only the layers it owns. Without an owner the layer
                # outlives its removal, so a thread still reading it does not crash QGIS.
                layer.setParent(None)
                self._pinned.append(layer)
            except RuntimeError:  # already deleted
                continue
        if self.removed:
            self.cancel("a layer it uses was removed")

    def _project_cleared(self) -> None:
        self.project_closed = True
        self.cancel("the project was closed")

    def _quitting(self) -> None:
        self._quit = True
        if self._loop is not None:
            self._loop.quit()


def in_thread(
    label: str,
    work: Callable[[], T],
    *,
    layers: Iterable[Any] = (),
    cancel: Callable[[], Any] | None = None,
    abandon: bool = False,
) -> T:
    """Run ``work`` on a plain thread and wait for it without freezing QGIS.

    Only for work that touches no QGIS or Qt object: a download with ``urllib``, waiting for
    a child process. On a host without an event loop it simply runs ``work``.

    Args:
        label: What is running (see :class:`Wait`).
        work: The blocking work.
        layers: Project layers the result is about; removing one fails the call.
        cancel: Makes ``work`` return soon (kills the child process, sets a flag it polls).
        abandon: A cancelled wait returns at once and lets the thread finish by itself; its
            result is dropped. Only for work that shares nothing with the caller (a blocked
            socket cannot be interrupted). Otherwise the wait lasts until ``work`` returns.

    Raises:
        ToolError: As :meth:`Wait.check`; whatever ``work`` raises is raised here.
    """
    if not responsive():
        return work()
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = work()
        except BaseException as exc:  # handed to the calling thread
            box["error"] = exc

    thread = threading.Thread(target=target, name="mcp-for-qgis-wait", daemon=True)
    block = None if abandon else thread.join
    with Wait(label, layers=layers, cancel=cancel or (lambda: None), block=block) as wait:
        thread.start()

        def poll() -> None:
            if not thread.is_alive() or (abandon and wait.cancel_reason is not None):
                wait.done()

        wait.run(poll, interval_ms=THREAD_WATCH_MS)
    if "error" in box:
        raise box["error"]
    value: T = box["value"]
    return value


def _tell(observer: Any, method: str, wait: Wait) -> None:
    try:
        getattr(observer, method)(wait)
    except Exception:  # an observer never breaks the call
        log.exception("%s failed in %r", method, observer)


__all__ = [
    "WATCH_MS",
    "Wait",
    "active",
    "cancel_active",
    "disable",
    "enable",
    "in_thread",
    "observe",
    "responsive",
    "unobserve",
]
