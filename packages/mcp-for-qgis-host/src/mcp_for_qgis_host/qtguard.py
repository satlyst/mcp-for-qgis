# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Guards on Qt's own file, process and network classes for ``python.execute`` (ADR-0026).

Python's audit hook does not see what Qt does in C++: ``QFile("x").remove()`` deletes a file
and ``QProcess.startDetached("sh")`` starts a program without an audit event. While guarded
code runs, the Python entry points of those classes are replaced by wrappers that apply the
same rules as the audit hook. Only calls made from Python go through them: QGIS's own C++ code
is not affected, and neither are other threads (``active`` says whether the caller is guarded).

Like the audit hook this is a guard rail, not a security boundary.
"""

from __future__ import annotations

import contextlib
import functools
from collections.abc import Callable, Iterator
from typing import Any

#: QIODevice open modes that write: WriteOnly, Append, Truncate.
_WRITE_MODES = 0x0002 | 0x0004 | 0x0008

Check = Callable[[Any], None]


def _int(flag: Any) -> int:
    """A Qt flag as a number (PyQt6 flags do not convert with int())."""
    value = getattr(flag, "value", flag)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _refuse_process(*_args: Any) -> None:
    raise PermissionError("python.execute may not start processes; use processing_run for "
                          "GRASS, SAGA or GDAL tools.")  # fmt: skip


def _rules(check: Check, network_on: Callable[[], bool]) -> list[tuple[Any, str, Any]]:
    """(class, method name, check(cls, args)) for every guarded entry point."""
    from qgis.PyQt import QtCore, QtGui, QtNetwork

    def own(cls: Any, args: tuple[Any, ...]) -> tuple[Any, tuple[Any, ...]]:
        """Split a call into (instance or None, the other arguments)."""
        if args and isinstance(args[0], cls):
            return args[0], args[1:]
        return None, args

    def file_open(cls: Any, args: tuple[Any, ...]) -> None:
        this, rest = own(cls, args)
        if this is not None and rest and _int(rest[-1]) & _WRITE_MODES:
            check(this.fileName())

    def file_self(cls: Any, args: tuple[Any, ...]) -> None:
        # f.remove() / f.resize(n) / f.setPermissions(p), or the static form with a path first
        this, rest = own(cls, args)
        check(this.fileName() if this is not None else rest[0] if rest else "")

    def file_to(cls: Any, args: tuple[Any, ...]) -> None:
        # f.rename(new) / f.copy(new) / f.link(new), or static (old, new)
        _this, rest = own(cls, args)
        if rest:
            check(rest[-1])

    def file_rename(cls: Any, args: tuple[Any, ...]) -> None:
        this, rest = own(cls, args)
        check(this.fileName() if this is not None else rest[0] if rest else "")
        file_to(cls, args)

    def save_open(cls: Any, args: tuple[Any, ...]) -> None:
        this, _rest = own(cls, args)
        if this is not None:
            check(this.fileName())

    def dir_names(indexes: tuple[int, ...]) -> Callable[[Any, tuple[Any, ...]], None]:
        def rule(cls: Any, args: tuple[Any, ...]) -> None:
            this, rest = own(cls, args)
            if this is None:
                return
            for index in indexes:
                if index < len(rest):
                    check(this.absoluteFilePath(str(rest[index])))

        return rule

    def dir_self(cls: Any, args: tuple[Any, ...]) -> None:
        this, _rest = own(cls, args)
        if this is not None:
            check(this.absolutePath())

    def saved(cls: Any, args: tuple[Any, ...]) -> None:
        # image.save(path, ...); a QIODevice target is checked when it is opened
        _this, rest = own(cls, args)
        if rest and isinstance(rest[0], str):
            check(rest[0])

    def process(_cls: Any, _args: tuple[Any, ...]) -> None:
        _refuse_process()

    def network(_cls: Any, _args: tuple[Any, ...]) -> None:
        if not network_on():
            raise PermissionError("Network access is turned off by the MCP for QGIS policy.")

    qfile, qdir = QtCore.QFile, QtCore.QDir
    rules: list[tuple[Any, str, Any]] = [
        (qfile, "open", file_open),
        (qfile, "remove", file_self),
        (qfile, "resize", file_self),
        (qfile, "setPermissions", file_self),
        (qfile, "moveToTrash", file_self),
        (qfile, "rename", file_rename),
        (qfile, "copy", file_to),
        (qfile, "link", file_to),
        (QtCore.QSaveFile, "open", save_open),
        (qdir, "mkdir", dir_names((0,))),
        (qdir, "mkpath", dir_names((0,))),
        (qdir, "rmdir", dir_names((0,))),
        (qdir, "rmpath", dir_names((0,))),
        (qdir, "remove", dir_names((0,))),
        (qdir, "rename", dir_names((0, 1))),
        (qdir, "removeRecursively", dir_self),
        (QtCore.QProcess, "start", process),
        (QtCore.QProcess, "startDetached", process),
        (QtCore.QProcess, "startCommand", process),
        (QtCore.QProcess, "execute", process),
        (QtCore.QProcess, "open", process),
        (QtGui.QDesktopServices, "openUrl", process),
        (QtGui.QImage, "save", saved),
        (QtGui.QPixmap, "save", saved),
        (QtGui.QPicture, "save", saved),
        (QtGui.QImageWriter, "write", lambda cls, args: check(args[0].fileName())
         if args and isinstance(args[0], cls) and args[0].fileName() else None),
        (QtNetwork.QAbstractSocket, "connectToHost", network),
        (QtNetwork.QAbstractSocket, "bind", network),
        (QtNetwork.QUdpSocket, "writeDatagram", network),
        (QtNetwork.QTcpServer, "listen", network),
    ]  # fmt: skip
    for name in ("get", "post", "put", "head", "deleteResource", "sendCustomRequest"):
        rules.append((QtNetwork.QNetworkAccessManager, name, network))
    with contextlib.suppress(ImportError, AttributeError):
        rules.append((QtNetwork.QSslSocket, "connectToHostEncrypted", network))
    with contextlib.suppress(ImportError):
        from qgis import core

        for name in ("blockingGet", "blockingPost"):
            rules.append((core.QgsNetworkAccessManager, name, network))
        for name in ("get", "post", "head", "put", "deleteResource"):
            rules.append((core.QgsBlockingNetworkRequest, name, network))
    return [(cls, name, rule) for cls, name, rule in rules if hasattr(cls, name)]


@contextlib.contextmanager
def guarded(
    active: Callable[[], bool], check: Check, network_on: Callable[[], bool]
) -> Iterator[None]:
    """Guard Qt's file, process and network entry points while the block runs.

    Args:
        active: True when the calling thread is the guarded one.
        check: Raises PermissionError when a path may not be written.
        network_on: False when the policy turns the network off.
    """
    undo: list[tuple[Any, str, Any]] = []
    missing = object()
    try:
        for cls, name, rule in _rules(check, network_on):
            original = getattr(cls, name)
            undo.append((cls, name, vars(cls).get(name, missing)))
            setattr(cls, name, _wrap(cls, original, rule, active))
        yield
    finally:
        for cls, name, was in reversed(undo):
            if was is missing:
                with contextlib.suppress(AttributeError, TypeError):
                    delattr(cls, name)
            else:
                setattr(cls, name, was)


def _wrap(cls: Any, original: Any, rule: Any, active: Callable[[], bool]) -> Any:
    @functools.wraps(original, assigned=("__name__", "__doc__"), updated=())
    def guarded_call(*args: Any, **kwargs: Any) -> Any:
        if active():
            rule(cls, args)
        return original(*args, **kwargs)

    return guarded_call


__all__ = ["guarded"]
