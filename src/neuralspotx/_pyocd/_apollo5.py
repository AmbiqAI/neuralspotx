"""Apollo5 bootloader handoff around programming (#387).

The Apollo510 pack loader calls boot-ROM helpers that are unreachable once an
application runs: its first erase takes an instruction bus fault. Ambiq's J-Link
reset script for the part avoids this by asking the secure bootloader (SBL) to halt
when it finishes, before it starts the application. ``halt_after_bootloader`` ports
that sequence. The probe's reset line does not restart the EVB, so ``boot`` requests a
system reset and lets the SBL start the new image.

While the SBL runs, debug accesses fault; both waits use ``_dhcsr``, which handles
each fault once and treats it as "not ready" until the deadline.
"""

from time import sleep

from pyocd.core import exceptions

from ._dhcsr import (
    BOOT_DEADLINE,
    DHCSR,
    NOT_READY,
    S_HALT,
    S_RETIRE_ST,
    flat_fault_handling,
    left_halt,
    poll,
    read,
)

_DEMCR = 0xE000EDFC
_AIRCR = 0xE000ED0C
# MCUCTRL register offsets and the secure-boot test; pack intake checks them against the SVD.
BOOTLOADER = 0x1B8
SCRATCH0 = 0x1C0  # bit 0 asks the SBL to halt when it finishes
SECURE_MASK, SECURE = 0x0C000000, 0x04000000  # BOOTLOADER.SECBOOTFEATURE == ENABLED
_VC_CORERESET = 1 << 0
_DBGKEY_DEBUGEN = 0xA05F0001  # C_DEBUGEN set, C_HALT clear: run
_SYSRESETREQ = 0x05FA0004
_RESET_SETTLE = 0.35  # the vendor script's wait before polling
HALT_DEADLINE = 4.0


def _system_reset(ap) -> None:
    # On silicon the write completes before the reset. A fault means the request may not
    # have arrived, and a core resumed in the flash loader would look like a boot.
    try:
        ap.write32(_AIRCR, _SYSRESETREQ)
    except NOT_READY as fault:
        raise ValueError(
            "The system reset request was not acknowledged; power-cycle the board"
        ) from fault
    sleep(_RESET_SETTLE)


def halt_after_bootloader(ap, dp, mcuctrl: int) -> None:
    """Reset into the SBL and leave the core halted where it would start the application."""
    with flat_fault_handling(dp):
        _halt_after_bootloader(ap, dp, mcuctrl)


def _halt_after_bootloader(ap, dp, mcuctrl: int) -> None:
    secure = ap.read32(mcuctrl + BOOTLOADER) & SECURE_MASK == SECURE
    request = mcuctrl + SCRATCH0 if secure else _DEMCR
    ap.write32(request, ap.read32(request) | 1)  # SCRATCH0 bit 0, or VC_CORERESET
    previous = False

    def stable_halt(dhcsr: int | None) -> bool:
        # Halted and retiring nothing, on two consecutive reads.
        nonlocal previous
        halted = dhcsr is not None and bool(dhcsr & S_HALT) and not dhcsr & S_RETIRE_ST
        settled, previous = halted and previous, halted
        return settled

    try:
        _system_reset(ap)
        result = poll(ap, dp, HALT_DEADLINE, stable_halt)
        problem, cause = None, result.fault
        if not result.done:
            problem = "The core did not halt after the secure bootloader"
        elif secure:
            # The SBL clears the request when it takes it.
            taken = read(ap, dp, request)
            if isinstance(taken, BaseException) or taken & 1:
                problem = "The secure bootloader did not take the halt request"
                cause = taken if isinstance(taken, BaseException) else None
        if problem:
            raise ValueError(
                f"{problem}; nothing was programmed. Retry, and power-cycle the board if it "
                "does not respond"
            ) from cause
    except BaseException:
        # Any exit, a probe error included: left set, the request would halt a later
        # reset as well.
        _clear_bit(ap, request, 1, strict=False)
        raise
    if not secure:
        # Ambiq's script clears DEMCR with "& 0x1", keeping only VC_CORERESET; this clears it.
        _clear_bit(ap, _DEMCR, 1, strict=True)


# Best-effort cleanup after a failure swallows any pyOCD error, a lost probe included,
# so the original failure is the one reported.
_CLEANUP = (exceptions.Error, RecursionError)


def _clear_bit(ap, address: int, bit: int, *, strict: bool) -> None:
    try:
        ap.write32(address, ap.read32(address) & ~bit)
    except _CLEANUP:
        if strict:
            raise


def boot(ap, dp) -> tuple[int | None, BaseException | None]:
    """Run the core and request a system reset.

    Returns DHCSR once the core has left halt and retired an instruction or sleeps, else
    the last valid DHCSR at the deadline (None if none was read), with the last read fault.
    """
    with flat_fault_handling(dp):
        return _boot(ap, dp)


def request_boot(ap) -> None:
    """Run the core and request a system reset; also the Apollo4 Plus EVB's boot."""
    ap.write32(_DEMCR, ap.read32(_DEMCR) & ~_VC_CORERESET)
    ap.write32(DHCSR, _DBGKEY_DEBUGEN)
    _system_reset(ap)


def _boot(ap, dp) -> tuple[int | None, BaseException | None]:
    request_boot(ap)

    result = poll(ap, dp, BOOT_DEADLINE, left_halt)
    return result.dhcsr, result.fault


def restart(ap, dp) -> None:
    """Best-effort boot after a failure, so that error is the one reported."""
    try:
        boot(ap, dp)
    except (ValueError, *_CLEANUP):
        pass
