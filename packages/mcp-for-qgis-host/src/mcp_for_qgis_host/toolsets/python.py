# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The Python escape hatch: run PyQGIS code in the host (ADR-0026).

Off by default. The tool exists only when the user enables it (``mcp-for-qgis serve --allow-python``
or ``python = true`` in their own policy file; a project policy cannot turn it on).

What limits it:

* **Time**: a watchdog raises :class:`ExecutionTimeout` in the running code after
  ``timeout_s``. It interrupts Python code only: a long call into C++ (a Processing algorithm,
  a GDAL read) finishes first.
* **Guards** (a Python audit hook, active only while the code runs, on its thread): file writes,
  deletes and renames follow the policy's allowed folders and protected sources; starting
  processes and loading native libraries (``ctypes``) are refused; network connections are
  refused when the policy turns the network off (TCP and UDP); starting threads and
  replacing the policy are refused. Qt's own classes do their work in C++, where the hook
  does not see it, so their Python entry points are guarded the same way while the code runs
  (:mod:`mcp_for_qgis_host.qtguard`: ``QFile``, ``QSaveFile``, ``QDir``, ``QProcess``, image
  ``save``, ``QNetworkAccessManager``, sockets). Still not seen: files written by GDAL and by
  QGIS classes themselves (``QgsVectorFileWriter``, ``QgsFileDownloader``, a provider's own
  network requests).
* **Journal**: the call runs inside the change journal like any tool, so its project and layer
  changes are logged and revertable, and undone if the code raises. The code itself is kept in
  the changes log.

This is a guard rail, not a security boundary: Python code in the host process can get around
any in-process restriction. Enable it only for agents you would let run code on this machine.
"""

from __future__ import annotations

import ast
import contextlib
import ctypes
import io
import json
import os
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_for_qgis_host import policy, qtguard
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

#: Characters of stdout / stderr / result returned.
MAX_OUTPUT = 20_000
MAX_TIMEOUT = 600.0


class ExecutionTimeout(BaseException):
    """Raised inside running code when its time is up (not caught by ``except Exception``)."""


@dataclass
class Execution:
    """What the code did.

    Args:
        stdout: What it printed (cut at 20 000 characters).
        stderr: What it wrote to stderr.
        result: repr() of the value of the last line, if it is an expression.
        result_json: The same value as JSON, when it converts.
        seconds: Run time.
        truncated: True if output was cut.
    """

    stdout: str
    stderr: str
    result: str | None
    result_json: Any
    seconds: float
    truncated: bool


class PythonToolset(Toolset):
    """Run PyQGIS code in the QGIS host (enabled by the user only)."""

    name = "python"
    description = (
        "Escape hatch: run PyQGIS code in the QGIS host when no tool fits. Time-limited, "
        "guarded (policy paths, no processes), logged and revertable via the changes log."
    )

    def __init__(self) -> None:
        self._namespace: dict[str, Any] | None = None

    @tool(destructive=True, open_world=True)
    def execute(
        self, code: str, *, timeout_s: float = 30.0, reset: bool = False
    ) -> ToolResult[Execution]:
        """Run Python code in the QGIS host and return its output.

        Use a dedicated tool when one exists: they check inputs and results; this does not.
        Names stay defined between calls (``reset`` clears them). Available without import:
        ``project`` (QgsProject.instance()), every ``Qgs*`` class, ``Qgis``, ``processing``.
        The value of the last line is returned when it is an expression.

        Args:
            code: Python source.
            timeout_s: Seconds before the code is interrupted (1-600).
            reset: Start from a fresh namespace.
        """
        if not policy.current().python:
            raise ToolError("python.execute is turned off.", code="disabled",
                            hint="Enable it with: mcp-for-qgis serve --allow-python.")  # fmt: skip
        if not 1 <= timeout_s <= MAX_TIMEOUT:
            raise ToolError(f"timeout_s must be 1-{MAX_TIMEOUT:g}.", code="invalid_arguments")
        try:
            tree = ast.parse(code, "<agent>", "exec")
        except SyntaxError as exc:
            raise ToolError(f"Syntax error, line {exc.lineno}: {exc.msg}",
                            code="invalid_arguments",
                            details={"line": exc.lineno, "text": exc.text}) from None  # fmt: skip
        if reset or self._namespace is None:
            self._namespace = _namespace()
        last = None
        final = tree.body[-1] if tree.body else None
        if isinstance(final, ast.Expr):
            tree.body.pop()
            last = ast.Expression(final.value)
        body = compile(tree, "<agent>", "exec")
        tail = compile(last, "<agent>", "eval") if last is not None else None

        out, err = _Capped(), _Capped()
        started = time.monotonic()
        value: Any = None
        failure: Exception | None = None
        dog = _Watchdog(threading.get_ident())
        try:
            with _watchdog(dog, timeout_s), _guarded(), contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):  # fmt: skip
                try:
                    exec(body, self._namespace)  # noqa: S102 - the point of this tool
                    if tail is not None:
                        value = eval(tail, self._namespace)  # noqa: S307
                    dog.finish()
                except ExecutionTimeout:
                    dog.fired = True
                except Exception as exc:
                    dog.finish()
                    failure = exc
        except ExecutionTimeout:  # delivered just as the code finished
            dog.fired = True
        seconds = round(time.monotonic() - started, 3)
        if dog.fired:
            raise ToolError(
                f"The code was stopped after {timeout_s:g} s.",
                code="timeout",
                hint="Any project changes it made were undone. Raise timeout_s, or use a tool "
                "(for long Processing runs, processing_run returns a job).",
                details={"stdout": out.text(), "stderr": err.text()},
            )
        if failure is not None:
            raise ToolError(
                f"{type(failure).__name__}: {failure}",
                code="python_error",
                hint="Any project changes it made were undone.",
                details={"traceback": _traceback(failure), "stdout": out.text(),
                         "stderr": err.text()},
            )  # fmt: skip
        result = ToolResult(data=Execution(
            stdout=out.text(), stderr=err.text(), result=None if tail is None else _repr(value),
            result_json=_json(value) if tail is not None else None, seconds=seconds,
            truncated=out.truncated or err.truncated,
        ))  # fmt: skip
        if out.truncated or err.truncated:
            result.warn("output_truncated", f"Output was cut at {MAX_OUTPUT:,} characters.",
                        Severity.INFO)  # fmt: skip
        return result


# --------------------------------------------------------------------------- namespace


def _namespace() -> dict[str, Any]:
    from qgis import core
    from qgis.core import QgsProject

    ns: dict[str, Any] = {"__name__": "__agent__", "__builtins__": __builtins__}
    ns.update({k: getattr(core, k) for k in dir(core) if k.startswith("Qgs") or k == "Qgis"})
    ns["project"] = QgsProject.instance()
    with contextlib.suppress(ImportError):
        import processing

        ns["processing"] = processing
    return ns


# --------------------------------------------------------------------------- output


class _Capped(io.TextIOBase):
    def __init__(self) -> None:
        self._parts: list[str] = []
        self._size = 0
        self.truncated = False

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        room = MAX_OUTPUT - self._size
        if room > 0:
            self._parts.append(text[:room])
            self._size += min(len(text), room)
        if len(text) > room:
            self.truncated = True
        return len(text)

    def text(self) -> str:
        return "".join(self._parts)


def _repr(value: Any) -> str:
    try:
        text = repr(value)
    except Exception as exc:  # a broken __repr__
        text = f"<unprintable {type(value).__name__}: {exc}>"
    return text if len(text) <= MAX_OUTPUT else text[:MAX_OUTPUT] + " ..."


def _json(value: Any) -> Any:
    try:
        text = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return value if len(text) <= MAX_OUTPUT else None


def _traceback(exc: BaseException) -> str:
    frames = [f for f in traceback.extract_tb(exc.__traceback__) if f.filename == "<agent>"]
    lines = [f"line {f.lineno}" for f in frames]
    return (" > ".join(lines) + ": " if lines else "") + "".join(
        traceback.format_exception_only(type(exc), exc)
    ).strip()


# --------------------------------------------------------------------------- the watchdog


class _Watchdog:
    def __init__(self, thread_id: int) -> None:
        self.thread_id = thread_id
        self.lock = threading.Lock()
        self.done = False
        self.raised = False
        self.fired = False

    def fire(self) -> None:
        """Timer thread: raise ExecutionTimeout in the running code (once, if not done)."""
        with self.lock:
            if self.done:
                return
            self.raised = True
            ctypes.pythonapi.PyThreadState_SetAsyncExc(
                ctypes.c_ulong(self.thread_id), ctypes.py_object(ExecutionTimeout)
            )

    def finish(self) -> None:
        """Code thread: stop the watchdog; withdraw a timeout not delivered yet."""
        with self.lock:
            if self.done:
                return
            self.done = True
            if self.raised:
                active, _guard.active = getattr(_guard, "active", False), False
                try:
                    ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(self.thread_id),
                                                               None)  # fmt: skip
                finally:
                    _guard.active = active


@contextlib.contextmanager
def _watchdog(dog: _Watchdog, seconds: float) -> Any:
    timer = threading.Timer(seconds, dog.fire)
    timer.daemon = True
    timer.start()
    try:
        yield dog
    finally:
        timer.cancel()
        dog.finish()


# --------------------------------------------------------------------------- the guard

_guard = threading.local()
_hook_installed = False
#: Audit events that write, and which of their arguments are paths written.
_WRITE_EVENTS: dict[str, tuple[int, ...]] = {
    "os.remove": (0,), "os.rmdir": (0,), "os.rename": (0, 1), "os.truncate": (0,),
    "os.mkdir": (0,), "shutil.rmtree": (0,), "shutil.move": (0, 1), "shutil.copyfile": (1,),
    "shutil.copytree": (1,), "os.chmod": (0,), "os.symlink": (1,), "os.link": (1,),
}  # fmt: skip
_PROCESS_EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                   "os.fork", "os.forkpty", "pty.spawn", "os.startfile")  # fmt: skip
_NETWORK_EVENTS = ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind",
                   "socket.gethostbyname", "socket.sendmsg")  # fmt: skip
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if not getattr(_guard, "active", False):
        return
    if event == "open":
        path, mode, flags = [*args, None, None, None][:3]
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and flags & _WRITE_FLAGS
        )
        if writing and isinstance(path, (str, bytes, os.PathLike)):
            _check(path)
    elif event in _WRITE_EVENTS:
        for index in _WRITE_EVENTS[event]:
            path = args[index] if index < len(args) else None
            if isinstance(path, (str, bytes, os.PathLike)):
                _check(path)
    elif event.startswith(_PROCESS_EVENTS):
        raise PermissionError("python.execute may not start processes; use processing_run "
                              "for GRASS, SAGA or GDAL tools.")  # fmt: skip
    elif event.startswith("ctypes."):
        raise PermissionError("python.execute may not use ctypes.")
    elif event in _NETWORK_EVENTS and not policy.current().network:
        raise PermissionError("Network access is turned off by the MCP for QGIS policy.")
    elif event == "_thread.start_new_thread":
        # a new thread would run outside these guards and outlive the time limit
        raise PermissionError("python.execute may not start threads.")
    elif event == "sys.addaudithook":
        raise PermissionError("python.execute may not add audit hooks.")


def _check(path: Any) -> None:
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    try:
        policy.current().check_write(Path(os.fspath(path)))
    except ToolError as exc:
        raise PermissionError(exc.message) from None


@contextlib.contextmanager
def _guarded() -> Any:
    global _hook_installed  # noqa: PLW0603 - an audit hook can be added once only
    if not _hook_installed:
        sys.addaudithook(_hook)
        _hook_installed = True
    import _thread

    def no_threads(*args: Any, **kwargs: Any) -> Any:
        # Python before 3.12 raises no audit event for a new thread
        if getattr(_guard, "active", False):
            raise PermissionError("python.execute may not start threads.")
        return start(*args, **kwargs)

    start = _thread.start_new_thread
    patched = [(m, n) for m in (_thread, threading)
               for n in ("start_new_thread", "_start_new_thread", "_start_joinable_thread")
               if getattr(m, n, None) is start]  # fmt: skip
    for module, name in patched:
        setattr(module, name, no_threads)
    _guard.active = True
    policy.freeze(True)
    try:
        with qtguard.guarded(lambda: getattr(_guard, "active", False), _check,
                             lambda: policy.current().network):  # fmt: skip
            yield
    finally:
        policy.freeze(False)
        _guard.active = False
        for module, name in patched:
            setattr(module, name, start)


__all__ = ["ExecutionTimeout", "PythonToolset"]
