"""Apollo5 bootloader handoff around programming (#387).

The Apollo510 pack loader calls boot-ROM helpers that are unreachable once an
application runs: its first erase takes an instruction bus fault. Ambiq's J-Link
reset script for the part avoids this by asking the secure bootloader (SBL) to halt
when it finishes, before it starts the application. ``halt_after_bootloader`` ports
that sequence. The probe's reset line does not restart the EVB, so ``boot`` requests a
system reset and lets the SBL start the new image.

While the SBL runs, debug accesses fault. pyOCD's DP fault handler clears the sticky
error with a DP write; that write faults too, and the handler recurses to Python's
limit, firing J-Link log callbacks at full depth. ``_flat_fault_handling`` stops a
fault raised while handling a fault from recursing. Both waits treat faults as "not
ready" and give up only at their deadline.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic, sleep
from typing import NamedTuple

from pyocd.core import exceptions

_DHCSR = 0xE000EDF0
_DEMCR = 0xE000EDFC
_AIRCR = 0xE000ED0C
_BOOTLDR = 0x400201B8  # MCUCTRL_BOOTLDR
_SCRATCH0 = 0x400201C0  # MCUCTRL_SCRATCH0; bit 0 asks the SBL to halt when it finishes
_SECURE_MASK, _SECURE = 0x0C000000, 0x04000000  # BOOTLDR secure boot enabled
_VC_CORERESET = 1 << 0
_DBGKEY_DEBUGEN = 0xA05F0001  # C_DEBUGEN set, C_HALT clear: run
_SYSRESETREQ = 0x05FA0004
_S_HALT = 1 << 17
_S_SLEEP = 1 << 18
_S_RETIRE_ST = 1 << 24
_RESET_SETTLE = 0.35  # the vendor script's wait before polling
_POLL = 0.1
HALT_DEADLINE = 4.0
# A changed image the SBL rejects keeps debug unreachable for about 5.5 s.
BOOT_DEADLINE = 10.0
# RecursionError remains possible if the handler guard cannot be installed.
_NOT_READY = (exceptions.Error, RecursionError)
_UNSET = object()


@contextmanager
def _flat_fault_handling(dp) -> Iterator[None]:
    """Handle each DP fault once; a fault while handling one propagates to its caller."""
    handle = getattr(dp, "_handle_error", None)
    if not callable(handle):
        yield
        return
    own = vars(dp).get("_handle_error", _UNSET)
    active = False

    def handle_once(error: Exception, num: int) -> None:
        nonlocal active
        if active:
            return  # the nested DP access re-raises its own fault
        active = True
        try:
            handle(error, num)
        finally:
            active = False

    dp._handle_error = handle_once
    try:
        yield
    finally:
        if own is _UNSET:
            del dp._handle_error
        else:
            dp._handle_error = own


def _read(ap, dp, address: int) -> int | BaseException:
    """Read a word, or return the fault while the target cannot answer."""
    try:
        return ap.read32(address)
    except _NOT_READY as fault:
        for step in (dp.clear_sticky_err, dp.power_up_debug):
            try:
                step()
            except _NOT_READY:
                pass
        return fault


def _valid(dhcsr: int) -> bool:
    # A faulted transfer can return all ones; a stale AIRCR write echo carries VECTKEY.
    return dhcsr != 0xFFFFFFFF and dhcsr >> 16 != 0x05FA


def _system_reset(ap) -> None:
    # On silicon the write completes before the reset. A fault means the request may not
    # have arrived, and a core resumed in the flash loader would look like a boot.
    try:
        ap.write32(_AIRCR, _SYSRESETREQ)
    except _NOT_READY as fault:
        raise ValueError(
            "The system reset request was not acknowledged; power-cycle the board"
        ) from fault
    sleep(_RESET_SETTLE)


class _Poll(NamedTuple):
    dhcsr: int | None  # last valid DHCSR, or None if none was read
    done: bool
    fault: BaseException | None  # last read fault, kept as the cause of a later error


def _poll(ap, dp, deadline: float, done: Callable[[int | None], bool]) -> _Poll:
    """Poll DHCSR until ``done`` holds or the deadline passes; ``done`` sees None for a
    read the target could not answer."""
    last, fault = None, None
    stop = monotonic() + deadline
    while True:
        value = _read(ap, dp, _DHCSR)
        dhcsr = None
        if isinstance(value, BaseException):
            fault = value
        elif _valid(value):
            dhcsr = last = value
        if done(dhcsr):
            return _Poll(last, True, fault)
        if monotonic() >= stop:
            return _Poll(last, False, fault)
        sleep(_POLL)


def halt_after_bootloader(ap, dp) -> None:
    """Reset into the SBL and leave the core halted where it would start the application."""
    with _flat_fault_handling(dp):
        _halt_after_bootloader(ap, dp)


def _halt_after_bootloader(ap, dp) -> None:
    secure = ap.read32(_BOOTLDR) & _SECURE_MASK == _SECURE
    if secure:
        ap.write32(_SCRATCH0, ap.read32(_SCRATCH0) | 1)
    else:
        ap.write32(_DEMCR, ap.read32(_DEMCR) | _VC_CORERESET)
    try:
        _system_reset(ap)
    except ValueError:
        _clear_bit(ap, _SCRATCH0 if secure else _DEMCR, 1, strict=False)
        raise
    previous = False

    def stable_halt(dhcsr: int | None) -> bool:
        # Halted and retiring nothing, on two consecutive reads.
        nonlocal previous
        halted = dhcsr is not None and bool(dhcsr & _S_HALT) and not dhcsr & _S_RETIRE_ST
        settled, previous = halted and previous, halted
        return settled

    poll = _poll(ap, dp, HALT_DEADLINE, stable_halt)
    problem, cause = None, poll.fault
    if not poll.done:
        problem = "The core did not halt after the secure bootloader"
    elif secure:
        # The SBL clears the request when it takes it.
        taken = _read(ap, dp, _SCRATCH0)
        if isinstance(taken, BaseException) or taken & 1:
            problem = "The secure bootloader did not take the halt request"
            cause = taken if isinstance(taken, BaseException) else None
    if problem:
        # Left set, the request would halt a later reset as well.
        _clear_bit(ap, _SCRATCH0 if secure else _DEMCR, 1, strict=False)
        raise ValueError(
            f"{problem}; nothing was programmed. Retry, and power-cycle the board if it "
            "does not respond"
        ) from cause
    if not secure:
        # Ambiq's script clears DEMCR with "& 0x1", keeping only VC_CORERESET; this clears it.
        _clear_bit(ap, _DEMCR, 1, strict=True)


def _clear_bit(ap, address: int, bit: int, *, strict: bool) -> None:
    try:
        ap.write32(address, ap.read32(address) & ~bit)
    except _NOT_READY:
        if strict:
            raise


def boot(ap, dp) -> tuple[int | None, BaseException | None]:
    """Run the core and request a system reset.

    Returns DHCSR once the core has left halt and retired an instruction or sleeps, else
    the last valid DHCSR at the deadline (None if none was read), with the last read fault.
    """
    with _flat_fault_handling(dp):
        return _boot(ap, dp)


def _boot(ap, dp) -> tuple[int | None, BaseException | None]:
    ap.write32(_DEMCR, ap.read32(_DEMCR) & ~_VC_CORERESET)
    ap.write32(_DHCSR, _DBGKEY_DEBUGEN)
    _system_reset(ap)

    def left_halt(dhcsr: int | None) -> bool:
        # The condition check_reset accepts, so a read during reset does not end the wait.
        return dhcsr is not None and not dhcsr & _S_HALT and bool(dhcsr & (_S_RETIRE_ST | _S_SLEEP))

    poll = _poll(ap, dp, BOOT_DEADLINE, left_halt)
    return poll.dhcsr, poll.fault


def restart(ap, dp) -> None:
    """Best-effort boot after a failure, so that error is the one reported."""
    try:
        boot(ap, dp)
    except (ValueError, *_NOT_READY):
        pass
