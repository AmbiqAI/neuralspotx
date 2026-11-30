"""Per-subprocess process-tree containment.

POSIX gets process-tree termination "for free" via ``start_new_session=True``
+ ``killpg``: every grandchild inherits the new process group, so one
``killpg(SIGKILL)`` reaps ``cmake``, ``ninja``, ``cl.exe``, link.exe, etc.

Windows has no such inheritance.  ``proc.kill()`` only terminates the
direct child, so a hung ``cmake`` would leave ``ninja`` and the compiler
running in the background — the "ghost ninja" problem.

The Win32 fix is a Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``:
any process assigned to the job (and every descendant it spawns) is
guaranteed to die when the job handle is closed or ``TerminateJobObject``
is called.  We attach the child immediately after ``Popen`` and keep the
handle alive until ``_close_container`` is called from the wait/teardown
path.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import time


def _group_alive(pgid: int) -> bool:
    """Whether any process is still in process group *pgid*."""

    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _leads_group(proc: subprocess.Popen) -> bool:
    try:
        return os.getpgid(proc.pid) == proc.pid
    except ProcessLookupError:
        # The leader is gone; its group may still have members.
        return True
    except OSError:
        return False


def _terminate_posix_group(proc: subprocess.Popen, *, grace_s: float = 2.0) -> None:
    """SIGTERM the process group, then SIGKILL whatever is left.

    Children start in their own session, so the leader's pid is the group
    id, which stays in use while any member is alive, even after the leader
    exits. A descendant that ignores SIGTERM (and may hold an output pipe
    open) is therefore still reached, whether or not the leader is gone.
    A child that does not lead its own group is signalled on its own, so
    nsx never signals its own group.
    """

    pgid = proc.pid
    if not _leads_group(proc):
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
        return

    if proc.poll() is not None and not _group_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _group_alive(pgid):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


class _ProcessContainer:
    """Per-subprocess container that owns the Win32 Job handle (if any).

    On POSIX this is just a sentinel; the heavy lifting is done by
    ``start_new_session=True`` + ``killpg`` on the process group.
    """

    __slots__ = ("_job_handle", "_kill_immediately")

    def __init__(self, *, kill_immediately: bool = False) -> None:
        self._kill_immediately = kill_immediately
        self._job_handle: int | None = None

    def attach(self, proc: subprocess.Popen) -> None:
        if os.name != "nt":
            return
        try:
            self._job_handle = _create_kill_on_close_job()
            _assign_process_to_job(
                self._job_handle,
                int(proc._handle),  # ty: ignore[unresolved-attribute]  # CPython-private Win32 HANDLE; no public accessor
            )
        except (OSError, AttributeError, TypeError, ValueError):
            # Best-effort: if Job Object creation/assignment fails (rare —
            # nested jobs on pre-Win8, restricted desktops), fall back to
            # the ``proc.kill()`` path.  We must NOT raise here or
            # we would mask the user's command.
            self._close_handle()

    def signal_immediate_stop(self, proc: subprocess.Popen) -> bool:
        """Signal a time-sensitive POSIX worker before shutdown waits for any other child."""
        if os.name == "nt" or not self._kill_immediately:
            return False
        try:
            if _leads_group(proc):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        return True

    def terminate(self, proc: subprocess.Popen) -> None:
        """Kill the entire tree rooted at *proc*."""
        if os.name != "nt":
            if self.signal_immediate_stop(proc):
                self.reap(proc)
            else:
                _terminate_posix_group(proc)
            return
        if proc.poll() is not None:
            self._close_handle()
            return
        try:
            if self._job_handle is not None:
                _terminate_job(self._job_handle)
            else:
                proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        except (ProcessLookupError, OSError):
            pass
        finally:
            self._close_handle()

    @staticmethod
    def reap(proc: subprocess.Popen) -> None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def close(self) -> None:
        """Release the job handle once the child exits cleanly."""
        self._close_handle()

    def _close_handle(self) -> None:
        if self._job_handle is None:
            return
        handle = self._job_handle
        self._job_handle = None
        try:
            _close_handle(handle)
        except OSError:
            pass


if os.name == "nt":  # pragma: no cover - exercised on the Windows CI lane
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # JobObjectExtendedLimitInformation = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_void_p),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _create_kill_on_close_job() -> int:
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            handle,
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(handle)
            raise ctypes.WinError(err)
        return int(handle)

    def _assign_process_to_job(job_handle: int, process_handle: int) -> None:
        if not _kernel32.AssignProcessToJobObject(job_handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def _terminate_job(job_handle: int) -> None:
        if not _kernel32.TerminateJobObject(job_handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def _close_handle(handle: int) -> None:
        if not _kernel32.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())

else:

    def _create_kill_on_close_job() -> int:  # pragma: no cover - POSIX stub
        raise OSError("Job Objects are Windows-only")

    def _assign_process_to_job(job_handle: int, process_handle: int) -> None:  # pragma: no cover
        raise OSError("Job Objects are Windows-only")

    def _terminate_job(job_handle: int) -> None:  # pragma: no cover
        raise OSError("Job Objects are Windows-only")

    def _close_handle(handle: int) -> None:  # pragma: no cover
        raise OSError("Job Objects are Windows-only")
