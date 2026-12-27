"""Read-only local environment inspection for ``lf5504_environment``.

This module never starts the bridge, never imports/loads DoPE and never opens a
serial port: it only inspects files, the Windows registry (for the list of COM
ports), environment variables and whether the optional analysis dependencies
are importable.
"""

from __future__ import annotations

import glob
import importlib.util
import os
import platform
import sys
from typing import Any, Mapping, Optional

from .config import MIN_PYTHON, ServerConfig
from .errors import issue
from .jsonutil import json_safe

#: DLLs that must be present in ``LF5504_DOPE_DIR`` in real mode
#: (see docs/DESIGN.md, environment variable table).
DOPE_DLL_NAMES = ("DoPE10Net.dll", "DoPE10.dll", "netstandard.dll")


def _module_available(name: str) -> bool:
    """Return True when *name* can be imported, without importing it."""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False


def list_serial_ports() -> tuple[list[str], str, Optional[str]]:
    """Enumerate serial ports without opening them.

    Returns ``(ports, source, error)``.  On Windows the ``SERIALCOMM`` registry
    value is read; elsewhere common ``/dev/tty*`` device nodes are listed.
    """
    if os.name == "nt":
        source = r"winreg:HKLM\HARDWARE\DEVICEMAP\SERIALCOMM"
        try:
            import winreg  # stdlib, Windows only
        except ImportError as exc:  # pragma: no cover - only on non-Windows
            return [], source, f"无法导入 winreg：{exc}"
        try:
            ports: list[str] = []
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM"
            ) as key:
                index = 0
                while True:
                    try:
                        _name, value, _value_type = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    if value:
                        ports.append(str(value))
                    index += 1
            return sorted(set(ports)), source, None
        except FileNotFoundError:
            # No serial devices registered on this machine - not an error.
            return [], source, None
        except OSError as exc:
            return [], source, str(exc)

    ports = sorted(
        {
            path
            for pattern in ("/dev/ttyS*", "/dev/ttyUSB*", "/dev/ttyACM*")
            for path in glob.glob(pattern)
        }
    )
    return ports, "glob:/dev/tty*", None


def _check_workdir(config: ServerConfig) -> tuple[dict, list, list]:
    errors: list = []
    warnings: list = []
    workdir = config.workdir
    info: dict[str, Any] = {
        "env_value": config.workdir_raw,
        "path": str(workdir),
        "exists": workdir.is_dir(),
        "is_dir": workdir.is_dir(),
        "is_file": workdir.is_file(),
        "parent_writable": None,
        "ok": True,
    }
    if workdir.exists() and not workdir.is_dir():
        info["ok"] = False
        errors.append(
            issue(
                "WORKDIR_NOT_DIRECTORY",
                f"LF5504_WORKDIR 已存在但不是目录：{workdir}",
            )
        )
        return info, errors, warnings

    if info["exists"]:
        writable = bool(os.access(workdir, os.W_OK))
        info["writable"] = writable
        if not writable:
            info["ok"] = False
            errors.append(issue("WORKDIR_NOT_WRITABLE", f"LF5504_WORKDIR 不可写：{workdir}"))
        return info, errors, warnings

    # Walk up until an existing ancestor is found; the bridge creates the
    # session directory on first use, the check itself must stay read-only.
    ancestor = workdir.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    writable = ancestor.is_dir() and bool(os.access(ancestor, os.W_OK))
    info["nearest_existing_parent"] = str(ancestor)
    info["parent_writable"] = writable
    if not writable:
        info["ok"] = False
        errors.append(
            issue(
                "WORKDIR_NOT_WRITABLE",
                f"LF5504_WORKDIR 不存在且无法创建：最近的现有上级目录不可写 {ancestor}（目标 {workdir}）",
            )
        )
    else:
        info["note"] = "目录尚不存在，将在首次启动桥接或采样时自动创建"
    return info, errors, warnings


def collect_environment(
    config: ServerConfig,
    *,
    bridge_running: bool = False,
    bridge_ready: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Inspect the local environment.  Pure read-only, no DoPE connection.

    Returns the ``structuredContent`` payload of ``lf5504_environment``:
    ``ok``/``ready`` are true when there is no blocking problem for the
    configured mode (mock or real).
    """
    errors: list = []
    warnings: list = []
    checks: dict[str, Any] = {}

    # ---- Python / platform ------------------------------------------------
    python_ok = sys.version_info[:2] >= MIN_PYTHON
    checks["python"] = {
        "version": platform.python_version(),
        "executable": sys.executable,
        "minimum": ".".join(str(part) for part in MIN_PYTHON),
        "ok": python_ok,
    }
    if not python_ok:
        errors.append(
            issue(
                "PYTHON_TOO_OLD",
                f"需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+，当前 {platform.python_version()}",
            )
        )
    checks["platform"] = {
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "platform": sys.platform,
    }
    checks["mode"] = {
        "mock": config.mock,
        "motion_enabled": config.motion_enabled,
        "dope_required": not config.mock,
        "bridge_exe_required": not config.mock,
    }

    # ---- DoPE DLL directory (real mode only) ------------------------------
    dope: dict[str, Any] = {
        "env_value": config.dope_dir_raw,
        "path": str(config.dope_dir) if config.dope_dir is not None else None,
        "exists": False,
        "dlls": {name: False for name in DOPE_DLL_NAMES},
        "required": not config.mock,
        "skipped": config.mock,
        "ok": True,
    }
    if config.mock:
        dope["note"] = "MOCK 模式不加载 DoPE DLL（DLL 检查跳过）"
    elif config.dope_dir is None:
        dope["ok"] = False
        errors.append(
            issue(
                "DOPE_DIR_NOT_SET",
                "真实模式必须设置环境变量 LF5504_DOPE_DIR，指向已安装的 DynamicExpert 目录"
                "（含 DoPE10Net.dll / DoPE10.dll / netstandard.dll）。",
            )
        )
    else:
        dope_path = config.dope_dir
        dope["exists"] = dope_path.is_dir()
        if not dope["exists"]:
            dope["ok"] = False
            errors.append(
                issue(
                    "DOPE_DIR_NOT_FOUND",
                    f"LF5504_DOPE_DIR 不存在或不是目录：{dope_path}",
                )
            )
        else:
            for name in DOPE_DLL_NAMES:
                dope["dlls"][name] = (dope_path / name).is_file()
            missing = [name for name in DOPE_DLL_NAMES if not dope["dlls"][name]]
            dope["ok"] = not missing
            if missing:
                errors.append(
                    issue(
                        "DOPE_DLL_MISSING",
                        f"LF5504_DOPE_DIR 缺少文件：{', '.join(missing)}"
                        "（DoPE 专有 DLL 不随仓库分发，请指向本机已安装的 DynamicExpert 目录）。",
                    )
                )
    checks["dope_dir"] = dope

    # ---- Bridge executable (real mode only) -------------------------------
    exe = config.bridge_exe
    bridge: dict[str, Any] = {
        "env_value": config.bridge_exe_raw,
        "path": str(exe),
        "source": "LF5504_BRIDGE_EXE" if config.bridge_exe_from_env else "default",
        "exists": exe.is_file(),
        "required": not config.mock,
        "skipped": config.mock,
        "ok": True,
    }
    if config.mock:
        bridge["note"] = "MOCK 模式不启动 DoPEBridge.exe（exe 检查跳过）"
    elif not bridge["exists"]:
        bridge["ok"] = False
        errors.append(
            issue(
                "BRIDGE_EXE_NOT_FOUND",
                f"找不到桥接程序：{exe}。请先构建 bridge（bridge/build.ps1 生成 "
                "bridge/bin/DoPEBridge.exe），或设置 LF5504_BRIDGE_EXE；"
                "也可设置 LF5504_MOCK=1 使用内置 mock。",
            )
        )
    checks["bridge_exe"] = bridge

    # ---- Work directory ---------------------------------------------------
    workdir_info, wd_errors, wd_warnings = _check_workdir(config)
    checks["workdir"] = workdir_info
    errors.extend(wd_errors)
    warnings.extend(wd_warnings)

    # ---- Serial ports (informational) -------------------------------------
    ports, source, scan_error = list_serial_ports()
    serial: dict[str, Any] = {
        "ports": ports,
        "source": source,
        "ok": True,
        "note": "串口列表仅供参考：LF5504/EDCi50 由 DoPE 驱动管理；"
        "液压泵站 PLC（COM1 Modbus RTU）不在本 MCP 控制范围。",
    }
    if scan_error:
        serial["error"] = scan_error
        warnings.append(
            issue("SERIAL_PORT_SCAN_FAILED", f"串口枚举失败：{scan_error}（不影响 DoPE 连接检查）")
        )
    elif not ports:
        warnings.append(
            issue("NO_SERIAL_PORT", "未发现串口；这不影响 DoPE 连接，但请确认控制器/泵站物理连接。")
        )
    checks["serial_ports"] = serial

    # ---- Optional analysis script and its optional dependencies -----------
    script = config.analysis_script
    analysis: dict[str, Any] = {
        "script": str(script),
        "exists": script.is_file(),
        "numpy": None,
        "pillow": None,
        "optional": True,
        "ok": True,
    }
    if analysis["exists"]:
        analysis["numpy"] = _module_available("numpy")
        analysis["pillow"] = _module_available("PIL")
        missing_deps = [
            label
            for label, present in (("numpy", analysis["numpy"]), ("Pillow (PIL)", analysis["pillow"]))
            if not present
        ]
        if missing_deps:
            analysis["ok"] = False
            warnings.append(
                issue(
                    "ANALYZER_DEPS_MISSING",
                    f"lf5504_analyze_sine 需要可选依赖 {', '.join(missing_deps)}；缺失时分析工具返回解释性错误，"
                    "不影响核心服务器。安装：python -m pip install numpy Pillow",
                )
            )
    else:
        analysis["ok"] = False
        warnings.append(
            issue(
                "ANALYZER_SCRIPT_MISSING",
                f"未找到分析脚本：{script}。lf5504_analyze_sine 将返回解释性错误（非致命），核心工具不受影响。",
            )
        )
    checks["analysis"] = analysis

    # ---- Runtime state (never triggers a connection) ----------------------
    checks["runtime"] = {
        "bridge_running": bool(bridge_running),
        "ready": json_safe(dict(bridge_ready)) if bridge_ready else None,
        "mock": config.mock,
        "log": str(config.log_path) if config.log_path is not None else "stderr",
    }

    # ---- Mode warnings ----------------------------------------------------
    if config.motion_enabled:
        pass
    else:
        warnings.append(
            issue(
                "MOTION_DISABLED",
                "运动控制未启用（LF5504_MCP_ENABLE_MOTION 未设为 1）：当前为只读模式。"
                "power/pressure/move_zero/tare/set_protect_limits/start_sine/stop_motion/"
                "safe_shutdown/disconnect 都会被拒绝（不会启动桥接或调用动作）。",
            )
        )
    if config.mock:
        warnings.append(
            issue(
                "MOCK_MODE",
                "MOCK 模式（LF5504_MOCK=1）：使用内置模拟桥接，不访问真实设备/DoPE DLL；"
                "运动开关门禁与 confirm 仍然生效。",
            )
        )

    ok = not errors
    mode_text = "mock" if config.mock else "real"
    motion_text = "动作已启用" if config.motion_enabled else "只读（动作未启用）"
    if ok:
        summary = f"环境检查通过：{mode_text} 模式，{motion_text}，工作目录可用；没有连接 DoPE、没有启动桥接。"
    else:
        summary = (
            f"环境检查发现 {len(errors)} 个阻塞问题：{errors[0]['message']}"
            f"（另有 {len(warnings)} 条提示）"
        )

    return {
        "ok": ok,
        "ready": ok,
        "tool": "lf5504_environment",
        "mock": config.mock,
        "motion_enabled": config.motion_enabled,
        "mode": mode_text,
        "summary": summary,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "repo_root": str(config.repo_root),
        "workdir": str(config.workdir),
        "analysis_script": str(script),
        "log_target": str(config.log_path) if config.log_path is not None else "stderr",
        "server_python": platform.python_version(),
        "note": "本检查为纯只读：不连接 DoPE、不启动桥接、不打开串口、不执行任何动作。",
    }
