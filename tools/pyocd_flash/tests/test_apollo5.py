"""Apollo5 bootloader handoff and boot, against a scripted debug port."""

import pytest
from pyocd.core import exceptions
from sim_probe import Probe

from neuralspotx._pyocd import _apollo5 as apollo5

BOOTLDR, SCRATCH0, DEMCR, DHCSR, AIRCR = 0x400201B8, 0x400201C0, 0xE000EDFC, 0xE000EDF0, 0xE000ED0C
SECURE, NON_SECURE = 0xA4000005, 0xA0000005  # bench BOOTLDR, and with secure boot off
HALTED, HALTED_RETIRED, RUNNING = 0x00130003, 0x01130003, 0x01110001
FAULT = exceptions.TransferFaultError("Unspecified error.")


class Chip:
    """Words the test scripts; DHCSR reads follow ``dhcsr`` once AIRCR is written."""

    def __init__(self, bootldr, dhcsr, *, scratch_after_reset=0):
        self.words = {BOOTLDR: bootldr, SCRATCH0: 0, DEMCR: 0x01000000}
        self.dhcsr = list(dhcsr)
        self.scratch_after_reset = scratch_after_reset
        self.log = []
        self.dp_recoveries = 0

    def read32(self, address):
        if address == DHCSR:
            value = self.dhcsr.pop(0) if len(self.dhcsr) > 1 else self.dhcsr[0]
            if isinstance(value, BaseException):
                raise value
            return value
        return self.words[address]

    def write32(self, address, value):
        self.log.append((address, value))
        if address == AIRCR:
            self.words[SCRATCH0] &= self.scratch_after_reset | ~1
            raise FAULT  # the reset can cut off the write response
        self.words[address] = value

    # Debug port.
    def clear_sticky_err(self):
        self.dp_recoveries += 1
        raise RecursionError  # pyOCD's fault handler recursing while the SBL runs

    def power_up_debug(self):
        return True


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(apollo5, "monotonic", lambda: now[0])
    monkeypatch.setattr(apollo5, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_secure_handoff_asks_the_bootloader_to_halt():
    # Bench sequence: a fault while the SBL runs, a retiring halt, then a settled halt.
    chip = Chip(SECURE, [FAULT, HALTED_RETIRED, HALTED, HALTED])
    apollo5.halt_after_bootloader(chip, chip)
    assert chip.log == [(SCRATCH0, 1), (AIRCR, 0x05FA0004)]
    assert chip.dp_recoveries == 1 and chip.words[SCRATCH0] == 0


def test_non_secure_handoff_uses_the_reset_vector_catch():
    chip = Chip(NON_SECURE, [HALTED, HALTED])
    apollo5.halt_after_bootloader(chip, chip)
    assert chip.log == [(DEMCR, 0x01000001), (AIRCR, 0x05FA0004), (DEMCR, 0x01000000)]


@pytest.mark.parametrize(
    "dhcsr",
    [
        [RUNNING],  # never halts
        [HALTED, FAULT],  # a halt is not settled across an unanswered read
        [0xFFFFFFFF],  # faulted reads
        [RecursionError()],
    ],
)
def test_handoff_without_a_settled_halt_withdraws_the_request(dhcsr, clock):
    chip = Chip(SECURE, dhcsr, scratch_after_reset=1)
    with pytest.raises(ValueError, match="did not halt after the secure bootloader; nothing"):
        apollo5.halt_after_bootloader(chip, chip)
    assert chip.words[SCRATCH0] == 0
    assert apollo5.HALT_DEADLINE <= clock[0] < apollo5.HALT_DEADLINE + 1


def test_handoff_requires_the_bootloader_to_take_the_request():
    chip = Chip(SECURE, [HALTED, HALTED], scratch_after_reset=1)
    with pytest.raises(ValueError, match="did not take the halt request"):
        apollo5.halt_after_bootloader(chip, chip)
    assert chip.words[SCRATCH0] == 0


def test_boot_runs_the_core_and_waits_out_a_rejected_image(clock):
    # A changed image the SBL rejects: halted, then about 5 s of unanswered reads.
    chip = Chip(SECURE, [0x04130003, *[RecursionError()] * 50, 0x01150001])
    chip.words[DEMCR] = 0x01000001
    assert apollo5.boot(chip, chip) == 0x01150001
    assert chip.log == [(DEMCR, 0x01000000), (DHCSR, 0xA05F0001), (AIRCR, 0x05FA0004)]
    assert 5 < clock[0] < apollo5.BOOT_DEADLINE


def test_boot_reports_the_last_state_at_the_deadline(clock):
    chip = Chip(SECURE, [HALTED, FAULT])
    assert apollo5.boot(chip, chip) == HALTED
    assert apollo5.BOOT_DEADLINE <= clock[0] < apollo5.BOOT_DEADLINE + 1
    assert apollo5.boot(Chip(SECURE, [FAULT]), chip) is None


def test_restart_after_a_failure_tolerates_an_unanswering_target():
    chip = Chip(SECURE, [RUNNING])

    def fault(*args):
        raise FAULT

    chip.read32 = fault
    with pytest.raises(exceptions.TransferFaultError):
        apollo5.boot(chip, chip)
    apollo5.restart(chip, chip)  # the caller reports its own failure instead


class Unreachable(Probe):
    """A simulated target whose AP reads and DP writes fault, as while the SBL runs."""

    unreachable = False

    def read_ap(self, addr, now=True):
        if self.unreachable:
            raise exceptions.TransferFaultError("Unspecified error.")
        return super().read_ap(addr, now)

    def write_dp(self, addr, data):
        if self.unreachable:
            raise exceptions.TransferFaultError("Unspecified error.")
        super().write_dp(addr, data)


@pytest.mark.parametrize("guarded", [True, False])
def test_faults_while_unreachable_do_not_recurse(tmp_path, monkeypatch, guarded):
    """pyOCD's DP handler clears sticky errors with a DP write that faults too."""
    from neuralspotx._pyocd import _device as device
    from neuralspotx._pyocd._connect import APOLLO5

    monkeypatch.chdir(tmp_path)
    probe = Unreachable()
    session, _ = device.guarded_session(probe, "cortex_m", APOLLO5, tmp_path)
    session.open()
    try:
        ap, dp = session.target.selected_core.ap, session.target.dp
        probe.unreachable = True
        if guarded:
            with apollo5._flat_fault_handling(dp):
                assert "_handle_error" in vars(dp)
                with pytest.raises(exceptions.TransferFaultError):
                    ap.read32(DHCSR)
            assert "_handle_error" not in vars(dp)  # the class handler is restored
        else:
            with pytest.raises(RecursionError):  # sensitivity: pyOCD alone recurses
                ap.read32(DHCSR)
        probe.unreachable = False
        assert ap.read32(0x40020000) == 0x08342050
    finally:
        session.close()
