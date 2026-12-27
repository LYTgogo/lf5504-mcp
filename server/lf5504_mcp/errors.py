"""Shared exception / issue types for the LF5504 MCP server.

Two families exist:

* :class:`BridgeError` - protocol level errors.  ``source="bridge"`` means the
  error object came from DoPEBridge (codes such as ``BUSY``, ``PRECONDITION``,
  ``MOTION_DISABLED``, ``GUARD`` ...).  ``source="server"`` means the bridge
  client itself failed (process missing, timeout, exited, ...).
* :class:`ToolError` - MCP tool level errors raised before or after talking to
  the bridge (``CONFIRM_REQUIRED``, ``MOTION_DISABLED``, ``INVALID_ARGUMENT``,
  ``NOT_CONNECTED``, ``ANALYZER_MISSING`` ...).

Both are converted by ``tools.call_tool`` into a normal ``tools/call`` result
with ``isError: true`` and a ``structuredContent`` object of the shape::

    {"ok": false, "tool": "lf5504_xxx",
     "error": {"code": "...", "message": "...", "source": "...", "details": {...}}}
"""

from __future__ import annotations

from typing import Any, Mapping, Optional


def issue(code: str, message: str, **extra: Any) -> dict:
    """Build a ``{code, message, ...}`` object used in errors/warnings lists."""
    item: dict = {"code": code, "message": message}
    for key, value in extra.items():
        if value is not None:
            item[key] = value
    return item


class BridgeError(Exception):
    """Error raised by the bridge client (transport or bridge-reported)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Optional[Mapping[str, Any]] = None,
        source: str = "bridge",
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details) if details else None
        self.source = source

    def to_error(self) -> dict:
        err: dict = {"code": self.code, "message": self.message, "source": self.source}
        if self.details:
            err["details"] = self.details
        return err


class ToolError(Exception):
    """Error raised by a tool handler (argument/gate/local failure)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = str(code)
        self.message = str(message)
        self.hint = hint
        self.details = dict(details) if details else None

    def to_error(self) -> dict:
        err: dict = {"code": self.code, "message": self.message}
        if self.hint:
            err["hint"] = self.hint
        if self.details:
            err["details"] = self.details
        return err
