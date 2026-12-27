"""DoPEBridge subprocess client (newline-delimited JSON over stdin/stdout).

Real mode only: spawns ``DoPEBridge.exe --out <workdir> [--dope-dir <dir>]
[--allow-motion]`` lazily, waits for its ``ready`` event, multiplexes requests
by numeric ``id`` and cleans the bridge up safely on exit.

The in-process mock (``LF5504_MOCK=1``) lives in :mod:`lf5504_mcp.mock_bridge`
and shares the :class:`BridgeClientBase` interface.  Obtain the right client
with :func:`create_bridge_client`.

Safety notes
------------
* ``--allow-motion`` is only passed when ``LF5504_MCP_ENABLE_MOTION=1``.
* Cleanup (``close``) first tries the ``shutdown`` command (safe LOW -> OFF ->
  Dispose inside the bridge).  If that is refused (e.g. ``BUSY`` because a sine
  is running), it requests ``safe_shutdown`` and closes the bridge's stdin.
  Closing stdin is the bridge's documented EOF safety path: it performs the
  safe shutdown (waiting for a running sine thread) before exiting.  Only if
  the bridge still does not exit is the process terminated/killed.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from collections import deque
from typing import Any, Mapping, Optional

from .config import ServerConfig, get_logger
from .errors import BridgeError

BRIDGE_PROTOCOL = "lf5504-bridge/0.1"


class BridgeClientBase:
    """Common interface implemented by the real and the mock bridge client."""

    mock: bool = False

    def __init__(self, config: ServerConfig, logger: Optional[logging.Logger] = None) -> None:
        self.config = config
        self.log = logger or get_logger()

    # -- state --------------------------------------------------------------
    @property
    def is_running(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def has_exited(self) -> bool:
        """True when a bridge was started successfully but has since exited."""
        raise NotImplementedError

    @property
    def ready_info(self) -> Optional[dict]:  # pragma: no cover - interface
        raise NotImplementedError

    # -- operations ---------------------------------------------------------
    def ensure_started(self, *, reconnect: bool = False) -> dict:  # pragma: no cover
        raise NotImplementedError

    def request(
        self, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
    ) -> dict:  # pragma: no cover
        raise NotImplementedError

    def shutdown(self, *, timeout: Optional[float] = None) -> dict:  # pragma: no cover
        """Send ``shutdown``; on success drop the bridge connection."""
        raise NotImplementedError

    def close(self) -> None:  # pragma: no cover - interface
        """Best-effort safe cleanup used at server exit (idempotent)."""
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Real subprocess bridge
# ---------------------------------------------------------------------------


class _Pending:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Optional[dict] = None


def _unwrap_bridge_response(response: Any, cmd: str) -> dict:
    """Convert a bridge response envelope into a result dict or BridgeError."""
    if not isinstance(response, dict):
        raise BridgeError("INTERNAL", f"桥接对 {cmd} 的响应不是 JSON 对象", source="server")
    if response.get("ok") is True:
        result = response.get("result")
        if result is None:
            return {}
        if isinstance(result, dict):
            return result
        return {"value": result}
    if response.get("ok") is False:
        err = response.get("error")
        if not isinstance(err, dict):
            err = {}
        code = str(err.get("code") or "INTERNAL")
        message = str(err.get("message") or f"桥接命令 {cmd} 失败（未提供错误信息）")
        extra = {k: v for k, v in err.items() if k not in ("code", "message")}
        raise BridgeError(code, message, details=extra or None, source="bridge")
    raise BridgeError("INTERNAL", f"桥接对 {cmd} 的响应缺少 ok 字段", source="server")


class _BridgeProcess:
    """One spawned DoPEBridge.exe process and its reader threads."""

    def __init__(self, config: ServerConfig, logger: logging.Logger) -> None:
        self.config = config
        self.log = logger
        self.proc: Optional[subprocess.Popen] = None
        self.ready_info: Optional[dict] = None
        self.startup_error: Optional[str] = None
        self.events: deque = deque(maxlen=200)

        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._ready_event = threading.Event()
        self._stdout_closed = threading.Event()
        self._exit_code: Optional[int] = None
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None

    # -- properties ---------------------------------------------------------
    @property
    def alive(self) -> bool:
        proc = self.proc
        return proc is not None and proc.poll() is None and not self._stdout_closed.is_set()

    @property
    def exit_code(self) -> Optional[int]:
        proc = self.proc
        if proc is None:
            return None
        if self._exit_code is not None:
            return self._exit_code
        code = proc.poll()
        return code if code is not None else proc.returncode

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> dict:
        config = self.config
        if config.dope_dir is None:
            raise BridgeError(
                "CONFIG_ERROR",
                "真实模式必须设置环境变量 LF5504_DOPE_DIR（指向含 DoPE10Net.dll / DoPE10.dll / "
                "netstandard.dll 的 DynamicExpert 目录）；或设置 LF5504_MOCK=1 使用内置 mock。",
                source="server",
            )
        if not config.dope_dir.is_dir():
            raise BridgeError(
                "CONFIG_ERROR",
                f"LF5504_DOPE_DIR 不存在或不是目录：{config.dope_dir}",
                source="server",
            )
        exe = config.bridge_exe
        if not exe.is_file():
            raise BridgeError(
                "BRIDGE_NOT_FOUND",
                f"找不到桥接程序：{exe}。请先构建 bridge（bridge/build.ps1）或设置 LF5504_BRIDGE_EXE；"
                "或设置 LF5504_MOCK=1 使用内置 mock。",
                source="server",
            )
        try:
            config.workdir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BridgeError(
                "CONFIG_ERROR", f"无法创建 LF5504_WORKDIR：{config.workdir}（{exc}）", source="server"
            ) from exc

        args = [str(exe), "--out", str(config.workdir), "--dope-dir", str(config.dope_dir)]
        if config.motion_enabled:
            args.append("--allow-motion")

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self.log.info("启动桥接：%s（cwd=%s）", _format_cmd(args), config.repo_root)
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=str(config.repo_root),
                env=os.environ.copy(),
                creationflags=creationflags,
            )
        except OSError as exc:
            raise BridgeError(
                "BRIDGE_START_FAILED", f"无法启动桥接进程 {exe}：{exc}", source="server"
            ) from exc
        self.proc = proc
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name="lf5504-bridge-stdout", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="lf5504-bridge-stderr", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

        deadline = time.monotonic() + float(config.bridge_start_timeout_s)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._ready_event.wait(timeout=min(0.2, remaining)):
                break
        if not self._ready_event.is_set():
            self.log.error("桥接在 %.1f s 内未输出 ready 事件，终止进程", config.bridge_start_timeout_s)
            self.dispose(wait_s=0.0)
            raise BridgeError(
                "BRIDGE_START_TIMEOUT",
                f"桥接启动超时：{config.bridge_start_timeout_s:g} s 内未收到 ready 事件（{exe}）。",
                source="server",
            )
        if self.startup_error is not None:
            message = self.startup_error
            self.dispose(wait_s=1.0)
            raise BridgeError(
                "BRIDGE_START_FAILED", f"桥接启动失败：{message}", source="server"
            )
        if self.ready_info is None:
            code = self.exit_code
            self.dispose(wait_s=0.5)
            raise BridgeError(
                "BRIDGE_START_FAILED",
                f"桥接进程在 ready 之前退出（退出码 {code}）。请检查 LF5504_DOPE_DIR / DoPE DLL、"
                "bridge/build.ps1 构建结果与日志（LF5504_MCP_LOG 或 stderr 中的 [bridge] 行）。",
                source="server",
            )
        protocol = self.ready_info.get("protocol")
        if protocol and protocol != BRIDGE_PROTOCOL:
            self.log.warning(
                "桥接协议版本不匹配：收到 %r，预期 %r（继续尝试通信）", protocol, BRIDGE_PROTOCOL
            )
        ready_motion = self.ready_info.get("allow_motion")
        if ready_motion is not None and bool(ready_motion) != self.config.motion_enabled:
            self.log.warning(
                "桥接 ready.allow_motion=%s 与 LF5504_MCP_ENABLE_MOTION=%s 不一致；"
                "MCP 服务器仍按自身开关门禁。",
                ready_motion,
                self.config.motion_enabled,
            )
        self.log.info("桥接就绪：%s", json.dumps(self.ready_info, ensure_ascii=False))
        return dict(self.ready_info)

    # -- reader threads -----------------------------------------------------
    def _read_stdout(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        try:
            for raw_line in proc.stdout:
                self._handle_stdout_line(raw_line)
        except (OSError, ValueError) as exc:  # e.g. pipe closed during dispose
            if not self._stdout_closed.is_set():
                self.log.warning("读取桥接 stdout 结束：%s", exc)
        except Exception:  # pragma: no cover - never let the reader die silently
            self.log.exception("桥接 stdout 读取线程异常")
        finally:
            self._on_stdout_eof()

    def _handle_stdout_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            # stdout is documented to contain only protocol JSON; never echo it
            # to our own stdout, just log (truncated) for diagnosis.
            self.log.warning("忽略桥接 stdout 非 JSON 行：%s", line[:500])
            return
        if not isinstance(obj, dict):
            self.log.warning("忽略桥接 stdout 非对象 JSON：%s", line[:500])
            return
        if "event" in obj and "id" not in obj:
            event = obj.get("event")
            if event == "ready":
                self.ready_info = obj
                self._ready_event.set()
                # ready is also logged by start()
            elif event == "startup_error":
                self.startup_error = str(obj.get("message") or "未知启动错误")
                self.log.error("桥接 startup_error：%s", self.startup_error)
                self._ready_event.set()
            else:
                self.events.append(obj)
                self.log.info("[bridge event] %s", line[:2000])
            return
        if "id" in obj:
            request_id = obj.get("id")
            with self._state_lock:
                pending = self._pending.pop(request_id, None)
            if pending is None:
                self.log.warning("收到未知 id 的桥接响应（可能已超时）：id=%r", request_id)
                return
            pending.response = obj
            pending.event.set()
            return
        self.log.warning("忽略无法识别的桥接 stdout 行：%s", line[:500])

    def _on_stdout_eof(self) -> None:
        self._stdout_closed.set()
        # stdout closes while the process is exiting; reap it briefly so error
        # messages can report the real exit code instead of "None".
        proc = self.proc
        if proc is not None:
            try:
                self._exit_code = proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._exit_code = proc.poll()
        self._ready_event.set()  # unblock a start() waiting for ready
        with self._state_lock:
            pending_items = list(self._pending.values())
            self._pending.clear()
        for pending in pending_items:
            pending.response = None
            pending.event.set()
        if self.ready_info is not None:
            self.log.warning("桥接 stdout 已关闭（进程退出码 %s）", self.exit_code)

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                text = line.rstrip()
                if text:
                    self.log.info("[bridge] %s", text[:2000])
        except (OSError, ValueError):
            pass
        except Exception:  # pragma: no cover
            self.log.exception("桥接 stderr 读取线程异常")

    # -- request/response ---------------------------------------------------
    def request(
        self, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
    ) -> dict:
        proc = self.proc
        if proc is None or self.ready_info is None:
            raise BridgeError("NOT_CONNECTED", "桥接尚未启动或尚未就绪", source="server")
        if proc.poll() is not None or self._stdout_closed.is_set():
            raise BridgeError(
                "BRIDGE_EXITED",
                f"桥接进程已退出（退出码 {self.exit_code}），无法执行命令 {cmd}",
                source="server",
            )
        wait_s = self.config.request_timeout_s if timeout is None else float(timeout)

        payload: dict[str, Any] = {}
        if params:
            payload.update(params)
        pending = _Pending()
        with self._state_lock:
            if self._stdout_closed.is_set() or proc.poll() is not None:
                raise BridgeError(
                    "BRIDGE_EXITED",
                    f"桥接进程已退出（退出码 {self.exit_code}），无法执行命令 {cmd}",
                    source="server",
                )
            self._next_id += 1
            request_id = self._next_id
            payload["id"] = request_id
            payload["cmd"] = cmd
            self._pending[request_id] = pending
        try:
            data = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
        except (TypeError, ValueError) as exc:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise BridgeError("BAD_REQUEST", f"无法序列化桥接命令 {cmd}：{exc}", source="server") from exc
        try:
            with self._write_lock:
                assert proc.stdin is not None
                proc.stdin.write(data)
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise BridgeError(
                "BRIDGE_EXITED",
                f"向桥接写入命令 {cmd} 失败（进程可能已退出）：{exc}",
                source="server",
            ) from exc

        if not pending.event.wait(timeout=wait_s):
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise BridgeError(
                "TIMEOUT",
                f"桥接命令 {cmd} 在 {wait_s:g} s 内未响应（id={request_id}）。"
                "命令可能仍在桥接内执行；请先查询 status/sine_status 确认状态。",
                source="server",
            )
        if pending.response is None:
            raise BridgeError(
                "BRIDGE_EXITED",
                f"桥接进程在命令 {cmd} 执行期间退出（退出码 {self.exit_code}）。"
                "现场状态未知：请立即确认设备状态并使用实体急停；随后可调用 lf5504_connect 重新连接。",
                source="server",
            )
        return _unwrap_bridge_response(pending.response, cmd)

    # -- cleanup ------------------------------------------------------------
    def dispose(self, wait_s: float = 0.0) -> None:
        """Close stdin, optionally wait, then terminate/kill the child.

        Safe to call more than once and after the process already exited.
        """
        proc = self.proc
        if proc is None:
            return
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        if proc.poll() is None and wait_s > 0:
            try:
                proc.wait(timeout=wait_s)
            except subprocess.TimeoutExpired:
                pass
        if proc.poll() is None:
            self.log.warning("桥接进程未在 %.1f s 内退出，发送 terminate", wait_s)
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except (OSError, ValueError):
                pass

    def close(self) -> None:
        """Graceful cleanup: ``shutdown`` -> (if BUSY) ``safe_shutdown`` -> EOF."""
        proc = self.proc
        if proc is None:
            return
        was_busy = False
        if self.alive:
            try:
                self.request("shutdown", timeout=8.0)
                self.log.info("已发送 shutdown，桥接正在安全关断并退出")
            except BridgeError as exc:
                self.log.warning("退出清理时 shutdown 未成功（%s）：%s", exc.code, exc.message)
                if exc.code == "BUSY":
                    was_busy = True
                    try:
                        self.request("safe_shutdown", timeout=8.0)
                        self.log.info("正弦运行中：已请求 safe_shutdown，等待桥接后台完成 LOW→OFF")
                    except BridgeError as exc2:
                        self.log.warning(
                            "退出清理时 safe_shutdown 未成功（%s）：%s", exc2.code, exc2.message
                        )
        # Closing stdin is the bridge's documented EOF safety path: it performs
        # the safe shutdown (waiting for a running sine thread) and then exits.
        # When a sine is active the bridge may need several seconds to stop,
        # return to low pressure / OFF and dispose; allow up to 30 s before the
        # last-resort terminate.
        self.dispose(wait_s=30.0 if was_busy else 6.0)


def _format_cmd(args: list[str]) -> str:
    if os.name == "nt" and hasattr(subprocess, "list2cmdline"):
        return subprocess.list2cmdline(args)
    return " ".join(args)


class BridgeClient(BridgeClientBase):
    """Lazy real-mode client managing at most one DoPEBridge.exe process."""

    mock = False

    def __init__(self, config: ServerConfig, logger: Optional[logging.Logger] = None) -> None:
        super().__init__(config, logger)
        self._lock = threading.RLock()
        self._proc: Optional[_BridgeProcess] = None

    # -- state --------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.alive

    @property
    def has_exited(self) -> bool:
        proc = self._proc
        return proc is not None and not proc.alive

    @property
    def ready_info(self) -> Optional[dict]:
        proc = self._proc
        if proc is None or proc.ready_info is None:
            return None
        return dict(proc.ready_info)

    # -- operations ---------------------------------------------------------
    def ensure_started(self, *, reconnect: bool = False) -> dict:
        with self._lock:
            proc = self._proc
            if proc is not None:
                if proc.alive and proc.ready_info is not None:
                    return dict(proc.ready_info)
                if proc.ready_info is not None and not reconnect:
                    raise BridgeError(
                        "BRIDGE_EXITED",
                        f"桥接进程此前已退出（退出码 {proc.exit_code}）。"
                        "现场状态未知：请先确认设备状态并使用实体急停，然后调用 lf5504_connect 重新连接。",
                        source="server",
                    )
                # Explicit reconnect (or a process that never became ready):
                # drop the old process and start a fresh one.
                if proc.alive:
                    proc.close()
                else:
                    proc.dispose(wait_s=0.0)
                self._proc = None

            new_proc = _BridgeProcess(self.config, self.log)
            try:
                ready = new_proc.start()
            except Exception:
                try:
                    new_proc.dispose(wait_s=0.0)
                finally:
                    if self._proc is new_proc:
                        self._proc = None
                raise
            self._proc = new_proc
            return dict(ready)

    def request(
        self, cmd: str, params: Optional[Mapping[str, Any]] = None, *, timeout: Optional[float] = None
    ) -> dict:
        proc = self._proc
        if proc is None or proc.ready_info is None:
            raise BridgeError("NOT_CONNECTED", "桥接未连接；请先调用 lf5504_connect", source="server")
        if not proc.alive:
            raise BridgeError(
                "BRIDGE_EXITED",
                f"桥接进程已退出（退出码 {proc.exit_code}），无法执行命令 {cmd}。"
                "请先确认现场安全，再调用 lf5504_connect 重新连接。",
                source="server",
            )
        return proc.request(cmd, params, timeout=timeout)

    def shutdown(self, *, timeout: Optional[float] = None) -> dict:
        """Send ``shutdown``; the bridge safely turns OFF, disposes and exits."""
        with self._lock:
            proc = self._proc
        if proc is None or not proc.alive:
            raise BridgeError(
                "NOT_CONNECTED",
                "桥接未运行，无法发送 shutdown"
                + (f"（进程已退出，退出码 {proc.exit_code}）" if proc is not None else ""),
                source="server",
            )
        wait_s = self.config.request_timeout_s if timeout is None else float(timeout)
        try:
            result = proc.request("shutdown", timeout=wait_s)
        except BridgeError:
            # BUSY (sine running) or another refusal: keep the connection so
            # the caller can decide what to do next.
            raise
        self.log.info("桥接已接受 shutdown（bye），等待进程退出")
        with self._lock:
            if self._proc is proc:
                self._proc = None
        proc.dispose(wait_s=10.0)
        return result

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            proc.close()
        finally:
            proc.dispose(wait_s=0.0)


def create_bridge_client(
    config: ServerConfig, logger: Optional[logging.Logger] = None
) -> BridgeClientBase:
    """Return the mock client in ``LF5504_MOCK=1`` mode, else the real client."""
    if config.mock:
        from .mock_bridge import MockBridgeClient

        return MockBridgeClient(config, logger)
    return BridgeClient(config, logger)
