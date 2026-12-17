"""Make sure helper processes (cloudflared, caddy, muse-cli) never outlive the bridge.

Windows: the bridge puts itself in a Job Object that kills every process in it
when the bridge exits, even if it is killed (Task Scheduler "End", a crash).
Linux: each child asks the kernel for SIGTERM when its parent dies.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys

log = logging.getLogger("bridge.procs")
_job = None


def kill_children_on_exit() -> None:
    """Call once at startup (Windows). Children started later join the job automatically."""
    global _job
    if os.name != "nt" or _job is not None:
        return
    try:
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(ctypes.get_last_error())
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(wintypes.HANDLE(job), JobObjectExtendedLimitInformation,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error())
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        if not k32.AssignProcessToJobObject(wintypes.HANDLE(job), k32.GetCurrentProcess()):
            raise OSError(ctypes.get_last_error())
        _job = job          # keep the handle open for the life of the process
    except Exception as e:  # never fatal: worst case a helper process is left running
        log.warning("could not set up child-process cleanup: %s", e)


def child_preexec():
    """preexec_fn for subprocess.Popen on Linux; None elsewhere."""
    if not sys.platform.startswith("linux"):
        return None

    def _set_pdeathsig():
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            libc.prctl(1, 15)        # PR_SET_PDEATHSIG, SIGTERM
        except Exception:
            pass
    return _set_pdeathsig
