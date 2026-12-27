#!/usr/bin/env python3
"""Fake DoPEBridge used only by ``test_bridge_client.py``.

Speaks the line-oriented bridge protocol from docs/DESIGN.md section 3 closely
enough to exercise the real subprocess client (``lf5504_mcp.bridge_client``):
ready event, id matching, interleaved events, error envelopes, slow replies,
crashes and the shutdown / EOF paths.  It NEVER touches DoPE or any hardware.

Environment switches (for failure-path tests):
    FAKE_BRIDGE_MODE=startup_error | exit_before_ready | no_ready
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def _reject_constant(value: str):
    raise ValueError(f"non-standard JSON constant: {value}")


def _force_utf8_stdio() -> None:
    """Protocol stdio is UTF-8 regardless of the Windows console code page.

    The real bridge (C#) always writes UTF-8; this fake bridge must do the same
    even when PYTHONIOENCODING / PYTHONUTF8 are not set, otherwise paths with
    non-ASCII characters (e.g. a Chinese workspace path) would be encoded as
    cp936 and mis-decoded by the UTF-8 client.
    """
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "backslashreplace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors, newline="\n")
        except (AttributeError, ValueError, OSError):
            pass


def _write(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--out", required=True)
    parser.add_argument("--dope-dir", default=None)
    parser.add_argument("--allow-motion", action="store_true")
    parser.add_argument("--rate", default=None)
    args, _unknown = parser.parse_known_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get("FAKE_BRIDGE_MODE", "normal")

    if mode == "startup_error":
        _write({"event": "startup_error", "message": "simulated startup failure: DoPE DLL not found"})
        return 3
    if mode == "exit_before_ready":
        sys.stderr.write("simulated crash before ready\n")
        sys.stderr.flush()
        return 5
    if mode == "no_ready":
        time.sleep(60)
        return 0

    _write(
        {
            "event": "ready",
            "protocol": "lf5504-bridge/0.1",
            "version": "0.1.0-fake",
            "allow_motion": bool(args.allow_motion),
            "out": str(out_dir),
        }
    )

    busy = False
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError) as exc:
            _write({"id": None, "ok": False, "error": {"code": "BAD_REQUEST", "message": f"invalid json: {exc}"}})
            continue
        rid = req.get("id")
        cmd = req.get("cmd")

        if cmd == "ping":
            # Events may legally interleave with responses; the client must skip them.
            _write({"event": "tick", "n": 1})
            _write(
                {
                    "id": rid,
                    "ok": True,
                    "result": {
                        "pong": True,
                        "version": "0.1.0-fake",
                        "allow_motion": bool(args.allow_motion),
                        "sine_active": False,
                    },
                }
            )
        elif cmd == "echo":
            _write({"id": rid, "ok": True, "result": {"echo": {k: v for k, v in req.items() if k not in ("id", "cmd")}}})
        elif cmd == "status":
            _write({"id": rid, "ok": True, "result": {"drive_on": False, "F_N": 0.0, "request_args": {k: v for k, v in req.items() if k not in ("id", "cmd")}}})
        elif cmd == "null_result":
            _write({"id": rid, "ok": True, "result": None})
        elif cmd == "slow":
            time.sleep(0.8)
            _write({"id": rid, "ok": True, "result": {"slept": 0.8}})
        elif cmd == "fail":
            _write({"id": rid, "ok": False, "error": {"code": "PRECONDITION", "message": "simulated precondition failure", "extra": 42}})
        elif cmd == "die":
            sys.stderr.write("simulated crash while handling die\n")
            sys.stderr.flush()
            os._exit(7)
        elif cmd == "busy":
            # Simulate a running sine session: shutdown is refused with BUSY
            # until safe_shutdown clears it.
            busy = True
            _write({"id": rid, "ok": True, "result": {"busy": True}})
        elif cmd == "safe_shutdown":
            busy = False
            _write({"id": rid, "ok": True, "result": {"shutdown_requested": True}})
        elif cmd == "shutdown":
            if busy:
                _write(
                    {
                        "id": rid,
                        "ok": False,
                        "error": {"code": "BUSY", "message": "simulated sine session is active"},
                    }
                )
                continue
            try:
                (out_dir / "fake_bridge_shutdown.marker").write_text("shutdown", encoding="utf-8")
            except OSError:
                pass
            _write({"id": rid, "ok": True, "result": {"bye": True}})
            return 0
        else:
            _write({"id": rid, "ok": False, "error": {"code": "BAD_REQUEST", "message": f"unknown cmd: {cmd}"}})

    # stdin EOF: the real bridge performs its safe shutdown here.
    try:
        (out_dir / "fake_bridge_eof.marker").write_text("eof", encoding="utf-8")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
