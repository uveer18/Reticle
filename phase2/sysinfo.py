"""Zero-dependency host environment and per-process resource telemetry.

Uses Win32 ``psapi`` / ``kernel32`` via ``ctypes`` on Windows (and ``resource``
/ ``/proc`` fallbacks on POSIX) so Reticle and Simulator processes report exact
OS Resident Set Size (RSS), peak RSS, and process CPU time independently.
"""

from __future__ import annotations

import ctypes
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

REPO_ROOT = Path(__file__).resolve().parents[1]


# ----------------------------------------------------------- process memory

if sys.platform == "win32":
    from ctypes import wintypes

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)

    _GetCurrentProcess = _kernel32.GetCurrentProcess
    _GetCurrentProcess.restype = wintypes.HANDLE

    _GetProcessMemoryInfo = _psapi.GetProcessMemoryInfo
    _GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _GetProcessMemoryInfo.restype = wintypes.BOOL

    _GlobalMemoryStatusEx = _kernel32.GlobalMemoryStatusEx
    _GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
    _GlobalMemoryStatusEx.restype = wintypes.BOOL


@dataclass(frozen=True)
class ProcessSample:
    """Instantaneous resource snapshot for the current OS process."""

    pid: int
    rss_bytes: int
    peak_rss_bytes: int
    cpu_time_s: float
    monotonic_s: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "rss_bytes": self.rss_bytes,
            "rss_mib": round(self.rss_bytes / (1024 * 1024), 3),
            "peak_rss_bytes": self.peak_rss_bytes,
            "peak_rss_mib": round(self.peak_rss_bytes / (1024 * 1024), 3),
            "cpu_time_s": round(self.cpu_time_s, 6),
            "monotonic_s": round(self.monotonic_s, 6),
        }


def sample_process_handle(handle: int) -> tuple[int, int]:
    """Read OS (WorkingSetSize, PeakWorkingSetSize) bytes for an open Win32 process handle.

    Works on both running and recently-exited child processes as long as the
    process handle has not yet been closed, enabling identical OS RSS/PeakRSS
    accounting across Python and Java subprocesses.
    """
    if sys.platform != "win32" or not handle:
        return 0, 0
    counters = _PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
    if _GetProcessMemoryInfo(wintypes.HANDLE(handle), ctypes.byref(counters), counters.cb):
        return int(counters.WorkingSetSize), int(counters.PeakWorkingSetSize)
    return 0, 0


def sample_process() -> ProcessSample:
    """Capture RSS, peak RSS, and CPU time of the calling process."""
    rss = 0
    peak_rss = 0
    if sys.platform == "win32":
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        if _GetProcessMemoryInfo(_GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            rss = int(counters.WorkingSetSize)
            peak_rss = int(counters.PeakWorkingSetSize)
    else:
        try:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF)
            # Linux reports KiB, macOS reports bytes
            mult = 1 if sys.platform == "darwin" else 1024
            peak_rss = int(ru.ru_maxrss * mult)
            rss = peak_rss
        except Exception:  # noqa: BLE001
            pass

    return ProcessSample(
        pid=os.getpid(),
        rss_bytes=rss,
        peak_rss_bytes=peak_rss,
        cpu_time_s=time.process_time(),
        monotonic_s=time.perf_counter(),
    )


def _total_ram_bytes() -> int | None:
    if sys.platform == "win32":
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if _GlobalMemoryStatusEx(ctypes.byref(stat)):
            return int(stat.ullTotalPhys)
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        return int(pages * page_size)
    except Exception:  # noqa: BLE001
        return None


def _windows_cpu_name() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return str(val).strip()
    except Exception:  # noqa: BLE001
        return None


def _git_info() -> dict[str, Any]:
    def _run(args: list[str]) -> str | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.stdout.strip() if proc.returncode == 0 else None
        except Exception:  # noqa: BLE001
            return None

    commit = _run(["rev-parse", "HEAD"])
    short_commit = _run(["rev-parse", "--short", "HEAD"])
    branch = _run(["rev-parse", "--abbrev-ref", "HEAD"])
    status = _run(["status", "--porcelain"])
    return {
        "commit": commit,
        "short_commit": short_commit,
        "branch": branch,
        "dirty": bool(status),
    }


def _java_info() -> dict[str, str | None]:
    def _run_ver(exe: str) -> str | None:
        try:
            proc = subprocess.run(
                [exe, "-version"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (proc.stdout + "\n" + proc.stderr).strip()
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            return " | ".join(lines[:3]) if lines else None
        except Exception:  # noqa: BLE001
            return None

    return {
        "java_version": _run_ver("java"),
        "javac_version": _run_ver("javac"),
    }


def collect_environment() -> dict[str, Any]:
    """Capture hardware, OS, runtime, and Git metadata for reproducibility (Req 8)."""
    ram_bytes = _total_ram_bytes()
    java_meta = _java_info()
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "hostname": platform.node(),
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
        "hardware": {
            "cpu_model": _windows_cpu_name() or platform.processor() or "unknown",
            "logical_cpus": os.cpu_count(),
            "total_ram_bytes": ram_bytes,
            "total_ram_gib": round(ram_bytes / (1024**3), 2) if ram_bytes else None,
        },
        "runtime": {
            "python_implementation": platform.python_implementation(),
            "python_version": platform.python_version(),
            "python_full": sys.version.splitlines()[0],
            "executable": sys.executable,
            "requests_version": requests.__version__,
            "java_version": java_meta["java_version"],
            "javac_version": java_meta["javac_version"],
        },
        "git": _git_info(),
    }
