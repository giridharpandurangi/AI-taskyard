"""Windows job objects: a group that holds a program and every program it starts, so they can
be stopped together, also ones still running after the program itself ended. A program
can't leave the group, and if AI Taskyard itself is killed, Windows ends the group too.

Windows only; procs.py imports this only there."""

from __future__ import annotations

import ctypes
import functools
from ctypes import wintypes

CREATE_SUSPENDED = 0x00000004  # a process flag: start the program paused
_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMITS = 9  # JobObjectExtendedLimitInformation
_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001  # what putting a process in a job needs
_SNAPSHOT_THREADS = 0x00000004
_SUSPEND_RESUME = 0x0002
_FAILED = 0xFFFFFFFF


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in ("Reads", "Writes", "Others", "ReadBytes", "WriteBytes", "OtherBytes")
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


@functools.cache
def _kernel32() -> ctypes.WinDLL:
    k = ctypes.WinDLL("kernel32")  # its own copy, so the types set here stay here
    handle = wintypes.HANDLE
    k.CreateJobObjectW.restype = handle
    k.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [handle, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k.OpenProcess.restype = handle
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [handle, handle]
    k.TerminateJobObject.argtypes = [handle, wintypes.UINT]
    k.CloseHandle.argtypes = [handle]
    k.CreateToolhelp32Snapshot.restype = handle
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Thread32First.argtypes = [handle, ctypes.POINTER(_ThreadEntry)]
    k.Thread32Next.argtypes = [handle, ctypes.POINTER(_ThreadEntry)]
    k.OpenThread.restype = handle
    k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.ResumeThread.restype = wintypes.DWORD
    k.ResumeThread.argtypes = [handle]
    return k


def job_for(pid: int) -> int | None:
    """Put process `pid` in a new job that ends everything in it when its handle is closed.
    The job's handle, or None if Windows refused."""
    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
    process = k.OpenProcess(_SET_QUOTA_AND_TERMINATE, False, pid)
    try:
        ok = (
            bool(process)
            and bool(
                k.SetInformationJobObject(
                    job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
                )
            )
            and bool(k.AssignProcessToJobObject(job, process))
        )
    finally:
        if process:
            k.CloseHandle(process)
    if not ok:
        k.CloseHandle(job)
        return None
    return job


def resume(pid: int) -> bool:
    """Let a program started paused (CREATE_SUSPENDED) run. False if it couldn't be."""
    k = _kernel32()
    snapshot = k.CreateToolhelp32Snapshot(_SNAPSHOT_THREADS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return False
    resumed = False
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = k.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = k.OpenThread(_SUSPEND_RESUME, False, entry.th32ThreadID)
                if thread:
                    resumed = k.ResumeThread(thread) != _FAILED or resumed
                    k.CloseHandle(thread)
            more = k.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        k.CloseHandle(snapshot)
    return resumed


def end(job: int) -> None:
    """Stop everything in the job, and let go of it."""
    k = _kernel32()
    k.TerminateJobObject(job, 1)
    k.CloseHandle(job)
