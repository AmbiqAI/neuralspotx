"""Connect-time discovery guards, exercised against pyOCD's real init sequences."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pyocd.coresight.coresight_target import CoreSightTarget
from pyocd.coresight.discovery import ADIv5Discovery, ADIv6Discovery
from pyocd.utility.sequencer import CallSequence

from neuralspotx._pyocd._connect import (
    APOLLO3,
    APOLLO4,
    APOLLO5,
    ConnectDelegate,
    ConnectProfile,
    GuardedRange,
    connect_profile,
)

CTI_DEVARCH = 0xE0042FBC


class FakeAP:
    """MEM-AP stand-in with pyOCD's per-instance read bindings."""

    def __init__(self, hang=range(CTI_DEVARCH, CTI_DEVARCH + 0x14)):
        self.hang = hang
        self.reads: list[tuple[int, int]] = []
        self.read_memory_block32 = self._block
        self.read_memory = self._single

    def _block(self, address, size):
        self.reads.append((address, size))
        if any(address + 4 * i in self.hang for i in range(size)):
            raise AssertionError(f"probe read {size} words at {address:#x}")
        return [address + 4 * i for i in range(size)]

    def _single(self, address, transfer_size=32, now=True):
        return self._block(address, 1)[0]


def init_sequence(target, per_ap, after=lambda: None):
    discovery = CallSequence(
        ("find_aps", lambda: None),
        ("create_aps", lambda: None),
        ("find_components", lambda: CallSequence(("init_ap.0", lambda: per_ap(target)))),
        ("create_cores", after),
    )
    return CallSequence(("dp_init", lambda: None), ("discovery", lambda: discovery))


def test_pyocd_task_names_still_exist():
    # A pyOCD that renames these tasks must fail here rather than attach unguarded.
    assert CoreSightTarget.create_init_sequence(MagicMock()).has_task("discovery")
    for discoverer in (ADIv5Discovery, ADIv6Discovery):
        assert discoverer(MagicMock()).discover().has_task("find_components")


def test_discovery_reads_guarded_range_as_zero_and_restores():
    ap = FakeAP()
    original_block, original_single = ap.read_memory_block32, ap.read_memory
    target = SimpleNamespace(aps={0: ap, 1: object()})
    seen = {}

    def rom_walk(t):
        # pyOCD's CoreSight-class ID read, a single read32, and a straddling block read.
        seen["devarch"] = t.aps[0].read_memory_block32(CTI_DEVARCH, 5)
        seen["single"] = t.aps[0].read_memory(CTI_DEVARCH + 0xC)
        seen["straddle"] = t.aps[0].read_memory_block32(CTI_DEVARCH - 0xC, 12)
        seen["cidr"] = t.aps[0].read_memory_block32(0xE0042FD0, 12)
        seen["etm"] = t.aps[0].read_memory_block32(0xE0041FBC, 5)

    def after():
        seen["restored_during_init"] = ap.read_memory_block32 == original_block

    delegate = ConnectDelegate(APOLLO4)
    seq = init_sequence(target, rom_walk, after)
    delegate.will_init_target(target, seq)
    seq.invoke()

    assert seen["devarch"] == [0] * 5
    assert seen["single"] == 0
    assert seen["straddle"] == [CTI_DEVARCH - 0xC, CTI_DEVARCH - 8, CTI_DEVARCH - 4] + [0] * 5 + [
        0xE0042FD0 + 4 * i for i in range(4)
    ]
    assert seen["cidr"] == [0xE0042FD0 + 4 * i for i in range(12)]
    assert seen["etm"] == [0xE0041FBC + 4 * i for i in range(5)]
    assert delegate.guarded_words == 11
    assert seen["restored_during_init"]
    assert ap.read_memory_block32 == original_block and ap.read_memory == original_single
    # Outside discovery, the guard no longer intercepts anything.
    with pytest.raises(AssertionError, match="probe read"):
        ap.read_memory_block32(CTI_DEVARCH, 1)


def test_guard_removed_when_discovery_fails():
    ap = FakeAP()
    original = ap.read_memory_block32
    target = SimpleNamespace(aps={0: ap})

    def failing(t):
        raise TimeoutError("probe")

    seq = init_sequence(target, failing)
    ConnectDelegate(APOLLO4).will_init_target(target, seq)
    with pytest.raises(TimeoutError):
        seq.invoke()
    assert ap.read_memory_block32 == original


@pytest.mark.parametrize("profile", [APOLLO3, ConnectProfile("unguarded")])
def test_profiles_without_guards_leave_pyocd_untouched(profile):
    ap = FakeAP(hang=range(0))
    target = SimpleNamespace(aps={0: ap})
    seq = init_sequence(target, lambda t: t.aps[0].read_memory_block32(CTI_DEVARCH, 5))
    before = seq.get_task("discovery")
    ConnectDelegate(profile).will_init_target(target, seq)
    assert seq.get_task("discovery") is before
    seq.invoke()
    assert ap.reads == [(CTI_DEVARCH, 5)]


@pytest.mark.parametrize("missing", ["discovery", "find_components"])
def test_refuses_to_attach_when_pyocd_tasks_change(missing):
    target = SimpleNamespace(aps={0: FakeAP()})
    seq = init_sequence(target, lambda t: None)
    if missing == "discovery":
        seq.remove_task("discovery")
        with pytest.raises(RuntimeError, match="refusing to attach"):
            ConnectDelegate(APOLLO4).will_init_target(target, seq)
        return
    seq.wrap_task("discovery", lambda discovery: discovery.remove_task("find_components"))
    ConnectDelegate(APOLLO4).will_init_target(target, seq)
    with pytest.raises(RuntimeError, match="refusing to attach"):
        seq.invoke()


def test_only_parts_with_attach_evidence_have_profiles():
    assert connect_profile("AMA3B2KK-KBR") is APOLLO3
    assert connect_profile("AMA4B2KP-KXR") is APOLLO4
    assert connect_profile("AP510NFA-CBR") is APOLLO5
    assert connect_profile("AP330MPA-CBR") is APOLLO5
    assert connect_profile("AMA4B2KL-KXR") is APOLLO4
    assert connect_profile("AP510BFA-CBR") is APOLLO5
    assert connect_profile("AP510DLA-CBR") is APOLLO5
    assert connect_profile("AMAP42KP-KBR") is APOLLO4
    # Siblings and other families wait for their own evidence (#387).
    siblings = ("AMA4B2KP-KBR", "AMAP42KL-KBR", "AMA4B2KP")
    apollo5 = ("AP510NFA-IBR", "AP510NFA-CCR", "AP510BFA-CCR", "AP330MPA-CCR", "AP330NPA-CCR")
    for part in (*siblings, *apollo5):
        with pytest.raises(ValueError, match=f"No pyOCD connect profile for part {part};"):
            connect_profile(part)


def test_bad_ranges_rejected():
    for start, end in ((0xE0042FBD, 0xE0042FD0), (0xE0042FD0, 0xE0042FD0)):
        with pytest.raises(ValueError, match="word-aligned"):
            GuardedRange(start, end, "bad")
    assert ConnectProfile("x").discovery_guards == ()


def test_confirm_applied_fails_when_pyocd_skipped_the_hook():
    delegate = ConnectDelegate(APOLLO4)
    with pytest.raises(
        RuntimeError, match=r"without the apollo4 discovery guard.*install pyocd==0\.46\.1"
    ):
        delegate.confirm_applied()
    ConnectDelegate(APOLLO3).confirm_applied()
    target = SimpleNamespace(aps={0: FakeAP()})
    seq = init_sequence(target, lambda t: None)
    delegate.will_init_target(target, seq)
    seq.invoke()
    delegate.confirm_applied()


def test_single_reads_guard_every_byte_they_transfer():
    ap = FakeAP()
    target = SimpleNamespace(aps={0: ap})
    seen = {}

    def reads(t):
        read = t.aps[0].read_memory
        seen["below"] = read(CTI_DEVARCH - 4)
        seen["wide"] = read(CTI_DEVARCH - 4, 64)  # spans into DEVARCH
        seen["byte"] = read(CTI_DEVARCH + 1, 8)
        seen["deferred"] = read(CTI_DEVARCH, now=False)()
        seen["after"] = read(0xE0042FD0)

    delegate = ConnectDelegate(APOLLO4)
    seq = init_sequence(target, reads)
    delegate.will_init_target(target, seq)
    seq.invoke()
    assert seen == {
        "below": CTI_DEVARCH - 4,
        "wide": 0,
        "byte": 0,
        "deferred": 0,
        "after": 0xE0042FD0,
    }
    assert delegate.guarded_words == 3


def test_refuses_when_no_memory_ap_can_be_guarded():
    target = SimpleNamespace(aps={1: object()})
    delegate = ConnectDelegate(APOLLO4)
    seq = init_sequence(target, lambda t: pytest.fail("discovery ran unguarded"))
    delegate.will_init_target(target, seq)
    with pytest.raises(RuntimeError, match="no memory access port"):
        seq.invoke()
    assert not delegate.applied
