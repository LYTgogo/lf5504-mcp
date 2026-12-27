"""Zero-dependency MCP stdio server for LF5504 (newline-delimited JSON-RPC 2.0).

Supported client requests::

    initialize                 protocol version negotiation
                               (2025-06-18 / 2025-03-26 / 2024-11-05)
    notifications/initialized  ignored (any notification is ignored)
    ping                       -> {}
    tools/list                 -> {"tools": [...]}
    tools/call                 -> {content, structuredContent, isError}

Unknown methods return JSON-RPC error -32601; malformed JSON returns -32700;
structurally invalid requests -32600; unknown tools / bad call parameters
-32602.  Tool execution failures are reported inside the ``tools/call`` result
with ``isError: true`` (never as JSON-RPC errors).

**stdout carries protocol JSON lines only.**  Diagnostics go to stderr or to
the optional ``LF5504_MCP_LOG`` file.  After grabbing the real stdout handle
the server points ``sys.stdout`` at stderr so stray ``print`` calls cannot
corrupt the protocol stream.
"""

from __future__ import annotations

import atexit
import json
import sys
import threading
import time
from typing import Any, Optional, TextIO

from . import __version__
from .config import (
    SERVER_NAME,
    ServerConfig,
    configure_logging,
    get_logger,
)
from .jsonutil import json_safe
from .tools import TOOL_SPECS, ToolContext, build_context, call_tool, cleanup, list_tools

#: Protocol revisions this server implements (newest first).
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "LF5504 / DOLI EDCi50 试验机 MCP 服务器（初始原型，非原厂软件替代品）。"
    "默认只读：动作工具需要环境变量 LF5504_MCP_ENABLE_MOTION=1 且 confirm=true；stop_motion 是安全动作，不需要 confirm。"
    "推荐流程：environment → plan_check → connect → power(on) → pressure(high) → move_zero(load) → tare → "
    "set_protect_limits(ACTION) → start_sine → 轮询 sine_status/status（必要时 stop_motion）→ "
    "safe_shutdown → analyze_sine → disconnect。"
    "液压泵站不在本 MCP 控制范围内；仅 EDC 高压位正常但无实际油压时载荷不会响应。"
    "所有运动/载荷操作必须在现场人员确认安全、实体急停可用、油泵/液压正常的条件下进行；"
    "若桥接进程意外退出（BRIDGE_EXITED），请立即现场确认设备状态并使用实体急停。"
    "LF5504_MOCK=1 时使用内置模拟桥接，不会访问真实设备。"
)

_MISSING = object()


class _TransportClosed(Exception):
    """Internal: the client closed our stdout pipe."""


def _reject_json_constant(value: str) -> Any:
    """Reject NaN/Infinity/-Infinity: they are not valid JSON (RFC 8259)."""
    raise ValueError(f"非标准 JSON 常量 {value}")


class McpServer:
    """Line-oriented JSON-RPC 2.0 MCP server core (synchronous, sequential)."""

    def __init__(
        self,
        ctx: ToolContext,
        *,
        stdin: Optional[TextIO] = None,
        stdout: Optional[TextIO] = None,
        logger: Any = None,
    ) -> None:
        self.ctx = ctx
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.log = logger or get_logger()
        self._write_lock = threading.Lock()
        self._transport_broken = False
        self.initialized = False
        self.client_info: Optional[dict] = None
        self.negotiated_protocol: Optional[str] = None

    # ------------------------------------------------------------ transport
    def _send(self, message: dict) -> None:
        """Write one protocol line to stdout (never logs to stdout)."""
        try:
            line = json.dumps(
                json_safe(message), ensure_ascii=False, separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
            self.log.exception("无法序列化协议消息：%s", exc)
            line = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": INTERNAL_ERROR, "message": "服务器无法序列化响应"},
                },
                ensure_ascii=True,
            )
        with self._write_lock:
            try:
                self.stdout.write(line + "\n")
                self.stdout.flush()
            except (OSError, ValueError) as exc:
                self._transport_broken = True
                self.log.error("写 stdout 失败（客户端可能已关闭管道）：%s", exc)

    def _send_result(self, msg_id: Any, result: dict) -> None:
        self._send({"jsonrpc": "2.0", "id": msg_id, "result": result})

    def _send_error(
        self, msg_id: Any, code: int, message: str, data: Optional[dict] = None
    ) -> None:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        self._send({"jsonrpc": "2.0", "id": msg_id, "error": error})

    # -------------------------------------------------------------- dispatch
    def handle_line(self, line: str) -> None:
        """Handle one raw input line (already without the trailing newline)."""
        text = line.strip().lstrip("\ufeff")
        if not text:
            return
        try:
            message = json.loads(text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            self.log.warning("解析错误（-32700）：%s", str(exc)[:300])
            self._send_error(None, PARSE_ERROR, f"解析错误：无效的 JSON（{str(exc)[:200]}）")
            return
        if isinstance(message, list):
            # MCP 2025-06-18 removed JSON-RPC batching; be explicit about it.
            self._send_error(None, INVALID_REQUEST, "不支持 JSON-RPC 批量请求（batch）")
            return
        if not isinstance(message, dict):
            self._send_error(None, INVALID_REQUEST, "无效的 JSON-RPC 请求：必须是 JSON 对象")
            return

        is_notification = "id" not in message
        msg_id = message.get("id")
        method = message.get("method")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            if is_notification:
                return
            self._send_error(
                msg_id, INVALID_REQUEST, "无效的 JSON-RPC 2.0 请求（需要 jsonrpc='2.0' 与字符串 method）"
            )
            return

        if is_notification:
            # notifications/initialized, notifications/cancelled, ... : no reply.
            if method not in ("notifications/initialized", "notifications/cancelled"):
                self.log.info("忽略通知：%s", method)
            return

        params = message.get("params")
        if params is None:
            params = {}
        if method in ("initialize", "ping", "tools/list", "tools/call") and not isinstance(params, dict):
            self._send_error(msg_id, INVALID_PARAMS, f"{method} 的 params 必须是 JSON 对象")
            return

        try:
            if method == "initialize":
                self._send_result(msg_id, self._handle_initialize(params))
            elif method == "ping":
                self._send_result(msg_id, {})
            elif method == "tools/list":
                self._send_result(msg_id, {"tools": list_tools()})
            elif method == "tools/call":
                self._send_result(msg_id, self._handle_tools_call(params))
            else:
                self.log.info("未知方法：%s", method)
                self._send_error(msg_id, METHOD_NOT_FOUND, f"未知方法：{method}")
        except _RpcError as exc:
            self._send_error(msg_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - keep serving after bugs
            self.log.exception("处理 %s 时发生内部错误", method)
            self._send_error(
                msg_id, INTERNAL_ERROR, f"服务器内部错误：{type(exc).__name__}: {exc}"
            )

    # --------------------------------------------------------------- methods
    def _handle_initialize(self, params: dict) -> dict:
        requested = params.get("protocolVersion")
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            chosen = requested
        else:
            # Per MCP version negotiation: answer with a version we support;
            # the client decides whether it can proceed with it.
            chosen = LATEST_PROTOCOL_VERSION
        self.negotiated_protocol = chosen
        self.initialized = True  # tools are usable; we do not require initialized notification
        client = params.get("clientInfo")
        if isinstance(client, dict):
            self.client_info = {"name": client.get("name"), "version": client.get("version")}
        self.log.info(
            "initialize：客户端请求协议 %r，协商结果 %r，clientInfo=%s",
            requested,
            chosen,
            self.client_info,
        )
        return {
            "protocolVersion": chosen,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    def _handle_tools_call(self, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RpcError(INVALID_PARAMS, "tools/call 需要字符串参数 name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _RpcError(INVALID_PARAMS, "tools/call 的 arguments 必须是 JSON 对象")
        if name not in TOOL_SPECS:
            self.log.info("tools/call 未知工具：%s", name)
            raise _RpcError(
                INVALID_PARAMS,
                f"未知工具：{name}",
                {"availableTools": list(TOOL_SPECS.keys())},
            )
        return call_tool(self.ctx, name, arguments)

    # ------------------------------------------------------------------ loop
    def serve_forever(self) -> None:
        """Read stdin line by line until EOF / broken pipe; never writes logs to stdout."""
        while not self._transport_broken:
            try:
                raw = self.stdin.readline()
            except (OSError, ValueError) as exc:
                self.log.info("读取 stdin 结束：%s", exc)
                break
            except KeyboardInterrupt:  # pragma: no cover
                self.log.info("收到键盘中断")
                break
            if raw == "":
                self.log.info("stdin EOF：客户端关闭连接，准备安全清理桥接")
                break
            try:
                self.handle_line(raw)
            except _TransportClosed:
                break
            except KeyboardInterrupt:  # pragma: no cover
                self.log.info("收到键盘中断")
                break
            except Exception:  # pragma: no cover - last-resort guard
                self.log.exception("处理输入行时发生未捕获异常（继续运行）")
        self.log.info("MCP 服务器主循环结束")


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _reconfigure_stdio() -> None:
    """Force UTF-8 on stdio regardless of the Windows console code page."""
    for stream, kwargs in (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        (sys.stderr, {"encoding": "utf-8", "errors": "backslashreplace"}),
    ):
        try:
            stream.reconfigure(**kwargs)  # type: ignore[attr-defined]
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: Optional[list[str]] = None) -> int:
    """Run the MCP stdio server until stdin reaches EOF."""
    del argv  # no command line options are defined; configuration is via env vars
    _reconfigure_stdio()
    config = ServerConfig.from_env()
    log = configure_logging(config)

    real_stdout = sys.stdout
    try:
        real_stdout.reconfigure(encoding="utf-8", errors="strict", newline="\n")
    except (AttributeError, ValueError, OSError):
        pass
    # Redirect stray prints to stderr: stdout is protocol-only from here on.
    sys.stdout = sys.stderr

    ctx = build_context(config, log)
    atexit.register(cleanup, ctx)

    log.info(
        "%s %s 启动（Python %s）：mock=%s，motion_enabled=%s，workdir=%s，bridge_exe=%s，log=%s",
        SERVER_NAME,
        __version__,
        sys.version.split()[0],
        config.mock,
        config.motion_enabled,
        config.workdir,
        "(mock 内置)" if config.mock else config.bridge_exe,
        config.log_path if config.log_path is not None else "stderr",
    )

    server = McpServer(ctx, stdin=sys.stdin, stdout=real_stdout, logger=log)
    started = time.monotonic()
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover
        log.info("收到键盘中断，退出")
    except Exception:  # pragma: no cover - keep exit path cleaning up
        log.exception("服务器主循环异常退出")
    finally:
        cleanup(ctx)
        log.info("MCP 服务器退出（运行 %.1f s）", time.monotonic() - started)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
