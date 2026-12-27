#!/usr/bin/env python3
"""Tests for the real-mode subprocess bridge client using a fake bridge.

A tiny Python "fake bridge" (``tests/fake_bridge.py``) speaks the line-oriented
DoPEBridge protocol and is launched through a generated ``.cmd`` wrapper via
``LF5504_BRIDGE_EXE``.  This exercises the actual :class:`BridgeClient`
subprocess/reader-thread/request-matching code paths without DoPE, DLLs or any
hardware.  The built-in mock bridge is covered by ``test_mcp_protocol.py`` and
``test_units.py``.

Run with::

    python -m unittest discover -s lf5504-mcp/server/tests -v
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
SERVER_DIR = TESTS_DIR.parent
REPO_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from lf5504_mcp.bridge_client import BridgeClient, BridgeClientBase, create_bridge_client  # noqa: E402
from lf5504_mcp.config import ServerConfig  # noqa: E402
from lf5504_mcp.errors import BridgeError  # noqa: E402
from lf5504_mcp.mock_bridge import MockBridgeClient  # noqa: E402

# Per-module, per-process temp root: never shared with the other test modules, so
# concurrent test runs cannot delete each other's fake-bridge launchers/markers.
TMP_ROOT = TESTS_DIR / f"_tmp_bridge_client_{os.getpid()}_{uuid.uuid4().hex[:8]}"
FAKE_SCRIPT = TESTS_DIR / "fake_bridge.py"

_LOGGER = logging.getLogger("lf5504_mcp.tests.bridge_client")
_LOGGER.addHandler(logging.NullHandler())
_LOGGER.propagate = False
_LOGGER.setLevel(logging.CRITICAL)


def _make_wrapper(directory: Path) -> Path:
    """Create a .cmd launcher for fake_bridge.py (Windows only).

    The batch file embeds the workspace path (which may contain non-ASCII
    characters such as Chinese), so it is written in the system ANSI code page
    (``mbcs``) which cmd.exe uses to read batch files.
    """
    wrapper = directory / "fake_bridge.cmd"
    text = f'@echo off\r\n"{sys.executable}" "{FAKE_SCRIPT}" %*\r\n'
    try:
        data = text.encode("mbcs")
    except (LookupError, UnicodeEncodeError):  # pragma: no cover - non-Chinese Windows
        data = text.encode("utf-8")
    wrapper.write_bytes(data)
    return wrapper


@unittest.skipUnless(os.name == "nt", "the fake bridge launcher is a Windows .cmd file")
class BridgeClientTests(unittest.TestCase):
    def setUp(self) -> None:
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.tmp = TMP_ROOT / f"bridge_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.wrapper = _make_wrapper(self.tmp)
        self.workdir = self.tmp / "sessions"
        self.dope_dir = self.tmp / "dope"
        self.dope_dir.mkdir()
        self.clients: list[BridgeClientBase] = []

    def tearDown(self) -> None:
        for client in self.clients:
            try:
                client.close()
            except Exception:
                pass
        time.sleep(0.1)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ------------------------------------------------------------
    def make_client(
        self, *, motion: bool = True, dope_dir: str | None = "default", bridge_exe: str | None = "default"
    ) -> BridgeClient:
        env = {
            "LF5504_MOCK": "",
            "LF5504_MCP_ENABLE_MOTION": "1" if motion else "",
            "LF5504_WORKDIR": str(self.workdir),
            "LF5504_DOPE_DIR": str(self.dope_dir) if dope_dir == "default" else (dope_dir or ""),
            "LF5504_BRIDGE_EXE": str(self.wrapper) if bridge_exe == "default" else (bridge_exe or ""),
        }
        config = ServerConfig.from_env(env, repo_root=REPO_ROOT)
        self.assertFalse(config.mock)
        self.assertIsInstance(create_bridge_client(config, _LOGGER), BridgeClient)
        client = BridgeClient(config, _LOGGER)
        self.clients.append(client)
        return client

    # -- tests --------------------------------------------------------------
    def test_startup_ready_id_matching_and_error_mapping(self) -> None:
        client = self.make_client(motion=True)
        self.assertFalse(client.is_running)
        self.assertIsNone(client.ready_info)
        with self.assertRaises(BridgeError) as ctx:
            client.request("ping", timeout=5)
        self.assertEqual(ctx.exception.code, "NOT_CONNECTED")
        self.assertEqual(ctx.exception.source, "server")

        ready = client.ensure_started()
        self.assertEqual(ready["event"], "ready")
        self.assertEqual(ready["protocol"], "lf5504-bridge/0.1")
        self.assertEqual(ready["version"], "0.1.0-fake")
        self.assertIs(ready["allow_motion"], True, "--allow-motion must be passed when motion is enabled")
        self.assertEqual(ready["out"], str(self.workdir))
        self.assertTrue(client.is_running)
        self.assertFalse(client.has_exited)
        self.assertEqual(client.ready_info["version"], "0.1.0-fake")

        # The fake bridge emits an event line before each ping response; the
        # reader must skip events and match the numeric id.
        ping = client.request("ping", timeout=5)
        self.assertIs(ping["pong"], True)
        self.assertEqual(ping["version"], "0.1.0-fake")

        echo = client.request("echo", {"a": [1, 2], "text": "中文", "nested": {"x": 1.5}}, timeout=5)
        self.assertEqual(echo["echo"], {"a": [1, 2], "text": "中文", "nested": {"x": 1.5}})
        status = client.request("status", timeout=5)
        self.assertIs(status["drive_on"], False)
        self.assertEqual(status["request_args"], {})

        # result: null -> {}
        self.assertEqual(client.request("null_result", timeout=5), {})

        # Bridge error envelope -> BridgeError preserving code/message/extras.
        with self.assertRaises(BridgeError) as ctx:
            client.request("fail", timeout=5)
        err = ctx.exception
        self.assertEqual(err.code, "PRECONDITION")
        self.assertIn("simulated precondition failure", err.message)
        self.assertEqual(err.source, "bridge")
        self.assertEqual(err.details, {"extra": 42})

        # ensure_started is idempotent (reuses the live process).
        self.assertEqual(client.ensure_started()["version"], "0.1.0-fake")
        self.assertEqual(client.request("ping", timeout=5)["pong"], True)

    def test_request_timeout_then_recovery(self) -> None:
        client = self.make_client()
        client.ensure_started()
        started = time.monotonic()
        with self.assertRaises(BridgeError) as ctx:
            client.request("slow", timeout=0.2)
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.assertEqual(ctx.exception.source, "server")
        self.assertLess(elapsed, 1.5, "request timeout should fire promptly")
        # The late response for the timed-out id must be ignored; the next
        # request must still be matched correctly.
        ping = client.request("ping", timeout=5)
        self.assertIs(ping["pong"], True)
        time.sleep(0.9)
        ping = client.request("ping", timeout=5)
        self.assertIs(ping["pong"], True)
        self.assertIs(client.is_running, True)

    def test_startup_error_and_premature_exit(self) -> None:
        with mock.patch.dict(os.environ, {"FAKE_BRIDGE_MODE": "startup_error"}):
            client = self.make_client()
            with self.assertRaises(BridgeError) as ctx:
                client.ensure_started()
            self.assertEqual(ctx.exception.code, "BRIDGE_START_FAILED")
            self.assertIn("simulated startup failure", ctx.exception.message)
            self.assertFalse(client.is_running)
            self.assertIsNone(client.ready_info)

        with mock.patch.dict(os.environ, {"FAKE_BRIDGE_MODE": "exit_before_ready"}):
            client2 = self.make_client()
            with self.assertRaises(BridgeError) as ctx:
                client2.ensure_started()
            self.assertEqual(ctx.exception.code, "BRIDGE_START_FAILED")
            self.assertIn("退出码 5", ctx.exception.message)
            self.assertFalse(client2.is_running)

        # The same client can start normally once the environment is healthy.
        ready = client2.ensure_started()
        self.assertEqual(ready["version"], "0.1.0-fake")
        self.assertIs(client2.request("ping", timeout=5)["pong"], True)

    def test_child_exit_detection_and_explicit_reconnect(self) -> None:
        client = self.make_client()
        client.ensure_started()
        with self.assertRaises(BridgeError) as ctx:
            client.request("die", timeout=10)
        self.assertEqual(ctx.exception.code, "BRIDGE_EXITED")
        self.assertIn("退出码 7", ctx.exception.message)
        self.assertNotEqual(ctx.exception.source, "bridge")

        # A dead bridge is never silently restarted by request/ensure_started.
        with self.assertRaises(BridgeError) as ctx:
            client.request("ping", timeout=5)
        self.assertEqual(ctx.exception.code, "BRIDGE_EXITED")
        with self.assertRaises(BridgeError) as ctx:
            client.ensure_started()
        self.assertEqual(ctx.exception.code, "BRIDGE_EXITED")
        self.assertIn("lf5504_connect", ctx.exception.message)
        self.assertTrue(client.has_exited)
        self.assertFalse(client.is_running)

        # Explicit reconnect (what lf5504_connect does) starts a fresh process.
        ready = client.ensure_started(reconnect=True)
        self.assertEqual(ready["version"], "0.1.0-fake")
        self.assertTrue(client.is_running)
        self.assertIs(client.request("ping", timeout=5)["pong"], True)

    def test_graceful_shutdown_close_and_busy_cleanup(self) -> None:
        # 1) shutdown() sends the bridge shutdown command; fake exits cleanly.
        client = self.make_client()
        client.ensure_started()
        result = client.shutdown(timeout=10)
        self.assertEqual(result, {"bye": True})
        self.assertFalse(client.is_running)
        self.assertTrue((self.workdir / "fake_bridge_shutdown.marker").exists())
        self.assertFalse((self.workdir / "fake_bridge_eof.marker").exists())
        with self.assertRaises(BridgeError) as ctx:
            client.shutdown()
        self.assertEqual(ctx.exception.code, "NOT_CONNECTED")

        # 2) close() also prefers the graceful shutdown command.
        shutdown_marker = self.workdir / "fake_bridge_shutdown.marker"
        shutdown_marker.unlink()
        client2 = self.make_client()
        client2.ensure_started()
        client2.close()
        client2.close()  # idempotent
        self.assertTrue(shutdown_marker.exists(), "close() should use the shutdown command")
        self.assertFalse(client2.is_running)

        # 3) BUSY during shutdown: close() requests safe_shutdown and then
        # closes stdin (the bridge's EOF safety path writes the eof marker).
        eof_marker = self.workdir / "fake_bridge_eof.marker"
        if eof_marker.exists():
            eof_marker.unlink()
        shutdown_marker.unlink()
        client3 = self.make_client()
        client3.ensure_started()
        self.assertIs(client3.request("busy", timeout=5)["busy"], True)
        with self.assertRaises(BridgeError) as ctx:
            client3.shutdown(timeout=5)
        self.assertEqual(ctx.exception.code, "BUSY", "BUSY must be surfaced and keep the connection")
        self.assertTrue(client3.is_running)
        client3.close()
        self.assertTrue(eof_marker.exists(), "close() should fall back to stdin EOF after BUSY")
        self.assertFalse(client3.is_running)

    def test_motion_disabled_omits_allow_motion_flag(self) -> None:
        client = self.make_client(motion=False)
        ready = client.ensure_started()
        self.assertIs(ready["allow_motion"], False, "read-only mode must not pass --allow-motion")
        self.assertEqual(client.ready_info["version"], "0.1.0-fake")
        client.close()

    def test_missing_dope_dir_and_missing_exe(self) -> None:
        client = self.make_client(dope_dir=None)
        with self.assertRaises(BridgeError) as ctx:
            client.ensure_started()
        self.assertEqual(ctx.exception.code, "CONFIG_ERROR")
        self.assertIn("LF5504_DOPE_DIR", ctx.exception.message)
        self.assertFalse(client.is_running)

        client2 = self.make_client(bridge_exe=str(self.tmp / "does_not_exist.exe"))
        with self.assertRaises(BridgeError) as ctx:
            client2.ensure_started()
        self.assertEqual(ctx.exception.code, "BRIDGE_NOT_FOUND")
        self.assertIn("LF5504_BRIDGE_EXE", ctx.exception.message)
        self.assertFalse(client2.is_running)

        client3 = self.make_client(dope_dir=str(self.tmp / "no_such_dope_dir"))
        with self.assertRaises(BridgeError) as ctx:
            client3.ensure_started()
        self.assertEqual(ctx.exception.code, "CONFIG_ERROR")

    def test_working_directory_is_created_and_bridge_receives_args(self) -> None:
        self.assertFalse(self.workdir.exists())
        client = self.make_client()
        ready = client.ensure_started()
        self.assertEqual(ready["out"], str(self.workdir))
        self.assertTrue(self.workdir.is_dir(), "workdir must be created before launching the bridge")
        self.assertEqual(ready["allow_motion"], True)


class FactoryTests(unittest.TestCase):
    def test_factory_selects_mock_or_real(self) -> None:
        config = ServerConfig.from_env({"LF5504_MOCK": "1"}, repo_root=REPO_ROOT)
        client = create_bridge_client(config, _LOGGER)
        self.assertIsInstance(client, MockBridgeClient)
        self.assertTrue(client.mock)

        config = ServerConfig.from_env({}, repo_root=REPO_ROOT)
        client = create_bridge_client(config, _LOGGER)
        self.assertIsInstance(client, BridgeClient)
        self.assertFalse(client.mock)


def tearDownModule() -> None:
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
