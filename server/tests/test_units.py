#!/usr/bin/env python3
"""In-process unit tests: config, plan_check, env_check and the mock bridge.

Run with::

    python -m unittest discover -s lf5504-mcp/server/tests -v
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import time
import unittest
import uuid
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SERVER_DIR = TESTS_DIR.parent
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from lf5504_mcp.config import ServerConfig  # noqa: E402
from lf5504_mcp.env_check import DOPE_DLL_NAMES, collect_environment  # noqa: E402
from lf5504_mcp.errors import BridgeError  # noqa: E402
from lf5504_mcp.mock_bridge import MockBridge, MockBridgeClient  # noqa: E402
from lf5504_mcp.plan_check import evaluate_plan  # noqa: E402

# Per-module, per-process temp root: never shared with the other test modules, so
# concurrent test runs cannot delete each other's mock sessions/meta files.
TMP_ROOT = TESTS_DIR / f"_tmp_units_{os.getpid()}_{uuid.uuid4().hex[:8]}"

_LOGGER = logging.getLogger("lf5504_mcp.tests.units")
_LOGGER.addHandler(logging.NullHandler())
_LOGGER.propagate = False
_LOGGER.setLevel(logging.CRITICAL)


def _valid_plan() -> dict:
    return {
        "mean_n": 1500.0,
        "amplitude_n": 1000.0,
        "frequency_hz": 1.0,
        "cycles": 100,
        "peak_ctrl": "ONE",
        "ramp_nps": 100.0,
        "limits": {
            "pos_upper_mm": 1.0,
            "pos_lower_mm": -1.0,
            "load_upper_n": 3000.0,
            "load_lower_n": -200.0,
            "reaction": "ACTION",
        },
    }


def _codes(result: dict, key: str = "errors") -> set[str]:
    return {item["code"] for item in result[key]}


class ConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = ServerConfig.from_env({}, repo_root=REPO_ROOT)
        self.assertFalse(cfg.mock)
        self.assertFalse(cfg.motion_enabled)
        self.assertIsNone(cfg.dope_dir)
        self.assertIsNone(cfg.dope_dir_raw)
        self.assertEqual(cfg.bridge_exe, REPO_ROOT / "bridge" / "bin" / "DoPEBridge.exe")
        self.assertFalse(cfg.bridge_exe_from_env)
        self.assertEqual(cfg.workdir, REPO_ROOT / "runtime" / "sessions")
        self.assertIsNone(cfg.log_path)
        self.assertEqual(cfg.analysis_script, REPO_ROOT / "analysis" / "analyze_sine.py")
        self.assertEqual(cfg.repo_root, REPO_ROOT)

    def test_env_overrides_and_relative_resolution(self) -> None:
        cfg = ServerConfig.from_env(
            {
                "LF5504_MOCK": "1",
                "LF5504_MCP_ENABLE_MOTION": "1",
                "LF5504_DOPE_DIR": "dope/runtime",
                "LF5504_BRIDGE_EXE": "tools/DoPEBridge.exe",
                "LF5504_WORKDIR": "my sessions",
                "LF5504_MCP_LOG": "logs/mcp.log",
            },
            repo_root=REPO_ROOT,
        )
        self.assertTrue(cfg.mock)
        self.assertTrue(cfg.motion_enabled)
        self.assertEqual(cfg.dope_dir, REPO_ROOT / "dope" / "runtime")
        self.assertEqual(cfg.bridge_exe, REPO_ROOT / "tools" / "DoPEBridge.exe")
        self.assertTrue(cfg.bridge_exe_from_env)
        self.assertEqual(cfg.workdir, REPO_ROOT / "my sessions")
        self.assertEqual(cfg.log_path, REPO_ROOT / "logs" / "mcp.log")
        # analysis script path is fixed relative to the repository root
        self.assertEqual(cfg.analysis_script, REPO_ROOT / "analysis" / "analyze_sine.py")

    def test_absolute_paths_are_kept(self) -> None:
        tmp = (TMP_ROOT / f"cfg_{uuid.uuid4().hex[:8]}").resolve()
        cfg = ServerConfig.from_env(
            {
                "LF5504_DOPE_DIR": str(tmp / "dope"),
                "LF5504_BRIDGE_EXE": str(tmp / "bridge.exe"),
                "LF5504_WORKDIR": str(tmp / "sessions"),
                "LF5504_MCP_LOG": str(tmp / "log.txt"),
            },
            repo_root=REPO_ROOT,
        )
        self.assertEqual(cfg.dope_dir, tmp / "dope")
        self.assertEqual(cfg.bridge_exe, tmp / "bridge.exe")
        self.assertEqual(cfg.workdir, tmp / "sessions")
        self.assertEqual(cfg.log_path, tmp / "log.txt")

    def test_flags_are_strict_literal_one(self) -> None:
        for value in ("true", "TRUE", "yes", "on", "2", "01", "1x", "", " ", None):
            env = {}
            if value is not None:
                env = {"LF5504_MOCK": value, "LF5504_MCP_ENABLE_MOTION": value}
            cfg = ServerConfig.from_env(env, repo_root=REPO_ROOT)
            self.assertFalse(cfg.mock, f"LF5504_MOCK={value!r} must not enable mock mode")
            self.assertFalse(cfg.motion_enabled, f"LF5504_MCP_ENABLE_MOTION={value!r} must not enable motion")
        cfg = ServerConfig.from_env({"LF5504_MOCK": " 1 ", "LF5504_MCP_ENABLE_MOTION": " 1 "}, repo_root=REPO_ROOT)
        self.assertTrue(cfg.mock)
        self.assertTrue(cfg.motion_enabled)


class PlanCheckTests(unittest.TestCase):
    def test_valid_plan(self) -> None:
        result = evaluate_plan(_valid_plan())
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["warnings"], [])
        computed = result["computed"]
        self.assertAlmostEqual(computed["waveform_low_n"], 500.0)
        self.assertAlmostEqual(computed["waveform_high_n"], 2500.0)
        self.assertAlmostEqual(computed["load_upper_required_n"], 2520.0)
        self.assertAlmostEqual(computed["load_lower_required_n"], -10.0)
        self.assertAlmostEqual(computed["cycle_period_s"], 1.0)
        self.assertAlmostEqual(computed["estimated_sine_duration_s"], 100.0)
        self.assertAlmostEqual(computed["default_guard_n"], 3800.0)
        self.assertEqual(computed["effective_params"]["peak_ctrl"], "ONE")
        self.assertEqual(computed["limits"]["reaction"], "ACTION")

    def test_frequency_cycles_ramp_amplitude_ranges(self) -> None:
        cases = [
            ("amplitude_n", 0, "AMPLITUDE_RANGE"),
            ("amplitude_n", -5, "AMPLITUDE_RANGE"),
            ("frequency_hz", 0, "FREQUENCY_RANGE"),
            ("frequency_hz", 5.0001, "FREQUENCY_RANGE"),
            ("cycles", 0, "CYCLES_RANGE"),
            ("cycles", 2001, "CYCLES_RANGE"),
            ("ramp_nps", 0, "RAMP_RANGE"),
            ("ramp_nps", 500.1, "RAMP_RANGE"),
            ("peak_ctrl", "MAYBE", "PEAK_CTRL_INVALID"),
            ("peak_ctrl", "one", "PEAK_CTRL_INVALID"),
        ]
        for field, value, code in cases:
            plan = _valid_plan()
            plan[field] = value
            result = evaluate_plan(plan)
            self.assertFalse(result["ok"], f"{field}={value!r} should be invalid")
            self.assertIn(code, _codes(result), f"{field}={value!r}: {result['errors']}")

        # Valid boundaries.
        plan = _valid_plan()
        plan.update({"frequency_hz": 5, "cycles": 2000, "ramp_nps": 500, "amplitude_n": 1})
        plan["limits"].update({"load_upper_n": 3000, "load_lower_n": -200})
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])

    def test_type_errors_are_collected_not_raised(self) -> None:
        plan = _valid_plan()
        plan.update({"amplitude_n": "1000", "cycles": 1.5, "mean_n": True, "ramp_nps": None})
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        codes = _codes(result)
        self.assertIn("INVALID_NUMBER", codes)
        self.assertIn("INVALID_INTEGER", codes)

        plan = _valid_plan()
        plan["limits"]["load_upper_n"] = float("nan")
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("INVALID_NUMBER", _codes(result))

        result = evaluate_plan({"amplitude_n": 1000})
        self.assertFalse(result["ok"])
        self.assertIn("MISSING_REQUIRED", _codes(result))

    def test_load_limit_coverage_is_strict(self) -> None:
        # 1500 ± 1000 requires upper > 2520 and lower < -10.
        plan = _valid_plan()
        plan["limits"]["load_upper_n"] = 2520.0  # equal is not enough
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("LOAD_UPPER_COVERAGE", _codes(result))

        plan = _valid_plan()
        plan["limits"]["load_lower_n"] = -10.0  # equal is not enough
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("LOAD_LOWER_COVERAGE", _codes(result))

        plan = _valid_plan()
        plan["limits"].update({"load_upper_n": 2521.0, "load_lower_n": -11.0})
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])

        # Pure positive waveform: lower limit still must be < -10 and cross 0.
        plan = _valid_plan()
        plan.update({"mean_n": 200.0, "amplitude_n": 100.0})
        plan["limits"].update({"load_upper_n": 400.0, "load_lower_n": 0.0})
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        codes = _codes(result)
        self.assertIn("LOAD_LOWER_COVERAGE", codes)
        self.assertIn("LOAD_LIMITS_NOT_CROSS_ZERO", codes)

        # Pure negative waveform: upper still must exceed 20 and cross 0.
        plan = _valid_plan()
        plan.update({"mean_n": -200.0, "amplitude_n": 100.0})
        plan["limits"].update({"load_upper_n": -5.0, "load_lower_n": -400.0})
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        codes = _codes(result)
        self.assertIn("LOAD_UPPER_COVERAGE", codes)
        self.assertIn("LOAD_LIMITS_NOT_CROSS_ZERO", codes)

    def test_position_limits_must_cross_zero_and_ordering(self) -> None:
        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": 0.0, "pos_lower_mm": -1.0})
        self.assertIn("POS_LIMITS_NOT_CROSS_ZERO", _codes(evaluate_plan(plan)))
        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": 1.0, "pos_lower_mm": 0.0})
        self.assertIn("POS_LIMITS_NOT_CROSS_ZERO", _codes(evaluate_plan(plan)))
        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": -0.5, "pos_lower_mm": -1.0})
        codes = _codes(evaluate_plan(plan))
        self.assertIn("POS_LIMITS_NOT_CROSS_ZERO", codes)

        plan = _valid_plan()
        plan["limits"].update({"load_upper_n": -50.0, "load_lower_n": -200.0})
        codes = _codes(evaluate_plan(plan))
        self.assertIn("LOAD_LIMITS_NOT_CROSS_ZERO", codes)

        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": -2.0, "pos_lower_mm": -1.0, "load_upper_n": -20.0, "load_lower_n": -10.0})
        result = evaluate_plan(plan)
        self.assertIn("LIMIT_ORDER", _codes(result))  # both limits report order errors
        self.assertEqual(sum(1 for e in result["errors"] if e["code"] == "LIMIT_ORDER"), 2)

    def test_hardware_ranges_and_force_range(self) -> None:
        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": 75.0, "pos_lower_mm": -75.0})
        self.assertTrue(evaluate_plan(plan)["ok"], "±75 mm is inclusive")

        plan = _valid_plan()
        plan["limits"].update({"pos_upper_mm": 75.1, "pos_lower_mm": -75.0})
        result = evaluate_plan(plan)
        self.assertIn("POS_LIMIT_RANGE", _codes(result))

        plan = _valid_plan()
        plan["limits"].update({"load_upper_n": 55000.0, "load_lower_n": -55000.0})
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])
        self.assertNotIn("LOAD_LIMIT_RANGE", _codes(result))

        plan = _valid_plan()
        plan["limits"].update({"load_upper_n": 55001.0, "load_lower_n": -55000.0})
        self.assertIn("LOAD_LIMIT_RANGE", _codes(evaluate_plan(plan)))

        # |mean| + amplitude > 50000 N -> FORCE_RANGE (bridge sensor nominal range).
        plan = _valid_plan()
        plan.update({"mean_n": 45000.0, "amplitude_n": 10000.0})
        plan["limits"].update({"pos_upper_mm": 75.0, "pos_lower_mm": -75.0, "load_upper_n": 55000.0, "load_lower_n": -55000.0})
        result = evaluate_plan(plan)
        codes = _codes(result)
        self.assertIn("FORCE_RANGE", codes)
        self.assertIn("DEFAULT_GUARD_RANGE", _codes(result, "warnings"))
        # 45000+10000 = 55000 exactly -> allowed; default guard still > 60000.
        plan.update({"mean_n": 44000.0, "amplitude_n": 6000.0})  # 50000 exactly
        result = evaluate_plan(plan)
        self.assertNotIn("FORCE_RANGE", _codes(result))
        self.assertNotIn("DEFAULT_GUARD_RANGE", _codes(result, "warnings"))
        self.assertAlmostEqual(result["computed"]["default_guard_n"], round(44000 + 2.2 * 6000 + 100, 3))

        # Normal plan: default guard 3800 <= 60000 -> no guard warning.
        self.assertNotIn("DEFAULT_GUARD_RANGE", _codes(evaluate_plan(_valid_plan()), "warnings"))

    def test_reaction_rules(self) -> None:
        plan = _valid_plan()
        plan["limits"]["reaction"] = "STATUS"
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("REACTION_NOT_ACTION", _codes(result))

        plan = _valid_plan()
        plan["limits"]["reaction"] = "BOGUS"
        self.assertIn("REACTION_INVALID", _codes(evaluate_plan(plan)))

        plan = _valid_plan()
        del plan["limits"]["reaction"]
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])
        self.assertIn("REACTION_NOT_SPECIFIED", _codes(result, "warnings"))

    def test_stiffness_estimation_warnings(self) -> None:
        # 1500 ± 1000 N with k=1000 N/mm -> +2.5 mm / +0.5 mm vs ±1.0 mm limits.
        plan = _valid_plan()
        plan["stiffness_n_per_mm"] = 1000.0
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])
        codes = _codes(result, "warnings")
        self.assertIn("STIFFNESS_POS_UPPER", codes)
        self.assertNotIn("STIFFNESS_POS_LOWER", codes)
        computed = result["computed"]
        self.assertAlmostEqual(computed["displacement_amplitude_mm"], 1.0)
        self.assertAlmostEqual(computed["estimated_max_displacement_mm"], 2.5)
        self.assertAlmostEqual(computed["estimated_min_displacement_mm"], 0.5)
        self.assertAlmostEqual(computed["estimated_peak_abs_displacement_mm"], 2.5)

        # Symmetric waveform -> both position warnings.
        plan = _valid_plan()
        plan.update({"mean_n": 0.0, "amplitude_n": 3000.0})
        plan["limits"].update({"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 4000.0, "load_lower_n": -4000.0})
        plan["stiffness_n_per_mm"] = 1000.0
        result = evaluate_plan(plan)
        self.assertTrue(result["ok"], result["errors"])
        codes = _codes(result, "warnings")
        self.assertIn("STIFFNESS_POS_UPPER", codes)
        self.assertIn("STIFFNESS_POS_LOWER", codes)

        plan = _valid_plan()
        plan["stiffness_n_per_mm"] = 0
        self.assertIn("STIFFNESS_RANGE", _codes(evaluate_plan(plan)))

        # Stiffness estimate is a warning only: a warning plan is still ok=true.
        plan = _valid_plan()
        plan["stiffness_n_per_mm"] = 10.0
        self.assertTrue(evaluate_plan(plan)["ok"])

    def test_limits_shape_errors(self) -> None:
        plan = _valid_plan()
        plan["limits"] = "not an object"
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("LIMITS_INVALID", _codes(result))

        plan = _valid_plan()
        plan["limits"]["extra_field"] = 1
        self.assertIn("UNKNOWN_LIMIT_FIELD", _codes(evaluate_plan(plan)))

        plan = _valid_plan()
        del plan["limits"]["load_upper_n"]
        result = evaluate_plan(plan)
        self.assertFalse(result["ok"])
        self.assertIn("MISSING_REQUIRED", _codes(result))

        result = evaluate_plan("not a mapping")  # type: ignore[arg-type]
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["code"], "INVALID_ARGUMENT")


class EnvironmentCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = (TMP_ROOT / f"env_{uuid.uuid4().hex[:8]}").resolve()
        self.tmp.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_dope_dir(self, names=DOPE_DLL_NAMES) -> Path:
        dope = self.tmp / "dope"
        dope.mkdir(exist_ok=True)
        for name in names:
            (dope / name).write_bytes(b"")
        return dope

    def _make_exe(self) -> Path:
        exe = self.tmp / "DoPEBridge.exe"
        exe.write_bytes(b"")
        return exe

    def test_mock_mode_readonly_and_no_bridge_start(self) -> None:
        workdir = self.tmp / "sessions"
        cfg = ServerConfig.from_env(
            {"LF5504_MOCK": "1", "LF5504_WORKDIR": str(workdir)}, repo_root=REPO_ROOT
        )
        result = collect_environment(cfg)
        self.assertIs(result["ok"], True)
        self.assertIs(result["ready"], True)
        self.assertEqual(result["mode"], "mock")
        self.assertEqual(result["errors"], [])
        self.assertEqual(_codes(result, "warnings"), {"MOTION_DISABLED", "MOCK_MODE"})
        checks = result["checks"]
        self.assertTrue(checks["dope_dir"]["skipped"])
        self.assertTrue(checks["bridge_exe"]["skipped"])
        self.assertIs(checks["dope_dir"]["ok"], True)
        self.assertIs(checks["bridge_exe"]["ok"], True)
        self.assertIs(checks["runtime"]["bridge_running"], False)
        self.assertFalse(workdir.exists(), "environment check must stay read-only and not create the workdir")
        self.assertIs(checks["workdir"]["ok"], True)
        self.assertFalse(checks["workdir"]["exists"])
        self.assertTrue(checks["workdir"]["parent_writable"])
        self.assertIn("analysis", checks)
        self.assertIsInstance(checks["serial_ports"]["ports"], list)
        self.assertGreaterEqual(len(result["warnings"]), 2)
        self.assertIn("只读", result["summary"])
        # Motion enabled: no MOTION_DISABLED warning, still no bridge started.
        cfg = ServerConfig.from_env(
            {"LF5504_MOCK": "1", "LF5504_MCP_ENABLE_MOTION": "1", "LF5504_WORKDIR": str(workdir)},
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertNotIn("MOTION_DISABLED", _codes(result, "warnings"))
        self.assertIs(result["motion_enabled"], True)

    def test_real_mode_ready_when_dlls_and_exe_exist(self) -> None:
        dope = self._make_dope_dir()
        exe = self._make_exe()
        workdir = self.tmp / "sessions"
        workdir.mkdir()
        cfg = ServerConfig.from_env(
            {
                "LF5504_DOPE_DIR": str(dope),
                "LF5504_BRIDGE_EXE": str(exe),
                "LF5504_WORKDIR": str(workdir),
            },
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertIs(result["ok"], True, result["errors"])
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["mode"], "real")
        checks = result["checks"]
        self.assertIs(checks["dope_dir"]["ok"], True)
        self.assertIs(checks["dope_dir"]["exists"], True)
        self.assertEqual(checks["dope_dir"]["dlls"], {name: True for name in DOPE_DLL_NAMES})
        self.assertIs(checks["bridge_exe"]["ok"], True)
        self.assertTrue(checks["bridge_exe"]["exists"])
        self.assertEqual(checks["bridge_exe"]["source"], "LF5504_BRIDGE_EXE")
        self.assertNotIn("MOCK_MODE", _codes(result, "warnings"))
        self.assertNotIn("DOPE_DIR_NOT_SET", _codes(result))
        self.assertIs(checks["workdir"]["ok"], True)
        self.assertTrue(checks["workdir"]["writable"])

    def test_real_mode_blocking_errors(self) -> None:
        # Nothing configured: DOPE_DIR missing + default exe may or may not exist.
        cfg = ServerConfig.from_env(
            {"LF5504_WORKDIR": str(self.tmp / "sessions"), "LF5504_BRIDGE_EXE": str(self.tmp / "missing.exe")},
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertIs(result["ok"], False)
        self.assertIs(result["ready"], False)
        codes = _codes(result)
        self.assertIn("DOPE_DIR_NOT_SET", codes)
        self.assertIn("BRIDGE_EXE_NOT_FOUND", codes)

        # DOPE dir exists but lacks DLLs -> DOPE_DLL_MISSING listing the names.
        dope = self._make_dope_dir(names=("DoPE10Net.dll",))
        exe = self._make_exe()
        cfg = ServerConfig.from_env(
            {
                "LF5504_DOPE_DIR": str(dope),
                "LF5504_BRIDGE_EXE": str(exe),
                "LF5504_WORKDIR": str(self.tmp / "sessions"),
            },
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertIs(result["ok"], False)
        codes = _codes(result)
        self.assertIn("DOPE_DLL_MISSING", codes)
        dlls = result["checks"]["dope_dir"]["dlls"]
        self.assertTrue(dlls["DoPE10Net.dll"])
        self.assertFalse(dlls["DoPE10.dll"])
        self.assertFalse(dlls["netstandard.dll"])
        missing_msg = next(e["message"] for e in result["errors"] if e["code"] == "DOPE_DLL_MISSING")
        self.assertIn("DoPE10.dll", missing_msg)
        self.assertIn("netstandard.dll", missing_msg)

        # Non-existent DOPE dir.
        cfg = ServerConfig.from_env(
            {
                "LF5504_DOPE_DIR": str(self.tmp / "nope"),
                "LF5504_BRIDGE_EXE": str(exe),
                "LF5504_WORKDIR": str(self.tmp / "sessions"),
            },
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertIn("DOPE_DIR_NOT_FOUND", _codes(result))

        # Workdir is a file -> WORKDIR_NOT_DIRECTORY.
        workdir_file = self.tmp / "workdir_file"
        workdir_file.write_text("x", encoding="utf-8")
        cfg = ServerConfig.from_env(
            {"LF5504_DOPE_DIR": str(dope), "LF5504_BRIDGE_EXE": str(exe), "LF5504_WORKDIR": str(workdir_file)},
            repo_root=REPO_ROOT,
        )
        result = collect_environment(cfg)
        self.assertIn("WORKDIR_NOT_DIRECTORY", _codes(result))
        self.assertIs(result["checks"]["workdir"]["ok"], False)

    def test_runtime_info_and_warnings(self) -> None:
        cfg = ServerConfig.from_env(
            {"LF5504_MOCK": "1", "LF5504_MCP_ENABLE_MOTION": "1", "LF5504_WORKDIR": str(self.tmp / "sessions")},
            repo_root=REPO_ROOT,
        )
        ready = {"protocol": "lf5504-bridge/0.1", "allow_motion": True, "mock": True}
        result = collect_environment(cfg, bridge_running=True, bridge_ready=ready)
        runtime = result["checks"]["runtime"]
        self.assertIs(runtime["bridge_running"], True)
        self.assertEqual(runtime["ready"]["protocol"], "lf5504-bridge/0.1")
        self.assertIs(result["ok"], True)


class MockBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.out = (TMP_ROOT / f"mock_{uuid.uuid4().hex[:8]}").resolve()
        self.out.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.out, ignore_errors=True)

    def _bridge(self, allow_motion: bool = True) -> MockBridge:
        return MockBridge(out_dir=self.out, allow_motion=allow_motion, logger=_LOGGER)

    def _load(self, bridge: MockBridge, limits: bool = True) -> None:
        b = bridge
        assert b.request("on")["snapshot"]["drive_on"] is True
        assert b.request("high")["snapshot"]["high_pressure"] is True
        assert b.request("move_zero", {"target": "load"})["snapshot"]["active_ctrl"] == 2
        b.request("tare", {"sensor": "both"})
        if limits:
            b.request(
                "set_limits",
                {
                    "pos_upper_mm": 1.0,
                    "pos_lower_mm": -1.0,
                    "load_upper_n": 3000,
                    "load_lower_n": -200,
                    "reaction": "ACTION",
                },
            )

    def test_basic_state_shapes(self) -> None:
        bridge = self._bridge()
        ping = bridge.request("ping")
        self.assertIs(ping["pong"], True)
        self.assertIs(ping["allow_motion"], True)
        self.assertIs(ping["sine_active"], False)

        snap = bridge.request("status")
        self.assertEqual(snap["bridge_state"], "connected")
        self.assertIs(snap["drive_on"], False)
        self.assertEqual(snap["active_ctrl"], 0)
        self.assertEqual(set(snap["tare"]), {"pos_m", "load_N"})
        self.assertEqual(snap["limits"]["pos"]["upper_mm"], 165.0)
        self.assertEqual(snap["limits"]["pos"]["reaction_name"], "STATUS")
        self.assertIsNone(snap["sine"])
        self.assertIs(snap["sine_active"], False)

        idle = bridge.request("sine_status")
        self.assertEqual(idle["state"], "idle")
        self.assertIs(idle["active"], False)

        limits = bridge.request("get_limits")
        self.assertEqual(set(limits), {"pos", "load"})
        self.assertEqual(set(limits["pos"]), {"upper_m", "lower_m", "upper_mm", "lower_mm", "reaction", "reaction_name"})
        self.assertEqual(set(limits["load"]), {"upper_n", "lower_n", "reaction", "reaction_name"})

        result = bridge.request("capture", {"seconds": 1.5})
        self.assertEqual(result["samples"], 150)
        self.assertTrue(Path(result["file"]).is_file())
        bridge.request("shutdown")

    def test_motion_gate_and_shutdown(self) -> None:
        bridge = self._bridge(allow_motion=False)
        # Read-only commands work, action commands are MOTION_DISABLED.
        self.assertIs(bridge.request("ping")["allow_motion"], False)
        self.assertIs(bridge.request("status")["drive_on"], False)
        bridge.request("capture", {"seconds": 1})
        for cmd, params in (
            ("on", {}),
            ("off", {}),
            ("high", {}),
            ("low", {}),
            ("move_zero", {"target": "load"}),
            ("tare", {"sensor": "pos", "enable": True}),
            ("set_limits", {"pos_upper_mm": 1, "pos_lower_mm": -1, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "STATUS"}),
            ("start_sine", {"mean_n": 0, "amplitude_n": 10, "frequency_hz": 1, "cycles": 1}),
            ("stop_motion", {}),
            ("safe_shutdown", {}),
        ):
            with self.assertRaises(BridgeError) as ctx:
                bridge.request(cmd, params)
            self.assertEqual(ctx.exception.code, "MOTION_DISABLED", f"{cmd}: {ctx.exception}")
            self.assertEqual(ctx.exception.source, "bridge")
        # shutdown is allowed even without --allow-motion (like the real bridge).
        self.assertEqual(bridge.request("shutdown"), {"bye": True})
        self.assertTrue(bridge.closed)
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("ping")
        self.assertEqual(ctx.exception.code, "BRIDGE_EXITED")

    def test_unknown_command_and_bad_parameters(self) -> None:
        bridge = self._bridge()
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("nope")
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        self._load(bridge)
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("capture", {"seconds": 61})
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("tare", {"sensor": "temperature"})
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("move_zero", {"target": "load", "speed": 501})
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("move_zero", {"target": "load", "speed": "fast"})
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")
        bridge.request("shutdown")

    def test_action_result_shapes(self) -> None:
        bridge = self._bridge()
        res = bridge.request("on")
        self.assertEqual(set(res), {"snapshot"})
        self.assertIs(res["snapshot"]["drive_on"], True)
        res = bridge.request("on")
        self.assertIs(res["already_on"], True)
        res = bridge.request("high")
        self.assertEqual(set(res), {"snapshot"})
        self.assertIs(res["snapshot"]["high_pressure"], True)
        res = bridge.request("high")
        self.assertIs(res["already"], True)
        res = bridge.request("low")
        self.assertIs(res["snapshot"]["high_pressure"], False)
        res = bridge.request("low")
        self.assertIs(res["already"], True)
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("move_zero", {"target": "load"})
        self.assertEqual(ctx.exception.code, "PRECONDITION")  # HIGH missing
        bridge.request("high")
        res = bridge.request("move_zero", {"target": "load"})
        for key in ("target", "F_N", "S_mm", "elapsed_s", "snapshot"):
            self.assertIn(key, res)
        self.assertLessEqual(abs(res["snapshot"]["F_N"]), 3.0)
        self.assertEqual(res["snapshot"]["active_ctrl"], 2)
        res = bridge.request("tare", {"sensor": "both"})
        for key in ("sensor", "enable", "tare", "F_N", "S_mm", "limits", "snapshot"):
            self.assertIn(key, res)
        self.assertEqual(set(res["tare"]), {"pos_m", "load_N"})
        self.assertAlmostEqual(res["snapshot"]["F_N"], 0.0, places=6)
        self.assertAlmostEqual(res["snapshot"]["S_mm"], 0.0, places=6)
        res = bridge.request("set_limits", {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION"})
        for key in ("limits", "pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n", "reaction"):
            self.assertIn(key, res)
        self.assertEqual(res["limits"]["pos"]["reaction_name"], "ACTION")
        self.assertEqual(res["limits"]["pos"]["upper_mm"], 1.0)
        # Guard path: restore a non-zero displacement (clear the position tare)
        # and move_zero position with a tiny displacement guard -> GUARD + LOW/OFF.
        res = bridge.request("tare", {"sensor": "pos", "enable": False})
        self.assertLess(res["S_mm"], -0.2)
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("move_zero", {"target": "position", "guard_mm": 0.1})
        self.assertEqual(ctx.exception.code, "GUARD")
        snap = bridge.request("status")
        self.assertIs(snap["drive_on"], False)
        self.assertIs(snap["high_pressure"], False)
        res = bridge.request("shutdown")
        self.assertEqual(res, {"bye": True})

    def test_sine_flow_states_and_preconditions(self) -> None:
        bridge = self._bridge()
        # Default limits are STATUS -> start_sine PRECONDITION (after loading).
        self._load(bridge, limits=False)
        sine_args = {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 5, "cycles": 2, "peak_ctrl": "ONE"}
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("start_sine", sine_args)
        self.assertEqual(ctx.exception.code, "PRECONDITION")
        self.assertIn("ACTION", ctx.exception.message)

        bridge.request("set_limits", {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION"})
        # Parameter validation mirrors the bridge.
        for bad in (
            {"amplitude_n": 0},
            {"amplitude_n": -1},
            {"frequency_hz": 0},
            {"frequency_hz": 5.1},
            {"cycles": 0},
            {"cycles": 2001},
            {"ramp_nps": 0},
            {"ramp_nps": 501},
            {"peak_ctrl": "SOME"},
            {"hold_seconds": -1},
            {"hold_seconds": 3601},
            {"guard_s_mm": 0},
            {"guard_delta_mm": 0},
            {"guard_n": 10},  # must exceed |mean|+amp+20
            {"guard_n": 2520},  # exactly |mean|+amp+20 is rejected (strict >)
            {"guard_n": 60001},
        ):
            params = {**sine_args, **bad}
            with self.assertRaises(BridgeError) as ctx:
                bridge.request("start_sine", params)
            self.assertEqual(ctx.exception.code, "BAD_REQUEST", f"{bad}: {ctx.exception}")
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("start_sine", {**sine_args, "mean_n": 45000, "amplitude_n": 10000, "guard_n": 56000})
        self.assertEqual(ctx.exception.code, "BAD_REQUEST")  # |mean|+amp > 50000
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("start_sine", {**sine_args, "destination_n": 2998.0})
        self.assertEqual(ctx.exception.code, "PRECONDITION")

        # Run a short sine to completion: cycles=2 @ 5 Hz -> 0.4 s.
        res = bridge.request("start_sine", {**sine_args, "cycles": 2})
        self.assertEqual(res["state"], "sine_running")
        session_id = res["session_id"]
        self.assertEqual(res["params"]["guard_n"], 3800.0)
        self.assertEqual(res["params"]["ramp_nps"], 100.0)
        self.assertEqual(res["params"]["hold_seconds"], 0.0)
        # While running: BUSY for everything else, read-only still works.
        self.assertIs(bridge.request("status")["sine_active"], True)
        self.assertEqual(bridge.request("status")["bridge_state"], "sine")
        for cmd, params in (
            ("capture", {"seconds": 1}),
            ("tare", {"sensor": "pos", "enable": True}),
            ("set_limits", {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION"}),
            ("start_sine", sine_args),
            ("off", {}),
        ):
            with self.assertRaises(BridgeError) as ctx:
                bridge.request(cmd, params)
            self.assertEqual(ctx.exception.code, "BUSY", f"{cmd}: {ctx.exception}")
        self.assertEqual(bridge.request("get_limits")["pos"]["reaction_name"], "ACTION")
        with self.assertRaises(BridgeError) as ctx:
            bridge.request("shutdown")
        self.assertEqual(ctx.exception.code, "BUSY")

        deadline = time.monotonic() + 8.0
        summary = bridge.request("sine_status")
        while summary["active"] and time.monotonic() < deadline:
            time.sleep(0.05)
            summary = bridge.request("sine_status")
        self.assertFalse(summary["active"], f"sine did not complete: {summary}")
        self.assertEqual(summary["state"], "sine_complete")
        self.assertEqual(summary["session_id"], session_id)
        self.assertEqual(summary["cycles_observed"], 2)
        meta = Path(summary["files"]["meta_json"])
        self.assertTrue(meta.is_file())
        import json as _json

        meta_obj = _json.loads(meta.read_text(encoding="utf-8"))
        self.assertIs(meta_obj["mock"], True)
        self.assertIs(meta_obj["sine_done"], True)
        self.assertEqual(meta_obj["sine_state"], "sine_complete")
        # Same keys/units as the real bridge, as read by analysis/analyze_sine.py.
        self.assertEqual(meta_obj["protect_pos_upper_mm"], 1.0)
        self.assertEqual(meta_obj["protect_pos_lower_mm"], -1.0)
        self.assertEqual(meta_obj["protect_load_upper_N"], 3000.0)
        self.assertEqual(meta_obj["protect_load_lower_N"], -200.0)
        snap = bridge.request("status")
        self.assertIs(snap["drive_on"], False)
        self.assertIs(snap["high_pressure"], False)
        self.assertFalse(snap["sine_active"])
        self.assertEqual(snap["sine"]["state"], "sine_complete")
        # Session directory keeps the last summary; shutdown works again.
        bridge.request("shutdown")

    def test_stop_motion_and_safe_shutdown_shapes(self) -> None:
        bridge = self._bridge()
        self._load(bridge)
        res = bridge.request("stop_motion")
        self.assertIs(res["stop_requested"], True)
        self.assertIn("snapshot", res)
        res = bridge.request("safe_shutdown")
        self.assertIs(res["shutdown_requested"], True)
        self.assertIs(res["snapshot"]["drive_on"], False)
        self.assertIs(res["snapshot"]["high_pressure"], False)

        # Run a long sine, then stop_motion -> stopped_holding (ON+HIGH kept).
        self._load(bridge)
        res = bridge.request("start_sine", {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 100, "peak_ctrl": "ONE"})
        self.assertEqual(res["state"], "sine_running")
        res = bridge.request("stop_motion")
        self.assertIs(res["stop_requested"], True)
        self.assertIs(res["sine_active"], False)
        self.assertEqual(res["state"], "stopped_holding")
        snap = bridge.request("status")
        self.assertIs(snap["drive_on"], True)
        self.assertIs(snap["high_pressure"], True)
        self.assertEqual(snap["sine"]["state"], "stopped_holding")
        self.assertIs(snap["sine"]["stop_requested"], True)
        # safe_shutdown after stopped_holding keeps the summary state (like the real bridge).
        res = bridge.request("safe_shutdown")
        self.assertIn("snapshot", res)
        self.assertEqual(bridge.request("sine_status")["state"], "stopped_holding")
        self.assertIs(bridge.request("status")["drive_on"], False)

        # Running sine + safe_shutdown -> shutdown state, OFF.
        self._load(bridge)
        bridge.request("start_sine", {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 100, "peak_ctrl": "ONE"})
        res = bridge.request("safe_shutdown")
        self.assertIs(res["shutdown_requested"], True)
        self.assertIs(res["sine_active"], False)
        self.assertEqual(res["state"], "shutdown")
        self.assertEqual(res["snapshot"]["drive_on"], False)
        summary = bridge.request("sine_status")
        self.assertEqual(summary["state"], "shutdown")
        self.assertIs(summary["shutdown_requested"], True)
        bridge.request("shutdown")

    def test_hold_state(self) -> None:
        bridge = self._bridge()
        self._load(bridge)
        res = bridge.request(
            "start_sine",
            {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 5, "cycles": 1, "peak_ctrl": "ONE", "hold_seconds": 5.0},
        )
        self.assertEqual(res["params"]["hold_seconds"], 5.0)
        deadline = time.monotonic() + 5.0
        summary = bridge.request("sine_status")
        while summary["state"] != "sine_holding" and time.monotonic() < deadline:
            time.sleep(0.05)
            summary = bridge.request("sine_status")
        self.assertEqual(summary["state"], "sine_holding", summary)
        self.assertIs(summary["active"], True)
        self.assertEqual(summary["cycles_observed"], 1)
        self.assertIs(bridge.request("status")["drive_on"], True)
        res = bridge.request("safe_shutdown")
        self.assertEqual(res["state"], "shutdown")
        bridge.request("shutdown")


class MockClientTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = (TMP_ROOT / f"mockclient_{uuid.uuid4().hex[:8]}").resolve()
        self.tmp.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _config(self, motion: bool) -> ServerConfig:
        return ServerConfig.from_env(
            {
                "LF5504_MOCK": "1",
                "LF5504_WORKDIR": str(self.tmp / "sessions"),
                "LF5504_MCP_ENABLE_MOTION": "1" if motion else "",
            },
            repo_root=REPO_ROOT,
        )

    def test_client_lifecycle(self) -> None:
        client = MockBridgeClient(self._config(True), _LOGGER)
        self.assertTrue(client.mock)
        self.assertFalse(client.is_running)
        self.assertFalse(client.has_exited)
        with self.assertRaises(BridgeError) as ctx:
            client.request("status")
        self.assertEqual(ctx.exception.code, "NOT_CONNECTED")
        ready = client.ensure_started()
        self.assertEqual(ready["protocol"], "lf5504-bridge/0.1")
        self.assertIs(ready["allow_motion"], True)
        self.assertIs(ready["mock"], True)
        self.assertEqual(ready["out"], str(self.tmp / "sessions"))
        self.assertTrue(client.is_running)
        self.assertIs(client.ready_info["mock"], True)
        self.assertIs(client.request("ping")["pong"], True)
        self.assertIs(client.request("on")["snapshot"]["drive_on"], True)
        # shutdown ends the mock bridge and allows a fresh lazy start.
        self.assertEqual(client.shutdown(), {"bye": True})
        self.assertFalse(client.is_running)
        self.assertIsNone(client.ready_info)
        with self.assertRaises(BridgeError) as ctx:
            client.request("ping")
        self.assertEqual(ctx.exception.code, "NOT_CONNECTED")
        client.ensure_started()
        self.assertIs(client.request("status")["drive_on"], False)  # fresh state
        client.close()
        self.assertFalse(client.is_running)
        client.close()  # idempotent

    def test_close_handles_running_sine(self) -> None:
        client = MockBridgeClient(self._config(True), _LOGGER)
        client.ensure_started()
        client.request("on")
        client.request("high")
        client.request("move_zero", {"target": "load"})
        client.request("set_limits", {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION"})
        client.request("start_sine", {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 10, "peak_ctrl": "ONE"})
        client.close()  # shutdown -> BUSY -> safe_shutdown -> force close
        self.assertFalse(client.is_running)

    def test_readonly_client_gate(self) -> None:
        client = MockBridgeClient(self._config(False), _LOGGER)
        ready = client.ensure_started()
        self.assertIs(ready["allow_motion"], False)
        self.assertIs(client.request("status")["drive_on"], False)
        with self.assertRaises(BridgeError) as ctx:
            client.request("on")
        self.assertEqual(ctx.exception.code, "MOTION_DISABLED")
        client.close()


class AnalyzeToolTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = (TMP_ROOT / f"analyze_{uuid.uuid4().hex[:8]}").resolve()
        self.tmp.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_script_is_a_nonfatal_explanatory_error(self) -> None:
        from dataclasses import replace

        from lf5504_mcp.tools import build_context, call_tool, cleanup

        base = ServerConfig.from_env(
            {"LF5504_MOCK": "1", "LF5504_WORKDIR": str(self.tmp / "sessions")}, repo_root=REPO_ROOT
        )
        config = replace(base, analysis_script=self.tmp / "missing_analyze_sine.py")
        ctx = build_context(config, _LOGGER)
        try:
            session = self.tmp / "session"
            session.mkdir()
            result = call_tool(ctx, "lf5504_analyze_sine", {"session_dir": str(session)})
            self.assertTrue(result["isError"])
            sc = result["structuredContent"]
            self.assertIs(sc["ok"], False)
            err = sc["error"]
            self.assertEqual(err["code"], "ANALYZER_MISSING")
            self.assertIn("非致命", err["message"])
            self.assertIn("numpy", err["message"] + err.get("hint", ""))
            self.assertIn("Pillow", err["message"] + err.get("hint", ""))
            self.assertIn("ANALYZER_MISSING", result["content"][0]["text"])
            self.assertIn("missing_analyze_sine.py", err["message"])
            # Non-fatal: the same context/server keeps answering other tools.
            check = call_tool(ctx, "lf5504_plan_check", _valid_plan())
            self.assertFalse(check["isError"])
            self.assertIs(check["structuredContent"]["ok"], True)
        finally:
            cleanup(ctx)

    def test_analyzer_summary_json_extraction(self) -> None:
        from lf5504_mcp.tools import _extract_trailing_json

        stdout = 'ANALYSIS DONE -> D:/some dir\n{\n "plan": {"mean_N": 1500},\n "fit_feedback": {"amplitude": 1000.0}\n}\n'
        parsed = _extract_trailing_json(stdout)
        self.assertEqual(parsed, {"plan": {"mean_N": 1500}, "fit_feedback": {"amplitude": 1000.0}})
        self.assertIsNone(_extract_trailing_json("ANALYSIS DONE -> D:/x\n"))
        self.assertIsNone(_extract_trailing_json("NO ACTIVE CYCLES: 0\n"))
        self.assertIsNone(_extract_trailing_json(""))
        self.assertEqual(_extract_trailing_json('log line\n{"ok": true}'), {"ok": True})


def tearDownModule() -> None:
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
