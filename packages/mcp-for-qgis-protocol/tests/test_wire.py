# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
from __future__ import annotations

import io
import math

import pytest

from mcp_for_qgis_protocol import CallContext, ToolRegistry, Toolset, framing, jsonrpc, tool
from mcp_for_qgis_protocol.dispatcher import HostDispatcher, serve_stream
from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError


class Echo(Toolset):
    name = "echo"
    description = "Echo."

    @tool(read_only=True)
    def say(self, text: str) -> dict[str, str]:
        """Echo text.

        Args:
            text: Text to echo.
        """
        return {"text": text}


def make(token: str | None = None) -> HostDispatcher:
    reg = ToolRegistry()
    reg.register(Echo())
    return HostDispatcher(reg, {"name": "test-host", "mode": "test"}, token=token)


# ---------------------------------------------------------------- framing


def test_encode_decode_roundtrip() -> None:
    msg = {"a": "naïve\nline", "b": [1, 2]}
    frame = framing.encode(msg)
    assert frame.endswith(b"\n") and frame.count(b"\n") == 1
    assert framing.decode(frame) == msg
    assert framing.decode(frame.decode()) == msg


def test_encode_rejects_nan() -> None:
    with pytest.raises(ValueError, match="JSON compliant"):
        framing.encode({"x": math.nan})


def test_decode_errors() -> None:
    with pytest.raises(ProtocolError) as err:
        framing.decode(b"{nope")
    assert err.value.code == ErrorCode.PARSE_ERROR


def test_frame_buffer_partial_and_limit() -> None:
    buf = framing.FrameBuffer(max_frame_bytes=32)
    assert buf.feed(b'{"a":1}\n{"b"') == [b'{"a":1}']
    assert buf.pending == 4
    assert buf.feed(b":2}\n\n") == [b'{"b":2}']
    with pytest.raises(ProtocolError):
        buf.feed(b"x" * 40)
    assert buf.pending == 0


# ---------------------------------------------------------------- jsonrpc


def test_message_builders_and_kinds() -> None:
    req = jsonrpc.request(1, "tools.list")
    assert jsonrpc.is_request(req) and not jsonrpc.is_notification(req)
    note = jsonrpc.notification("progress", {"p": 1})
    assert jsonrpc.is_notification(note)
    resp = jsonrpc.response(1, {})
    assert jsonrpc.is_response(resp)
    err = jsonrpc.error_response(1, ErrorCode.INTERNAL_ERROR, "x", {"d": 1})
    assert err["error"] == {"code": -32603, "message": "x", "data": {"d": 1}}
    assert jsonrpc.request(2, "m", {"a": 1})["params"] == {"a": 1}


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {"jsonrpc": "1.0", "method": "x"},
        {"jsonrpc": "2.0", "method": ""},
        {"jsonrpc": "2.0", "method": "x", "params": [1]},
        {"jsonrpc": "2.0", "result": 1},
        {"jsonrpc": "2.0"},
        {"jsonrpc": "2.0", "method": "x", "id": 1.5},
    ],
)
def test_validate_message_rejects(bad: object) -> None:
    with pytest.raises(ProtocolError):
        jsonrpc.validate_message(bad)


# ---------------------------------------------------------------- dispatcher


def test_hello_list_call() -> None:
    d = make()
    hello = d.handle(jsonrpc.request(1, "host.hello", {"protocol_versions": [1, 2]}))
    assert hello is not None
    assert hello["result"] == {"protocol_version": 1, "host": {"name": "test-host", "mode": "test"}}
    listed = d.handle(jsonrpc.request(2, "tools.list"))
    assert listed is not None
    assert listed["result"]["toolsets"][0]["tools"][0]["name"] == "echo.say"
    called = d.handle(
        jsonrpc.request(3, "tools.call", {"name": "echo.say", "arguments": {"text": "hi"}})
    )
    assert called is not None
    assert called["result"]["data"] == {"text": "hi"}
    assert d.handle(jsonrpc.request(4, "host.ping")) == jsonrpc.response(4, {})


def test_errors() -> None:
    d = make()
    unknown = d.handle(jsonrpc.request(1, "nope"))
    assert unknown is not None and unknown["error"]["code"] == ErrorCode.METHOD_NOT_FOUND
    bad_call = d.handle(jsonrpc.request(2, "tools.call", {"arguments": {}}))
    assert bad_call is not None and bad_call["error"]["code"] == ErrorCode.INVALID_PARAMS
    bad_version = d.handle(jsonrpc.request(3, "host.hello", {"protocol_versions": [99]}))
    assert bad_version is not None
    assert bad_version["error"]["code"] == ErrorCode.PROTOCOL_VERSION_UNSUPPORTED
    invalid = d.handle({"nope": 1})
    assert invalid is not None and invalid["error"]["code"] == ErrorCode.INVALID_REQUEST
    assert d.handle(jsonrpc.notification("nope")) is None  # errors on notifications are silent
    assert d.handle(jsonrpc.response(9, {})) is None  # stray responses ignored


def test_token_required() -> None:
    d = make(token="s3cret")
    denied = d.handle(jsonrpc.request(1, "tools.list"))
    assert denied is not None and denied["error"]["code"] == ErrorCode.UNAUTHORIZED
    wrong = d.handle(jsonrpc.request(2, "host.hello", {"token": "x"}))
    assert wrong is not None and wrong["error"]["code"] == ErrorCode.UNAUTHORIZED
    ok = d.handle(jsonrpc.request(3, "host.hello", {"token": "s3cret"}))
    assert ok is not None and "result" in ok
    listed = d.handle(jsonrpc.request(4, "tools.list"))
    assert listed is not None and "result" in listed


def test_internal_error_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    d = make()

    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("kaput")

    monkeypatch.setattr(d.registry, "toolsets", boom)
    out = d.handle(jsonrpc.request(1, "tools.list"))
    assert out is not None and out["error"]["code"] == ErrorCode.INTERNAL_ERROR
    assert d.handle(jsonrpc.notification("tools.list")) is None


def test_serve_stream_until_shutdown() -> None:
    frames = b"".join(
        [
            framing.encode(jsonrpc.request(1, "host.hello", {})),
            b"\n",
            b"{broken\n",
            framing.encode(jsonrpc.request(2, "tools.call", {"name": "say", "arguments": {}})),
            framing.encode(jsonrpc.request(3, "host.shutdown")),
            framing.encode(jsonrpc.request(4, "host.ping")),  # never processed
        ]
    )
    out = io.BytesIO()
    serve_stream(make(), io.BytesIO(frames), out)
    replies = [framing.decode(line) for line in out.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [1, None, 2, 3]
    assert replies[1]["error"]["code"] == ErrorCode.PARSE_ERROR
    assert replies[2]["result"]["error"]["code"] == "invalid_arguments"


def test_progress_notifications_reach_stream() -> None:
    class Slow(Toolset):
        name = "slow"

        @tool(read_only=True)
        def run(self, ctx: CallContext) -> None:
            """Report progress."""
            ctx.report_progress(50, 100, "halfway")

    reg = ToolRegistry()
    reg.register(Slow())
    frames = framing.encode(jsonrpc.request(7, "tools.call", {"name": "slow.run"}))
    out = io.BytesIO()
    serve_stream(HostDispatcher(reg, {}), io.BytesIO(frames), out)
    msgs = [framing.decode(line) for line in out.getvalue().splitlines()]
    assert msgs[0]["method"] == "progress"
    assert msgs[0]["params"] == {
        "call_id": "7",
        "progress": 50,
        "total": 100,
        "message": "halfway",
    }
    assert msgs[1]["id"] == 7


def test_around_call_can_refuse_or_decorate() -> None:
    seen: list[tuple[str, object, dict]] = []

    def around(name: str, arguments: object, params: dict, run: object) -> dict:
        seen.append((name, arguments, params))
        if params.get("confirm"):
            return {"is_error": True, "error": {"code": "not_approved", "message": "no"}}
        result = run()  # type: ignore[operator]
        result["activity"] = ["the user selected 3 features"]
        return result

    d = make()
    d.around_call = around
    ok = d.handle(
        jsonrpc.request(1, "tools.call", {"name": "echo.say", "arguments": {"text": "a"}})
    )
    assert ok is not None and ok["result"]["activity"] == ["the user selected 3 features"]
    refused = d.handle(
        jsonrpc.request(
            2, "tools.call", {"name": "echo.say", "arguments": {}, "confirm": {"reason": "ask"}}
        )
    )
    assert refused is not None and refused["result"]["error"]["code"] == "not_approved"
    assert seen[1][2]["confirm"] == {"reason": "ask"}


def test_a_running_call_can_be_cancelled() -> None:
    """``tools.cancel`` reaches a call that is running: a host that handles messages while
    a tool waits (QGIS Desktop) gets it in the middle of the call."""
    holder: dict[str, HostDispatcher] = {}
    seen: dict[str, object] = {}

    class Slow(Toolset):
        name = "slow"
        description = "Slow."

        @tool(read_only=True)
        def work(self, ctx: CallContext) -> dict[str, bool]:
            """Wait, as a long tool would.

            Args:
                ctx: The call.
            """
            before = ctx.cancelled
            cancel = jsonrpc.request(9, "tools.cancel", {"call_id": ctx.call_id})
            seen["reply"] = holder["d"].handle(cancel)  # arrives while this call runs
            return {"before": before, "after": ctx.cancelled}

    reg = ToolRegistry()
    reg.register(Slow())
    d = holder["d"] = HostDispatcher(reg, {})
    call = jsonrpc.request(1, "tools.call", {"name": "slow.work", "call_id": "c1"})
    reply = d.handle(call)
    assert reply is not None and reply["result"]["data"] == {"before": False, "after": True}
    assert seen["reply"] == jsonrpc.response(9, {"cancelled": True})
    # Not running (finished, or never started): nothing to cancel.
    late = d.handle(jsonrpc.request(2, "tools.cancel", {"call_id": "c1"}))
    assert late == jsonrpc.response(2, {"cancelled": False})
    assert d.cancel("unknown") is False
