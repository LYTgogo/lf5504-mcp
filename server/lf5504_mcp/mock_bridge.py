"""Built-in in-process mock of the DoPEBridge protocol (``LF5504_MOCK=1``).

The mock reproduces the *shape* of the bridge state machine described in
``docs/DESIGN.md`` so demos and tests can exercise the full MCP tool surface
without DoPE, hardware or moving parts:

* ``ping``, ``status``, ``get_limits``, ``capture`` (writes a real CSV with
  simulated samples), ``sine_status``;
* motion/action commands guarded by ``allow_motion``: ``on``, ``off``,
  ``high``, ``low``, ``move_zero``, ``tare``, ``set_limits``, ``start_sine``,
  ``stop_motion``, ``safe_shutdown``, ``shutdown``;
* the same key preconditions as the real bridge (drive ON, high pressure,
  ActiveCtrl == LOAD, |F| <= 20 N, ACTION limits covering the waveform + margin,
  parameter ranges, BUSY while a sine is active).

The mock never touches DoPE or any hardware.  A sine "runs" in simulated time:
sampling ``status``/``sine_status`` advances the fake cycle counter, force and
displacement according to the wall clock.  The simulated duration equals
``cycles / frequency_hz`` seconds, exactly like a real run; ``hold_seconds`` is
honoured.  Interrupted / shutdown sessions keep their session directory with a
``sine_meta.json`` marked ``"mock": true`` (no fake 100 Hz sample CSVs are
written, so the optional analyzer must not be expected to produce real plots).

Default protection limits mimic the observed idle machine state: POS
+-165 mm / LOAD +-55000 N with reaction STATUS, so ``lf5504_plan_check`` and
``start_sine`` correctly demand an explicit ACTION limit setup first.
"""

from __future__ import annotations

import copy
import csv
import json
import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from .bridge_client import BRIDGE_PROTOCOL, BridgeClientBase
from .config import ServerConfig, get_logger
from .errors import BridgeError

MOCK_VERSION = "0.1.0-mock"

#: Initial limits of the mock (same values the real machine showed when idle).
DEFAULT_POS_UPPER_M = 0.165
DEFAULT_POS_LOWER_M = -0.165
DEFAULT_POS_UPPER_MM = 165.0
DEFAULT_POS_LOWER_MM = -165.0
DEFAULT_LOAD_UPPER_N = 55000.0
DEFAULT_LOAD_LOWER_N = -55000.0
#: Residual force after a successful mock ``move_zero load`` (within |F| <= 3 N).
IDLE_F_N = 0.4
IDLE_S_MM = -0.25
#: Synthetic compliance used to fabricate a plausible displacement while a mock
#: sine runs: 1/5000 mm per N.
MOCK_COMPLIANCE_MM_PER_N = 1.0 / 5000.0
MOCK_CAPTURE_HZ = 100

WRITE_COMMANDS = frozenset(
    {
        "on",
        "off",
        "high",
        "low",
        "move_zero",
        "tare",
        "set_limits",
        "start_sine",
        "stop_motion",
        "safe_shutdown",
        "shutdown",
    }
)
#: Commands accepted while a sine session is running (everything else -> BUSY).
SINE_ALLOWED_COMMANDS = frozenset(
    {"ping", "status", "get_limits", "sine_status", "stop_motion", "safe_shutdown"}
)

_CTRL_NAMES = {0: "IDLE", 1: "POS", 2: "LOAD"}


def _default_limits() -> dict:
    return {
        "pos": {
            "upper_m": DEFAULT_POS_UPPER_M,
            "lower_m": DEFAULT_POS_LOWER_M,
            "upper_mm": DEFAULT_POS_UPPER_MM,
            "lower_mm": DEFAULT_POS_LOWER_MM,
            "reaction": 0,
            "reaction_name": "STATUS",
        },
        "load": {
            "upper_n": DEFAULT_LOAD_UPPER_N,
            "lower_n": DEFAULT_LOAD_LOWER_N,
            "reaction": 0,
            "reaction_name": "STATUS",
        },
    }


def _r(value: float, digits: int = 4) -> float:
    return round(float(value), digits)


def _get_number(
    params: Mapping[str, Any],
    key: str,
    *,
    default: Optional[float] = None,
    required: bool = False,
) -> Optional[float]:
    if key not in params or params[key] is None:
        if required:
            raise BridgeError("BAD_REQUEST", f"缺少数字参数 {key}")
        return default
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BridgeError("BAD_REQUEST", f"参数 {key} 必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise BridgeError("BAD_REQUEST", f"参数 {key} 必须是有限数字")
    return number


def _get_int(
    params: Mapping[str, Any],
    key: str,
    *,
    default: Optional[int] = None,
    required: bool = False,
) -> Optional[int]:
    number = _get_number(params, key, default=None, required=required)
    if number is None:
        return default
    if not number.is_integer():
        raise BridgeError("BAD_REQUEST", f"参数 {key} 必须是整数")
    return int(number)


def _get_enum(
    params: Mapping[str, Any],
    key: str,
    choices: tuple[str, ...],
    *,
    required: bool = False,
    default: Optional[str] = None,
) -> Optional[str]:
    if key not in params or params[key] is None:
        if required:
            raise BridgeError("BAD_REQUEST", f"缺少参数 {key}（可选：{'/'.join(choices)}）")
        return default
    value = params[key]
    if not isinstance(value, str) or value not in choices:
        raise BridgeError("BAD_REQUEST", f"参数 {key} 必须是 {'/'.join(choices)} 之一")
    return value


def _get_bool(
    params: Mapping[str, Any], key: str, *, required: bool = False, default: Optional[bool] = None
) -> Optional[bool]:
    if key not in params or params[key] is None:
        if required:
            raise BridgeError("BAD_REQUEST", f"缺少布尔参数 {key}")
        return default
    value = params[key]
    if not isinstance(value, bool):
        raise BridgeError("BAD_REQUEST", f"参数 {key} 必须是布尔值")
    return value


class MockBridge:
    """In-process state machine speaking the DoPEBridge request/response shape."""

    protocol = BRIDGE_PROTOCOL
    version = MOCK_VERSION

    def __init__(
        self,
        *,
        out_dir: Path,
        allow_motion: bool,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.allow_motion = bool(allow_motion)
        self._log = logger or get_logger()

        self._lock = threading.RLock()
        self._closed = False
        self._start_mono = time.monotonic()
        self._api_base_s = 123.45  # mirrors the example snapshot in DESIGN.md

        self._drive_on = False
        self._high_pressure = False
        self._active_ctrl = 0
        self._F_N = IDLE_F_N
        self._S_mm = IDLE_S_MM
        self._cycles = 0
        self._limits = _default_limits()
        self._tare = {"pos": 0.0, "load": 0.0}  # pos in m, load in N (TareGetValue units)

        self._sine: Optional[dict] = None
        self._sine_rt: Optional[dict] = None

    # ------------------------------------------------------------------ state
    @property
    def closed(self) -> bool:
        return self._closed

    def force_close(self) -> None:
        with self._lock:
            self._closed = True

    def _sine_active_locked(self) -> bool:
        return bool(self._sine is not None and self._sine.get("active"))

    def _sine_idle_status_locked(self) -> dict:
        # The real bridge returns JSON null here; the MCP layer normalises it
        # to the same idle shape (see tools._IDLE_SINE_STATUS).
        return {
            "session_id": None,
            "session_dir": None,
            "state": "idle",
            "active": False,
            "target_cycles": 0,
            "cycles_observed": 0,
            "F_N": _r(self._F_N),
            "S_mm": _r(self._S_mm),
            "F_min_N": None,
            "F_max_N": None,
            "elapsed_s": 0.0,
            "guard": None,
            "error": None,
            "stop_requested": False,
            "shutdown_requested": False,
            "files": {"phase_csv": None, "hold_csv": None, "meta_json": None},
        }

    def _public_sine_locked(self) -> Optional[dict]:
        if self._sine is None:
            return None
        return copy.deepcopy(self._sine)

    def _safe_off_locked(self) -> None:
        """LOW -> OFF (no Dispose).  Used by off/safe_shutdown/shutdown."""
        self._high_pressure = False
        self._drive_on = False
        self._active_ctrl = 0
        # Note: like the real bridge, the last sine summary keeps its terminal
        # state (``stopped_holding`` / ``sine_complete`` ...) after LOW->OFF.

    def _snapshot_locked(self) -> dict:
        self._advance_locked()
        sine_active = self._sine_active_locked()
        ctrl1 = 0x0990 if self._drive_on else 0x0810
        ctrl2 = (0x0800 if self._high_pressure else 0) | (0x0400 if sine_active else 0)
        api_time = self._api_base_s + (time.monotonic() - self._start_mono)
        state_text = (
            f"MOCK;CTRL1=0x{ctrl1:04X};CTRL2=0x{ctrl2:04X};"
            f"drive={'ON' if self._drive_on else 'OFF'};"
            f"high={'ON' if self._high_pressure else 'OFF'};"
            f"ctrl={_CTRL_NAMES.get(self._active_ctrl, '?')}"
        )
        return {
            "local_time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "bridge_state": "sine" if sine_active else "connected",
            "drive_on": self._drive_on,
            "high_pressure": self._high_pressure,
            "active_ctrl": self._active_ctrl,
            "active_ctrl_name": _CTRL_NAMES.get(self._active_ctrl, "UNKNOWN"),
            "F_N": _r(self._F_N),
            "S_mm": _r(self._S_mm),
            "cycles": self._cycles,
            "api_time_s": _r(api_time, 3),
            "ctrl1": ctrl1,
            "ctrl2": ctrl2,
            "safety": 0,
            "in_signals": 0,
            "out_signals": 0x0E07 if self._drive_on else 0x0801,
            "command": _r(self._F_N, 3),
            "feedback": _r(self._F_N, 3),
            "output": 2.5,
            "state_text": state_text,
            "motion_bits": {"move": sine_active, "up": False, "down": False},
            "limits": copy.deepcopy(self._limits),
            "tare": {"pos_m": _r(self._tare["pos"], 6), "load_N": _r(self._tare["load"])},
            "sine_active": sine_active,
            "sine": self._public_sine_locked(),
        }

    # ------------------------------------------------------------- sine model
    def _write_meta_locked(self) -> None:
        st, rt = self._sine, self._sine_rt
        if st is None or rt is None:
            return
        try:
            cycles_after = self._cycles
            meta = {
                "mock": True,
                "mock_note": "模拟会话：不包含真实 100 Hz 采样 CSV，仅供状态机演示/测试。",
                "sine_session_id": st["session_id"],
                "sine_state": st["state"],
                "sine_mean_N": rt["mean"],
                "sine_amplitude_N": rt["amp"],
                "sine_frequency_Hz": rt["freq"],
                "sine_cycles_requested": rt["cycles"],
                "sine_peakctrl": rt["peak_ctrl"],
                "sine_ramp_Nps": rt["ramp"],
                "sine_destination_N": rt["destination"],
                "sine_guard_N": rt["guard_n"],
                "sine_guard_S_mm": rt["guard_s_mm"],
                "sine_guard_delta_mm": rt["guard_delta_mm"],
                "sine_hold_seconds": rt["hold"],
                "protect_pos_upper_m": rt["protect_pos_upper_m"],
                "protect_pos_lower_m": rt["protect_pos_lower_m"],
                "protect_load_upper_n": rt["protect_load_upper_n"],
                "protect_load_lower_n": rt["protect_load_lower_n"],
                # Same keys/units as the real bridge (analysis/analyze_sine.py reads these).
                "protect_pos_upper_mm": rt["protect_pos_upper_m"] * 1000.0,
                "protect_pos_lower_mm": rt["protect_pos_lower_m"] * 1000.0,
                "protect_load_upper_N": rt["protect_load_upper_n"],
                "protect_load_lower_N": rt["protect_load_lower_n"],
                "cycles_before": rt["cycles_before"],
                "cycles_after": cycles_after,
                "cycles_delta": cycles_after - rt["cycles_before"],
                "sine_done": bool(
                    st["state"] in ("sine_complete", "sine_holding") and not st.get("stop_requested")
                ),
                "sine_guard": st.get("guard"),
                "sine_rc": 0,
                "sine_tan": 0,
                "sine_wall_s": st.get("elapsed_s", 0.0),
                "sine_samples": 0,
                "sine_stopped_by_user": bool(st.get("stop_requested")),
                "sine_shutdown": bool(st.get("shutdown_requested")),
                "sine_completed_cycles": bool(st["cycles_observed"] >= rt["cycles"]),
                "written_local_time": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            rt["meta_path"].write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            st["files"]["meta_json"] = str(rt["meta_path"])
        except OSError as exc:
            self._log.warning("mock 正弦会话写入 sine_meta.json 失败：%s", exc)

    def _finalize_sine_locked(
        self,
        *,
        state: str,
        elapsed: float,
        cycles_observed: int,
        stop_requested: Optional[bool] = None,
        shutdown_requested: Optional[bool] = None,
    ) -> None:
        st, rt = self._sine, self._sine_rt
        if st is None or rt is None:
            return
        st["active"] = False
        st["state"] = state
        st["elapsed_s"] = _r(elapsed, 3)
        st["cycles_observed"] = int(cycles_observed)
        st["F_N"] = _r(self._F_N)
        st["S_mm"] = _r(self._S_mm)
        if stop_requested is not None:
            st["stop_requested"] = bool(stop_requested)
        if shutdown_requested is not None:
            st["shutdown_requested"] = bool(shutdown_requested)
        if state != "stopped_holding":
            self._high_pressure = False
            self._drive_on = False
            self._active_ctrl = 0
        rt["finalized"] = True
        self._write_meta_locked()
        self._log.info(
            "mock 正弦会话 %s 结束：state=%s cycles=%d/%d elapsed=%.2fs",
            st["session_id"],
            state,
            st["cycles_observed"],
            rt["cycles"],
            st["elapsed_s"],
        )

    def _advance_locked(self, now: Optional[float] = None) -> None:
        """Advance the simulated sine using wall-clock time.  Idempotent."""
        st, rt = self._sine, self._sine_rt
        if st is None or rt is None or not st.get("active"):
            return
        current = time.monotonic() if now is None else now
        elapsed = max(0.0, current - rt["t0"])
        sine_dur = rt["cycles"] / rt["freq"]
        if elapsed < sine_dur:
            cycles_obs = min(rt["cycles"], int(elapsed * rt["freq"]))
            phase = 2.0 * math.pi * rt["freq"] * elapsed
            f_val = rt["mean"] + rt["amp"] * math.sin(phase)
            s_val = rt["s0"] + (f_val - rt["f0"]) * MOCK_COMPLIANCE_MM_PER_N
            self._cycles = rt["cycles_before"] + cycles_obs
            self._F_N = f_val
            self._S_mm = s_val
            st["state"] = "sine_running"
            st["cycles_observed"] = cycles_obs
            st["F_N"] = _r(f_val)
            st["S_mm"] = _r(s_val)
            st["F_min_N"] = _r(min(st["F_min_N"], f_val))
            st["F_max_N"] = _r(max(st["F_max_N"], f_val))
            st["elapsed_s"] = _r(elapsed, 3)
            return

        # Waveform finished: return to destination_n (default 0 N).
        self._cycles = rt["cycles_before"] + rt["cycles"]
        f_end = rt["destination"]
        s_end = rt["s0"] + (f_end - rt["f0"]) * MOCK_COMPLIANCE_MM_PER_N
        self._F_N = f_end
        self._S_mm = s_end
        hold = rt["hold"]
        if hold > 0 and elapsed < sine_dur + hold:
            st["state"] = "sine_holding"
            st["cycles_observed"] = rt["cycles"]
            st["F_N"] = _r(f_end)
            st["S_mm"] = _r(s_end)
            st["elapsed_s"] = _r(elapsed, 3)
            if not rt.get("hold_meta_written"):
                rt["hold_meta_written"] = True
                self._write_meta_locked()
            return
        # Normal completion (hold=0 immediately): LOW -> OFF.  The real bridge
        # reports terminal state ``sine_complete`` (also after a hold).
        self._finalize_sine_locked(
            state="sine_complete", elapsed=elapsed, cycles_observed=rt["cycles"]
        )

    # ------------------------------------------------------------ dispatch
    def request(
        self, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
    ) -> dict:
        with self._lock:
            if self._closed:
                raise BridgeError("BRIDGE_EXITED", "mock 桥接已关闭", source="server")
            return self._dispatch_locked(str(cmd), dict(params or {}))

    def _dispatch_locked(self, cmd: str, params: dict) -> dict:
        if cmd == "ping":
            self._advance_locked()
            return {
                "pong": True,
                "version": MOCK_VERSION,
                "allow_motion": self.allow_motion,
                "sine_active": self._sine_active_locked(),
            }
        if cmd == "status":
            return self._snapshot_locked()

        self._advance_locked()
        sine_active = self._sine_active_locked()
        if sine_active and cmd not in SINE_ALLOWED_COMMANDS:
            sid = self._sine["session_id"] if self._sine else "?"
            raise BridgeError(
                "BUSY",
                f"正弦会话 {sid} 正在运行：只接受 status/sine_status/stop_motion/safe_shutdown"
                "（以及只读 ping/get_limits）",
            )
        # Like the real bridge, ``shutdown`` is not gated by --allow-motion
        # (it only performs a safe shutdown and disposes the session).
        if cmd in WRITE_COMMANDS and cmd != "shutdown" and not self.allow_motion:
            raise BridgeError(
                "MOTION_DISABLED",
                f"mock 桥接未以 --allow-motion 启动（LF5504_MCP_ENABLE_MOTION 未启用）：命令 {cmd} 被拒绝",
            )

        handlers = {
            "get_limits": self._cmd_get_limits_locked,
            "sine_status": self._cmd_sine_status_locked,
            "capture": self._cmd_capture_locked,
            "on": self._cmd_on_locked,
            "off": self._cmd_off_locked,
            "high": self._cmd_high_locked,
            "low": self._cmd_low_locked,
            "move_zero": self._cmd_move_zero_locked,
            "tare": self._cmd_tare_locked,
            "set_limits": self._cmd_set_limits_locked,
            "start_sine": self._cmd_start_sine_locked,
            "stop_motion": self._cmd_stop_motion_locked,
            "safe_shutdown": self._cmd_safe_shutdown_locked,
            "shutdown": self._cmd_shutdown_locked,
        }
        handler = handlers.get(cmd)
        if handler is None:
            raise BridgeError("BAD_REQUEST", f"未知的桥接命令：{cmd}")
        return handler(params)

    # ------------------------------------------------------- read commands
    def _cmd_get_limits_locked(self, params: dict) -> dict:
        return copy.deepcopy(self._limits)

    def _cmd_sine_status_locked(self, params: dict) -> dict:
        self._advance_locked()
        if self._sine is None:
            return self._sine_idle_status_locked()
        return copy.deepcopy(self._sine)

    def _cmd_capture_locked(self, params: dict) -> dict:
        seconds = _get_number(params, "seconds", required=True)
        assert seconds is not None
        if not (1.0 <= seconds <= 60.0):
            raise BridgeError("BAD_REQUEST", "capture 的 seconds 必须在 1..60 内")
        samples = max(1, int(round(seconds * MOCK_CAPTURE_HZ)))
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = _unique_path(self.out_dir, f"capture_{stamp}", ".csv")
            base_local = datetime.now().astimezone().replace(microsecond=0)
            base_utc = base_local.astimezone(timezone.utc)
            api_base = self._api_base_s + (time.monotonic() - self._start_mono)
            f0, s0 = self._F_N, self._S_mm
            f_min = f_max = f_sum = s_min = s_max = None
            cycles_first = self._cycles
            with path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    [
                        "sample_seq",
                        "host_utc",
                        "host_local",
                        "host_elapsed_s",
                        "api_time_s",
                        "F_N",
                        "S_mm",
                        "Cycles",
                        "CtrlState1",
                        "CtrlState2",
                        "SafetyState",
                        "InSignals",
                        "OutSignals",
                        "ActiveCtrl",
                        "Command",
                        "Feedback",
                        "Output",
                        "state_text",
                    ]
                )
                ctrl1 = 0x0990 if self._drive_on else 0x0810
                ctrl2 = 0x0800 if self._high_pressure else 0
                out_signals = 0x0E07 if self._drive_on else 0x0801
                for index in range(samples):
                    t = index / float(MOCK_CAPTURE_HZ)
                    f_val = f0 + 1.5 * math.sin(2.0 * math.pi * 0.5 * t) + 0.01 * t
                    s_val = s0 + 0.001 * t
                    f_min = f_val if f_min is None else min(f_min, f_val)
                    f_max = f_val if f_max is None else max(f_max, f_val)
                    f_sum = f_val if f_sum is None else f_sum + f_val
                    s_min = s_val if s_min is None else min(s_min, s_val)
                    s_max = s_val if s_max is None else max(s_max, s_val)
                    delta = timedelta(seconds=t)
                    writer.writerow(
                        [
                            index,
                            (base_utc + delta).isoformat(timespec="milliseconds"),
                            (base_local + delta).isoformat(timespec="milliseconds"),
                            f"{t:.3f}",
                            f"{api_base + t:.4f}",
                            f"{f_val:.4f}",
                            f"{s_val:.5f}",
                            cycles_first,
                            ctrl1,
                            ctrl2,
                            0,
                            0,
                            out_signals,
                            self._active_ctrl,
                            f"{f_val:.4f}",
                            f"{f_val:.4f}",
                            2.5,
                            f"MOCK;CTRL1=0x{ctrl1:04X};CTRL2=0x{ctrl2:04X};capture",
                        ]
                    )
        except OSError as exc:
            raise BridgeError("INTERNAL", f"mock capture 写入 CSV 失败：{exc}") from exc
        assert f_min is not None and f_max is not None and f_sum is not None
        assert s_min is not None and s_max is not None
        self._log.info("mock capture 写入 %s（%d 样本）", path, samples)
        return {
            "file": str(path),
            "samples": samples,
            "F_min_N": _r(f_min),
            "F_max_N": _r(f_max),
            "F_mean_N": _r(f_sum / samples),
            "S_min_mm": _r(s_min),
            "S_max_mm": _r(s_max),
            "cycles_first": cycles_first,
            "cycles_last": self._cycles,
            "seconds": seconds,
        }

    # ------------------------------------------------------ motion commands
    def _cmd_on_locked(self, params: dict) -> dict:
        # Same result shape as the real bridge: {"already_on"?, "snapshot"}.
        if self._drive_on:
            return {"already_on": True, "snapshot": self._snapshot_locked()}
        self._drive_on = True
        self._active_ctrl = 0
        self._log.info("mock: ON（模拟使能）")
        return {"snapshot": self._snapshot_locked()}

    def _cmd_off_locked(self, params: dict) -> dict:
        if not self._drive_on and not self._high_pressure:
            return {"already_off": True, "snapshot": self._snapshot_locked()}
        self._safe_off_locked()
        return {"snapshot": self._snapshot_locked()}

    def _cmd_high_locked(self, params: dict) -> dict:
        return self._set_pressure_locked(True)

    def _cmd_low_locked(self, params: dict) -> dict:
        return self._set_pressure_locked(False)

    def _set_pressure_locked(self, high: bool) -> dict:
        # Mirrors CmdHigh(high): only HIGH requires drive ON; already-target
        # returns {"already": true, "snapshot": ...}.
        if high and not self._drive_on:
            raise BridgeError("PRECONDITION", "高压位需要先使能驱动（drive ON）；请先执行 lf5504_power on")
        if self._high_pressure == high:
            return {"already": True, "snapshot": self._snapshot_locked()}
        self._high_pressure = high
        self._log.info("mock: %s（模拟切换 EDC 高压位）", "HIGH" if high else "LOW")
        return {"snapshot": self._snapshot_locked()}

    def _fail_safe_locked(self) -> None:
        """Guard/timeout path: try to halt, then LOW -> OFF."""
        self._high_pressure = False
        self._drive_on = False
        self._active_ctrl = 0

    def _cmd_move_zero_locked(self, params: dict) -> dict:
        target = _get_enum(params, "target", ("load", "position"), required=False, default="load")
        speed = _get_number(params, "speed", default=None)
        guard_n = _get_number(params, "guard_n", default=None)
        guard_mm = _get_number(params, "guard_mm", default=None)
        timeout_s = _get_number(params, "timeout_s", default=None)
        for name, value in (
            ("speed", speed),
            ("guard_n", guard_n),
            ("guard_mm", guard_mm),
            ("timeout_s", timeout_s),
        ):
            if value is not None and value <= 0:
                raise BridgeError("BAD_REQUEST", f"move_zero 的 {name} 必须 > 0")
        if timeout_s is not None and timeout_s > 300.0:
            raise BridgeError("BAD_REQUEST", "move_zero 的 timeout_s 必须在 (0, 300] 内")
        if target == "load" and speed is not None and speed > 500.0:
            raise BridgeError("BAD_REQUEST", "move_zero(load) 的 speed 必须在 (0, 500] N/s 内")
        if target == "position" and speed is not None and speed > 6000.0:
            raise BridgeError("BAD_REQUEST", "move_zero(position) 的 speed 必须在 (0, 6000] mm/min 内")
        if not self._drive_on:
            raise BridgeError("PRECONDITION", "move_zero 需要 drive ON；请先执行 lf5504_power on")
        if not self._high_pressure:
            raise BridgeError(
                "PRECONDITION",
                "move_zero 需要高压位存在（drive ON 且 HIGH）；请按标准流程 ON→HIGH→回 0",
            )

        if target == "load":
            start_f = self._F_N
            start_s = self._S_mm
            effective_speed = 50.0 if speed is None else speed
            effective_guard_n = (
                max(3200.0, abs(start_f) + 500.0) if guard_n is None else guard_n
            )
            # The real bridge raises the effective guard to |start F| + 100 N.
            effective_guard_n = max(effective_guard_n, abs(start_f) + 100.0)
            if abs(start_f) > effective_guard_n or abs(start_s) > 74.0:
                self._fail_safe_locked()
                raise BridgeError(
                    "GUARD",
                    f"载荷护栏触发：|F|={abs(start_f):.2f} N（guard_n={effective_guard_n:.1f} N），"
                    f"|S|={abs(start_s):.3f} mm（护栏 74 mm）；"
                    "已尝试停止并 LOW→OFF（mock）",
                )
            # The mock "moves" instantly to ~0 N in LOAD control.
            self._F_N = IDLE_F_N
            self._active_ctrl = 2
            elapsed_s = max(0.05, abs(start_f - self._F_N) / effective_speed)
            self._log.info(
                "mock: move_zero target=load speed=%.1f N/s guard_n=%.1f -> F≈0（LOAD 控制）",
                effective_speed,
                effective_guard_n,
            )
            return {
                "target": "load",
                "F_N": _r(self._F_N),
                "S_mm": _r(self._S_mm),
                "elapsed_s": _r(elapsed_s, 3),
                "snapshot": self._snapshot_locked(),
            }

        # target == "position"
        start_s = self._S_mm
        effective_speed_mm_min = 1000.0 if speed is None else speed
        effective_guard_n = 5000.0 if guard_n is None else guard_n
        effective_guard_mm = 75.0 if guard_mm is None else guard_mm
        if abs(self._F_N) > effective_guard_n or abs(self._S_mm) > effective_guard_mm:
            f_now, s_now = self._F_N, self._S_mm
            self._fail_safe_locked()
            raise BridgeError(
                "GUARD",
                f"位置回零护栏触发：|F|={abs(f_now):.2f} N（guard_n={effective_guard_n:.1f}）、"
                f"|S|={abs(s_now):.3f} mm（guard_mm={effective_guard_mm:.1f}）；已尝试停止并 LOW→OFF（mock）",
            )
        self._S_mm = 0.0
        self._active_ctrl = 1
        elapsed_s = max(0.05, abs(start_s) / (effective_speed_mm_min / 60.0))
        self._log.info(
            "mock: move_zero target=position speed=%.1f mm/min guard_n=%.1f guard_mm=%.1f -> S≈0（POS 控制）",
            effective_speed_mm_min,
            effective_guard_n,
            effective_guard_mm,
        )
        return {
            "target": "position",
            "F_N": _r(self._F_N),
            "S_mm": _r(self._S_mm),
            "elapsed_s": _r(elapsed_s, 3),
            "snapshot": self._snapshot_locked(),
        }

    def _cmd_tare_locked(self, params: dict) -> dict:
        sensor = _get_enum(params, "sensor", ("pos", "load", "both"), required=True)
        enable = _get_bool(params, "enable", required=False, default=True)
        assert sensor is not None and enable is not None
        # Standard order for "both": position first, then load.
        if sensor in ("pos", "both"):
            if enable:
                self._tare["pos"] = self._S_mm / 1000.0
                self._S_mm = 0.0
            else:
                self._S_mm += self._tare["pos"] * 1000.0
                self._tare["pos"] = 0.0
        if sensor in ("load", "both"):
            if enable:
                self._tare["load"] = self._F_N
                self._F_N = 0.0
            else:
                self._F_N += self._tare["load"]
                self._tare["load"] = 0.0
        self._log.info("mock: tare sensor=%s enable=%s", sensor, enable)
        snapshot = self._snapshot_locked()
        return {
            "sensor": sensor,
            "enable": enable,
            "tare": {"pos_m": _r(self._tare["pos"], 6), "load_N": _r(self._tare["load"])},
            "F_N": _r(self._F_N),
            "S_mm": _r(self._S_mm),
            "limits": copy.deepcopy(self._limits),
            "snapshot": snapshot,
        }

    def _cmd_set_limits_locked(self, params: dict) -> dict:
        pos_upper_mm = _get_number(params, "pos_upper_mm", required=True)
        pos_lower_mm = _get_number(params, "pos_lower_mm", required=True)
        load_upper_n = _get_number(params, "load_upper_n", required=True)
        load_lower_n = _get_number(params, "load_lower_n", required=True)
        reaction = _get_enum(params, "reaction", ("ACTION", "STATUS"), required=False, default="ACTION")
        assert None not in (pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n)
        if not pos_upper_mm > pos_lower_mm:
            raise BridgeError("BAD_REQUEST", "pos_upper_mm 必须大于 pos_lower_mm")
        if not load_upper_n > load_lower_n:
            raise BridgeError("BAD_REQUEST", "load_upper_n 必须大于 load_lower_n")
        if not (pos_upper_mm > 0.0 and pos_lower_mm < 0.0):
            raise BridgeError("BAD_REQUEST", "位移保护限位必须上下限跨 0（pos_upper_mm > 0 > pos_lower_mm）")
        if not (load_upper_n > 0.0 and load_lower_n < 0.0):
            raise BridgeError("BAD_REQUEST", "载荷保护限位必须上下限跨 0（load_upper_n > 0 > load_lower_n）")
        # Hardware working ranges enforced by the real bridge (ValidateWorkingLimits).
        if pos_upper_mm > 75.0 or pos_lower_mm < -75.0:
            raise BridgeError("BAD_REQUEST", "位移保护限位必须在 ±75 mm 内")
        if load_upper_n > 55000.0 or load_lower_n < -55000.0:
            raise BridgeError("BAD_REQUEST", "载荷保护限位必须在 ±55000 N 内")
        if not (load_lower_n < self._F_N < load_upper_n):
            raise BridgeError(
                "PRECONDITION",
                f"当前载荷 F={self._F_N:.2f} N 不在新的载荷限位 [{load_lower_n:g}, {load_upper_n:g}] N 内",
            )
        if not (pos_lower_mm < self._S_mm < pos_upper_mm):
            raise BridgeError(
                "PRECONDITION",
                f"当前位移 S={self._S_mm:.4f} mm 不在新的位移限位 [{pos_lower_mm:g}, {pos_upper_mm:g}] mm 内",
            )
        reaction_value = 1 if reaction == "ACTION" else 0
        self._limits = {
            "pos": {
                "upper_m": pos_upper_mm / 1000.0,
                "lower_m": pos_lower_mm / 1000.0,
                "upper_mm": pos_upper_mm,
                "lower_mm": pos_lower_mm,
                "reaction": reaction_value,
                "reaction_name": reaction,
            },
            "load": {
                "upper_n": load_upper_n,
                "lower_n": load_lower_n,
                "reaction": reaction_value,
                "reaction_name": reaction,
            },
        }
        self._log.info(
            "mock: set_limits POS [%g, %g] mm, LOAD [%g, %g] N, reaction=%s",
            pos_lower_mm,
            pos_upper_mm,
            load_lower_n,
            load_upper_n,
            reaction,
        )
        # Same result shape as the real bridge (which verifies by read-back and
        # rolls back + raises DOPE_ERROR on mismatch; the mock always matches).
        return {
            "ok": True,
            "limits": copy.deepcopy(self._limits),
            "pos_upper_mm": pos_upper_mm,
            "pos_lower_mm": pos_lower_mm,
            "load_upper_n": load_upper_n,
            "load_lower_n": load_lower_n,
            "reaction": reaction,
        }

    def _cmd_start_sine_locked(self, params: dict) -> dict:
        # ---- parameter parsing / ranges (BAD_REQUEST) --------------------
        mean = _get_number(params, "mean_n", required=True)
        amp = _get_number(params, "amplitude_n", required=True)
        freq = _get_number(params, "frequency_hz", required=True)
        cycles = _get_int(params, "cycles", required=True)
        peak_ctrl = _get_enum(params, "peak_ctrl", ("ONE", "NONE"), required=False, default="ONE")
        ramp = _get_number(params, "ramp_nps", default=100.0)
        destination = _get_number(params, "destination_n", default=0.0)
        guard_s = _get_number(params, "guard_s_mm", default=5.0)
        guard_delta = _get_number(params, "guard_delta_mm", default=3.0)
        hold = _get_number(params, "hold_seconds", default=0.0)
        guard_n_arg = _get_number(params, "guard_n", default=None)
        assert None not in (mean, amp, freq, cycles, peak_ctrl, ramp, destination, guard_s, guard_delta, hold)
        if not amp > 0:
            raise BridgeError("BAD_REQUEST", "amplitude_n 必须 > 0")
        if not (0.0 < freq <= 5.0):
            raise BridgeError("BAD_REQUEST", "frequency_hz 必须满足 0 < f <= 5")
        if not (1 <= cycles <= 2000):
            raise BridgeError("BAD_REQUEST", "cycles 必须在 1..2000 内")
        if not (0.0 < ramp <= 500.0):
            raise BridgeError("BAD_REQUEST", "ramp_nps 必须满足 0 < ramp <= 500")
        if not (0.0 <= hold <= 3600.0):
            raise BridgeError("BAD_REQUEST", "hold_seconds 必须在 [0, 3600] 内")
        if guard_s <= 0 or guard_delta <= 0:
            raise BridgeError("BAD_REQUEST", "guard_s_mm 与 guard_delta_mm 必须 > 0")
        if abs(mean) + amp > 50000.0:
            raise BridgeError("BAD_REQUEST", "|mean_n|+amplitude_n 超出传感器标称范围 50000 N")
        guard_floor = abs(mean) + amp + 20.0
        if guard_n_arg is None:
            guard_n = max(abs(mean) + 2.2 * amp + 100.0, 3200.0)
            if guard_n > 60000.0:
                raise BridgeError(
                    "BAD_REQUEST",
                    f"默认 guard_n={guard_n:g} N 超过 60000 N 上限；请显式传入 guard_n（> {guard_floor:g} 且 <= 60000）",
                )
        else:
            guard_n = guard_n_arg
            if guard_n <= guard_floor:
                raise BridgeError("BAD_REQUEST", f"guard_n 必须 > |mean|+amplitude+20 = {guard_floor:g} N")
            if guard_n > 60000.0:
                raise BridgeError("BAD_REQUEST", "guard_n 必须 <= 60000 N")

        # ---- state / interlock preconditions (PRECONDITION) --------------
        if not self._drive_on:
            raise BridgeError("PRECONDITION", "正弦启动前需要 drive ON；请先执行 lf5504_power on")
        if not self._high_pressure:
            raise BridgeError(
                "PRECONDITION",
                "正弦启动前需要高压位存在（high_pressure=false）；按标准流程 ON→HIGH→回 0→保护限位 后再启动",
            )
        if self._active_ctrl != 2:
            raise BridgeError(
                "PRECONDITION",
                f"ActiveCtrl 必须为 2（LOAD 载荷控制），当前为 {self._active_ctrl}"
                f"（{_CTRL_NAMES.get(self._active_ctrl, 'UNKNOWN')}）；请先 lf5504_move_zero target=load",
            )
        if abs(self._F_N) > 20.0:
            raise BridgeError(
                "PRECONDITION",
                f"启动正弦前 |F| 必须 <= 20 N，当前 F={self._F_N:.2f} N；请先 lf5504_move_zero target=load",
            )
        lim = self._limits
        if lim["pos"]["reaction_name"] != "ACTION" or lim["load"]["reaction_name"] != "ACTION":
            raise BridgeError(
                "PRECONDITION",
                "保护限位回读必须 POS/LOAD 均为 ACTION（当前 "
                f"POS={lim['pos']['reaction_name']}, LOAD={lim['load']['reaction_name']}）；"
                "请先 lf5504_set_protect_limits reaction=ACTION",
            )
        if not (lim["load"]["lower_n"] < self._F_N < lim["load"]["upper_n"]):
            raise BridgeError(
                "PRECONDITION",
                f"当前载荷 F={self._F_N:.2f} N 不在载荷保护限位 [{lim['load']['lower_n']:g}, {lim['load']['upper_n']:g}] N 内",
            )
        if not (lim["pos"]["lower_m"] * 1000.0 < self._S_mm < lim["pos"]["upper_m"] * 1000.0):
            raise BridgeError(
                "PRECONDITION",
                f"当前位移 S={self._S_mm:.4f} mm 不在位移保护限位 "
                f"[{lim['pos']['lower_m'] * 1000.0:g}, {lim['pos']['upper_m'] * 1000.0:g}] mm 内",
            )
        needed_upper = max(0.0, mean + amp) + 20.0
        if not lim["load"]["upper_n"] > needed_upper:
            raise BridgeError(
                "PRECONDITION",
                f"载荷上限 {lim['load']['upper_n']:g} N 未覆盖波形 + 余量：要求 > {needed_upper:g} N"
                f"（max(0, mean+amplitude)+20，波形峰值 {mean + amp:g} N）",
            )
        needed_lower = min(0.0, mean - amp) - 10.0
        if not lim["load"]["lower_n"] < needed_lower:
            raise BridgeError(
                "PRECONDITION",
                f"载荷下限 {lim['load']['lower_n']:g} N 未覆盖波形 - 余量：要求 < {needed_lower:g} N"
                f"（min(0, mean-amplitude)-10，波形谷值 {mean - amp:g} N）",
            )
        if not (lim["pos"]["upper_m"] > 0.0 and lim["pos"]["lower_m"] < 0.0):
            raise BridgeError("PRECONDITION", "位移保护限位必须上下限跨 0")
        if lim["pos"]["upper_m"] * 1000.0 > 75.0 or lim["pos"]["lower_m"] * 1000.0 < -75.0:
            raise BridgeError("PRECONDITION", "位移保护限位必须在 ±75 mm 内")
        if lim["load"]["upper_n"] > 55000.0 or lim["load"]["lower_n"] < -55000.0:
            raise BridgeError("PRECONDITION", "载荷保护限位必须在 ±55000 N 内")
        if destination < lim["load"]["lower_n"] + 5.0 or destination > lim["load"]["upper_n"] - 5.0:
            raise BridgeError("PRECONDITION", "destination_n 超出载荷保护限位（距上下限至少 5 N）")

        # ---- create session directory ------------------------------------
        now_local = datetime.now()
        base_id = "sine_" + now_local.strftime("%Y%m%d_%H%M%S")
        session_id = base_id
        session_dir = self.out_dir / session_id
        suffix = 1
        while session_dir.exists():
            suffix += 1
            session_id = f"{base_id}_{suffix}"
            session_dir = self.out_dir / session_id
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            session_dir.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise BridgeError("INTERNAL", f"无法创建正弦会话目录 {session_dir}：{exc}") from exc
        meta_path = session_dir / "sine_meta.json"

        effective = {
            "mean_n": mean,
            "amplitude_n": amp,
            "frequency_hz": freq,
            "cycles": cycles,
            "peak_ctrl": peak_ctrl,
            "ramp_nps": ramp,
            "destination_n": destination,
            "guard_n": guard_n,
            "guard_s_mm": guard_s,
            "guard_delta_mm": guard_delta,
            "hold_seconds": hold,
        }
        cycles_before = self._cycles
        self._sine = {
            "session_id": session_id,
            "session_dir": str(session_dir),
            "state": "sine_running",
            "active": True,
            "target_cycles": cycles,
            "cycles_observed": 0,
            "F_N": _r(self._F_N),
            "S_mm": _r(self._S_mm),
            "F_min_N": _r(self._F_N),
            "F_max_N": _r(self._F_N),
            "elapsed_s": 0.0,
            "guard": None,
            "error": None,
            "stop_requested": False,
            "shutdown_requested": False,
            "files": {"phase_csv": None, "hold_csv": None, "meta_json": str(meta_path)},
        }
        self._sine_rt = {
            "t0": time.monotonic(),
            "cycles": cycles,
            "freq": freq,
            "mean": mean,
            "amp": amp,
            "peak_ctrl": peak_ctrl,
            "ramp": ramp,
            "destination": destination,
            "hold": hold,
            "guard_n": guard_n,
            "guard_s_mm": guard_s,
            "guard_delta_mm": guard_delta,
            "s0": self._S_mm,
            "f0": self._F_N,
            "cycles_before": cycles_before,
            "session_dir": session_dir,
            "meta_path": meta_path,
            "finalized": False,
            "hold_meta_written": False,
            "protect_pos_upper_m": lim["pos"]["upper_m"],
            "protect_pos_lower_m": lim["pos"]["lower_m"],
            "protect_load_upper_n": lim["load"]["upper_n"],
            "protect_load_lower_n": lim["load"]["lower_n"],
        }
        self._active_ctrl = 2
        self._write_meta_locked()
        self._log.info(
            "mock 正弦会话启动 %s：mean=%g N amp=%g N freq=%g Hz cycles=%d peak=%s "
            "ramp=%g guard_n=%g hold=%gs（不需要真实设备）",
            session_id,
            mean,
            amp,
            freq,
            cycles,
            peak_ctrl,
            ramp,
            guard_n,
            hold,
        )
        return {
            "session_id": session_id,
            "session_dir": str(session_dir),
            "state": "sine_running",
            "params": effective,
        }

    def _cmd_stop_motion_locked(self, params: dict) -> dict:
        self._advance_locked()
        st, rt = self._sine, self._sine_rt
        if st is not None and rt is not None and st.get("active"):
            elapsed = max(0.0, time.monotonic() - rt["t0"])
            cycles_obs = st["cycles_observed"]
            self._finalize_sine_locked(
                state="stopped_holding",
                elapsed=elapsed,
                cycles_observed=cycles_obs,
                stop_requested=True,
            )
            self._log.info("mock: 正弦停止 -> stopped_holding（保留 ON+高压，mock 已停止推进）")
            # The real bridge returns immediately and stops asynchronously; the
            # mock finalises synchronously and reports the resulting state.
            return {
                "stop_requested": True,
                "sine_active": False,
                "state": "stopped_holding",
                "snapshot": self._snapshot_locked(),
            }
        # No active sine: mimic SHalt/Halt(LOAD) and return the snapshot.
        self._log.info("mock: stop_motion（无运行中正弦）-> 保持当前状态并返回快照")
        return {"stop_requested": True, "snapshot": self._snapshot_locked()}

    def _cmd_safe_shutdown_locked(self, params: dict) -> dict:
        self._advance_locked()
        st, rt = self._sine, self._sine_rt
        if st is not None and rt is not None and st.get("active"):
            elapsed = max(0.0, time.monotonic() - rt["t0"])
            cycles_obs = st["cycles_observed"]
            session_id = st["session_id"]
            self._finalize_sine_locked(
                state="shutdown",
                elapsed=elapsed,
                cycles_observed=cycles_obs,
                stop_requested=True,
                shutdown_requested=True,
            )
            self._log.info("mock: safe_shutdown（正弦运行中）-> shutdown（LOW→OFF 已完成）")
            return {
                "shutdown_requested": True,
                "sine_active": False,
                "session_id": session_id,
                "state": "shutdown",
                "snapshot": self._snapshot_locked(),
            }
        self._safe_off_locked()
        self._log.info("mock: safe_shutdown -> LOW→OFF 完成（不 dispose）")
        return {"shutdown_requested": True, "snapshot": self._snapshot_locked()}

    def _cmd_shutdown_locked(self, params: dict) -> dict:
        # An active sine is refused earlier by SINE_ALLOWED_COMMANDS (BUSY).
        self._safe_off_locked()
        self._closed = True
        self._log.info("mock: shutdown -> 已安全关断并结束 mock 桥接")
        return {"bye": True}


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    path = directory / f"{stem}{suffix}"
    counter = 2
    while path.exists():
        path = directory / f"{stem}_{counter}{suffix}"
        counter += 1
    return path


class MockBridgeClient(BridgeClientBase):
    """Client facade around :class:`MockBridge` with the real client's interface."""

    mock = True

    def __init__(self, config: ServerConfig, logger: Optional[logging.Logger] = None) -> None:
        super().__init__(config, logger or get_logger())
        self._bridge: Optional[MockBridge] = None
        self._ready: Optional[dict] = None
        self._lock = threading.RLock()

    # -- state --------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        bridge = self._bridge
        return bridge is not None and not bridge.closed

    @property
    def has_exited(self) -> bool:
        # The in-process mock never crashes or exits on its own.
        return False

    @property
    def ready_info(self) -> Optional[dict]:
        return dict(self._ready) if self._ready is not None else None

    # -- operations ---------------------------------------------------------
    def ensure_started(self, *, reconnect: bool = False) -> dict:
        with self._lock:
            if self.is_running:
                assert self._ready is not None
                return dict(self._ready)
            try:
                self.config.workdir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise BridgeError(
                    "BRIDGE_START_FAILED",
                    f"无法创建 LF5504_WORKDIR：{self.config.workdir}（{exc}）",
                    source="server",
                ) from exc
            bridge = MockBridge(
                out_dir=self.config.workdir,
                allow_motion=self.config.motion_enabled,
                logger=self.log,
            )
            self._bridge = bridge
            self._ready = {
                "event": "ready",
                "protocol": BRIDGE_PROTOCOL,
                "version": MOCK_VERSION,
                "allow_motion": bridge.allow_motion,
                "out": str(self.config.workdir),
                "mock": True,
            }
            self.log.info(
                "启动内置 mock 桥接（LF5504_MOCK=1）：out=%s allow_motion=%s；不会访问真实设备",
                self.config.workdir,
                bridge.allow_motion,
            )
            return dict(self._ready)

    def request(
        self, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
    ) -> dict:
        bridge = self._bridge
        if bridge is None or bridge.closed:
            raise BridgeError("NOT_CONNECTED", "mock 桥接未连接；请先调用 lf5504_connect", source="server")
        result = bridge.request(cmd, params)
        if cmd == "shutdown":
            with self._lock:
                self._bridge = None
                self._ready = None
        return result

    def shutdown(self, *, timeout: Optional[float] = None) -> dict:
        bridge = self._bridge
        if bridge is None or bridge.closed:
            raise BridgeError("NOT_CONNECTED", "mock 桥接未运行，无法执行 shutdown", source="server")
        result = bridge.request("shutdown", {})
        with self._lock:
            self._bridge = None
            self._ready = None
        return result

    def close(self) -> None:
        with self._lock:
            bridge = self._bridge
            self._bridge = None
            self._ready = None
        if bridge is None or bridge.closed:
            return
        try:
            # Like the real bridge client: ``shutdown`` first (allowed even in
            # read-only mode - it only performs a safe shutdown/dispose), then
            # ``safe_shutdown`` if a sine is still active.
            try:
                bridge.request("shutdown", {})
            except BridgeError as exc:
                self.log.warning("mock 退出清理时 shutdown 未成功（%s）：%s", exc.code, exc.message)
                if exc.code == "BUSY":
                    try:
                        bridge.request("safe_shutdown", {})
                    except BridgeError as exc2:
                        self.log.warning(
                            "mock 退出清理时 safe_shutdown 未成功（%s）：%s", exc2.code, exc2.message
                        )
        finally:
            bridge.force_close()
