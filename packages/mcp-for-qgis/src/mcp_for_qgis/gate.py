# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The permission gate: every tool call passes here before it reaches QGIS (ADR-0026).

In order: blocked tools, read-only mode, the network switch, then in ``ask`` mode the user's
approval for any call that can delete or overwrite: a ``destructive`` tool, or any tool given
``overwrite=true`` and the like (:mod:`mcp_for_qgis_protocol.approval`). Approval uses MCP
elicitation: a form request on the handshake protocol, or an ``input_required`` result (with a
sealed request state binding the answer to these exact arguments) on 2026-07-28. A client
without elicitation cannot ask, so the call is refused with a clear message: the agent must
not ask the user in chat and proceed, because the server cannot check such an answer.
"""

from __future__ import annotations

import hashlib
import json
import logging
import weakref
from collections.abc import Callable
from typing import Any

import mcp_types as types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_for_qgis.catalog import mcp_name
from mcp_for_qgis.policy import Policy
from mcp_for_qgis.results import error_result
from mcp_for_qgis_protocol import approval

log = logging.getLogger(__name__)

APPROVAL = "approval"
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "approve": {"type": "boolean", "title": "Allow this change", "default": False},
        "remember": {
            "type": "boolean",
            "title": "Don't ask again for this tool on the same target in this session",
            "default": False,
        },
    },
    "required": ["approve"],
}


class NeedsInput(Exception):  # noqa: N818 - not an error: a request for the user's answer
    """Raised to answer a 2026-07-28 call with an ``input_required`` result."""

    def __init__(self, result: types.InputRequiredResult) -> None:
        super().__init__("input required")
        self.result = result


class Gate:
    """Applies a :class:`Policy` to tool calls."""

    def __init__(self, policy: Policy, host_confirms: Callable[[], bool] | None = None) -> None:
        self.policy = policy
        #: True when the attached host (QGIS Desktop) can ask the user itself. Approvals then
        #: happen in the QGIS window, where the user is working (ADR-0027).
        self.host_confirms = host_confirms
        self._remembered: weakref.WeakKeyDictionary[Any, set[str]] = weakref.WeakKeyDictionary()
        #: "Don't ask again" on 2026-07-28 (no sessions): remembered for this server process.
        self._process = _ProcessKey()

    async def check(
        self, ctx: Any, spec: Any, arguments: dict[str, Any], params: Any = None
    ) -> dict[str, Any] | None:
        """None if the call may run; otherwise the refusal (a wire-form error result).

        In ask mode with a host that can ask the user (QGIS Desktop), the answer is
        ``{"confirm": {...}}`` instead: the app passes it to the host, which shows the
        approval dialog in QGIS before running the tool.

        Raises:
            NeedsInput: The user's approval must be asked with an ``input_required`` result.
        """
        if spec is None:
            return None  # unknown tool: the app answers with did-you-mean
        name = spec.qualified_name
        pattern = self.policy.blocked(name)
        if pattern is not None:
            return _refuse("tool_blocked", f"{mcp_name(name)} is blocked by the MCP for QGIS "
                           f"policy (rule '{pattern}').", "Do this another way, or ask the user to "
                           "change [tools] blocked in their policy file.")  # fmt: skip
        if self.policy.mode == "read-only" and approval.changes_something(spec, arguments):
            what = "changes the project, layers or files"
            if spec.read_only:  # e.g. map.render with a path
                what = "writes a file when given a path"
            return _refuse(
                "read_only_mode",
                f"MCP for QGIS is in read-only mode; {mcp_name(name)} {what}.",
                "Only read-only tools can run. The user can change the mode (mcp-for-qgis serve "
                "--permission).",
            )
        if not self.policy.network and spec.open_world:
            return _refuse("network_disabled", f"{mcp_name(name)} reaches the internet, which "
                           "the MCP for QGIS policy turns off.", "Use local data.")  # fmt: skip
        if self.policy.mode == "ask" and approval.is_destructive(spec, arguments):
            if self.host_confirms is not None and self.host_confirms():
                return {"confirm": {"tool": mcp_name(name), "message": _message(spec, arguments)}}
            return await self._approve(ctx, spec, arguments, params)
        return None

    # ------------------------------------------------------------------ approval

    async def _approve(
        self, ctx: Any, spec: Any, arguments: dict[str, Any], params: Any
    ) -> dict[str, Any] | None:
        session = ctx.session
        modern = session.protocol_version in MODERN_PROTOCOL_VERSIONS
        connection = self._process if modern else getattr(session, "_connection", None)
        name = spec.qualified_name
        covered = approval.scope(spec, arguments)
        if connection is not None and covered in self._remembered.get(connection, set()):
            return None
        if not _can_elicit(session):
            return _refuse(
                "approval_required",
                f"{mcp_name(name)} needs approval ({approval.reason(spec, arguments)}), and "
                "MCP for QGIS is set to ask the user first, but this client cannot show approval "
                "requests (MCP elicitation).",
                "Tell the user this call needs their approval and stop; do not proceed on a "
                "chat reply. The user can allow it by starting MCP for QGIS with --permission "
                'allow (or mode = "allow" in their policy), or use a client that supports '
                "elicitation.",
            )
        message = _message(spec, arguments)
        token = _fingerprint(name, arguments)
        if modern:
            answer = _input_response(params, token)
            if answer is None:
                raise NeedsInput(types.InputRequiredResult(
                    input_requests={APPROVAL: types.ElicitRequest(
                        params=types.ElicitRequestFormParams(message=message,
                                                             requested_schema=_SCHEMA))},
                    request_state=token,
                ))  # fmt: skip
        else:
            try:
                answer = await session.elicit_form(message, _SCHEMA,
                                                   related_request_id=ctx.request_id)  # fmt: skip
            except Exception as exc:  # the client failed to show it
                log.warning("approval request failed: %s", exc)
                return _refuse("approval_failed", f"The approval request for {mcp_name(name)} "
                               f"could not be shown: {exc}", "Tell the user; do not retry "
                               "without their approval.")  # fmt: skip
        content = answer.content or {}
        if answer.action == "accept" and content.get("approve") is True:
            if content.get("remember") is True and connection is not None:
                self._remembered.setdefault(connection, set()).add(covered)
            return None
        verb = {"accept": "did not approve", "decline": "declined", "cancel": "cancelled"}
        return _refuse("not_approved", f"The user {verb.get(answer.action, 'declined')} "
                       f"{mcp_name(name)}.", "Do not retry it; ask the user what they want "
                       "instead.")  # fmt: skip


class _ProcessKey:
    """A weak-referenceable key for approvals remembered per process."""


def _can_elicit(session: Any) -> bool:
    caps = getattr(session, "client_capabilities", None)
    elicitation = getattr(caps, "elicitation", None)
    if elicitation is None:
        return False
    form, url = getattr(elicitation, "form", None), getattr(elicitation, "url", None)
    return form is not None or url is None  # an empty object means form support


def _input_response(params: Any, token: str) -> types.ElicitResult | None:
    """The client's answer on a 2026-07-28 retry, if it is for these exact arguments."""
    if params is None or getattr(params, "request_state", None) != token:
        return None
    responses = getattr(params, "input_responses", None) or {}
    answer = responses.get(APPROVAL)
    return answer if isinstance(answer, types.ElicitResult) else None


def _fingerprint(name: str, arguments: dict[str, Any]) -> str:
    body = json.dumps({"tool": name, "arguments": arguments}, sort_keys=True, default=str)
    return "approve:" + hashlib.sha256(body.encode()).hexdigest()


def _message(spec: Any, arguments: dict[str, Any]) -> str:
    summary = (spec.description or "").strip().splitlines()[0] if spec.description else ""
    shown = json.dumps(arguments, default=str)
    if len(shown) > 600:
        shown = shown[:600] + " ..."
    return (f"MCP for QGIS wants to run {mcp_name(spec.qualified_name)} ({summary}) - "
            f"{approval.reason(spec, arguments)}.\nArguments: {shown}\nChanges are logged and "
            "can be reverted with changes_revert; a replaced file cannot.")  # fmt: skip


def _refuse(code: str, message: str, hint: str) -> dict[str, Any]:
    return error_result(code, message, hint, refused_by="policy")


__all__ = ["Gate", "NeedsInput"]
