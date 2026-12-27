"""Pure (no I/O) sine-plan and protection-limit consistency checks.

The rules mirror the ``start_sine`` preconditions of the bridge protocol in
``docs/DESIGN.md`` section 3.3 so a plan can be validated *before* any hardware
is touched:

* amplitude > 0; 0 < frequency <= 5 Hz; 1 <= cycles <= 2000;
  0 < ramp_nps <= 500 N/s.
* The protection limits must be ``ACTION`` (``STATUS`` only records, it does
  not stop the actuator).
* Position limits must straddle zero and load limits must straddle zero.
* Load limits must cover the waveform with margin::

      load_upper_n > max(0, mean_n + amplitude_n) + 20
      load_lower_n < min(0, mean_n - amplitude_n) - 10

* Hardware / bridge ranges enforced by ``CmdStartSine`` / ``ValidateWorkingLimits``:
  ``|mean_n| + amplitude_n <= 50000 N`` (sensor nominal range), POS protect
  limits within +-75 mm, LOAD protect limits within +-55000 N.  The default
  ``guard_n = max(|mean| + 2.2*amplitude + 100, 3200)`` must not exceed
  60000 N; when it does the plan can still run with an explicit
  ``guard_n <= 60000`` so this is reported as a warning, not an error.

* Optional ``stiffness_n_per_mm`` gives a linear displacement estimate
  ``dS ≈ dF / k`` which is compared against the position limits (warnings
  only - the real stiffness depends on specimen, grips and fixture).

No absolute machine load rating is enforced here: ``docs/DESIGN.md`` does not
define one, so the protection limits are the only force envelope available.

The public entry point is :func:`evaluate_plan` which always returns::

    {"ok": bool, "errors": [{code, message, field?}], "warnings": [...],
     "computed": {...}}

It never raises for bad input values; they are reported in ``errors``.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Optional

from .errors import issue

#: Waveform parameters accepted by both lf5504_plan_check and lf5504_start_sine.
PLAN_REQUIRED_FIELDS = ("mean_n", "amplitude_n", "frequency_hz", "cycles", "peak_ctrl")
PLAN_ALLOWED_KEYS = frozenset(
    PLAN_REQUIRED_FIELDS
    + ("ramp_nps", "limits", "stiffness_n_per_mm")
)
LIMIT_REQUIRED_FIELDS = ("pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n")
LIMITS_ALLOWED_KEYS = frozenset(LIMIT_REQUIRED_FIELDS + ("reaction",))

DEFAULT_RAMP_NPS = 100.0
MAX_FREQUENCY_HZ = 5.0
MIN_CYCLES = 1
MAX_CYCLES = 2000
MAX_RAMP_NPS = 500.0
PEAK_CTRL_MODES = ("ONE", "NONE")

#: Limits enforced by the bridge (DoPEBridge.cs / SineWorker.cs).
MAX_ABS_FORCE_N = 50000.0  #: |mean_n| + amplitude_n (sensor nominal range)
MAX_GUARD_N = 60000.0  #: guard_n upper bound accepted by start_sine
POS_LIMIT_MAX_MM = 75.0  #: POS protect limits must stay within +-75 mm
LOAD_LIMIT_MAX_N = 55000.0  #: LOAD protect limits must stay within +-55000 N

#: Extra load-limit margin required by the bridge before starting a sine.
LOAD_UPPER_MARGIN_N = 20.0
LOAD_LOWER_MARGIN_N = 10.0


def _as_number(value: Any) -> Optional[float]:
    """Return a finite float, or ``None`` for anything else (bools rejected)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _as_integer(value: Any) -> Optional[int]:
    """Accept JSON numbers with an integral value; reject bools/strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        return None
    return int(number)


def _read_number(
    args: Mapping[str, Any],
    key: str,
    errors: list,
    *,
    default: Optional[float] = None,
    field_prefix: str = "",
) -> Optional[float]:
    label = f"{field_prefix}{key}"
    if key not in args or args[key] is None:
        return default
    number = _as_number(args[key])
    if number is None:
        errors.append(
            issue(
                "INVALID_NUMBER",
                f"参数 {label} 必须是有限数字（当前值：{args[key]!r}）",
                field=label,
            )
        )
        return None
    return number


def _read_integer(
    args: Mapping[str, Any],
    key: str,
    errors: list,
    *,
    default: Optional[int] = None,
    field_prefix: str = "",
) -> Optional[int]:
    label = f"{field_prefix}{key}"
    if key not in args or args[key] is None:
        return default
    number = _as_integer(args[key])
    if number is None:
        errors.append(
            issue(
                "INVALID_INTEGER",
                f"参数 {label} 必须是整数（当前值：{args[key]!r}）",
                field=label,
            )
        )
        return None
    return number


def _fmt(value: float) -> str:
    """Compact human readable number formatting for messages."""
    return f"{value:g}"


def _require_fields(args: Mapping[str, Any], required: Iterable[str], errors: list) -> None:
    for key in required:
        if key not in args or args[key] is None:
            errors.append(issue("MISSING_REQUIRED", f"缺少必填参数 {key}", field=key))


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def evaluate_plan(args: Mapping[str, Any]) -> dict:
    """Validate a sine plan plus protection limits.  Pure function, no I/O."""
    errors: list = []
    warnings: list = []
    computed: dict = {}

    if not isinstance(args, Mapping):
        return {
            "ok": False,
            "errors": [issue("INVALID_ARGUMENT", "方案参数必须是一个 JSON 对象")],
            "warnings": [],
            "computed": {},
        }

    _require_fields(args, PLAN_REQUIRED_FIELDS + ("limits",), errors)

    mean = _read_number(args, "mean_n", errors)
    amplitude = _read_number(args, "amplitude_n", errors)
    frequency = _read_number(args, "frequency_hz", errors)
    cycles = _read_integer(args, "cycles", errors)
    ramp = _read_number(args, "ramp_nps", errors, default=DEFAULT_RAMP_NPS)
    stiffness = _read_number(args, "stiffness_n_per_mm", errors)

    # ---- peak_ctrl -------------------------------------------------------
    peak_ctrl = args.get("peak_ctrl")
    if peak_ctrl is not None and peak_ctrl not in PEAK_CTRL_MODES:
        errors.append(
            issue(
                "PEAK_CTRL_INVALID",
                f"peak_ctrl 必须是 'ONE' 或 'NONE'（当前值：{peak_ctrl!r}）",
                field="peak_ctrl",
            )
        )

    # ---- parameter ranges ------------------------------------------------
    if amplitude is not None and amplitude <= 0:
        errors.append(
            issue(
                "AMPLITUDE_RANGE",
                f"amplitude_n 必须 > 0（当前 {_fmt(amplitude)} N）",
                field="amplitude_n",
            )
        )
    if frequency is not None and not (0.0 < frequency <= MAX_FREQUENCY_HZ):
        errors.append(
            issue(
                "FREQUENCY_RANGE",
                f"frequency_hz 必须满足 0 < f <= {_fmt(MAX_FREQUENCY_HZ)} Hz"
                f"（当前 {_fmt(frequency)} Hz）",
                field="frequency_hz",
            )
        )
    if cycles is not None and not (MIN_CYCLES <= cycles <= MAX_CYCLES):
        errors.append(
            issue(
                "CYCLES_RANGE",
                f"cycles 必须在 {MIN_CYCLES}..{MAX_CYCLES} 内（当前 {cycles}）",
                field="cycles",
            )
        )
    if ramp is not None and not (0.0 < ramp <= MAX_RAMP_NPS):
        errors.append(
            issue(
                "RAMP_RANGE",
                f"ramp_nps 必须满足 0 < ramp <= {_fmt(MAX_RAMP_NPS)} N/s"
                f"（当前 {_fmt(ramp)} N/s）",
                field="ramp_nps",
            )
        )
    if stiffness is not None and stiffness <= 0:
        errors.append(
            issue(
                "STIFFNESS_RANGE",
                f"stiffness_n_per_mm 必须 > 0（当前 {_fmt(stiffness)} N/mm）",
                field="stiffness_n_per_mm",
            )
        )
        stiffness = None

    # ---- force range (bridge: |mean| + amplitude <= 50000 N) ---------------
    if mean is not None and amplitude is not None and amplitude > 0:
        peak_abs_force = abs(mean) + amplitude
        computed["peak_abs_force_n"] = _round(peak_abs_force, 4)
        if peak_abs_force > MAX_ABS_FORCE_N:
            errors.append(
                issue(
                    "FORCE_RANGE",
                    f"|mean_n| + amplitude_n = {_fmt(peak_abs_force)} N 超出传感器标称范围 "
                    f"{_fmt(MAX_ABS_FORCE_N)} N（桥接 start_sine 会拒绝）。",
                    field="amplitude_n",
                )
            )
        default_guard = max(abs(mean) + 2.2 * amplitude + 100.0, 3200.0)
        computed["default_guard_n"] = _round(default_guard, 3)
        if default_guard > MAX_GUARD_N:
            warnings.append(
                issue(
                    "DEFAULT_GUARD_RANGE",
                    f"按缺省 guard_n 公式 max(|mean|+2.2*amplitude+100, 3200) 计算得 "
                    f"{_fmt(round(default_guard, 1))} N，超过桥接上限 {_fmt(MAX_GUARD_N)} N；"
                        "start_sine 时必须显式传入 guard_n（需 > |mean|+amplitude+20 且 <= 60000），"
                    "或降低幅值。",
                    field="amplitude_n",
                )
            )

    # ---- computed waveform envelope -------------------------------------
    waveform_low = waveform_high = None
    if mean is not None and amplitude is not None and amplitude > 0:
        waveform_low = mean - amplitude
        waveform_high = mean + amplitude
        computed["waveform_low_n"] = _round(waveform_low, 4)
        computed["waveform_high_n"] = _round(waveform_high, 4)
        computed["load_upper_required_n"] = _round(
            max(0.0, mean + amplitude) + LOAD_UPPER_MARGIN_N, 4
        )
        computed["load_lower_required_n"] = _round(
            min(0.0, mean - amplitude) - LOAD_LOWER_MARGIN_N, 4
        )
    if frequency is not None and 0 < frequency <= MAX_FREQUENCY_HZ:
        computed["cycle_period_s"] = _round(1.0 / frequency, 6)
        if cycles is not None and cycles >= 1:
            computed["estimated_sine_duration_s"] = _round(cycles / frequency, 3)

    # ---- protection limits ------------------------------------------------
    limits = args.get("limits")
    pos_upper = pos_lower = load_upper = load_lower = None
    if isinstance(limits, Mapping):
        unknown = sorted(set(limits) - LIMITS_ALLOWED_KEYS)
        if unknown:
            errors.append(
                issue(
                    "UNKNOWN_LIMIT_FIELD",
                    "limits 包含未知字段：" + ", ".join(unknown),
                    field="limits",
                )
            )
        for key in LIMIT_REQUIRED_FIELDS:
            if key not in limits or limits[key] is None:
                errors.append(
                    issue("MISSING_REQUIRED", f"缺少必填参数 limits.{key}", field=f"limits.{key}")
                )
        pos_upper = _read_number(limits, "pos_upper_mm", errors, field_prefix="limits.")
        pos_lower = _read_number(limits, "pos_lower_mm", errors, field_prefix="limits.")
        load_upper = _read_number(limits, "load_upper_n", errors, field_prefix="limits.")
        load_lower = _read_number(limits, "load_lower_n", errors, field_prefix="limits.")

        reaction_value = limits.get("reaction")
        if reaction_value is None:
            warnings.append(
                issue(
                    "REACTION_NOT_SPECIFIED",
                    "limits.reaction 未提供；启动正弦前桥接会回读要求 POS/LOAD 均为 ACTION，"
                    "请确认保护限位已按 ACTION 设置（lf5504_set_protect_limits reaction='ACTION'）。",
                )
            )
        elif reaction_value == "ACTION":
            pass
        elif reaction_value == "STATUS":
            errors.append(
                issue(
                    "REACTION_NOT_ACTION",
                    "保护限位 reaction 为 STATUS：超限只记录不动作。start_sine 要求 POS/LOAD 均为 ACTION。",
                    field="limits.reaction",
                )
            )
        else:
            errors.append(
                issue(
                    "REACTION_INVALID",
                    f"limits.reaction 必须是 'ACTION' 或 'STATUS'（当前值：{reaction_value!r}）",
                    field="limits.reaction",
                )
            )
        computed["limits"] = {
            "pos_upper_mm": pos_upper,
            "pos_lower_mm": pos_lower,
            "load_upper_n": load_upper,
            "load_lower_n": load_lower,
            "reaction": limits.get("reaction"),
        }
    elif limits is not None:
        errors.append(
            issue("LIMITS_INVALID", "limits 必须是一个对象（包含 pos_upper_mm 等字段）", field="limits")
        )

    if None not in (pos_upper, pos_lower):
        if not pos_upper > pos_lower:
            errors.append(
                issue(
                    "LIMIT_ORDER",
                    f"位移上限 pos_upper_mm={_fmt(pos_upper)} 必须大于下限 pos_lower_mm={_fmt(pos_lower)}",
                    field="limits.pos_upper_mm",
                )
            )
        if not (pos_upper > 0.0 and pos_lower < 0.0):
            errors.append(
                issue(
                    "POS_LIMITS_NOT_CROSS_ZERO",
                    f"位移保护限位必须上下限跨 0：要求 pos_upper_mm > 0 且 pos_lower_mm < 0"
                    f"（当前 [{_fmt(pos_lower)}, {_fmt(pos_upper)}] mm）。",
                    field="limits.pos_upper_mm",
                )
            )
        if pos_upper > POS_LIMIT_MAX_MM or pos_lower < -POS_LIMIT_MAX_MM:
            errors.append(
                issue(
                    "POS_LIMIT_RANGE",
                    f"位移保护限位超出允许范围 ±{_fmt(POS_LIMIT_MAX_MM)} mm"
                    f"（当前 [{_fmt(pos_lower)}, {_fmt(pos_upper)}] mm）；桥接 set_limits/start_sine 会拒绝。",
                    field="limits.pos_upper_mm",
                )
            )
    if None not in (load_upper, load_lower):
        if not load_upper > load_lower:
            errors.append(
                issue(
                    "LIMIT_ORDER",
                    f"载荷上限 load_upper_n={_fmt(load_upper)} 必须大于下限 load_lower_n={_fmt(load_lower)}",
                    field="limits.load_upper_n",
                )
            )
        if not (load_upper > 0.0 and load_lower < 0.0):
            errors.append(
                issue(
                    "LOAD_LIMITS_NOT_CROSS_ZERO",
                    f"载荷保护限位必须上下限跨 0：要求 load_upper_n > 0 且 load_lower_n < 0"
                    f"（当前 [{_fmt(load_lower)}, {_fmt(load_upper)}] N）。",
                    field="limits.load_upper_n",
                )
            )
        if load_upper > LOAD_LIMIT_MAX_N or load_lower < -LOAD_LIMIT_MAX_N:
            errors.append(
                issue(
                    "LOAD_LIMIT_RANGE",
                    f"载荷保护限位超出允许范围 ±{_fmt(LOAD_LIMIT_MAX_N)} N"
                    f"（当前 [{_fmt(load_lower)}, {_fmt(load_upper)}] N）；桥接 set_limits/start_sine 会拒绝。",
                    field="limits.load_upper_n",
                )
            )

    # ---- coverage: waveform + margin must sit inside the load limits ------
    if None not in (mean, amplitude) and amplitude > 0 and load_upper is not None:
        upper_need = max(0.0, mean + amplitude) + LOAD_UPPER_MARGIN_N
        if not load_upper > upper_need:
            errors.append(
                issue(
                    "LOAD_UPPER_COVERAGE",
                    f"载荷上限 load_upper_n={_fmt(load_upper)} N 未覆盖波形：要求 > "
                    f"max(0, mean+amplitude)+{_fmt(LOAD_UPPER_MARGIN_N)} = {_fmt(upper_need)} N"
                    f"（波形峰值 {_fmt(mean + amplitude)} N）。",
                    field="limits.load_upper_n",
                )
            )
    if None not in (mean, amplitude) and amplitude > 0 and load_lower is not None:
        lower_need = min(0.0, mean - amplitude) - LOAD_LOWER_MARGIN_N
        if not load_lower < lower_need:
            errors.append(
                issue(
                    "LOAD_LOWER_COVERAGE",
                    f"载荷下限 load_lower_n={_fmt(load_lower)} N 未覆盖波形：要求 < "
                    f"min(0, mean-amplitude)-{_fmt(LOAD_LOWER_MARGIN_N)} = {_fmt(lower_need)} N"
                    f"（波形谷值 {_fmt(mean - amplitude)} N）。",
                    field="limits.load_lower_n",
                )
            )

    # ---- optional stiffness -> displacement estimate ----------------------
    if stiffness is not None and mean is not None and amplitude is not None and amplitude > 0:
        est_high_mm = (mean + amplitude) / stiffness
        est_low_mm = (mean - amplitude) / stiffness
        est_abs_max_mm = max(abs(est_high_mm), abs(est_low_mm))
        computed["displacement_amplitude_mm"] = _round(amplitude / stiffness, 6)
        computed["estimated_max_displacement_mm"] = _round(est_high_mm, 6)
        computed["estimated_min_displacement_mm"] = _round(est_low_mm, 6)
        computed["estimated_peak_abs_displacement_mm"] = _round(est_abs_max_mm, 6)
        computed["stiffness_basis"] = "linear estimate dS=dF/k; actual displacement depends on specimen/fixture stiffness"
        if pos_upper is not None and pos_lower is not None and pos_upper > pos_lower:
            if est_high_mm > pos_upper:
                warnings.append(
                    issue(
                        "STIFFNESS_POS_UPPER",
                        f"按刚度 k={_fmt(stiffness)} N/mm 线性估算：最大位移约 {_fmt(round(est_high_mm, 4))} mm，"
                        f"超过位移上限 pos_upper_mm={_fmt(pos_upper)} mm。"
                        "实际位移取决于试样/夹具真实刚度，请以实测为准并确认位移限位与机械行程。",
                        field="stiffness_n_per_mm",
                    )
                )
            if pos_lower is not None and est_low_mm < pos_lower:
                warnings.append(
                    issue(
                        "STIFFNESS_POS_LOWER",
                        f"按刚度 k={_fmt(stiffness)} N/mm 线性估算：最小位移约 {_fmt(round(est_low_mm, 4))} mm，"
                        f"超过位移下限 pos_lower_mm={_fmt(pos_lower)} mm。"
                        "实际位移取决于试样/夹具真实刚度，请以实测为准并确认位移限位与机械行程。",
                        field="stiffness_n_per_mm",
                    )
                )

    computed["effective_params"] = {
        "mean_n": mean,
        "amplitude_n": amplitude,
        "frequency_hz": frequency,
        "cycles": cycles,
        "peak_ctrl": peak_ctrl if peak_ctrl in PEAK_CTRL_MODES else None,
        "ramp_nps": ramp,
        "stiffness_n_per_mm": stiffness,
    }

    ok = not errors
    return {"ok": ok, "errors": errors, "warnings": warnings, "computed": computed}
