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


def _read(ap, dp, address: int) -> int | None:
    """Read a word, or None while the target cannot answer."""
    try:
        return ap.read32(address)
    except _NOT_READY:
        for step in (dp.clear_sticky_err, dp.power_up_debug):
            try:
                step()
            except _NOT_READY:
                pass
        return None


def _valid(dhcsr: int) -> bool:
    # A faulted transfer can return all ones; a write echo returns the DBGKEY half-word.
    return dhcsr != 0xFFFFFFFF and dhcsr >> 16 != 0x05FA


def _system_reset(ap) -> None:
    try:
        ap.write32(_AIRCR, _SYSRESETREQ)
    except _NOT_READY:
        pass  # the reset can cut off the write response
    sleep(_RESET_SETTLE)


def _poll(ap, dp, deadline: float, done: Callable[[int | None], bool]) -> tuple[int | None, bool]:
    """Poll DHCSR until ``done`` holds or the deadline passes; ``done`` sees None for a
    read the target could not answer.

    Returns the last valid DHCSR, or None if none was read, and whether ``done`` held.
    """
    last = None
    stop = monotonic() + deadline
    while True:
        dhcsr = _read(ap, dp, _DHCSR)
        if dhcsr is not None and not _valid(dhcsr):
            dhcsr = None
        last = last if dhcsr is None else dhcsr
        if done(dhcsr):
            return last, True
        if monotonic() >= stop:
            return last, False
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
    _system_reset(ap)
    previous = False

    def stable_halt(dhcsr: int | None) -> bool:
        # Halted and retiring nothing, on two consecutive reads.
        nonlocal previous
        halted = dhcsr is not None and bool(dhcsr & _S_HALT) and not dhcsr & _S_RETIRE_ST
        settled, previous = halted and previous, halted
        return settled

    _, halted = _poll(ap, dp, HALT_DEADLINE, stable_halt)
    if not secure:
        ap.write32(_DEMCR, ap.read32(_DEMCR) & ~_VC_CORERESET)
    problem = None
    if not halted:
        problem = "The core did not halt after the secure bootloader"
    elif secure and ap.read32(_SCRATCH0) & 1:
        problem = "The secure bootloader did not take the halt request"
    if problem:
        if secure:
            _withdraw_halt_request(ap)
        raise ValueError(f"{problem}; nothing was programmed. Power-cycle the board and retry")


def _withdraw_halt_request(ap) -> None:
    # Otherwise the SBL may halt on a later reset instead of starting the application.
    try:
        ap.write32(_SCRATCH0, ap.read32(_SCRATCH0) & ~1)
    except _NOT_READY:
        pass


def boot(ap, dp) -> int | None:
    """Run the core and request a system reset.

    Returns DHCSR once the core leaves halt, else the last valid DHCSR at the deadline,
    or None if none could be read.
    """
    with _flat_fault_handling(dp):
        return _boot(ap, dp)


def _boot(ap, dp) -> int | None:
    ap.write32(_DEMCR, ap.read32(_DEMCR) & ~_VC_CORERESET)
    ap.write32(_DHCSR, _DBGKEY_DEBUGEN)
    _system_reset(ap)
    dhcsr, _ = _poll(ap, dp, BOOT_DEADLINE, lambda d: d is not None and not d & _S_HALT)
    return dhcsr


def restart(ap, dp) -> None:
    """Best-effort boot after a failure, so that error is the one reported."""
    try:
        boot(ap, dp)
    except _NOT_READY:
        pass
