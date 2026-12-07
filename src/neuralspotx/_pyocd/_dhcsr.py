"""Read DHCSR after a reset, while the target may not answer yet.

A reset leaves debug unreachable for a while: the Apollo510 secure bootloader runs for
up to about 5.5 s, and an Apollo3 that locks up after a hardware reset faults debug
reads for about 5 s. pyOCD's DP fault handler clears the sticky error with a DP write;
that write faults too, and the handler recurses to Python's limit, firing J-Link log
callbacks at full depth. ``flat_fault_handling`` stops a fault raised while handling a
fault from recursing, and ``poll`` treats faults as "not ready" until its deadline.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic, sleep
from typing import NamedTuple

from pyocd.core import exceptions

DHCSR = 0xE000EDF0
S_HALT = 1 << 17
S_SLEEP = 1 << 18
S_RETIRE_ST = 1 << 24
_POLL = 0.1
# The longest silicon wait seen: a changed image the Apollo510 SBL rejects, about 5.5 s.
BOOT_DEADLINE = 10.0
# RecursionError remains possible if the handler guard cannot be installed.
NOT_READY = (exceptions.Error, RecursionError)
_UNSET = object()


@contextmanager
def flat_fault_handling(dp) -> Iterator[None]:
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


def read(ap, dp, address: int) -> int | BaseException:
    """Read a word, or return the fault while the target cannot answer."""
    try:
        return ap.read32(address)
    except NOT_READY as fault:
        for step in (dp.clear_sticky_err, dp.power_up_debug):
            try:
                step()
            except NOT_READY:
                pass
        return fault


def valid(dhcsr: int) -> bool:
    # A faulted transfer can return all ones; a stale AIRCR write echo carries VECTKEY.
    return dhcsr != 0xFFFFFFFF and dhcsr >> 16 != 0x05FA


class Poll(NamedTuple):
    dhcsr: int | None  # last valid DHCSR, or None if none was read
    done: bool
    fault: BaseException | None  # last read fault, kept as the cause of a later error


def poll(ap, dp, deadline: float, done: Callable[[int | None], bool]) -> Poll:
    """Poll DHCSR until ``done`` holds or the deadline passes; ``done`` sees None for a
    read the target could not answer."""
    last, fault = None, None
    stop = monotonic() + deadline
    while True:
        value = read(ap, dp, DHCSR)
        dhcsr = None
        if isinstance(value, BaseException):
            fault = value
        elif valid(value):
            dhcsr = last = value
        if done(dhcsr):
            return Poll(last, True, fault)
        if monotonic() >= stop:
            return Poll(last, False, fault)
        sleep(_POLL)


def left_halt(dhcsr: int | None) -> bool:
    """The state the post-reset check accepts: out of halt, and retired or sleeping."""
    return dhcsr is not None and not dhcsr & S_HALT and bool(dhcsr & (S_RETIRE_ST | S_SLEEP))


def wait_left_halt(ap, dp) -> tuple[int | None, BaseException | None]:
    """Poll DHCSR after a reset until the core has left halt, or until the deadline.

    Returns the last valid DHCSR (None if none was read) and the last read fault.
    """
    with flat_fault_handling(dp):
        result = poll(ap, dp, BOOT_DEADLINE, left_halt)
    return result.dhcsr, result.fault
