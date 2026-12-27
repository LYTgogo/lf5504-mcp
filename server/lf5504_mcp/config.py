"""Configuration, path resolution and logging for the LF5504 MCP server.

Only the environment variables documented in ``docs/DESIGN.md`` section 6 are
read:

===========================  ==================================================
``LF5504_MOCK``              ``1`` -> use the built-in in-process mock bridge
``LF5504_MCP_ENABLE_MOTION`` ``1`` -> allow action tools (default: read-only)
``LF5504_DOPE_DIR``          DynamicExpert directory (required in real mode)
``LF5504_BRIDGE_EXE``        bridge exe (default ``<repo>/bridge/bin/DoPEBridge.exe``)
``LF5504_WORKDIR``           session/log directory (default ``<repo>/runtime/sessions``)
``LF5504_MCP_LOG``           optional log file (default: stderr)
===========================  ==================================================

Relative paths coming from the environment are resolved against the repository
root (``lf5504-mcp/``), not against the process working directory, so the
server behaves the same no matter how the MCP client launches it.
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

SERVER_NAME = "lf5504-mcp"
MIN_PYTHON = (3, 10)

#: Repository root ``lf5504-mcp/`` (this file lives in ``server/lf5504_mcp/``).
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BRIDGE_EXE_REL = Path("bridge") / "bin" / "DoPEBridge.exe"
DEFAULT_WORKDIR_REL = Path("runtime") / "sessions"
ANALYSIS_SCRIPT_REL = Path("analysis") / "analyze_sine.py"

LOGGER_NAME = "lf5504_mcp"


def _clean(value: Optional[str]) -> Optional[str]:
    """Strip surrounding whitespace; treat empty strings as "not set"."""
    if value is None:
        return None
    value = value.strip()
    return value or None


def env_flag(value: Optional[str]) -> bool:
    """Strict flag check: only the literal string ``1`` enables a switch."""
    return value is not None and value.strip() == "1"


def resolve_path(raw: str, *, base: Path = REPO_ROOT) -> Path:
    """Resolve a user supplied path.

    * ``~`` and environment variables are expanded.
    * Relative paths are resolved against *base* (the repository root).
    * The result is absolute and normalised, but symlinks are not resolved
      (the file may not exist yet).
    """
    expanded = os.path.expandvars(os.path.expanduser(str(raw)))
    path = Path(expanded)
    if not path.is_absolute():
        path = base / path
    return Path(os.path.abspath(str(path)))


@dataclass(frozen=True)
class ServerConfig:
    """Immutable snapshot of the server configuration taken at startup."""

    repo_root: Path
    mock: bool
    motion_enabled: bool
    dope_dir_raw: Optional[str]
    dope_dir: Optional[Path]
    bridge_exe_raw: Optional[str]
    bridge_exe: Path
    bridge_exe_from_env: bool
    workdir_raw: Optional[str]
    workdir: Path
    log_raw: Optional[str]
    log_path: Optional[Path]
    analysis_script: Path
    bridge_start_timeout_s: float = 30.0
    request_timeout_s: float = 60.0
    analyzer_timeout_s: float = 300.0

    @classmethod
    def from_env(
        cls,
        environ: Optional[Mapping[str, str]] = None,
        *,
        repo_root: Optional[Path] = None,
    ) -> "ServerConfig":
        env = os.environ if environ is None else environ
        root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT

        mock = env_flag(env.get("LF5504_MOCK"))
        motion_enabled = env_flag(env.get("LF5504_MCP_ENABLE_MOTION"))

        dope_raw = _clean(env.get("LF5504_DOPE_DIR"))
        dope_dir = resolve_path(dope_raw, base=root) if dope_raw else None

        exe_raw = _clean(env.get("LF5504_BRIDGE_EXE"))
        if exe_raw:
            bridge_exe = resolve_path(exe_raw, base=root)
        else:
            bridge_exe = resolve_path(str(DEFAULT_BRIDGE_EXE_REL), base=root)

        workdir_raw = _clean(env.get("LF5504_WORKDIR"))
        if workdir_raw:
            workdir = resolve_path(workdir_raw, base=root)
        else:
            workdir = resolve_path(str(DEFAULT_WORKDIR_REL), base=root)

        log_raw = _clean(env.get("LF5504_MCP_LOG"))
        log_path = resolve_path(log_raw, base=root) if log_raw else None

        return cls(
            repo_root=root,
            mock=mock,
            motion_enabled=motion_enabled,
            dope_dir_raw=dope_raw,
            dope_dir=dope_dir,
            bridge_exe_raw=exe_raw,
            bridge_exe=bridge_exe,
            bridge_exe_from_env=bool(exe_raw),
            workdir_raw=workdir_raw,
            workdir=workdir,
            log_raw=log_raw,
            log_path=log_path,
            analysis_script=resolve_path(str(ANALYSIS_SCRIPT_REL), base=root),
        )


def get_logger() -> logging.Logger:
    return logging.getLogger(LOGGER_NAME)


def configure_logging(config: ServerConfig) -> logging.Logger:
    """Configure the package logger.

    Logs go to ``LF5504_MCP_LOG`` when set (parent directories are created),
    otherwise to stderr.  **Never** to stdout: stdout is reserved for MCP
    protocol JSON lines.
    """
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - defensive cleanup
            pass

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    handler: logging.Handler
    if config.log_path is not None:
        try:
            config.log_path.parent.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(config.log_path, encoding="utf-8")
        except OSError as exc:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(formatter)
            logger.addHandler(handler)
            logger.warning("无法打开日志文件 %s（%s），日志改写到 stderr", config.log_path, exc)
            return logger
    else:
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return logger
