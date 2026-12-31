"""Which Windows process a number means, held still long enough to act on it.

Windows gives a process number to a new program as soon as the old one is gone, so a number that was
checked and then handed to taskkill can reach a stranger. It never reuses a number while anyone holds
a handle to its process. `hold` opens one: check the process, act on the number, then close it.

`below` finds the Windows processes under some held ones. Parent numbers alone are not proof, for the
same reason; a process counts only when it started after the parent it names, while that parent's
number could not have belonged to anyone else.

Off Windows nothing can be held: `hold` returns None and callers end nothing.
"""
from __future__ import annotations

import ctypes
import os
import time
from typing import Callable, Iterable, Optional

_ACCESS = 0x1000 | 0x100000        # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
_WAIT_TIMEOUT = 0x102
_kernel = None


class _Entry(ctypes.Structure):
    """PROCESSENTRY32W with fixed sizes: a C `long` is 8 bytes under MSYS2 and 4 on Windows."""
    _fields_ = [("size", ctypes.c_uint32), ("usage", ctypes.c_uint32), ("pid", ctypes.c_uint32),
                ("heap", ctypes.c_uint64), ("module", ctypes.c_uint32), ("threads", ctypes.c_uint32),
                ("ppid", ctypes.c_uint32), ("priority", ctypes.c_int32), ("flags", ctypes.c_uint32),
                ("name", ctypes.c_uint16 * 260)]


def _k():
    global _kernel
    if _kernel is None:
        k = ctypes.WinDLL("kernel32") if os.name == "nt" else ctypes.CDLL("kernel32.dll")
        k.OpenProcess.restype = ctypes.c_void_p
        k.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        k.CloseHandle.argtypes = (ctypes.c_void_p,)
        k.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        k.WaitForSingleObject.restype = ctypes.c_uint32
        k.GetProcessTimes.argtypes = (ctypes.c_void_p,) + (ctypes.c_void_p,) * 4
        k.ProcessIdToSessionId.argtypes = (ctypes.c_uint32, ctypes.c_void_p)
        k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k.CreateToolhelp32Snapshot.argtypes = (ctypes.c_uint32, ctypes.c_uint32)
        k.Process32FirstW.argtypes = k.Process32NextW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        _kernel = k
    return _kernel


class Held:
    """One running process whose number cannot be reused until `close`."""

    def __init__(self, pid: int, handle, created: int, session: int, name: str = "") -> None:
        self.pid, self.created, self.session, self.name = pid, created, session, name
        self.parent = 0                # the number of the held process `below` found it under
        self._handle = handle

    def alive(self) -> bool:
        return self._handle is not None and _k().WaitForSingleObject(self._handle, 0) == _WAIT_TIMEOUT

    def close(self) -> None:
        if self._handle is not None:
            _k().CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "Held":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def hold(winpid: Optional[int]) -> Optional[Held]:
    """The running process `winpid` names right now, held; None when there is none, or when Windows
    does not let this user open it."""
    if not winpid or winpid < 0:
        return None
    try:
        k = _k()
    except OSError:
        return None
    handle = k.OpenProcess(_ACCESS, 0, winpid)
    if not handle:
        return None
    times, session = (ctypes.c_uint64 * 4)(), ctypes.c_uint32()
    at = ctypes.addressof(times)
    known = (k.GetProcessTimes(handle, at, at + 8, at + 16, at + 24)
             and k.ProcessIdToSessionId(winpid, ctypes.byref(session)))
    held = Held(winpid, handle, times[0], session.value)
    if known and held.alive():
        return held
    held.close()
    return None


def now() -> int:
    """The time in the units of `Held.created`: 100 ns steps since 1601."""
    return time.time_ns() // 100 + 116_444_736_000_000_000


def created(winpid: Optional[int]) -> Optional[int]:
    """When the process holding `winpid` started, in Windows' own units; None when unknown. Kept
    beside a saved number, it tells the same process from a later one with that number."""
    held = hold(winpid)
    if held is None:
        return None
    with held:
        return held.created


def processes() -> dict[int, tuple[int, str]]:
    """{pid: (the parent number it was started with, program name)} for every Windows process."""
    k, table = _k(), {}
    snap = k.CreateToolhelp32Snapshot(0x2, 0)              # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return table
    try:
        entry = _Entry(size=ctypes.sizeof(_Entry))
        more = k.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            name = "".join(map(chr, entry.name)).split("\0", 1)[0]
            table[entry.pid] = (entry.ppid, name)
            more = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return table


def _walk(roots: Iterable[Held], table: dict, get: Callable[[int], Optional[Held]],
          keep_out: set) -> list[Held]:
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _name) in table.items():
        kids.setdefault(ppid, []).append(pid)
    found, seen, stack = [], {r.pid for r in roots} | set(keep_out), list(roots)
    while stack:
        parent = stack.pop()
        for pid in kids.get(parent.pid, []):
            if pid in seen:
                continue
            child = get(pid)
            # Older than its parent: the parent it names is gone and the number was reused.
            # Another Windows session: a program on the user's own desktop.
            if child is None or child.created < parent.created or child.session != parent.session:
                continue
            seen.add(pid)
            child.name, child.parent = table[pid][1], parent.pid
            found.append(child)
            stack.append(child)
    return found


def below(roots: Iterable[Held], keep_out: Iterable[int] = (),
          table: Callable[[], dict] = processes, opener: Callable = hold) -> list[Held]:
    """Every running process under the held `roots`, each held; the caller closes them. `keep_out`
    pids are left out with everything under them.

    The process list is read twice. The first pass opens each candidate, but a number may have
    changed hands between the list and the opening; the second list is read while all of them are
    held, so what it says about a number is about the process held."""
    roots, out = list(roots), set(keep_out)
    opened: dict[int, Optional[Held]] = {}

    def get(pid: int) -> Optional[Held]:
        if pid not in opened:
            opened[pid] = opener(pid)
        return opened[pid]
    found: list[Held] = []
    try:
        _walk(roots, table(), get, out)
        found = _walk(roots, table(), opened.get, out)
    finally:
        kept = {id(h) for h in found}
        for held in opened.values():
            if held is not None and id(held) not in kept:
                held.close()
    return found
