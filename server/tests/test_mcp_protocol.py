#!/usr/bin/env python3
"""End-to-end MCP stdio protocol tests for the LF5504 server.

These tests launch the *real* ``server/run_server.py`` as a subprocess with
``LF5504_MOCK=1`` (never touches DoPE or any hardware), talk newline-delimited
JSON-RPC 2.0 over stdin/stdout and verify:

* initialize / protocol version negotiation / notifications / ping;
* tools/list complete tool set and valid JSON Schemas;
* lf5504_environment, lf5504_plan_check (valid and contradictory plans);
* read-only mock tools (status, limits, sine_status, capture, connect);
* the motion gate (missing confirm / motion switch disabled) and that rejected
  actions never start the bridge;
* enabled-mode mock flow: power/pressure/move_zero/tare/set_protect_limits/
  start_sine/sine_status/stop_motion/safe_shutdown/disconnect, BUSY while a
  sine runs, normal completion, hold, and shutdown-while-running.

Run with::

    python -m unittest discover -s lf5504-mcp/server/tests -v
    # or
    python lf5504-mcp/server/tests/test_mcp_protocol.py -v

Only the Python standard library is required.
"""

from __future__ import annotations

import csv
import importlib.util
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SERVER_DIR = TESTS_DIR.parent
REPO_ROOT = SERVER_DIR.parent
ENTRY = SERVER_DIR / "run_server.py"
# Per-module, per-process temp root: never shared with the other test modules, so
# concurrent test runs cannot delete each other's server workdirs/logs.
TMP_ROOT = TESTS_DIR / f"_tmp_protocol_{os.getpid()}_{uuid.uuid4().hex[:8]}"

ENV_KEYS = (
    "LF5504_MOCK",
    "LF5504_MCP_ENABLE_MOTION",
    "LF5504_DOPE_DIR",
    "LF5504_BRIDGE_EXE",
    "LF5504_WORKDIR",
    "LF5504_MCP_LOG",
)

ALL_TOOLS = [
    "lf5504_environment",
    "lf5504_plan_check",
    "lf5504_connect",
    "lf5504_status",
    "lf5504_get_protect_limits",
    "lf5504_capture",
    "lf5504_power",
    "lf5504_pressure",
    "lf5504_move_zero",
    "lf5504_tare",
    "lf5504_set_protect_limits",
    "lf5504_start_sine",
    "lf5504_sine_status",
    "lf5504_stop_motion",
    "lf5504_safe_shutdown",
    "lf5504_disconnect",
    "lf5504_analyze_sine",
]
CONFIRM_REQUIRED_TOOLS = {
    "lf5504_power",
    "lf5504_pressure",
    "lf5504_move_zero",
    "lf5504_tare",
    "lf5504_set_protect_limits",
    "lf5504_start_sine",
    "lf5504_safe_shutdown",
    "lf5504_disconnect",
}
NO_CONFIRM_TOOLS = set(ALL_TOOLS) - CONFIRM_REQUIRED_TOOLS - {"lf5504_stop_motion"}

_MISSING = object()


# ---------------------------------------------------------------------------
# Subprocess MCP test client
# ---------------------------------------------------------------------------
class McpTestClient:
    """Minimal MCP stdio client (JSON-RPC 2.0 over newline-delimited stdio)."""

    def __init__(self, env_overrides: dict | None = None, *, label: str = "srv") -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TMP_ROOT / f"{label}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir(parents=True, exist_ok=False)
        self.workdir = self.tmp / "sessions"
        self.log_path = self.tmp / "server.log"

        env = os.environ.copy()
        for key in list(env):
            if key.upper().startswith("LF5504_"):
                env.pop(key, None)
        env.update(
            {
                "LF5504_MOCK": "1",
                "LF5504_WORKDIR": str(self.workdir),
                "LF5504_MCP_LOG": str(self.log_path),
            }
        )
        for key, value in (env_overrides or {}).items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)

        self.proc = subprocess.Popen(
            [sys.executable, str(ENTRY)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="strict",
            bufsize=1,
            cwd=str(REPO_ROOT),
            env=env,
        )
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._stderr_parts: list[str] = []
        self._reader_error: BaseException | None = None
        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        self._next_id = 0
        self._closed = False
        self.transcript: list[dict] = []

    # -- background pumps ---------------------------------------------------
    def _pump_stdout(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._lines.put(line)
        except BaseException as exc:  # pragma: no cover - only on protocol/encoding failure
            self._reader_error = exc
        finally:
            self._lines.put(None)

    def _pump_stderr(self) -> None:
        try:
            assert self.proc.stderr is not None
            for line in self.proc.stderr:
                self._stderr_parts.append(line)
        except BaseException:  # pragma: no cover
            pass

    def stderr_text(self) -> str:
        return "".join(self._stderr_parts)

    # -- low-level IO -------------------------------------------------------
    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text.rstrip("\n") + "\n")
        self.proc.stdin.flush()

    def send_json(self, message: dict) -> None:
        self.send_raw(json.dumps(message, ensure_ascii=False))

    def notify(self, method: str, params=_MISSING) -> None:
        message: dict = {"jsonrpc": "2.0", "method": method}
        if params is not _MISSING:
            message["params"] = params
        self.send_json(message)

    def send_request(self, method: str, params=_MISSING, rid=None) -> None:
        message: dict = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not _MISSING:
            message["params"] = params
        self.send_json(message)

    def next_message(self, timeout: float = 25.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    f"timed out waiting for server stdout after {timeout:g}s; "
                    f"stderr tail:\n{self.stderr_text()[-2000:]}"
                )
            try:
                line = self._lines.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError(
                    f"server stdout closed unexpectedly (exit code {self.proc.poll()}, "
                    f"reader_error={self._reader_error!r}); stderr tail:\n{self.stderr_text()[-2000:]}"
                )
            text = line.rstrip("\r\n")
            if not text:
                raise AssertionError("server wrote an empty line to stdout (protocol stream must be JSON lines only)")
            try:
                message = json.loads(text)
            except json.JSONDecodeError as exc:
                raise AssertionError(f"stdout contained a non-JSON line: {text[:300]!r} ({exc})") from exc
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise AssertionError(f"stdout line is not a JSON-RPC 2.0 message: {text[:300]!r}")
            self.transcript.append(message)
            return message

    def expect_response(self, rid, timeout: float = 25.0) -> dict:
        message = self.next_message(timeout)
        if message.get("id") != rid or ("result" not in message and "error" not in message):
            raise AssertionError(
                f"expected a response with id={rid!r}, got: {json.dumps(message, ensure_ascii=False)[:500]}"
            )
        return message

    def request(self, method: str, params=_MISSING, timeout: float = 25.0) -> dict:
        self._next_id += 1
        rid = self._next_id
        self.send_request(method, params, rid)
        return self.expect_response(rid, timeout)

    def rpc_result(self, method: str, params=_MISSING, timeout: float = 25.0) -> dict:
        response = self.request(method, params, timeout)
        if "error" in response:
            raise AssertionError(f"unexpected JSON-RPC error for {method}: {response['error']}")
        return response["result"]

    # -- tools --------------------------------------------------------------
    def call(self, name: str, arguments: dict | None = None, timeout: float = 40.0) -> dict:
        """Call a tool and validate the MCP CallToolResult envelope."""
        response = self.request(
            "tools/call", {"name": name, "arguments": arguments if arguments is not None else {}}, timeout
        )
        if "error" in response:
            raise AssertionError(f"tools/call {name} returned JSON-RPC error: {response['error']}")
        result = response["result"]
        assert isinstance(result, dict), result
        content = result.get("content")
        assert isinstance(content, list) and content, f"{name}: content must be a non-empty list"
        assert content[0].get("type") == "text" and isinstance(content[0].get("text"), str), (
            f"{name}: content[0] must be {{type:'text', text:str}}"
        )
        assert isinstance(result.get("structuredContent"), dict), f"{name}: structuredContent must be an object"
        assert isinstance(result.get("isError"), bool), f"{name}: isError must be boolean"
        sc = result["structuredContent"]
        assert sc.get("tool") == name, f"{name}: structuredContent.tool mismatch: {sc.get('tool')!r}"
        if result["isError"]:
            assert sc.get("ok") is False, f"{name}: error result must have ok=false"
            err = sc.get("error")
            assert isinstance(err, dict) and isinstance(err.get("code"), str) and isinstance(err.get("message"), str), (
                f"{name}: error result needs error.code/error.message: {sc}"
            )
            assert err["code"] in content[0]["text"], f"{name}: error text must mention the error code"
        else:
            # Success text must be the pretty-printed structuredContent JSON.
            parsed = json.loads(content[0]["text"])
            assert parsed == sc, f"{name}: content text JSON differs from structuredContent"
        return result

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> int:
        if self._closed:
            return self.proc.returncode if self.proc.returncode is not None else -1
        self._closed = True
        try:
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=30.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            raise AssertionError(
                "MCP server did not exit within 30s after stdin EOF; stderr tail:\n" + self.stderr_text()[-2000:]
            )
        self._stdout_thread.join(timeout=3.0)
        self._stderr_thread.join(timeout=3.0)
        return self.proc.returncode

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


def _assert_valid_schema(test: unittest.TestCase, schema: dict, where: str = "inputSchema") -> None:
    """Structural validation of an inputSchema (no third-party jsonschema available)."""
    allowed_types = {"object", "array", "string", "number", "integer", "boolean", "null"}

    def walk(node, path: str) -> None:
        test.assertIsInstance(node, dict, f"{path}: schema node must be an object")
        json.dumps(node)  # must be JSON serialisable
        if "type" in node:
            node_type = node["type"]
            if isinstance(node_type, list):
                test.assertTrue(node_type, f"{path}: type list must not be empty")
                for item in node_type:
                    test.assertIn(item, allowed_types, f"{path}: bad type {item!r}")
            else:
                test.assertIn(node_type, allowed_types, f"{path}: bad type {node_type!r}")
        for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength"):
            if key in node:
                test.assertIsInstance(node[key], (int, float), f"{path}.{key} must be numeric")
                test.assertNotIsInstance(node[key], bool, f"{path}.{key} must be numeric")
        if "enum" in node:
            test.assertIsInstance(node["enum"], list, f"{path}.enum must be a list")
            test.assertTrue(node["enum"], f"{path}.enum must not be empty")
        if node.get("type") == "object" or "properties" in node:
            props = node.get("properties", {})
            test.assertIsInstance(props, dict, f"{path}.properties must be an object")
            for key, value in props.items():
                test.assertIsInstance(key, str)
                walk(value, f"{path}.properties.{key}")
            required = node.get("required", [])
            test.assertIsInstance(required, list, f"{path}.required must be a list")
            for key in required:
                test.assertIsInstance(key, str)
                test.assertIn(key, props, f"{path}: required field {key!r} is not declared in properties")
            if "additionalProperties" in node:
                test.assertIsInstance(node["additionalProperties"], bool, f"{path}.additionalProperties must be boolean")
        if "items" in node:
            walk(node["items"], f"{path}.items")

    walk(schema, where)
    test.assertEqual(schema.get("type"), "object", f"{where}: tool inputSchema must be an object schema")


def _drop_tmp_root() -> None:
    for _ in range(5):
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
        if not TMP_ROOT.exists():
            return
        time.sleep(0.2)


def _write_synthetic_sine_session(directory: Path, *, active: bool = True) -> None:
    """Create a tiny synthetic sine session compatible with analysis/analyze_sine.py.

    ``active=False`` produces 05_sine rows without the CYCLES_ACTIVE bit, which
    makes the analyzer print "NO ACTIVE CYCLES" and exit 0 without artifacts.
    """
    directory.mkdir(parents=True, exist_ok=True)
    columns = [
        "sample_seq",
        "segment",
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
        "UpperLimits",
        "LowerLimits",
        "UpperSft",
        "LowerSft",
        "BitOut0",
        "Command",
        "Feedback",
        "Output",
        "state_text",
    ]
    t0 = datetime.now(timezone.utc)
    with (directory / "sine_phase_samples.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for index in range(330):
            t = index / 100.0
            in_cycles = 0.1 <= t <= 3.1
            sine = 1500.0 + 1000.0 * math.sin(2.0 * math.pi * (t - 0.1))
            force = sine if in_cycles else 0.0
            displacement = 0.12 * math.sin(2.0 * math.pi * (t - 0.1)) if in_cycles else 0.0
            cycles = int(max(0.0, min(t - 0.1, 3.0)))
            ctrl2 = (0x0400 | 0x0800) if (active and in_cycles) else 0x0800
            stamp = t0 + timedelta(seconds=t)
            writer.writerow(
                [
                    index + 1,
                    "05_sine",
                    stamp.isoformat(),
                    stamp.astimezone().isoformat(),
                    f"{t:.2f}",
                    f"{t:.4f}",
                    f"{force:.4f}",
                    f"{displacement:.5f}",
                    cycles,
                    2448,
                    ctrl2,
                    0,
                    0,
                    3591,
                    2,
                    0,
                    0,
                    0,
                    0,
                    3,
                    f"{force:.4f}",
                    f"{force:.4f}",
                    2.5,
                    "synthetic-test-sample",
                ]
            )
    meta = {
        "sine_mean_N": 1500,
        "sine_amplitude_N": 1000,
        "sine_frequency_Hz": 1.0,
        "sine_cycles_requested": 3,
        "sine_peakctrl": "ONE",
        "sine_ramp_Nps": 100,
        "sine_guard_N": 3800,
        "protect_pos_upper_mm": 1.0,
        "protect_pos_lower_mm": -1.0,
        "protect_load_upper_N": 3000,
        "protect_load_lower_N": -200,
        "cycles_before": 0,
        "cycles_after": 3,
        "cycles_delta": 3,
        "sine_done": True,
        "sine_guard": None,
        "sine_rc": 0,
        "sine_tan": 0,
        "sine_wall_s": 3.3,
        "sine_samples": 330,
        "sine_stopped_by_user": False,
        "sine_shutdown": False,
        "synthetic": True,
    }
    (directory / "sine_meta.json").write_text(json.dumps(meta), encoding="utf-8")


# ---------------------------------------------------------------------------
# Protocol / read-only tools (motion switch disabled)
# ---------------------------------------------------------------------------
class ProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _drop_tmp_root()
        cls.client = McpTestClient(label="protocol")

    @classmethod
    def tearDownClass(cls) -> None:
        code = cls.client.close()
        cls.client.cleanup()
        assert code == 0, f"server exit code {code}; stderr: {cls.client.stderr_text()[-2000:]}"
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    # -- helpers ------------------------------------------------------------
    def test_01_initialize_ping_and_notifications(self) -> None:
        client = self.client
        # ping is allowed even before initialize
        self.assertEqual(client.rpc_result("ping"), {})

        for version in ("2024-11-05", "2025-03-26", "2025-06-18"):
            result = client.rpc_result(
                "initialize",
                {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": "lf5504-unittest", "version": "1.0"},
                },
            )
            self.assertEqual(result["protocolVersion"], version)
            self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
            self.assertEqual(result["serverInfo"], {"name": "lf5504-mcp", "version": "0.1.0"})
            self.assertIsInstance(result["instructions"], str)
            self.assertIn("LF5504_MCP_ENABLE_MOTION", result["instructions"])

        # Unknown / newer / missing requested versions -> latest supported.
        for params in ({"protocolVersion": "1999-01-01"}, {"protocolVersion": "2025-11-25"}, {}):
            result = client.rpc_result("initialize", params)
            self.assertEqual(result["protocolVersion"], "2025-06-18")
            self.assertEqual(result["serverInfo"]["name"], "lf5504-mcp")

        # Notifications produce no response at all: the next stdout line must be
        # the response to the following ping.
        client.notify("notifications/initialized")
        client.notify("notifications/cancelled", {"requestId": 12345, "reason": "test"})
        client.notify("some/unknownNotification", {"x": 1})
        self.assertEqual(client.rpc_result("ping"), {})

        # tools/list works without params and ignores an unknown cursor.
        listing = client.rpc_result("tools/list")
        self.assertEqual(len(listing["tools"]), len(ALL_TOOLS))
        listing2 = client.rpc_result("tools/list", {"cursor": "whatever"})
        self.assertEqual([t["name"] for t in listing2["tools"]], [t["name"] for t in listing["tools"]])

    def test_02_tools_list_schema_and_confirm_rules(self) -> None:
        tools = self.client.rpc_result("tools/list")["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(sorted(names), sorted(ALL_TOOLS))
        self.assertEqual(len(names), len(set(names)), "tool names must be unique")
        by_name = {tool["name"]: tool for tool in tools}
        for tool in tools:
            name = tool["name"]
            self.assertTrue(name.startswith("lf5504_"), name)
            self.assertIsInstance(tool["description"], str)
            self.assertGreater(len(tool["description"]), 20, f"{name}: description too short")
            _assert_valid_schema(self, tool["inputSchema"], f"{name}.inputSchema")
            self.assertIn("annotations", tool)
            self.assertIsInstance(tool["annotations"].get("title"), str)
            for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                self.assertIsInstance(tool["annotations"].get(hint), bool, f"{name}: annotation {hint}")

        for name in CONFIRM_REQUIRED_TOOLS:
            props = by_name[name]["inputSchema"]["properties"]
            self.assertIn("confirm", props, f"{name}: confirm must be declared")
            self.assertEqual(props["confirm"]["type"], "boolean")
            self.assertIn("confirm", by_name[name]["inputSchema"]["required"], f"{name}: confirm must be required")
            self.assertIn("confirm=true", by_name[name]["description"], f"{name}: description must explain confirm")
            self.assertIn("LF5504_MCP_ENABLE_MOTION", by_name[name]["description"])
            self.assertIn("现场", by_name[name]["description"])

        for name in NO_CONFIRM_TOOLS:
            props = by_name[name]["inputSchema"]["properties"]
            self.assertNotIn("confirm", props, f"{name}: read-only tool must not take confirm")
            self.assertNotIn("confirm", by_name[name]["inputSchema"].get("required", []))

        stop_schema = by_name["lf5504_stop_motion"]["inputSchema"]
        self.assertIn("confirm", stop_schema["properties"], "stop_motion accepts an ignored confirm for compatibility")
        self.assertNotIn("confirm", stop_schema.get("required", []), "stop_motion must not require confirm")

        # Spot-check important schemas against docs/DESIGN.md.
        plan = by_name["lf5504_plan_check"]["inputSchema"]
        self.assertEqual(
            set(plan["required"]), {"mean_n", "amplitude_n", "frequency_hz", "cycles", "peak_ctrl", "limits"}
        )
        self.assertEqual(
            set(plan["properties"]["limits"]["required"]),
            {"pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n"},
        )
        self.assertEqual(plan["properties"]["limits"]["properties"]["reaction"]["enum"], ["ACTION", "STATUS"])
        self.assertEqual(plan["properties"]["peak_ctrl"]["enum"], ["ONE", "NONE"])

        sine = by_name["lf5504_start_sine"]["inputSchema"]
        self.assertEqual(
            set(sine["required"]), {"mean_n", "amplitude_n", "frequency_hz", "cycles", "confirm"}
        )
        for key in (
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
        ):
            self.assertIn(key, sine["properties"], f"start_sine missing parameter {key}")
        self.assertEqual(sine["properties"]["peak_ctrl"].get("default"), "ONE")
        self.assertEqual(sine["properties"]["ramp_nps"].get("default"), 100)
        self.assertEqual(sine["properties"]["hold_seconds"].get("default"), 0)
        self.assertEqual(sine["properties"]["guard_s_mm"].get("default"), 5)
        self.assertEqual(sine["properties"]["guard_delta_mm"].get("default"), 3)
        self.assertEqual(sine["properties"]["cycles"]["minimum"], 1)
        self.assertEqual(sine["properties"]["cycles"]["maximum"], 2000)
        self.assertEqual(sine["properties"]["frequency_hz"]["maximum"], 5)

        self.assertEqual(
            set(by_name["lf5504_capture"]["inputSchema"]["required"]), {"seconds"}
        )
        self.assertEqual(
            set(by_name["lf5504_move_zero"]["inputSchema"]["required"]), {"target", "confirm"}
        )
        self.assertEqual(
            set(by_name["lf5504_tare"]["inputSchema"]["required"]), {"sensor", "confirm"}
        )
        self.assertEqual(
            set(by_name["lf5504_set_protect_limits"]["inputSchema"]["required"]),
            {"pos_upper_mm", "pos_lower_mm", "load_upper_n", "load_lower_n", "confirm"},
        )
        self.assertEqual(
            set(by_name["lf5504_analyze_sine"]["inputSchema"]["required"]), {"session_dir"}
        )

    def test_03_environment_tool(self) -> None:
        client = self.client
        result = client.call("lf5504_environment")
        self.assertFalse(result["isError"])
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertIs(sc["ready"], True)
        self.assertIs(sc["mock"], True)
        self.assertIs(sc["motion_enabled"], False)
        self.assertEqual(sc["errors"], [])
        warning_codes = {w["code"] for w in sc["warnings"]}
        self.assertIn("MOTION_DISABLED", warning_codes)
        self.assertIn("MOCK_MODE", warning_codes)
        checks = sc["checks"]
        for key in (
            "python",
            "platform",
            "mode",
            "dope_dir",
            "bridge_exe",
            "workdir",
            "serial_ports",
            "analysis",
            "runtime",
        ):
            self.assertIn(key, checks, f"environment checks missing {key}")
        self.assertIs(checks["mode"]["mock"], True)
        self.assertIs(checks["mode"]["motion_enabled"], False)
        self.assertIs(checks["dope_dir"]["skipped"], True)
        self.assertIs(checks["bridge_exe"]["skipped"], True)
        self.assertIs(checks["runtime"]["bridge_running"], False, "environment must not start the bridge")
        self.assertIsInstance(checks["serial_ports"]["ports"], list)
        self.assertEqual(checks["workdir"]["path"], str(client.workdir))
        # The environment tool itself must not have started the mock bridge.
        self.assertIsNone(checks["runtime"]["ready"])
        # Log goes to LF5504_MCP_LOG, not stdout.
        self.assertTrue(client.log_path.exists(), "LF5504_MCP_LOG file was not created")
        log_text = client.log_path.read_text(encoding="utf-8")
        self.assertIn("启动", log_text)
        self.assertIn("lf5504_environment", log_text)

    def test_04_plan_check_valid_and_contradictory(self) -> None:
        client = self.client
        valid_plan = {
            "mean_n": 1500,
            "amplitude_n": 1000,
            "frequency_hz": 1,
            "cycles": 100,
            "peak_ctrl": "ONE",
            "ramp_nps": 100,
            "limits": {
                "pos_upper_mm": 1.0,
                "pos_lower_mm": -1.0,
                "load_upper_n": 3000,
                "load_lower_n": -200,
                "reaction": "ACTION",
            },
        }
        result = client.call("lf5504_plan_check", valid_plan)
        self.assertFalse(result["isError"], "plan_check reports bad plans via ok/errors, not isError")
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], True, sc["errors"])
        self.assertEqual(sc["errors"], [])
        self.assertEqual(sc["warnings"], [])
        self.assertAlmostEqual(sc["computed"]["waveform_low_n"], 500.0)
        self.assertAlmostEqual(sc["computed"]["waveform_high_n"], 2500.0)
        self.assertAlmostEqual(sc["computed"]["load_upper_required_n"], 2520.0)
        self.assertAlmostEqual(sc["computed"]["load_lower_required_n"], -10.0)
        self.assertAlmostEqual(sc["computed"]["estimated_sine_duration_s"], 100.0)
        self.assertAlmostEqual(sc["computed"]["default_guard_n"], 3800.0)

        # Optional stiffness -> displacement estimate warnings (not errors).
        stiff_plan = dict(valid_plan)
        stiff_plan["stiffness_n_per_mm"] = 1000.0
        sc = client.call("lf5504_plan_check", stiff_plan)["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertEqual(sc["errors"], [])
        self.assertIn("STIFFNESS_POS_UPPER", {w["code"] for w in sc["warnings"]})
        self.assertNotIn("STIFFNESS_POS_LOWER", {w["code"] for w in sc["warnings"]})
        self.assertAlmostEqual(sc["computed"]["displacement_amplitude_mm"], 1.0)
        self.assertAlmostEqual(sc["computed"]["estimated_max_displacement_mm"], 2.5)
        self.assertAlmostEqual(sc["computed"]["estimated_min_displacement_mm"], 0.5)
        self.assertAlmostEqual(sc["computed"]["estimated_peak_abs_displacement_mm"], 2.5)

        # Missing optional reaction -> warning only, still ok.
        no_reaction = json.loads(json.dumps(valid_plan))
        del no_reaction["limits"]["reaction"]
        sc = client.call("lf5504_plan_check", no_reaction)["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertEqual(sc["errors"], [])
        self.assertIn("REACTION_NOT_SPECIFIED", {w["code"] for w in sc["warnings"]})

        # Contradictory plan: lots of errors, still isError=false.
        bad_plan = {
            "mean_n": 1500,
            "amplitude_n": 1500,
            "frequency_hz": 9,
            "cycles": 0,
            "ramp_nps": 900,
            "peak_ctrl": "MAYBE",
            "limits": {
                "pos_upper_mm": 0.5,
                "pos_lower_mm": 0.2,
                "load_upper_n": 2000,
                "load_lower_n": 200,
                "reaction": "STATUS",
            },
        }
        result = client.call("lf5504_plan_check", bad_plan)
        self.assertFalse(result["isError"])
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], False)
        codes = {e["code"] for e in sc["errors"]}
        expected = {
            "PEAK_CTRL_INVALID",
            "FREQUENCY_RANGE",
            "CYCLES_RANGE",
            "RAMP_RANGE",
            "POS_LIMITS_NOT_CROSS_ZERO",
            "LOAD_LIMITS_NOT_CROSS_ZERO",
            "REACTION_NOT_ACTION",
            "LOAD_UPPER_COVERAGE",
            "LOAD_LOWER_COVERAGE",
        }
        self.assertTrue(expected.issubset(codes), f"missing expected error codes: {expected - codes}; got {sorted(codes)}")
        for err in sc["errors"]:
            self.assertIsInstance(err["code"], str)
            self.assertIsInstance(err["message"], str)
            self.assertTrue(err["message"])

        # Force-range and hardware-range rules (mirroring the bridge).
        huge_plan = {
            "mean_n": 45000,
            "amplitude_n": 10000,
            "frequency_hz": 1,
            "cycles": 10,
            "peak_ctrl": "ONE",
            "limits": {
                "pos_upper_mm": 100.0,
                "pos_lower_mm": -100.0,
                "load_upper_n": 60000.0,
                "load_lower_n": -60000.0,
                "reaction": "ACTION",
            },
        }
        sc = client.call("lf5504_plan_check", huge_plan)["structuredContent"]
        codes = {e["code"] for e in sc["errors"]}
        self.assertIs(sc["ok"], False)
        for code in ("FORCE_RANGE", "POS_LIMIT_RANGE", "LOAD_LIMIT_RANGE"):
            self.assertIn(code, codes, f"expected {code} in {sorted(codes)}")
        self.assertIn("DEFAULT_GUARD_RANGE", {w["code"] for w in sc["warnings"]})

        # Missing required fields / bad types are collected as errors, not exceptions.
        sc = client.call("lf5504_plan_check", {"amplitude_n": "lots"})["structuredContent"]
        self.assertIs(sc["ok"], False)
        codes = {e["code"] for e in sc["errors"]}
        self.assertIn("MISSING_REQUIRED", codes)
        self.assertIn("INVALID_NUMBER", codes)

        # Unknown top-level argument is a tool error (the schema forbids extra properties).
        result = client.call("lf5504_plan_check", {**valid_plan, "surprise": 1})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")

    def test_05_jsonrpc_errors_and_stdout_purity(self) -> None:
        client = self.client

        # Unknown method -> -32601, request id echoed.
        msg = client.request("does/notExist", {"x": 1})
        self.assertEqual(msg["error"]["code"], -32601)
        self.assertIn("does/notExist", msg["error"]["message"])

        # Unknown notification -> no response at all.
        client.notify("notifications/whatever", {"y": 2})
        self.assertEqual(client.rpc_result("ping"), {})

        # Unknown tool -> -32602 (structural error, not isError result).
        msg = client.request("tools/call", {"name": "lf5504_does_not_exist", "arguments": {}})
        self.assertEqual(msg["error"]["code"], -32602)
        self.assertIn("lf5504_does_not_exist", msg["error"]["message"])
        msg = client.request("tools/call", {"arguments": {}})
        self.assertEqual(msg["error"]["code"], -32602)
        msg = client.request("tools/call", {"name": "lf5504_status", "arguments": [1, 2]})
        self.assertEqual(msg["error"]["code"], -32602)
        msg = client.request("tools/list", ["not", "an", "object"])
        self.assertEqual(msg["error"]["code"], -32602)

        # arguments: null is treated like "no arguments".
        result = client.request("tools/call", {"name": "lf5504_status", "arguments": None})
        self.assertIn("result", result)
        self.assertFalse(result["result"]["isError"])

        # Parse error -> -32700 with id null.
        client.send_raw('{"jsonrpc": "2.0", "id": 1, "method": "ping"')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32700)
        self.assertIsNone(msg["id"])

        # NaN / Infinity are not valid JSON (RFC 8259) -> parse error.
        client.send_raw('{"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"x": NaN}}')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32700)
        self.assertIsNone(msg["id"])
        client.send_raw('{"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"x": Infinity}}')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32700)

        # Batches are not supported -> -32600 with id null.
        client.send_raw('[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32600)
        self.assertIsNone(msg["id"])

        # Missing method / wrong jsonrpc -> -32600, id echoed when present.
        client.send_raw('{"jsonrpc": "2.0", "id": 777}')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32600)
        self.assertEqual(msg["id"], 777)
        client.send_raw('{"jsonrpc": "1.0", "id": 778, "method": "ping"}')
        msg = client.next_message()
        self.assertEqual(msg["error"]["code"], -32600)
        self.assertEqual(msg["id"], 778)
        # Invalid notification (no id) gets no response.
        client.send_raw('{"jsonrpc": "1.0", "method": "ping"}')
        client.send_raw('not json at all')
        msg = client.next_message()  # response to "not json at all" comes first
        self.assertEqual(msg["error"]["code"], -32700)

        # String ids are echoed correctly.
        client.send_request("ping", rid="abc-123")
        msg = client.expect_response("abc-123")
        self.assertEqual(msg["result"], {})

        # Server is still alive and healthy after all malformed input.
        self.assertEqual(client.rpc_result("ping"), {})
        for message in client.transcript:
            self.assertEqual(message.get("jsonrpc"), "2.0")
            if message.get("id") is not None:
                self.assertTrue("result" in message or "error" in message)

    def test_06_readonly_mock_tools(self) -> None:
        client = self.client
        # --- status auto-connects the mock (still read-only) ---------------
        sc = client.call("lf5504_status")["structuredContent"]
        self.assertIs(sc["mock"], True)
        self.assertIs(sc["drive_on"], False)
        self.assertIs(sc["high_pressure"], False)
        self.assertEqual(sc["active_ctrl"], 0)
        self.assertEqual(sc["active_ctrl_name"], "IDLE")
        self.assertEqual(sc["bridge_state"], "connected")
        self.assertIsInstance(sc["F_N"], (int, float))
        self.assertIsInstance(sc["S_mm"], (int, float))
        self.assertIsNone(sc["sine"])
        self.assertFalse(sc["sine_active"])
        self.assertEqual(sc["limits"]["pos"]["reaction_name"], "STATUS")
        self.assertIn("pos_m", sc["tare"])
        self.assertIn("load_N", sc["tare"])

        # environment now reports the bridge as running (mock, no hardware).
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], True)
        self.assertIs(env_sc["checks"]["runtime"]["ready"]["mock"], True)
        self.assertIs(env_sc["checks"]["runtime"]["ready"]["allow_motion"], False)

        # --- get_protect_limits -------------------------------------------
        sc = client.call("lf5504_get_protect_limits")["structuredContent"]
        limits = sc["limits"]
        self.assertEqual(limits["pos"]["upper_mm"], 165.0)
        self.assertEqual(limits["pos"]["lower_mm"], -165.0)
        self.assertEqual(limits["pos"]["reaction_name"], "STATUS")
        self.assertEqual(limits["load"]["upper_n"], 55000.0)
        self.assertEqual(limits["load"]["lower_n"], -55000.0)

        # --- sine_status before any session: normalised idle --------------
        sc = client.call("lf5504_sine_status")["structuredContent"]
        self.assertEqual(sc["state"], "idle")
        self.assertIs(sc["active"], False)
        self.assertIsNone(sc["session_id"])
        self.assertEqual(sc["target_cycles"], 0)
        self.assertEqual(sc["files"], {"phase_csv": None, "hold_csv": None, "meta_json": None})

        # --- connect (idempotent, no enable) ------------------------------
        sc = client.call("lf5504_connect")["structuredContent"]
        self.assertIs(sc["mock"], True)
        self.assertIs(sc["motion_enabled"], False)
        self.assertEqual(sc["bridge"]["protocol"], "lf5504-bridge/0.1")
        self.assertIs(sc["bridge"]["allow_motion"], False)
        self.assertEqual(sc["status"]["drive_on"], False)
        sc = client.call("lf5504_connect")["structuredContent"]
        self.assertEqual(sc["bridge"]["protocol"], "lf5504-bridge/0.1")

        # --- capture: 100 Hz simulated CSV ---------------------------------
        sc = client.call("lf5504_capture", {"seconds": 1})["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertEqual(sc["samples"], 100)
        capture_file = Path(sc["file"])
        self.assertTrue(capture_file.is_file(), f"capture file missing: {capture_file}")
        self.assertEqual(capture_file.parent, client.workdir)
        self.assertRegex(capture_file.name, r"^capture_\d{8}_\d{6}(_\d+)?\.csv$")
        csv_lines = capture_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(csv_lines), 101)
        self.assertEqual(
            csv_lines[0],
            "sample_seq,host_utc,host_local,host_elapsed_s,api_time_s,F_N,S_mm,Cycles,CtrlState1,"
            "CtrlState2,SafetyState,InSignals,OutSignals,ActiveCtrl,Command,Feedback,Output,state_text",
        )
        self.assertEqual(len(next(csv.reader([csv_lines[1]]))), 18, "mock capture CSV rows use the bridge column set")
        for key in (
            "F_min_N",
            "F_max_N",
            "F_mean_N",
            "S_min_mm",
            "S_max_mm",
            "cycles_first",
            "cycles_last",
        ):
            self.assertIn(key, sc)
        self.assertLessEqual(sc["F_min_N"], sc["F_mean_N"])
        self.assertLessEqual(sc["F_mean_N"], sc["F_max_N"])
        self.assertEqual(sc["cycles_first"], 0)

        # Fractional seconds are accepted (bridge DArg semantics).
        sc = client.call("lf5504_capture", {"seconds": 1.5})["structuredContent"]
        self.assertEqual(sc["samples"], 150)
        self.assertTrue(Path(sc["file"]).is_file())

        # Invalid seconds -> INVALID_ARGUMENT (isError result).
        for bad in (0, 0.5, 61, -1, "1", True):
            result = client.call("lf5504_capture", {"seconds": bad})
            self.assertTrue(result["isError"], f"seconds={bad!r} should be rejected")
            self.assertEqual(result["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")

        # Unknown arguments are rejected for every tool.
        for tool, args in (
            ("lf5504_status", {"foo": 1}),
            ("lf5504_environment", {"verbose": True}),
            ("lf5504_capture", {"seconds": 1, "extra": 2}),
        ):
            result = client.call(tool, args)
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")


class ReadOnlyGateTests(unittest.TestCase):
    """Motion switch disabled: actions are refused before any bridge/action."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = McpTestClient(label="readonly")

    @classmethod
    def tearDownClass(cls) -> None:
        code = cls.client.close()
        cls.client.cleanup()
        assert code == 0, f"server exit code {code}; stderr: {cls.client.stderr_text()[-2000:]}"
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    def _action_calls(self) -> list[tuple[str, dict]]:
        return [
            ("lf5504_power", {"action": "on", "confirm": True}),
            ("lf5504_power", {"action": "off", "confirm": True}),
            ("lf5504_pressure", {"mode": "high", "confirm": True}),
            ("lf5504_move_zero", {"target": "load", "confirm": True}),
            ("lf5504_tare", {"sensor": "pos", "enable": True, "confirm": True}),
            (
                "lf5504_set_protect_limits",
                {
                    "pos_upper_mm": 1.0,
                    "pos_lower_mm": -1.0,
                    "load_upper_n": 3000,
                    "load_lower_n": -200,
                    "reaction": "ACTION",
                    "confirm": True,
                },
            ),
            (
                "lf5504_start_sine",
                {
                    "mean_n": 1500,
                    "amplitude_n": 1000,
                    "frequency_hz": 1,
                    "cycles": 10,
                    "peak_ctrl": "ONE",
                    "confirm": True,
                },
            ),
            ("lf5504_safe_shutdown", {"confirm": True}),
            ("lf5504_disconnect", {"confirm": True}),
        ]

    def test_01_actions_rejected_without_starting_bridge(self) -> None:
        client = self.client
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False)

        for tool, args in self._action_calls():
            result = client.call(tool, args)
            self.assertTrue(result["isError"], f"{tool} must be rejected when motion is disabled")
            sc = result["structuredContent"]
            self.assertEqual(sc["error"]["code"], "MOTION_DISABLED", f"{tool}: {sc['error']}")
            self.assertEqual(sc["error"].get("source"), None)
            text = result["content"][0]["text"]
            self.assertIn("MOTION_DISABLED", text)
            self.assertIn("LF5504_MCP_ENABLE_MOTION", text)
            self.assertIn("只读", text)

        # stop_motion is a safety action without confirm, but the switch still applies.
        result = client.call("lf5504_stop_motion", {})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "MOTION_DISABLED")

        # Motion check comes before the confirm check: still MOTION_DISABLED.
        result = client.call("lf5504_power", {"action": "on"})
        self.assertEqual(result["structuredContent"]["error"]["code"], "MOTION_DISABLED")

        # None of the rejected calls may have started the bridge.
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False, "rejected actions must not start the bridge")
        self.assertIsNone(env_sc["checks"]["runtime"]["ready"])

    def test_02_readonly_flow_after_autoconnect(self) -> None:
        client = self.client
        sc = client.call("lf5504_status")["structuredContent"]
        self.assertIs(sc["drive_on"], False)
        self.assertIs(sc["mock"], True)

        # Actions remain refused even though the mock bridge is now running.
        for tool, args in self._action_calls():
            result = client.call(tool, args)
            self.assertTrue(result["isError"], tool)
            self.assertEqual(result["structuredContent"]["error"]["code"], "MOTION_DISABLED", tool)

        # Read-only tools still work.
        self.assertIs(client.call("lf5504_get_protect_limits")["structuredContent"]["limits"]["pos"]["reaction"], 0)
        self.assertFalse(client.call("lf5504_sine_status")["structuredContent"]["active"])
        self.assertEqual(client.call("lf5504_capture", {"seconds": 1})["structuredContent"]["samples"], 100)
        # Nothing was enabled / changed by the rejected calls.
        sc = client.call("lf5504_status")["structuredContent"]
        self.assertIs(sc["drive_on"], False)
        self.assertIs(sc["high_pressure"], False)
        self.assertEqual(sc["active_ctrl"], 0)

    def test_03_analyze_sine_missing_or_failing_is_nonfatal(self) -> None:
        client = self.client
        empty_dir = client.tmp / "empty_session"
        empty_dir.mkdir()

        result = client.call("lf5504_analyze_sine", {"session_dir": str(empty_dir)})
        self.assertTrue(result["isError"], "an empty session dir cannot produce analysis output")
        sc = result["structuredContent"]
        # The analyzer script is optional: missing script or failing script are
        # both acceptable here, depending on whether analysis/ exists.
        self.assertIn(sc["error"]["code"], ("ANALYZER_MISSING", "ANALYZER_FAILED", "ANALYZER_TIMEOUT"), sc["error"])
        if sc["error"]["code"] == "ANALYZER_MISSING":
            self.assertIn("numpy", sc["error"]["message"] + sc["error"].get("hint", ""))
        if sc["error"]["code"] == "ANALYZER_FAILED":
            details = sc["error"].get("details", {})
            self.assertIn("returncode", details)
            self.assertNotEqual(details["returncode"], 0)

        # Missing directory -> INVALID_ARGUMENT.
        result = client.call("lf5504_analyze_sine", {"session_dir": str(client.tmp / "nope")})
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")
        result = client.call("lf5504_analyze_sine", {})
        self.assertEqual(result["structuredContent"]["error"]["code"], "INVALID_ARGUMENT")

        # The server keeps working after analyzer failures.
        self.assertEqual(client.rpc_result("ping"), {})
        self.assertFalse(client.call("lf5504_status")["isError"])

    def _analyzer_ready(self) -> bool:
        script = REPO_ROOT / "analysis" / "analyze_sine.py"
        if not script.is_file():
            return False
        return importlib.util.find_spec("numpy") is not None and importlib.util.find_spec("PIL") is not None

    def test_04_analyze_sine_synthetic_session(self) -> None:
        if not self._analyzer_ready():
            self.skipTest("analysis/analyze_sine.py or optional numpy/Pillow not available")
        client = self.client
        session = client.tmp / "sine_synthetic_ok"
        _write_synthetic_sine_session(session, active=True)
        result = client.call("lf5504_analyze_sine", {"session_dir": str(session)}, timeout=120.0)
        self.assertFalse(result["isError"], result["structuredContent"].get("error"))
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertEqual(sc["returncode"], 0)
        self.assertIs(sc["analysis_complete"], True)
        self.assertEqual(sc["warnings"], [])
        self.assertIsInstance(sc["summary"], dict, "trailing JSON from analyze_sine.py must be parsed")
        self.assertEqual(sc["summary"]["plan"]["mean_N"], 1500)
        self.assertAlmostEqual(sc["summary"]["fit_feedback"]["amplitude"], 1000.0, delta=80.0)
        self.assertGreaterEqual(sc["summary"]["peak_valley"]["cycles_detected"], 2)
        self.assertIn("ANALYSIS DONE", sc["stdout"])
        for artifact in (
            "sine_analysis.json",
            "sine_analysis.md",
            "sine_cycle_peaks.csv",
            "sine_waveform_force_time.png",
            "sine_position_time.png",
        ):
            self.assertIn(artifact, sc["files"])
            self.assertTrue((session / artifact).is_file(), f"missing analyzer artifact {artifact}")
        self.assertIn("sine_phase_samples.csv", sc["files"], "files lists current session files including inputs")

    def test_05_analyze_sine_incomplete_session_is_explained(self) -> None:
        if not self._analyzer_ready():
            self.skipTest("analysis/analyze_sine.py or optional numpy/Pillow not available")
        client = self.client
        session = client.tmp / "sine_synthetic_inactive"
        _write_synthetic_sine_session(session, active=False)
        result = client.call("lf5504_analyze_sine", {"session_dir": str(session)}, timeout=120.0)
        self.assertFalse(result["isError"], "script exit code 0 -> tool succeeds with analysis_complete=false")
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], True)
        self.assertIs(sc["analysis_complete"], False)
        self.assertIsNone(sc["summary"])
        self.assertIn("ANALYSIS_INCOMPLETE", {w["code"] for w in sc["warnings"]})
        self.assertIn("NO ACTIVE CYCLES", sc["stdout"])
        self.assertNotIn("sine_analysis.json", sc["files"], "no artifacts should be claimed for an incomplete analysis")


# ---------------------------------------------------------------------------
# Motion-enabled mock flow
# ---------------------------------------------------------------------------
class MotionEnabledTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = McpTestClient({"LF5504_MCP_ENABLE_MOTION": "1"}, label="motion")

    @classmethod
    def tearDownClass(cls) -> None:
        code = cls.client.close()
        cls.client.cleanup()
        assert code == 0, f"server exit code {code}; stderr: {cls.client.stderr_text()[-2000:]}"
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    # -- helpers ------------------------------------------------------------
    def ok(self, name: str, args: dict | None = None) -> dict:
        result = self.client.call(name, args or {})
        self.assertFalse(result["isError"], f"{name} unexpectedly failed: {result['structuredContent'].get('error')}")
        sc = result["structuredContent"]
        self.assertIs(sc["ok"], True)
        return sc

    def err(self, name: str, args: dict | None, code: str | None = None) -> dict:
        result = self.client.call(name, args or {})
        self.assertTrue(result["isError"], f"{name} should have failed but returned: {result['structuredContent']}")
        sc = result["structuredContent"]
        if code is not None:
            self.assertEqual(sc["error"]["code"], code, f"{name}: {sc['error']}")
        return sc

    def _prepare_loaded(self, *, mean_n: float = 1500.0, amplitude_n: float = 1000.0) -> None:
        """ON -> HIGH -> load zero -> tare -> ACTION limits; leaves F≈0, ActiveCtrl=LOAD."""
        sc = self.ok("lf5504_power", {"action": "on", "confirm": True})
        self.assertIs(sc["snapshot"]["drive_on"], True)
        sc = self.ok("lf5504_pressure", {"mode": "high", "confirm": True})
        self.assertIs(sc["snapshot"]["high_pressure"], True)
        sc = self.ok("lf5504_move_zero", {"target": "load", "confirm": True})
        self.assertEqual(sc["snapshot"]["active_ctrl"], 2)
        self.assertEqual(sc["snapshot"]["active_ctrl_name"], "LOAD")
        self.assertLessEqual(abs(sc["snapshot"]["F_N"]), 3.0)
        sc = self.ok("lf5504_tare", {"sensor": "pos", "confirm": True})
        self.assertIs(sc["enable"], True, "enable defaults to true when omitted")
        self.assertAlmostEqual(sc["snapshot"]["S_mm"], 0.0, places=6)
        sc = self.ok("lf5504_tare", {"sensor": "load", "enable": True, "confirm": True})
        self.assertAlmostEqual(sc["snapshot"]["F_N"], 0.0, places=6)
        self.assertAlmostEqual(sc["tare"]["load_N"], 0.4, places=6)
        sc = self.ok(
            "lf5504_set_protect_limits",
            {
                "pos_upper_mm": 1.0,
                "pos_lower_mm": -1.0,
                "load_upper_n": 3000,
                "load_lower_n": -200,
                "reaction": "ACTION",
                "confirm": True,
            },
        )
        self.assertEqual(sc["reaction"], "ACTION")
        self.assertEqual(sc["limits"]["pos"]["reaction_name"], "ACTION")
        self.assertEqual(sc["limits"]["load"]["reaction_name"], "ACTION")
        self.assertAlmostEqual(sc["limits"]["pos"]["upper_m"], 0.001)
        self.assertEqual(sc["limits"]["load"]["upper_n"], 3000.0)
        self.assertAlmostEqual(self.ok("lf5504_status")["F_N"], 0.0, places=6)

    def _start_long_sine(self) -> dict:
        return self.ok(
            "lf5504_start_sine",
            {
                "mean_n": 1500,
                "amplitude_n": 1000,
                "frequency_hz": 1,
                "cycles": 100,
                "peak_ctrl": "ONE",
                "ramp_nps": 100,
                "hold_seconds": 0,
                "confirm": True,
            },
        )

    # -- tests --------------------------------------------------------------
    def test_01_confirmation_and_motion_gates(self) -> None:
        client = self.client
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["motion_enabled"], True)
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False)
        self.assertNotIn("MOTION_DISABLED", {w["code"] for w in env_sc["warnings"]})

        # Safety tools before any bridge exists: stop_motion refuses to auto-start.
        self.err("lf5504_stop_motion", {}, "NOT_CONNECTED")
        sc = self.ok("lf5504_safe_shutdown", {"confirm": True})
        self.assertIs(sc["already_safe"], True)
        self.assertIs(sc["shutdown_requested"], False)
        sc = self.ok("lf5504_disconnect", {"confirm": True})
        self.assertIs(sc["disconnected"], True)
        self.assertIs(sc["already_disconnected"], True)
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False)

        # Missing / false / non-boolean confirm -> CONFIRM_REQUIRED, no bridge start.
        for args in ({"action": "on"}, {"action": "on", "confirm": False}, {"action": "on", "confirm": "true"}, {"action": "on", "confirm": 1}):
            sc = self.err("lf5504_power", args, "CONFIRM_REQUIRED")
            self.assertIn("现场", sc["error"].get("hint", ""))
        for tool, args in (
            ("lf5504_pressure", {"mode": "high"}),
            ("lf5504_move_zero", {"target": "load"}),
            ("lf5504_tare", {"sensor": "pos"}),
            ("lf5504_set_protect_limits", {"pos_upper_mm": 1, "pos_lower_mm": -1, "load_upper_n": 3000, "load_lower_n": -200}),
            ("lf5504_start_sine", {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1}),
            ("lf5504_safe_shutdown", {}),
            ("lf5504_disconnect", {}),
        ):
            self.err(tool, args, "CONFIRM_REQUIRED")
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False, "gate rejections must not start the bridge")

        # Parameter validation happens before the bridge is started, too.
        self.err("lf5504_power", {"action": "bogus", "confirm": True}, "INVALID_ARGUMENT")
        self.err("lf5504_pressure", {"mode": "medium", "confirm": True}, "INVALID_ARGUMENT")
        self.err("lf5504_power", {"action": "on", "confirm": True, "extra": 1}, "INVALID_ARGUMENT")
        self.err("lf5504_start_sine", {"amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "confirm": True}, "INVALID_ARGUMENT")
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 6, "cycles": 1, "confirm": True},
            "INVALID_ARGUMENT",
        )
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 0, "confirm": True},
            "INVALID_ARGUMENT",
        )
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "ramp_nps": 600, "confirm": True},
            "INVALID_ARGUMENT",
        )
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "hold_seconds": 4000, "confirm": True},
            "INVALID_ARGUMENT",
        )
        # guard_n must exceed |mean|+amplitude+20 and be <= 60000.
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "guard_n": 500, "confirm": True},
            "INVALID_ARGUMENT",
        )
        self.err(
            "lf5504_start_sine",
            {"mean_n": 0, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "guard_n": 60001, "confirm": True},
            "INVALID_ARGUMENT",
        )
        # |mean| + amplitude <= 50000 N
        self.err(
            "lf5504_start_sine",
            {"mean_n": 45000, "amplitude_n": 10000, "frequency_hz": 1, "cycles": 1, "guard_n": 56000, "confirm": True},
            "INVALID_ARGUMENT",
        )
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False, "invalid parameters must not start the bridge")

        # move_zero target-specific ranges and unknown params.
        self.err("lf5504_move_zero", {"target": "load", "speed": 501, "confirm": True}, "INVALID_ARGUMENT")
        self.err("lf5504_move_zero", {"target": "position", "speed": 6001, "confirm": True}, "INVALID_ARGUMENT")
        self.err("lf5504_move_zero", {"target": "load", "timeout_s": 301, "confirm": True}, "INVALID_ARGUMENT")
        self.err("lf5504_move_zero", {"target": "nowhere", "confirm": True}, "INVALID_ARGUMENT")

        # set_protect_limits static validation (before any bridge start).
        base_limits = {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION", "confirm": True}
        self.err("lf5504_set_protect_limits", {**base_limits, "load_lower_n": 200}, "INVALID_ARGUMENT")
        self.err("lf5504_set_protect_limits", {**base_limits, "load_upper_n": 3000, "load_lower_n": 100}, "INVALID_ARGUMENT")
        self.err("lf5504_set_protect_limits", {**base_limits, "pos_upper_mm": 80.0}, "INVALID_ARGUMENT")
        self.err("lf5504_set_protect_limits", {**base_limits, "pos_upper_mm": -1.0, "pos_lower_mm": 1.0}, "INVALID_ARGUMENT")
        self.err("lf5504_set_protect_limits", {**base_limits, "load_upper_n": 56000.0}, "INVALID_ARGUMENT")
        self.err("lf5504_set_protect_limits", {**base_limits, "reaction": "MAYBE"}, "INVALID_ARGUMENT")
        env_sc = client.call("lf5504_environment")["structuredContent"]
        self.assertIs(env_sc["checks"]["runtime"]["bridge_running"], False)

        # status auto-connects; power on / off round trip.
        sc = self.ok("lf5504_status")
        self.assertIs(sc["mock"], True)
        self.assertIs(sc["drive_on"], False)
        sc = self.ok("lf5504_power", {"action": "on", "confirm": True})
        self.assertIs(sc["snapshot"]["drive_on"], True)
        sc = self.ok("lf5504_power", {"action": "on", "confirm": True})
        self.assertIs(sc["already_on"], True)
        sc = self.ok("lf5504_power", {"action": "off", "confirm": True})
        self.assertIs(sc["snapshot"]["drive_on"], False)
        sc = self.ok("lf5504_power", {"action": "off", "confirm": True})
        self.assertIs(sc["already_off"], True)

    def test_02_full_mock_flow_and_stop(self) -> None:
        client = self.client
        self._prepare_loaded()
        st = self.ok("lf5504_status")
        self.assertEqual(st["active_ctrl"], 2)
        self.assertAlmostEqual(st["F_N"], 0.0, places=6)
        self.assertAlmostEqual(st["S_mm"], 0.0, places=6)

        # Limits default reaction is ACTION when omitted from the tool call.
        # start_sine requires ACTION limits -> with the current STATUS defaults
        # (fresh mock) it must be refused; here limits are already ACTION, so
        # first verify the STATE preconditions via a fresh bridge in test_04.

        # Start a long-running sine (100 cycles @ 1 Hz = 100 s simulated).
        sc = self._start_long_sine()
        session_id = sc["session_id"]
        session_dir = Path(sc["session_dir"])
        self.assertTrue(session_id.startswith("sine_"), session_id)
        self.assertEqual(sc["state"], "sine_running")
        self.assertTrue(session_dir.is_dir(), f"session dir not created: {session_dir}")
        self.assertEqual(session_dir.parent, client.workdir)
        params = sc["params"]
        self.assertAlmostEqual(params["mean_n"], 1500.0)
        self.assertAlmostEqual(params["amplitude_n"], 1000.0)
        self.assertAlmostEqual(params["frequency_hz"], 1.0)
        self.assertEqual(params["cycles"], 100)
        self.assertEqual(params["peak_ctrl"], "ONE")
        self.assertAlmostEqual(params["ramp_nps"], 100.0)
        self.assertAlmostEqual(params["destination_n"], 0.0)
        self.assertAlmostEqual(params["hold_seconds"], 0.0)
        self.assertAlmostEqual(params["guard_n"], 3800.0)  # max(1500 + 2.2*1000 + 100, 3200)
        self.assertAlmostEqual(params["guard_s_mm"], 5.0)
        self.assertAlmostEqual(params["guard_delta_mm"], 3.0)
        meta_path = session_dir / "sine_meta.json"
        self.assertTrue(meta_path.is_file(), "mock session should create sine_meta.json")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertIs(meta["mock"], True)
        self.assertEqual(meta["sine_cycles_requested"], 100)

        # sine_status / status share the running state.
        ss = self.ok("lf5504_sine_status")
        self.assertEqual(ss["session_id"], session_id)
        self.assertEqual(ss["state"], "sine_running")
        self.assertIs(ss["active"], True)
        self.assertEqual(ss["target_cycles"], 100)
        self.assertGreaterEqual(ss["cycles_observed"], 0)
        self.assertEqual(Path(ss["session_dir"]), session_dir)
        self.assertEqual(Path(ss["files"]["meta_json"]), meta_path)
        self.assertIsNone(ss["files"]["phase_csv"])
        st = self.ok("lf5504_status")
        self.assertIs(st["sine_active"], True)
        self.assertEqual(st["bridge_state"], "sine")
        self.assertEqual(st["sine"]["session_id"], session_id)
        self.assertIs(st["drive_on"], True)
        self.assertIs(st["high_pressure"], True)

        # While the sine runs only status/sine_status/stop_motion/safe_shutdown
        # (plus read-only get_limits) are accepted; everything else -> BUSY.
        self.err("lf5504_capture", {"seconds": 1}, "BUSY")
        self.err("lf5504_tare", {"sensor": "pos", "confirm": True}, "BUSY")
        self.err("lf5504_move_zero", {"target": "load", "confirm": True}, "BUSY")
        self.err(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION", "confirm": True},
            "BUSY",
        )
        self.err(
            "lf5504_start_sine",
            {"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 1, "confirm": True},
            "BUSY",
        )
        self.err("lf5504_power", {"action": "off", "confirm": True}, "BUSY")
        self.err("lf5504_pressure", {"mode": "low", "confirm": True}, "BUSY")
        self.err("lf5504_disconnect", {"confirm": True}, "BUSY")
        # Read-only limits still work and return cached/current limits.
        limits = self.ok("lf5504_get_protect_limits")["limits"]
        self.assertEqual(limits["pos"]["reaction_name"], "ACTION")
        self.assertEqual(limits["load"]["upper_n"], 3000.0)

        # stop_motion needs no confirm.
        sc = self.ok("lf5504_stop_motion", {})
        self.assertIs(sc["stop_requested"], True)
        self.assertIs(sc["sine_active"], False)
        self.assertEqual(sc["state"], "stopped_holding")
        ss = self.ok("lf5504_sine_status")
        self.assertEqual(ss["state"], "stopped_holding")
        self.assertIs(ss["active"], False)
        self.assertIs(ss["stop_requested"], True)
        self.assertIs(ss["shutdown_requested"], False)
        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], True, "stop_motion keeps ON")
        self.assertIs(st["high_pressure"], True, "stop_motion keeps HIGH")
        self.assertFalse(st["sine_active"])
        self.assertEqual(st["sine"]["state"], "stopped_holding")

        # Stopped-holding allows normal commands again: move_zero load then safe_shutdown.
        sc = self.ok("lf5504_move_zero", {"target": "load", "confirm": True})
        self.assertLessEqual(abs(sc["snapshot"]["F_N"]), 3.0)
        self.assertEqual(sc["target"], "load")
        for key in ("F_N", "S_mm", "elapsed_s", "snapshot"):
            self.assertIn(key, sc)
        sc = self.ok("lf5504_safe_shutdown", {"confirm": True})
        self.assertIs(sc["shutdown_requested"], True)
        self.assertIs(sc["snapshot"]["drive_on"], False)
        self.assertIs(sc["snapshot"]["high_pressure"], False)
        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], False)
        self.assertIs(st["high_pressure"], False)
        self.assertEqual(st["active_ctrl"], 0)
        # Like the real bridge, the last sine summary keeps stopped_holding.
        self.assertEqual(st["sine"]["state"], "stopped_holding")

        # disconnect -> shutdown -> bridge process ends.
        sc = self.ok("lf5504_disconnect", {"confirm": True})
        self.assertIs(sc["disconnected"], True)
        self.assertIs(sc["bye"], True)
        # Next read-only call lazily reconnects a fresh mock bridge.
        st = self.ok("lf5504_status")
        self.assertIs(st["mock"], True)
        self.assertIs(st["drive_on"], False)
        self.assertIsNone(st["sine"])
        ss = self.ok("lf5504_sine_status")
        self.assertEqual(ss["state"], "idle")
        self.assertIs(ss["active"], False)

    def test_03_disconnect_busy_and_safe_shutdown_while_running(self) -> None:
        self._prepare_loaded()
        sc = self._start_long_sine()
        session_id = sc["session_id"]

        # disconnect during a running sine -> BUSY, connection kept.
        sc = self.err("lf5504_disconnect", {"confirm": True}, "BUSY")
        self.assertIn("lf5504_stop_motion", sc["error"].get("hint", ""))
        self.assertTrue(self.ok("lf5504_sine_status")["active"])

        # safe_shutdown while running: mock stops synchronously -> state shutdown.
        sc = self.ok("lf5504_safe_shutdown", {"confirm": True})
        self.assertIs(sc["shutdown_requested"], True)
        self.assertIs(sc["sine_active"], False)
        self.assertEqual(sc["state"], "shutdown")
        self.assertEqual(sc["session_id"], session_id)
        self.assertIs(sc["snapshot"]["drive_on"], False)
        self.assertIs(sc["snapshot"]["high_pressure"], False)
        ss = self.ok("lf5504_sine_status")
        self.assertEqual(ss["state"], "shutdown")
        self.assertIs(ss["active"], False)
        self.assertIs(ss["shutdown_requested"], True)
        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], False)
        self.assertIs(st["high_pressure"], False)
        self.assertEqual(st["sine"]["state"], "shutdown")
        meta = json.loads(Path(ss["files"]["meta_json"]).read_text(encoding="utf-8"))
        self.assertIs(meta["sine_shutdown"], True)
        self.assertEqual(meta["sine_state"], "shutdown")

        # Now disconnect succeeds and ends the bridge "process".
        sc = self.ok("lf5504_disconnect", {"confirm": True})
        self.assertIs(sc["disconnected"], True)
        self.assertIs(sc["bye"], True)

    def test_04_parameter_preconditions_on_fresh_bridge(self) -> None:
        """Fresh mock bridge: default limits are STATUS, so start_sine is refused
        until ACTION limits are set; other preconditions are checked in order."""
        # Fresh bridge (previous test ended with disconnect).
        sc = self.ok("lf5504_power", {"action": "on", "confirm": True})
        self.assertIs(sc["snapshot"]["drive_on"], True)
        # high pressure before ON -> mock PRECONDITION path is covered after off/on.
        self.ok("lf5504_pressure", {"mode": "high", "confirm": True})
        self.ok("lf5504_move_zero", {"target": "load", "confirm": True})
        sine_args = {
            "mean_n": 1500,
            "amplitude_n": 1000,
            "frequency_hz": 1,
            "cycles": 2,
            "peak_ctrl": "ONE",
            "confirm": True,
        }
        # Default limits: reaction STATUS -> PRECONDITION mentioning ACTION.
        sc = self.err("lf5504_start_sine", sine_args, "PRECONDITION")
        self.assertIn("ACTION", sc["error"]["message"])
        self.assertEqual(self.ok("lf5504_get_protect_limits")["limits"]["pos"]["reaction_name"], "STATUS")

        # Set limits with reaction=ACTION and coverage too small for 1500±1000:
        # load upper 2000 <= 2520 -> mock PRECONDITION (start_sine).
        self.ok(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 2000, "load_lower_n": -200, "reaction": "ACTION", "confirm": True},
        )
        sc = self.err("lf5504_start_sine", sine_args, "PRECONDITION")
        self.assertIn("载荷上限", sc["error"]["message"])
        # Restore enough coverage (reaction omitted -> default ACTION).
        self.ok(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "confirm": True},
        )
        # destination_n outside limits -> PRECONDITION.
        sc = self.err("lf5504_start_sine", {**sine_args, "destination_n": 2998.0}, "PRECONDITION")
        self.assertIn("destination_n", sc["error"]["message"])
        # coverage lower bound: load_lower must be < min(0, mean-amp) - 10 = -10
        self.ok(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -5, "reaction": "ACTION", "confirm": True},
        )
        sc = self.err("lf5504_start_sine", sine_args, "PRECONDITION")
        self.assertIn("载荷下限", sc["error"]["message"])
        # Current reading must be inside the new limits (mock PRECONDITION).
        sc = self.err(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 0.01, "pos_lower_mm": -0.01, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION", "confirm": True},
            "PRECONDITION",
        )
        # Clean up: restore proper limits, then safe_shutdown + disconnect.
        self.ok(
            "lf5504_set_protect_limits",
            {"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION", "confirm": True},
        )
        self.ok("lf5504_safe_shutdown", {"confirm": True})
        self.ok("lf5504_disconnect", {"confirm": True})

    def test_05_normal_completion_and_metadata(self) -> None:
        self._prepare_loaded()
        sc = self.ok(
            "lf5504_start_sine",
            {
                "mean_n": 1500,
                "amplitude_n": 1000,
                "frequency_hz": 5,
                "cycles": 1,
                "peak_ctrl": "ONE",
                "confirm": True,
            },
        )
        session_id = sc["session_id"]
        deadline = time.monotonic() + 10.0
        ss = self.ok("lf5504_sine_status")
        while ss["active"] and time.monotonic() < deadline:
            time.sleep(0.05)
            ss = self.ok("lf5504_sine_status")
        self.assertFalse(ss["active"], f"sine did not finish within 10 s: {ss}")
        self.assertEqual(ss["session_id"], session_id)
        self.assertEqual(ss["state"], "sine_complete")
        self.assertEqual(ss["target_cycles"], 1)
        self.assertEqual(ss["cycles_observed"], 1)
        self.assertIs(ss["stop_requested"], False)
        self.assertIs(ss["shutdown_requested"], False)
        meta_path = Path(ss["files"]["meta_json"])
        self.assertTrue(meta_path.is_file())
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertIs(meta["sine_done"], True)
        self.assertEqual(meta["sine_state"], "sine_complete")
        self.assertEqual(meta["sine_cycles_requested"], 1)
        self.assertEqual(meta["cycles_delta"], 1)
        self.assertIs(meta["mock"], True)

        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], False, "normal completion ends with LOW -> OFF")
        self.assertIs(st["high_pressure"], False)
        self.assertFalse(st["sine_active"])
        self.assertEqual(st["sine"]["state"], "sine_complete")
        self.assertEqual(st["bridge_state"], "connected")
        self.ok("lf5504_disconnect", {"confirm": True})

    def test_06_hold_then_safe_shutdown(self) -> None:
        self._prepare_loaded()
        sc = self.ok(
            "lf5504_start_sine",
            {
                "mean_n": 1500,
                "amplitude_n": 1000,
                "frequency_hz": 5,
                "cycles": 1,
                "peak_ctrl": "ONE",
                "hold_seconds": 5.0,
                "confirm": True,
            },
        )
        self.assertEqual(sc["params"]["hold_seconds"], 5.0)
        deadline = time.monotonic() + 8.0
        ss = self.ok("lf5504_sine_status")
        while ss["state"] != "sine_holding" and time.monotonic() < deadline:
            time.sleep(0.05)
            ss = self.ok("lf5504_sine_status")
        if ss["state"] != "sine_holding":
            self.fail(f"expected sine_holding during hold_seconds, got: {ss}")
        self.assertIs(ss["active"], True)
        self.assertEqual(ss["cycles_observed"], 1)
        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], True, "holding keeps drive ON")
        self.assertIs(st["high_pressure"], True, "holding keeps HIGH")
        self.assertEqual(st["sine"]["state"], "sine_holding")

        # safe_shutdown during hold -> shutdown, LOW -> OFF.
        sc = self.ok("lf5504_safe_shutdown", {"confirm": True})
        self.assertIs(sc["shutdown_requested"], True)
        ss = self.ok("lf5504_sine_status")
        self.assertEqual(ss["state"], "shutdown")
        self.assertIs(ss["active"], False)
        self.assertIs(ss["shutdown_requested"], True)
        st = self.ok("lf5504_status")
        self.assertIs(st["drive_on"], False)
        self.assertIs(st["high_pressure"], False)
        self.ok("lf5504_disconnect", {"confirm": True})


if __name__ == "__main__":
    unittest.main(verbosity=2)
