"""MCP tool definitions and handlers for the LF5504 server.

Naming, parameters and the two safety gates follow ``docs/DESIGN.md`` section 4:

* Action tools (``power``, ``pressure``, ``move_zero``, ``tare``,
  ``set_protect_limits``, ``start_sine``, ``safe_shutdown``, ``disconnect``)
  require ``confirm=true`` **and** the environment switch
  ``LF5504_MCP_ENABLE_MOTION=1``.
* ``stop_motion`` is a safety action: no ``confirm`` but the motion switch is
  still required.  It never auto-starts the bridge.
* Read-only tools (``environment``, ``plan_check``, ``status``,
  ``get_protect_limits``, ``capture``, ``sine_status``) and ``analyze_sine``
  work without the motion switch.  ``status``/``get_protect_limits``/
  ``capture``/``sine_status`` lazily start the bridge (in read-only mode it
  is started without ``--allow-motion``); ``environment``/``plan_check``/
  ``analyze_sine`` never touch the bridge.

Result conventions
------------------
Every ``tools/call`` returns ``content: [{type: "text", text}]``,
``structuredContent: {ok, tool, ...}`` and ``isError``.

* Success: ``{"ok": true, "tool": "<name>", ...payload}``; bridge results are
  merged flat (e.g. ``structuredContent.drive_on`` for status).
* Failure: ``isError: true`` and
  ``{"ok": false, "tool": "<name>", "error": {"code", "message", ["source"], ["hint"], ["details"]}}``.
  Bridge-reported codes are passed through unchanged (``BUSY``,
  ``PRECONDITION``, ``GUARD``, ``MOTION_DISABLED`` ...); server-side codes are
  ``CONFIRM_REQUIRED``, ``MOTION_DISABLED``, ``INVALID_ARGUMENT``,
  ``NOT_CONNECTED``, ``BRIDGE_EXITED``, ``TIMEOUT``, ``CONFIG_ERROR``,
  ``BRIDGE_NOT_FOUND``, ``BRIDGE_START_FAILED``, ``ANALYZER_MISSING``,
  ``ANALYZER_FAILED``, ``ANALYZER_TIMEOUT``, ``INTERNAL``.
* ``lf5504_plan_check`` and ``lf5504_environment`` always answer with
  ``isError: false``; their ``ok`` field reports the plan / environment
  verdict, with ``errors``/``warnings`` lists of ``{code, message, ...}``.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from .bridge_client import BridgeClientBase, create_bridge_client
from .config import ServerConfig, get_logger, resolve_path
from .env_check import collect_environment
from .errors import BridgeError, ToolError
from .jsonutil import json_safe
from .plan_check import PLAN_ALLOWED_KEYS, evaluate_plan

# ---------------------------------------------------------------------------
# Tool names
# ---------------------------------------------------------------------------
TOOL_ENVIRONMENT = "lf5504_environment"
TOOL_PLAN_CHECK = "lf5504_plan_check"
TOOL_CONNECT = "lf5504_connect"
TOOL_STATUS = "lf5504_status"
TOOL_GET_PROTECT_LIMITS = "lf5504_get_protect_limits"
TOOL_CAPTURE = "lf5504_capture"
TOOL_POWER = "lf5504_power"
TOOL_PRESSURE = "lf5504_pressure"
TOOL_MOVE_ZERO = "lf5504_move_zero"
TOOL_TARE = "lf5504_tare"
TOOL_SET_PROTECT_LIMITS = "lf5504_set_protect_limits"
TOOL_START_SINE = "lf5504_start_sine"
TOOL_SINE_STATUS = "lf5504_sine_status"
TOOL_STOP_MOTION = "lf5504_stop_motion"
TOOL_SAFE_SHUTDOWN = "lf5504_safe_shutdown"
TOOL_DISCONNECT = "lf5504_disconnect"
TOOL_ANALYZE_SINE = "lf5504_analyze_sine"

SAFETY_PREMISE = (
    "【现场安全前提】仅限现场人员确认安全、人员远离夹具/作动器危险区、实体急停可用、"
    "油泵/液压正常的条件下使用；液压泵站不在本 MCP 控制范围（仅 EDC 高压位正常但无实际油压时载荷不会响应）。"
)
MOTION_GATE_TEXT = "需要 LF5504_MCP_ENABLE_MOTION=1（默认只读）且 confirm=true"


# ---------------------------------------------------------------------------
# Context / bridge helpers
# ---------------------------------------------------------------------------
@dataclass
class ToolContext:
    config: ServerConfig
    bridge: BridgeClientBase
    log: logging.Logger


def build_context(
    config: Optional[ServerConfig] = None, logger: Optional[logging.Logger] = None
) -> ToolContext:
    config = config or ServerConfig.from_env()
    logger = logger or get_logger()
    return ToolContext(config=config, bridge=create_bridge_client(config, logger), log=logger)


def cleanup(ctx: ToolContext) -> None:
    """Best-effort bridge cleanup; safe to call more than once (atexit/finally)."""
    try:
        ctx.bridge.close()
    except Exception:  # pragma: no cover - never raise during interpreter exit
        ctx.log.exception("清理桥接时发生异常")


def _ok(tool: str, payload: Optional[Mapping[str, Any]] = None) -> dict:
    sc: dict[str, Any] = {"ok": True, "tool": tool}
    if payload:
        sc.update(payload)
    sc["ok"] = True
    sc["tool"] = tool
    return sc


def _limits_from_result(result: Mapping[str, Any]) -> Optional[dict]:
    """Extract ``{pos, load}`` limits from a bridge get_limits/set_limits result."""
    limits = result.get("limits")
    if isinstance(limits, Mapping) and "pos" in limits and "load" in limits:
        return dict(limits)
    if "pos" in result and "load" in result:
        return {"pos": result["pos"], "load": result["load"]}
    return None


def _call_bridge(
    ctx: ToolContext, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: float = 60.0
) -> dict:
    result = ctx.bridge.request(cmd, params, timeout=timeout)
    if isinstance(result, dict):
        return result
    return {"value": result}


# ---------------------------------------------------------------------------
# Gate + argument helpers
# ---------------------------------------------------------------------------
def _require_motion(ctx: ToolContext, tool: str) -> None:
    if not ctx.config.motion_enabled:
        raise ToolError(
            "MOTION_DISABLED",
            f"运动控制未启用，{tool} 被拒绝（只读模式）：LF5504_MCP_ENABLE_MOTION 未设为 1。"
            "请设置环境变量 LF5504_MCP_ENABLE_MOTION=1 并重启 MCP 服务器后再试。",
            hint="未启用运动时不会启动桥接、不会调用任何动作。只读工具"
            "（lf5504_environment / lf5504_plan_check / lf5504_status / lf5504_get_protect_limits / "
            "lf5504_capture / lf5504_sine_status / lf5504_analyze_sine）仍可使用。",
        )


def _require_confirm(tool: str, args: Mapping[str, Any]) -> None:
    if args.get("confirm") is not True:
        raise ToolError(
            "CONFIRM_REQUIRED",
            f"{tool} 需要显式 confirm=true 才能执行：缺省、false 或非布尔值都会被拒绝，"
            "不会启动桥接、不会调用任何动作。",
            hint=SAFETY_PREMISE,
        )


def _reject_unknown(tool: str, args: Mapping[str, Any], allowed: Any) -> None:
    allowed_set = set(allowed)
    unknown = sorted(set(args) - allowed_set)
    if unknown:
        raise ToolError(
            "INVALID_ARGUMENT",
            f"{tool} 不接受参数：{', '.join(unknown)}",
            details={"unknown": unknown, "allowed": sorted(allowed_set)},
        )


def _number_arg(
    tool: str,
    args: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    default: Optional[float] = None,
    gt: Optional[float] = None,
    ge: Optional[float] = None,
    le: Optional[float] = None,
) -> Optional[float]:
    if key not in args or args[key] is None:
        if required:
            raise ToolError("INVALID_ARGUMENT", f"{tool} 缺少必填数字参数 {key}")
        return default
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是数字（当前 {value!r}）")
    number = float(value)
    if not math.isfinite(number):
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是有限数字")
    if gt is not None and not number > gt:
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须 > {gt:g}（当前 {number:g}）")
    if ge is not None and not number >= ge:
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须 >= {ge:g}（当前 {number:g}）")
    if le is not None and not number <= le:
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须 <= {le:g}（当前 {number:g}）")
    return number


def _int_arg(
    tool: str,
    args: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    default: Optional[int] = None,
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> Optional[int]:
    if key not in args or args[key] is None:
        if required:
            raise ToolError("INVALID_ARGUMENT", f"{tool} 缺少必填整数参数 {key}")
        return default
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是整数（当前 {value!r}）")
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是整数（当前 {value!r}）")
    integer = int(number)
    if minimum is not None and integer < minimum:
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须 >= {minimum}（当前 {integer}）")
    if maximum is not None and integer > maximum:
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须 <= {maximum}（当前 {integer}）")
    return integer


def _bool_arg(
    tool: str,
    args: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    default: Optional[bool] = None,
) -> Optional[bool]:
    if key not in args or args[key] is None:
        if required:
            raise ToolError("INVALID_ARGUMENT", f"{tool} 缺少必填布尔参数 {key}")
        return default
    value = args[key]
    if not isinstance(value, bool):
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是布尔值 true/false（当前 {value!r}）")
    return value


def _str_arg(
    tool: str,
    args: Mapping[str, Any],
    key: str,
    *,
    required: bool = True,
    allowed: Optional[tuple[str, ...]] = None,
    default: Optional[str] = None,
) -> Optional[str]:
    if key not in args or args[key] is None:
        if required:
            raise ToolError("INVALID_ARGUMENT", f"{tool} 缺少必填字符串参数 {key}")
        return default
    value = args[key]
    if not isinstance(value, str):
        raise ToolError("INVALID_ARGUMENT", f"{tool} 的参数 {key} 必须是字符串（当前 {value!r}）")
    if allowed is not None and value not in allowed:
        raise ToolError(
            "INVALID_ARGUMENT",
            f"{tool} 的参数 {key} 必须是 {' / '.join(allowed)} 之一（当前 {value!r}）",
        )
    return value


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
def _tool_environment(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_ENVIRONMENT, args, set())
    payload = collect_environment(
        ctx.config, bridge_running=ctx.bridge.is_running, bridge_ready=ctx.bridge.ready_info
    )
    sc: dict[str, Any] = {"ok": bool(payload.get("ok")), "tool": TOOL_ENVIRONMENT}
    for key, value in payload.items():
        if key in ("ok", "tool"):
            continue
        sc[key] = value
    return sc


def _tool_plan_check(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_PLAN_CHECK, args, PLAN_ALLOWED_KEYS)
    result = evaluate_plan(args)
    return {
        "ok": bool(result["ok"]),
        "tool": TOOL_PLAN_CHECK,
        "errors": result["errors"],
        "warnings": result["warnings"],
        "computed": result["computed"],
    }


def _tool_connect(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_CONNECT, args, set())
    ready = ctx.bridge.ensure_started(reconnect=True)
    status = _call_bridge(ctx, "status", timeout=20.0)
    return _ok(
        TOOL_CONNECT,
        {
            "mock": ctx.bridge.mock,
            "motion_enabled": ctx.config.motion_enabled,
            "bridge": ready,
            "status": status,
        },
    )


def _tool_status(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_STATUS, args, set())
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "status", timeout=20.0)
    return _ok(TOOL_STATUS, {"mock": ctx.bridge.mock, **result})


def _tool_get_protect_limits(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_GET_PROTECT_LIMITS, args, set())
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "get_limits", timeout=20.0)
    limits = _limits_from_result(result)
    # Normalise to a single ``limits`` object (the real bridge returns
    # ``{pos, load}`` directly; keep any extra fields such as ``cached``).
    payload: dict[str, Any] = {"mock": ctx.bridge.mock}
    for key, value in result.items():
        if key in ("pos", "load", "limits"):
            continue
        payload[key] = value
    if limits is not None:
        payload["limits"] = limits
    return _ok(TOOL_GET_PROTECT_LIMITS, payload)


def _tool_capture(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_CAPTURE, args, {"seconds"})
    # The bridge accepts fractional seconds in [1, 60] (DArg); keep the same.
    seconds = _number_arg(TOOL_CAPTURE, args, "seconds", required=True, ge=1.0, le=60.0)
    assert seconds is not None
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "capture", {"seconds": seconds}, timeout=float(seconds) + 30.0)
    return _ok(TOOL_CAPTURE, {"mock": ctx.bridge.mock, "seconds": seconds, **result})


def _tool_power(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_POWER, args, {"action", "confirm"})
    action = _str_arg(TOOL_POWER, args, "action", required=True, allowed=("on", "off"))
    assert action is not None
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, action, timeout=60.0)
    return _ok(TOOL_POWER, {"mock": ctx.bridge.mock, "action": action, **result})


def _tool_pressure(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_PRESSURE, args, {"mode", "confirm"})
    mode = _str_arg(TOOL_PRESSURE, args, "mode", required=True, allowed=("high", "low"))
    assert mode is not None
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, mode, timeout=60.0)
    return _ok(TOOL_PRESSURE, {"mock": ctx.bridge.mock, "mode": mode, **result})


def _tool_move_zero(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_MOVE_ZERO, args, {"target", "speed", "guard_n", "guard_mm", "timeout_s", "confirm"})
    target = _str_arg(TOOL_MOVE_ZERO, args, "target", required=True, allowed=("load", "position"))
    speed = _number_arg(TOOL_MOVE_ZERO, args, "speed", gt=0.0)
    if speed is not None:
        # Ranges enforced by the real bridge (DoPEBridge.cs CmdMoveZero).
        if target == "load" and speed > 500.0:
            raise ToolError(
                "INVALID_ARGUMENT",
                f"{TOOL_MOVE_ZERO} 的 speed 超出范围：target=load 时须 0 < speed <= 500 N/s（当前 {speed:g} N/s）",
            )
        if target == "position" and speed > 6000.0:
            raise ToolError(
                "INVALID_ARGUMENT",
                f"{TOOL_MOVE_ZERO} 的 speed 超出范围：target=position 时须 0 < speed <= 6000 mm/min（当前 {speed:g} mm/min）",
            )
    guard_n = _number_arg(TOOL_MOVE_ZERO, args, "guard_n", gt=0.0)
    guard_mm = _number_arg(TOOL_MOVE_ZERO, args, "guard_mm", gt=0.0)
    timeout_s = _number_arg(TOOL_MOVE_ZERO, args, "timeout_s", gt=0.0, le=300.0)
    params: dict[str, Any] = {"target": target}
    for key, value in (
        ("speed", speed),
        ("guard_n", guard_n),
        ("guard_mm", guard_mm),
        ("timeout_s", timeout_s),
    ):
        if value is not None:
            params[key] = value
    ctx.bridge.ensure_started()
    # The bridge performs the actual move and its own guard/timeout handling;
    # give the request enough time beyond the bridge-side timeout (the bridge
    # computes its own default timeout up to 180 s when timeout_s is omitted).
    request_timeout = (timeout_s if timeout_s is not None else 180.0) + 30.0
    result = _call_bridge(ctx, "move_zero", params, timeout=request_timeout)
    return _ok(TOOL_MOVE_ZERO, {"mock": ctx.bridge.mock, "target": target, **result})


def _tool_tare(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_TARE, args, {"sensor", "enable", "confirm"})
    sensor = _str_arg(TOOL_TARE, args, "sensor", required=True, allowed=("pos", "load", "both"))
    # Optional in the bridge (BArg default true) and in this tool: omitted = clear/zero.
    enable = _bool_arg(TOOL_TARE, args, "enable", required=False, default=True)
    assert sensor is not None and enable is not None
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "tare", {"sensor": sensor, "enable": enable}, timeout=60.0)
    return _ok(TOOL_TARE, {"mock": ctx.bridge.mock, "sensor": sensor, "enable": enable, **result})


def _tool_set_protect_limits(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(
        TOOL_SET_PROTECT_LIMITS,
        args,
        {
            "pos_upper_mm",
            "pos_lower_mm",
            "load_upper_n",
            "load_lower_n",
            "reaction",
            "confirm",
        },
    )
    pos_upper_mm = _number_arg(TOOL_SET_PROTECT_LIMITS, args, "pos_upper_mm", required=True)
    pos_lower_mm = _number_arg(TOOL_SET_PROTECT_LIMITS, args, "pos_lower_mm", required=True)
    load_upper_n = _number_arg(TOOL_SET_PROTECT_LIMITS, args, "load_upper_n", required=True)
    load_lower_n = _number_arg(TOOL_SET_PROTECT_LIMITS, args, "load_lower_n", required=True)
    reaction = _str_arg(
        TOOL_SET_PROTECT_LIMITS,
        args,
        "reaction",
        required=False,
        allowed=("ACTION", "STATUS"),
        default="ACTION",
    )
    assert None not in (pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n, reaction)
    # Fast, purely static sanity checks; the bridge performs the authoritative
    # validation (including current readings) and read-back verification.
    if not pos_upper_mm > pos_lower_mm:
        raise ToolError(
            "INVALID_ARGUMENT", "pos_upper_mm 必须大于 pos_lower_mm（位移上限 > 下限）"
        )
    if not load_upper_n > load_lower_n:
        raise ToolError(
            "INVALID_ARGUMENT", "load_upper_n 必须大于 load_lower_n（载荷上限 > 下限）"
        )
    if not (pos_upper_mm > 0.0 and pos_lower_mm < 0.0):
        raise ToolError(
            "INVALID_ARGUMENT",
            f"位移保护限位必须上下限跨 0：pos_upper_mm > 0 且 pos_lower_mm < 0"
            f"（当前上限 {pos_upper_mm:g} mm，下限 {pos_lower_mm:g} mm）",
        )
    if pos_upper_mm > 75.0 or pos_lower_mm < -75.0:
        raise ToolError(
            "INVALID_ARGUMENT",
            f"位移保护限位必须在 ±75 mm 内（桥接限制；当前上限 {pos_upper_mm:g} mm，下限 {pos_lower_mm:g} mm）",
        )
    if not (load_upper_n > 0.0 and load_lower_n < 0.0):
        raise ToolError(
            "INVALID_ARGUMENT",
            f"载荷保护限位必须上下限跨 0：load_upper_n > 0 且 load_lower_n < 0"
            f"（当前上限 {load_upper_n:g} N，下限 {load_lower_n:g} N）",
        )
    if load_upper_n > 55000.0 or load_lower_n < -55000.0:
        raise ToolError(
            "INVALID_ARGUMENT",
            f"载荷保护限位必须在 ±55000 N 内（桥接限制；当前上限 {load_upper_n:g} N，下限 {load_lower_n:g} N）",
        )
    ctx.bridge.ensure_started()
    params = {
        "pos_upper_mm": pos_upper_mm,
        "pos_lower_mm": pos_lower_mm,
        "load_upper_n": load_upper_n,
        "load_lower_n": load_lower_n,
        "reaction": reaction,
    }
    result = _call_bridge(ctx, "set_limits", params, timeout=60.0)
    payload: dict[str, Any] = {"mock": ctx.bridge.mock, **result}
    limits = _limits_from_result(result)
    if limits is not None:
        payload["limits"] = limits
    return _ok(TOOL_SET_PROTECT_LIMITS, payload)


def _tool_start_sine(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(
        TOOL_START_SINE,
        args,
        {
            "mean_n",
            "amplitude_n",
            "frequency_hz",
            "cycles",
            "peak_ctrl",
            "ramp_nps",
            "destination_n",
            "guard_n",
            "guard_s_mm",
            "guard_delta_mm",
            "hold_seconds",
            "confirm",
        },
    )
    mean_n = _number_arg(TOOL_START_SINE, args, "mean_n", required=True)
    amplitude_n = _number_arg(TOOL_START_SINE, args, "amplitude_n", required=True, gt=0.0)
    frequency_hz = _number_arg(
        TOOL_START_SINE, args, "frequency_hz", required=True, gt=0.0, le=5.0
    )
    cycles = _int_arg(TOOL_START_SINE, args, "cycles", required=True, minimum=1, maximum=2000)
    # Optional with the bridge's default ("ONE"); passing it explicitly is recommended.
    peak_ctrl = _str_arg(
        TOOL_START_SINE, args, "peak_ctrl", required=False, allowed=("ONE", "NONE"), default="ONE"
    )
    ramp_nps = _number_arg(TOOL_START_SINE, args, "ramp_nps", gt=0.0, le=500.0)
    destination_n = _number_arg(TOOL_START_SINE, args, "destination_n")
    guard_n = _number_arg(TOOL_START_SINE, args, "guard_n", gt=0.0, le=60000.0)
    guard_s_mm = _number_arg(TOOL_START_SINE, args, "guard_s_mm", gt=0.0)
    guard_delta_mm = _number_arg(TOOL_START_SINE, args, "guard_delta_mm", gt=0.0)
    hold_seconds = _number_arg(TOOL_START_SINE, args, "hold_seconds", ge=0.0, le=3600.0)
    assert mean_n is not None and amplitude_n is not None and frequency_hz is not None
    assert cycles is not None and peak_ctrl is not None

    # Bridge-side parameter rules (SineWorker.cs CmdStartSine) mirrored here so
    # obviously invalid plans fail before any bridge interaction.
    peak_abs_force = abs(mean_n) + amplitude_n
    if peak_abs_force > 50000.0:
        raise ToolError(
            "INVALID_ARGUMENT",
            f"|mean_n| + amplitude_n = {peak_abs_force:g} N 超出传感器标称范围 50000 N（桥接 start_sine 会拒绝）",
        )
    guard_floor = peak_abs_force + 20.0
    if guard_n is not None:
        # The bridge rejects only guard_n < |mean|+amplitude+20 (equality is accepted).
        if guard_n < guard_floor:
            raise ToolError(
                "INVALID_ARGUMENT",
                f"guard_n 必须 >= |mean_n|+amplitude_n+20 = {guard_floor:g} N（当前 {guard_n:g} N）",
            )
    else:
        default_guard_n = max(abs(mean_n) + 2.2 * amplitude_n + 100.0, 3200.0)
        if default_guard_n > 60000.0:
            raise ToolError(
                "INVALID_ARGUMENT",
                f"缺省 guard_n 计算值 max(|mean|+2.2*amplitude+100, 3200) = {default_guard_n:g} N，"
                f"超过桥接上限 60000 N；请显式传入 guard_n（须 >= {guard_floor:g} 且 <= 60000 N）或降低幅值。",
            )

    params: dict[str, Any] = {
        "mean_n": mean_n,
        "amplitude_n": amplitude_n,
        "frequency_hz": frequency_hz,
        "cycles": cycles,
        "peak_ctrl": peak_ctrl,
    }
    # Optional parameters are only forwarded when supplied; the bridge applies
    # its documented defaults (ramp 100 N/s, destination 0 N, hold 0 s,
    # guard_n max(|mean|+2.2*amp+100, 3200), guard_s_mm 5, guard_delta_mm 3).
    for key, value in (
        ("ramp_nps", ramp_nps),
        ("destination_n", destination_n),
        ("guard_n", guard_n),
        ("guard_s_mm", guard_s_mm),
        ("guard_delta_mm", guard_delta_mm),
        ("hold_seconds", hold_seconds),
    ):
        if value is not None:
            params[key] = value

    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "start_sine", params, timeout=60.0)
    return _ok(TOOL_START_SINE, {"mock": ctx.bridge.mock, **result})


def _tool_sine_status(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_SINE_STATUS, args, set())
    ctx.bridge.ensure_started()
    result = _call_bridge(ctx, "sine_status", timeout=20.0)
    # The real bridge returns JSON null (-> {}) before any sine session has
    # run; normalise that to an explicit idle object so MCP clients always see
    # the same fields in both mock and real mode.
    if not result.get("state"):
        result = {**_IDLE_SINE_STATUS, **result}
    return _ok(TOOL_SINE_STATUS, {"mock": ctx.bridge.mock, **result})


def _tool_stop_motion(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    # ``confirm`` is accepted for compatibility with callers but not required.
    _reject_unknown(TOOL_STOP_MOTION, args, {"confirm"})
    if ctx.bridge.has_exited:
        raise BridgeError(
            "BRIDGE_EXITED",
            "桥接进程此前已退出，无法发送停止命令。请立即现场确认设备状态并使用实体急停；"
            "检查后调用 lf5504_connect 重新连接。",
            source="server",
        )
    if not ctx.bridge.is_running:
        raise ToolError(
            "NOT_CONNECTED",
            "桥接未运行，没有可停止的运动；stop_motion 不会自动启动桥接（避免误启动设备）。",
            hint="若刚启动服务器，请先调用 lf5504_connect 或 lf5504_status；若设备本就未使能，则无需停止。",
        )
    result = _call_bridge(ctx, "stop_motion", timeout=60.0)
    return _ok(TOOL_STOP_MOTION, {"mock": ctx.bridge.mock, **result})


def _tool_safe_shutdown(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_SAFE_SHUTDOWN, args, {"confirm"})
    if ctx.bridge.has_exited:
        raise BridgeError(
            "BRIDGE_EXITED",
            "桥接进程此前已退出，无法发送安全关断命令，也无法确认设备状态。"
            "请立即现场确认设备状态并使用实体急停；检查后调用 lf5504_connect 重新连接。",
            source="server",
        )
    if not ctx.bridge.is_running:
        return _ok(
            TOOL_SAFE_SHUTDOWN,
            {
                "mock": ctx.bridge.mock,
                "already_safe": True,
                "shutdown_requested": False,
                "note": "桥接未运行，没有可关断的设备会话；未执行任何动作。",
            },
        )
    result = _call_bridge(ctx, "safe_shutdown", timeout=120.0)
    return _ok(TOOL_SAFE_SHUTDOWN, {"mock": ctx.bridge.mock, **result})


def _tool_disconnect(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_DISCONNECT, args, {"confirm"})
    if ctx.bridge.has_exited:
        ctx.bridge.close()
        return _ok(
            TOOL_DISCONNECT,
            {
                "mock": ctx.bridge.mock,
                "disconnected": True,
                "already_disconnected": True,
                "note": "桥接进程此前已退出，已清理句柄；现场状态请另行确认。",
            },
        )
    if not ctx.bridge.is_running:
        ctx.bridge.close()
        return _ok(
            TOOL_DISCONNECT,
            {
                "mock": ctx.bridge.mock,
                "disconnected": True,
                "already_disconnected": True,
                "note": "桥接未运行，无需断开；未执行任何动作。",
            },
        )
    try:
        result = ctx.bridge.shutdown(timeout=60.0)
    except BridgeError as exc:
        if exc.code == "BUSY":
            raise ToolError(
                "BUSY",
                f"正弦会话正在运行，桥接拒绝 shutdown：{exc.message}",
                hint="请先调用 lf5504_stop_motion（或 lf5504_safe_shutdown 同时停止并关断），"
                "等待 lf5504_sine_status 显示 active=false（state=stopped_holding/sine_complete/shutdown）"
                "并完成安全关断后，再调用 lf5504_disconnect。",
            ) from exc
        raise
    return _ok(TOOL_DISCONNECT, {"mock": ctx.bridge.mock, "disconnected": True, **result})


def _tool_analyze_sine(ctx: ToolContext, args: Mapping[str, Any]) -> dict:
    _reject_unknown(TOOL_ANALYZE_SINE, args, {"session_dir"})
    raw_session_dir = _str_arg(TOOL_ANALYZE_SINE, args, "session_dir", required=True)
    assert raw_session_dir is not None
    raw_session_dir = raw_session_dir.strip()
    if not raw_session_dir:
        raise ToolError("INVALID_ARGUMENT", "session_dir 不能为空")
    session_dir = resolve_path(raw_session_dir, base=ctx.config.repo_root)
    if not session_dir.exists() or not session_dir.is_dir():
        raise ToolError(
            "INVALID_ARGUMENT",
            f"session_dir 不存在或不是目录：{session_dir}",
            hint="请传入 lf5504_start_sine 返回的 session_dir（或 LF5504_WORKDIR 下的 sine_YYYYMMDD_HHMMSS 目录）；"
            "相对路径按仓库根目录 lf5504-mcp/ 解析。",
        )
    script = ctx.config.analysis_script
    deps_hint = "分析脚本需要可选依赖 numpy 与 Pillow：python -m pip install numpy Pillow"
    if not script.is_file():
        raise ToolError(
            "ANALYZER_MISSING",
            f"未找到分析脚本：{script}。lf5504_analyze_sine 目前不可用（非致命：服务器与其他工具不受影响）。",
            hint=f"请确认 lf5504-mcp/analysis/analyze_sine.py 已随仓库提供。{deps_hint}",
            details={"script": str(script), "session_dir": str(session_dir)},
        )

    cmd = [sys.executable, str(script), str(session_dir)]
    ctx.log.info("调用分析脚本：%s", subprocess.list2cmdline(cmd) if hasattr(subprocess, "list2cmdline") else cmd)
    # Force the analyzer child's stdio to UTF-8 so its output round-trips on
    # Windows consoles whose default code page is not UTF-8 (e.g. cp936).
    child_env = os.environ.copy()
    child_env["PYTHONIOENCODING"] = "utf-8"
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(script.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ctx.config.analyzer_timeout_s,
            env=child_env,
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(
            "ANALYZER_TIMEOUT",
            f"分析脚本运行超过 {ctx.config.analyzer_timeout_s:g} s 未结束（session_dir={session_dir}）。",
            hint=deps_hint,
            details={
                "script": str(script),
                "session_dir": str(session_dir),
                "stdout_tail": _tail_text(exc.stdout),
                "stderr_tail": _tail_text(exc.stderr),
            },
        ) from exc
    except OSError as exc:
        raise ToolError(
            "ANALYZER_FAILED",
            f"无法启动分析脚本 {script}：{exc}",
            hint=deps_hint,
            details={"script": str(script), "session_dir": str(session_dir)},
        ) from exc

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    if completed.returncode != 0:
        combined = (stderr + "\n" + stdout).lower()
        hint = deps_hint if any(
            marker in combined
            for marker in ("modulenotfounderror", "no module named", "importerror", "numpy", "pil")
        ) else "请检查会话目录是否包含 sine_phase_samples.csv 与 sine_meta.json（mock 会话没有采样 CSV）。"
        raise ToolError(
            "ANALYZER_FAILED",
            f"分析脚本退出码 {completed.returncode}（session_dir={session_dir}）。",
            hint=hint,
            details={
                "script": str(script),
                "session_dir": str(session_dir),
                "returncode": completed.returncode,
                "stdout_tail": stdout[-4000:],
                "stderr_tail": stderr[-4000:],
            },
        )

    # analyze_sine.py prints "ANALYSIS DONE -> <dir>" and then a pretty JSON
    # block, so the JSON is not the whole stdout: extract the trailing value.
    summary = _extract_trailing_json(stdout)
    warnings: list = []
    analysis_complete = True
    for marker in ("NO SINUSOIDAL SEGMENT", "NO ACTIVE CYCLES"):
        if marker in stdout:
            analysis_complete = False
            warnings.append(
                {
                    "code": "ANALYSIS_INCOMPLETE",
                    "message": f"分析脚本输出包含 {marker!r}：脚本退出码为 0 但没有生成曲线/完整摘要，"
                    "请检查会话 CSV 是否包含 05_sine 段与 CYCLES_ACTIVE 周期。",
                }
            )
    files: list[str] = []
    try:
        files = sorted(p.name for p in session_dir.iterdir() if p.is_file())
    except OSError:
        pass
    return _ok(
        TOOL_ANALYZE_SINE,
        {
            "session_dir": str(session_dir),
            "analyzer": str(script),
            "python": sys.executable,
            "returncode": 0,
            "analysis_complete": analysis_complete,
            "summary": summary,
            "stdout": stdout[-8000:],
            "stderr": stderr[-4000:],
            "files": files[:200],
            "warnings": warnings,
            "files_note": "files 为 session_dir 当前顶层文件列表（含输入 CSV 等），不是仅本次分析产物。",
            "note": "调用 analysis/analyze_sine.py <session_dir>（未传 --out，产物写在会话目录内）。"
            "summary 从 stdout 末尾 JSON 提取；analysis_complete=false 表示脚本未生成完整产物，请以 stdout/files 为准。",
        },
    )


def _extract_trailing_json(text: str) -> Any:
    """Extract the last top-level JSON object/array printed by the analyzer.

    The script prints ``ANALYSIS DONE -> <dir>`` followed by a pretty JSON
    block.  Scan lines from the bottom for a line that opens a JSON value and
    try to parse from there to the end of stdout.  Returns ``None`` when no
    valid JSON tail exists.
    """
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        head = lines[index].lstrip()
        if not (head.startswith("{") or head.startswith("[")):
            continue
        candidate = "\n".join(lines[index:]).strip()
        try:
            return json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None


def _tail_text(value: Any, limit: int = 4000) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", errors="replace")
        except Exception:  # pragma: no cover
            return ""
    return str(value)[-limit:]


# ---------------------------------------------------------------------------
# JSON schemas for tools/list
# ---------------------------------------------------------------------------
def _schema(
    properties: Optional[Mapping[str, Any]] = None, required: Optional[list[str]] = None
) -> dict:
    return {
        "type": "object",
        "properties": dict(properties or {}),
        "required": list(required or []),
        "additionalProperties": False,
    }


def _confirm_prop() -> dict:
    return {
        "type": "boolean",
        "description": (
            "必须显式传 true 才能执行；表示已确认现场安全前提（实体急停可用、人员远离危险区、"
            "油泵/液压正常）。缺省、false 或非布尔值都会被拒绝，且不会启动桥接/调用动作。"
        ),
    }


_LIMITS_PROPERTY = {
    "type": "object",
    "description": "当前（或计划设置的）保护限位，单位与 lf5504_set_protect_limits 相同。",
    "properties": {
        "pos_upper_mm": {"type": "number", "description": "位移保护上限（mm），需 > 0。"},
        "pos_lower_mm": {"type": "number", "description": "位移保护下限（mm），需 < 0。"},
        "load_upper_n": {"type": "number", "description": "载荷保护上限（N），需 > 0。"},
        "load_lower_n": {"type": "number", "description": "载荷保护下限（N），需 < 0。"},
        "reaction": {
            "type": "string",
            "enum": ["ACTION", "STATUS"],
            "description": "超限反应；start_sine 要求 POS/LOAD 均为 ACTION（STATUS 只记录不动作，会报错）。缺省会给出 warning。",
        },
    },
    "required": ["pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n"],
    "additionalProperties": False,
}

#: Shape returned by lf5504_sine_status before any sine session has started.
#: The real bridge returns JSON null here; the mock returns the same fields
#: with ``state="idle"``.  tools.py normalises both to this object.
_IDLE_SINE_STATUS: dict[str, Any] = {
    "session_id": None,
    "session_dir": None,
    "state": "idle",
    "active": False,
    "target_cycles": 0,
    "cycles_observed": 0,
    "F_N": None,
    "S_mm": None,
    "F_min_N": None,
    "F_max_N": None,
    "elapsed_s": 0.0,
    "guard": None,
    "error": None,
    "stop_requested": False,
    "shutdown_requested": False,
    "files": {"phase_csv": None, "hold_csv": None, "meta_json": None},
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[ToolContext, Mapping[str, Any]], dict]
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    motion_required: bool = False
    confirm_required: bool = False
    extra: dict = field(default_factory=dict)

    def to_definition(self) -> dict:
        definition: dict[str, Any] = {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": copy.deepcopy(self.input_schema),
            "annotations": {
                "title": self.title,
                "readOnlyHint": bool(self.read_only),
                "destructiveHint": bool(self.destructive),
                "idempotentHint": bool(self.idempotent),
                "openWorldHint": False,
            },
        }
        return definition


def _build_tool_specs() -> dict[str, ToolSpec]:
    specs: list[ToolSpec] = []

    specs.append(
        ToolSpec(
            name=TOOL_ENVIRONMENT,
            title="环境检查（只读）",
            description=(
                "检查本机环境：DoPE DLL 目录、桥接 exe、工作目录、串口列表、运动开关、分析脚本与可选依赖。"
                "纯只读：不连接 DoPE、不启动桥接、不打开串口、不执行任何动作。"
                "mock 模式（LF5504_MOCK=1）跳过 DLL/exe 要求。返回 ok/ready/checks/errors/warnings。"
            ),
            input_schema=_schema(),
            handler=_tool_environment,
            read_only=True,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_PLAN_CHECK,
            title="正弦方案校验（只读计算）",
            description=(
                "纯计算校验正弦方案与保护限位是否矛盾，不连接设备。规则：amplitude_n>0；0<frequency_hz<=5；"
                "1<=cycles<=2000；0<ramp_nps<=500；保护限位需 ACTION；位移/载荷限位均须跨 0；"
                "载荷上限 > max(0, mean+amplitude)+20 N，载荷下限 < min(0, mean-amplitude)-10 N；"
                "可选 stiffness_n_per_mm 按 dS=dF/k 线性估算位移并提示是否超过位移限位。"
                "返回 ok、errors[]、warnings[]、computed；ok=false 时 isError 仍为 false。"
            ),
            input_schema=_schema(
                {
                    "mean_n": {"type": "number", "description": "正弦平均载荷（N）；波形范围为 mean±amplitude。"},
                    "amplitude_n": {"type": "number", "exclusiveMinimum": 0, "description": "正弦载荷幅值（N），必须 > 0。"},
                    "frequency_hz": {"type": "number", "exclusiveMinimum": 0, "maximum": 5, "description": "频率（Hz），0 < f <= 5。"},
                    "cycles": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "完整周期数，1..2000。"},
                    "peak_ctrl": {"type": "string", "enum": ["ONE", "NONE"], "description": "峰值控制：ONE 或 NONE。"},
                    "ramp_nps": {"type": "number", "exclusiveMinimum": 0, "maximum": 500, "default": 100, "description": "斜坡速率（N/s），默认 100，0 < ramp <= 500。"},
                    "limits": _LIMITS_PROPERTY,
                    "stiffness_n_per_mm": {"type": "number", "exclusiveMinimum": 0, "description": "可选：试样/系统刚度估算（N/mm），用于线性估算位移幅值并提示是否超出位移限位。"},
                },
                ["mean_n", "amplitude_n", "frequency_hz", "cycles", "peak_ctrl", "limits"],
            ),
            handler=_tool_plan_check,
            read_only=True,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_CONNECT,
            title="连接桥接 / 初始化 DoPE（不使能）",
            description=(
                "启动 DoPEBridge 并等待 ready（桥接内部完成 DoPE 连接与初始化），返回 ready 信息与当前 status。"
                "不使能、不上电、不执行动作，因此不需要 confirm 或运动开关。已连接时复用现有会话；"
                "若桥接此前已退出则重新启动。mock 模式创建内置模拟桥接。"
            ),
            input_schema=_schema(),
            handler=_tool_connect,
            read_only=False,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_STATUS,
            title="当前状态快照（只读）",
            description=(
                "返回当前状态快照（drive_on、high_pressure、active_ctrl=0 空闲/1 位置/2 载荷、F_N、S_mm、cycles、"
                "保护限位、tare、sine_active、sine 等）。未连接时自动启动桥接并连接（只读，不使能）。"
                "正弦运行中返回共享状态快照。"
            ),
            input_schema=_schema(),
            handler=_tool_status,
            read_only=True,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_GET_PROTECT_LIMITS,
            title="读保护限位（只读）",
            description=(
                "读回 POS/LOAD 保护限位（upper_m/lower_m/reaction/reaction_name、upper_n/lower_n/...）。"
                "未连接时自动连接；正弦运行中桥接可返回启动时缓存值。"
            ),
            input_schema=_schema(),
            handler=_tool_get_protect_limits,
            read_only=True,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_CAPTURE,
            title="100 Hz 采样写 CSV（只读）",
            description=(
                "以 100 Hz 采样 seconds 秒（number，1..60，允许小数），在 LF5504_WORKDIR 写入 capture_YYYYMMDD_HHMMSS.csv，"
                "返回 {file, samples, F_min_N, F_max_N, F_mean_N, S_min_mm, S_max_mm, cycles_first, cycles_last}。"
                "不使能、不运动，不需要 confirm 或运动开关；未连接时自动连接。正弦运行中桥接返回 BUSY。"
            ),
            input_schema=_schema(
                {"seconds": {"type": "number", "minimum": 1, "maximum": 60, "description": "采样秒数（1..60，允许小数），100 Hz。"}},
                ["seconds"],
            ),
            handler=_tool_capture,
            read_only=False,
            idempotent=False,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_POWER,
            title="上电使能 / 断电（ON/OFF）",
            description=(
                "action='on'：Move.On() 使能驱动；action='off'：安全断电（若高压位存在先低压，再 OFF）。返回 status 快照。"
                f"高风险动作，{MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "action": {"type": "string", "enum": ["on", "off"], "description": "on=使能（Move.On，可能使作动器动作）；off=先低压再 OFF。"},
                    "confirm": _confirm_prop(),
                },
                ["action", "confirm"],
            ),
            handler=_tool_power,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_PRESSURE,
            title="高压 / 低压（EDC 高压位）",
            description=(
                "mode='high'：要求 drive ON，置 IOHighPressureSet(true) 并确认 HIGH_PRESSURE；mode='low'：关闭高压位（保持使能状态）。"
                f"高风险动作，{MOTION_GATE_TEXT}。只控制 EDC 高压位，不控制液压泵站；仅高压位正常但无实际油压时载荷不会响应。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "mode": {"type": "string", "enum": ["high", "low"], "description": "high=开启高压位（需先 drive ON）；low=关闭高压位。"},
                    "confirm": _confirm_prop(),
                },
                ["mode", "confirm"],
            ),
            handler=_tool_pressure,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_MOVE_ZERO,
            title="回零（载荷 0 N / 位置 0 mm）",
            description=(
                "target='load'：载荷控制回 0 N（默认 50 N/s，进入 LOAD 控制，ActiveCtrl=2）；"
                "target='position'：位置控制回 0 mm（speed 单位 mm/min，默认 1000；一般仅装样前使用）。"
                "需要 drive ON 且高压位存在（标准流程 ON→HIGH→回 0）；正弦运行中返回 BUSY。"
                "桥接监测护栏/超时，超限或超时会尝试 SHalt/Halt 并安全 LOW→OFF 后返回 GUARD/TIMEOUT 错误。"
                f"高风险动作，{MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "target": {"type": "string", "enum": ["load", "position"], "description": "load=载荷控制回 0 N；position=位置控制回 0 mm。"},
                    "speed": {"type": "number", "exclusiveMinimum": 0, "description": "load：N/s，范围 (0,500]，缺省 50；position：mm/min，范围 (0,6000]，缺省 1000。"},
                    "guard_n": {"type": "number", "exclusiveMinimum": 0, "description": "载荷护栏（N）。load 缺省 max(3200, |起始F|+500)；position 缺省 5000。"},
                    "guard_mm": {"type": "number", "exclusiveMinimum": 0, "description": "位移护栏（mm），position 缺省 75；load 不使用。"},
                    "timeout_s": {"type": "number", "exclusiveMinimum": 0, "maximum": 300, "description": "超时秒数，范围 (0,300]；缺省由桥接按起始值/速度计算。"},
                    "confirm": _confirm_prop(),
                },
                ["target", "confirm"],
            ),
            handler=_tool_move_zero,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_TARE,
            title="位移/载荷清零（Tare）",
            description=(
                "等价清零面板复选框：sensor='pos' 位移清零、'load' 载荷清零、'both' 先位移后载荷；enable=false 清除清零（恢复）。"
                "注意清零会平移该通道软端（保护限位数值），标准顺序：物理回 0 → 清零 → 再设置保护限位。正弦运行中返回 BUSY。"
                f"高风险动作，{MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "sensor": {"type": "string", "enum": ["pos", "load", "both"], "description": "pos=位移；load=载荷；both=先位移后载荷。"},
                    "enable": {"type": "boolean", "default": True, "description": "true=Tare(sensor, true) 清零；false=Tare(sensor, false) 清除清零。缺省 true（与桥接默认一致）。"},
                    "confirm": _confirm_prop(),
                },
                ["sensor", "confirm"],
            ),
            handler=_tool_tare,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_SET_PROTECT_LIMITS,
            title="设置保护限位并回读",
            description=(
                "写 Ctrl.Sft(POS/LOAD) 保护限位并回读验证（返回 limits 与 verified）。要求有限值、上限>下限、上下限跨 0、"
                "当前读数在限位内；reaction='ACTION' 才会在超限时停作动器（start_sine 要求 ACTION），'STATUS' 只记录。"
                "正弦运行中返回 BUSY。"
                f"高风险动作，{MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "pos_upper_mm": {"type": "number", "exclusiveMinimum": 0, "maximum": 75, "description": "位移保护上限（mm），需 0 < 值 <= 75。"},
                    "pos_lower_mm": {"type": "number", "minimum": -75, "exclusiveMaximum": 0, "description": "位移保护下限（mm），需 -75 <= 值 < 0。"},
                    "load_upper_n": {"type": "number", "exclusiveMinimum": 0, "maximum": 55000, "description": "载荷保护上限（N），需 0 < 值 <= 55000。"},
                    "load_lower_n": {"type": "number", "minimum": -55000, "exclusiveMaximum": 0, "description": "载荷保护下限（N），需 -55000 <= 值 < 0。"},
                    "reaction": {"type": "string", "enum": ["ACTION", "STATUS"], "default": "ACTION", "description": "超限反应；ACTION=停作动器（正弦启动要求），STATUS=仅记录。缺省 ACTION（与桥接默认一致）。"},
                    "confirm": _confirm_prop(),
                },
                ["pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n", "confirm"],
            ),
            handler=_tool_set_protect_limits,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_START_SINE,
            title="异步启动正弦载荷（DynCycles）",
            description=(
                "异步启动正弦载荷并立即返回 {session_id, session_dir, state:'sine_running', params}；不等待运行结束。"
                "前置条件（桥接校验）：drive ON；高压位存在；ActiveCtrl==2（LOAD）；|F|<=20 N；POS/LOAD 保护限位回读均为 ACTION；"
                "当前 F/S 在限位内；load_upper > max(0, mean+amplitude)+20；load_lower < min(0, mean-amplitude)-10；位置限位跨 0；"
                "amplitude>0、0<freq<=5、1<=cycles<=2000、0<ramp<=500、0<=hold_seconds<=3600、|mean|+amplitude<=50000 N；"
                "guard_n 须 > |mean|+amplitude+20 且 <=60000（缺省 max(|mean|+2.2*amplitude+100, 3200)，默认值超 60000 时须显式给出）；"
                "destination_n 须在载荷限位内且距上下限至少 5 N。参数范围不满足在 MCP 层即返回 INVALID_ARGUMENT（不触碰桥接）。"
                "运行中只接受 status/sine_status/stop_motion/safe_shutdown。"
                "完成后回 destination_n（默认 0 N），hold_seconds=0 时立即 LOW→OFF；hold_seconds>0 时保持后自动 LOW→OFF。"
                "guard_n 缺省 max(|mean|+2.2*amplitude+100, 3200) N；guard_s_mm 缺省 5；guard_delta_mm 缺省 3。"
                f"高风险动作，{MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema(
                {
                    "mean_n": {"type": "number", "description": "平均载荷（N）。"},
                    "amplitude_n": {"type": "number", "exclusiveMinimum": 0, "description": "载荷幅值（N），> 0。"},
                    "frequency_hz": {"type": "number", "exclusiveMinimum": 0, "maximum": 5, "description": "频率（Hz），0 < f <= 5。"},
                    "cycles": {"type": "integer", "minimum": 1, "maximum": 2000, "description": "完整周期数 1..2000（桥接内部 HalfCycles=2*cycles）。"},
                    "peak_ctrl": {"type": "string", "enum": ["ONE", "NONE"], "default": "ONE", "description": "峰值控制 ONE / NONE；缺省 ONE（与桥接默认一致，建议显式给出）。"},
                    "ramp_nps": {"type": "number", "exclusiveMinimum": 0, "maximum": 500, "default": 100, "description": "斜坡速率（N/s），缺省 100。"},
                    "destination_n": {"type": "number", "default": 0, "description": "结束目标载荷（N），缺省 0。"},
                    "guard_n": {"type": "number", "exclusiveMinimum": 0, "maximum": 60000, "description": "载荷护栏（N）；须 > |mean|+amplitude+20 且 <= 60000；缺省 max(|mean|+2.2*amplitude+100, 3200)（该默认值 > 60000 时须显式给出）。"},
                    "guard_s_mm": {"type": "number", "exclusiveMinimum": 0, "default": 5, "description": "|S| 绝对护栏（mm），缺省 5。"},
                    "guard_delta_mm": {"type": "number", "exclusiveMinimum": 0, "default": 3, "description": "|ΔS| 相对起始位移护栏（mm），缺省 3。"},
                    "hold_seconds": {"type": "number", "minimum": 0, "maximum": 3600, "default": 0, "description": "完成后保持秒数（0..3600），缺省 0（完成后立即 LOW→OFF）；>0 时保持后自动 LOW→OFF。"},
                    "confirm": _confirm_prop(),
                },
                ["mean_n", "amplitude_n", "frequency_hz", "cycles", "confirm"],
            ),
            handler=_tool_start_sine,
            destructive=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_SINE_STATUS,
            title="正弦会话状态（只读）",
            description=(
                "查询正弦会话状态：session_id、session_dir、state（sine_running / sine_holding / stopped_holding / sine_complete / "
                "guard_aborted / shutdown / error；尚无会话时为 idle，由 MCP 层归一化保证字段齐全）、active、target_cycles、cycles_observed、"
                "F_N、S_mm、F_min_N、F_max_N、elapsed_s、guard、error、stop_requested、shutdown_requested、files。未连接时自动连接（只读）。"
            ),
            input_schema=_schema(),
            handler=_tool_sine_status,
            read_only=True,
            idempotent=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_STOP_MOTION,
            title="停止当前运动 / 正弦（安全动作）",
            description=(
                "安全动作，不需要 confirm，但仍要求 LF5504_MCP_ENABLE_MOTION=1。正弦运行中：置停止标志（桥接后台执行 SHalt，失败回退 Halt(LOAD)），"
                "停止记录、保留 ON+高压，状态变为 stopped_holding；随后调用方应继续 lf5504_move_zero target=load 与 lf5504_safe_shutdown。"
                "真实桥接在正弦运行中立即返回 {stop_requested:true, sine_active:true}，需轮询 sine_status 等 active=false；"
                "无正弦时返回 {stop_requested:true, snapshot:{...}}（先对当前运动 SHalt，失败回退 Halt(LOAD)）。"
                "mock 模式同步完成停止并返回 snapshot/state。不会自动启动桥接（未连接返回 NOT_CONNECTED；桥接已退出返回 BRIDGE_EXITED）。"
                "可选 confirm 字段会被忽略。"
            ),
            input_schema=_schema(
                {"confirm": {"type": "boolean", "description": "不需要；stop_motion 是安全动作。此字段仅为兼容调用方，会被忽略。"}}
            ),
            handler=_tool_stop_motion,
            idempotent=True,
            motion_required=True,
            confirm_required=False,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_SAFE_SHUTDOWN,
            title="安全关断（停止 + 低压 + OFF）",
            description=(
                "停止运动（如有）+ 低压 + OFF，不 dispose 连接。有正弦在跑时置停止+关断标志并尽快返回 {shutdown_requested:true}，"
                "由桥接后台完成 SHalt/Halt→LOW→OFF（用 lf5504_sine_status 轮询最终状态，真实桥接此时返回 sine_active:true）；"
                "无正弦时返回 {shutdown_requested:true, snapshot:{...}}（关断后的快照）。"
                "桥接未运行时返回 ok=true、already_safe=true（未执行任何动作）；桥接已意外退出时返回 BRIDGE_EXITED 并提示现场确认。"
                f"需要 {MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema({"confirm": _confirm_prop()}, ["confirm"]),
            handler=_tool_safe_shutdown,
            idempotent=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_DISCONNECT,
            title="安全关断并结束桥接进程",
            description=(
                "发送 shutdown：桥接安全 LOW→OFF、Dispose 连接后退出，返回 {disconnected:true, bye:true}。"
                "正弦运行中桥接返回 BUSY（错误）：先 lf5504_stop_motion / lf5504_safe_shutdown，确认安全关断后再断开。"
                "桥接未运行时返回 ok=true、already_disconnected=true（未执行任何动作）。"
                f"需要 {MOTION_GATE_TEXT}。{SAFETY_PREMISE}"
            ),
            input_schema=_schema({"confirm": _confirm_prop()}, ["confirm"]),
            handler=_tool_disconnect,
            idempotent=True,
            motion_required=True,
            confirm_required=True,
        )
    )

    specs.append(
        ToolSpec(
            name=TOOL_ANALYZE_SINE,
            title="分析正弦会话（出图/摘要，可选依赖）",
            description=(
                "调用 lf5504-mcp/analysis/analyze_sine.py <session_dir> 生成图与摘要（脚本需要可选依赖 numpy 与 Pillow）。"
                "返回 {session_dir, analyzer, python, returncode, analysis_complete, summary, stdout, stderr, files, files_note, warnings, note}。"
                "summary 从 stdout 末尾的 JSON 块提取（脚本先打印 'ANALYSIS DONE -> <dir>'）；脚本退出码 0 但输出 "
                "'NO SINUSOIDAL SEGMENT' / 'NO ACTIVE CYCLES' 时 analysis_complete=false 并给出 warnings（没有生成图/摘要）。"
                "files 是 session_dir 当前顶层文件列表（含输入 CSV）。"
                "脚本缺失（ANALYZER_MISSING）或依赖缺失/运行失败（ANALYZER_FAILED）时返回解释性错误（非致命，服务器继续运行）。"
                "相对 session_dir 按仓库根目录解析。"
            ),
            input_schema=_schema(
                {
                    "session_dir": {
                        "type": "string",
                        "minLength": 1,
                        "description": "正弦会话目录（含 sine_phase_samples.csv 与 sine_meta.json），通常来自 lf5504_start_sine 的 session_dir 或 LF5504_WORKDIR 下的 sine_YYYYMMDD_HHMMSS。",
                    }
                },
                ["session_dir"],
            ),
            handler=_tool_analyze_sine,
            idempotent=True,
        )
    )

    return {spec.name: spec for spec in specs}


TOOL_SPECS: dict[str, ToolSpec] = _build_tool_specs()


def list_tools() -> list[dict]:
    """Return fresh tool definitions for ``tools/list``."""
    return [spec.to_definition() for spec in TOOL_SPECS.values()]


# ---------------------------------------------------------------------------
# tools/call
# ---------------------------------------------------------------------------
def _text_for(sc: Mapping[str, Any], is_error: bool) -> str:
    if is_error:
        err = sc.get("error") if isinstance(sc.get("error"), Mapping) else {}
        lines = [f"错误 [{err.get('code', 'UNKNOWN')}]: {err.get('message', '')}"]
        if err.get("hint"):
            lines.append(f"提示: {err['hint']}")
        if err.get("details"):
            lines.append("详情: " + json.dumps(err["details"], ensure_ascii=False, default=str))
        return "\n".join(lines)
    return json.dumps(sc, ensure_ascii=False, indent=2, default=str)


def _result(sc: dict, *, is_error: bool) -> dict:
    safe = json_safe(sc)
    return {
        "content": [{"type": "text", "text": _text_for(safe, is_error)}],
        "structuredContent": safe,
        "isError": bool(is_error),
    }


def call_tool(ctx: ToolContext, name: str, arguments: Any) -> dict:
    """Execute a tool and return an MCP ``tools/call`` result.

    Unknown tool names are handled by the protocol layer (JSON-RPC -32602);
    this function expects a known name.  All tool-level failures are returned
    as ``isError: true`` results, never raised.
    """
    spec = TOOL_SPECS[name]
    started = time.monotonic()
    try:
        if not isinstance(arguments, Mapping):
            raise ToolError("INVALID_ARGUMENT", f"{name} 的 arguments 必须是 JSON 对象")
        args: Mapping[str, Any] = arguments
        # Gate order matters: when motion is disabled we refuse immediately,
        # without starting the bridge or touching any action command.
        if spec.motion_required:
            _require_motion(ctx, name)
        if spec.confirm_required:
            _require_confirm(name, args)
        sc = spec.handler(ctx, args)
        if not isinstance(sc, dict):  # defensive: handlers always return dicts
            raise RuntimeError(f"{name} handler 返回了非对象结果")
        sc.setdefault("ok", True)
        sc.setdefault("tool", name)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        ctx.log.info("%s -> ok=%s (%.0f ms)", name, sc.get("ok"), elapsed_ms)
        return _result(sc, is_error=False)
    except (ToolError, BridgeError) as exc:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        ctx.log.warning("%s 失败：%s (%.0f ms)", name, exc, elapsed_ms)
        sc = {"ok": False, "tool": name, "error": exc.to_error()}
        return _result(sc, is_error=True)
    except Exception as exc:  # pragma: no cover - defensive
        ctx.log.exception("%s 内部错误", name)
        sc = {
            "ok": False,
            "tool": name,
            "error": {
                "code": "INTERNAL",
                "message": f"服务器内部错误：{type(exc).__name__}: {exc}",
            },
        }
        return _result(sc, is_error=True)
