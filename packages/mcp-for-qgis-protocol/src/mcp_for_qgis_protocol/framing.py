# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
r"""Newline-delimited JSON framing (one UTF-8 JSON message per line).

JSON encoders never emit raw newlines inside a document (they are escaped as ``\n``), so a
newline is an unambiguous frame boundary. Frames are capped at :data:`MAX_FRAME_BYTES` to keep
a misbehaving peer from exhausting memory.
"""

from __future__ import annotations

import json
from typing import Any

from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError

#: Largest accepted frame (64 MiB). Large payloads (rasters, images) travel as files instead.
MAX_FRAME_BYTES = 64 * 1024 * 1024


def encode(message: Any) -> bytes:
    r"""Encode one message as a frame (compact JSON + ``\n``)."""
    data = json.dumps(message, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return data.encode("utf-8") + b"\n"


def decode(line: bytes | str) -> Any:
    """Decode one frame.

    Raises:
        ProtocolError: If the frame is too large or is not valid UTF-8 JSON.
    """
    raw = line.encode("utf-8") if isinstance(line, str) else line
    if len(raw) > MAX_FRAME_BYTES:
        raise ProtocolError(ErrorCode.INVALID_REQUEST, f"frame larger than {MAX_FRAME_BYTES} bytes")
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProtocolError(ErrorCode.PARSE_ERROR, f"invalid JSON frame: {exc}") from exc


class FrameBuffer:
    """Incremental decoder for byte streams that deliver partial frames (sockets).

    Feed it chunks; it returns every complete frame seen so far, in order.
    """

    def __init__(self, max_frame_bytes: int = MAX_FRAME_BYTES) -> None:
        self._buf = bytearray()
        self._max = max_frame_bytes

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add bytes and return the complete frames (without the trailing newline)."""
        self._buf.extend(chunk)
        frames: list[bytes] = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            frame = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            if frame.strip():
                frames.append(frame)
        if len(self._buf) > self._max:
            self._buf.clear()
            raise ProtocolError(
                ErrorCode.INVALID_REQUEST, f"frame larger than {self._max} bytes; buffer dropped"
            )
        return frames

    @property
    def pending(self) -> int:
        """Bytes buffered that do not yet form a complete frame."""
        return len(self._buf)
