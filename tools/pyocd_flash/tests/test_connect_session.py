"""The production session factory guards real pyOCD discovery on a simulated Apollo4 ROM."""

from unittest.mock import MagicMock

import pytest
from pyocd.core import exceptions
from pyocd.coresight.coresight_target import CoreSightTarget
from pyocd.probe.debug_probe import DebugProbe
from pyocd.target import TARGET
from sim_probe import CTI_ID_BLOCK, Probe

from neuralspotx._pyocd import _device as device
from neuralspotx._pyocd._compat import UnsupportedPyOCDError
from neuralspotx._pyocd._connect import APOLLO3, APOLLO4, APOLLO5, RETRY_SECONDS


@pytest.fixture(autouse=True)
def restore_cwd(tmp_path, monkeypatch):
    # pyOCD's Session changes into project_dir; keep later tests out of deleted directories.
    monkeypatch.chdir(tmp_path)


def attach(profile, tmp_path, *, accelerated, target_key="cortex_m"):
    probe = Probe(accelerated=accelerated)
    session, delegate = device.guarded_session(probe, target_key, profile, tmp_path)
    session.open()
    try:
        delegate.confirm_applied()
        target = session.target
        found = [c for c in target.selected_core.ap.rom_table.components]
        result = (probe, delegate, target.read32(0x40020000), len(found))
    finally:
        session.close()
    return result


@pytest.mark.parametrize("accelerated", [False, True])
def test_unguarded_discovery_reads_the_wedging_block(tmp_path, accelerated):
    # Sensitivity check: without the Apollo4 profile, real pyOCD reads the CTI ID block.
    probe, delegate, _, _ = attach(APOLLO3, tmp_path, accelerated=accelerated)
    assert probe.wedged == list(range(CTI_ID_BLOCK.start, CTI_ID_BLOCK.stop, 4))
    assert delegate.guarded_words == 0


@pytest.mark.parametrize("accelerated", [False, True])
def test_apollo4_profile_never_reaches_the_wedging_block(tmp_path, accelerated):
    probe, delegate, chippn, components = attach(APOLLO4, tmp_path, accelerated=accelerated)
    assert probe.wedged == []
    assert delegate.applied and delegate.guarded_words == 5
    assert chippn == 0x08342050
    assert components == 5  # SCS, DWT, FPB, ETM and the unidentified CTI


class PackLikeTarget(CoreSightTarget):
    """Wraps discovery in its own init sequence, as pyOCD's pack targets do."""

    def create_init_sequence(self):
        seq = super().create_init_sequence()
        seq.wrap_task("discovery", lambda discovery: discovery)
        return seq


class OwnInitTarget(CoreSightTarget):
    def init(self):
        self.create_init_sequence().invoke()


def test_guard_composes_with_a_target_that_wraps_discovery(tmp_path, monkeypatch):
    monkeypatch.setitem(TARGET, "nsx_pack_like", PackLikeTarget)
    probe, delegate, _, _ = attach(APOLLO4, tmp_path, accelerated=True, target_key="nsx_pack_like")
    assert probe.wedged == [] and delegate.guarded_words == 5


def test_guarded_profile_refuses_a_target_with_its_own_init(tmp_path, monkeypatch):
    monkeypatch.setitem(TARGET, "nsx_own_init", OwnInitTarget)
    probe = Probe()
    with pytest.raises(UnsupportedPyOCDError, match="will_init_target call in OwnInitTarget"):
        device.guarded_session(probe, "nsx_own_init", APOLLO4, tmp_path)
    assert not probe.is_open


class OwnDelegateTarget(CoreSightTarget):
    def __init__(self, session, *args, **kwargs):
        super().__init__(session, *args, **kwargs)
        self.delegate = object()


def test_guarded_profile_refuses_a_target_with_its_own_delegate(tmp_path, monkeypatch):
    monkeypatch.setitem(TARGET, "nsx_own_delegate", OwnDelegateTarget)
    probe = Probe()
    with pytest.raises(ValueError, match="installs its own delegate"):
        device.guarded_session(probe, "nsx_own_delegate", APOLLO4, tmp_path)
    assert not probe.is_open and probe.wedged == []


def test_session_refuses_a_user_script_delegate(tmp_path):
    (tmp_path / "pyocd_user.py").write_text("def will_connect(): pass\n", encoding="utf-8")
    with pytest.raises(ValueError, match="user script"):
        device.guarded_session(Probe(), "cortex_m", APOLLO3, tmp_path)


def test_bench_attach_check_uses_the_guarded_factory(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "attach_check.py"
    spec = importlib.util.spec_from_file_location("attach_check", script)
    assert spec and spec.loader
    attach_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(attach_check)
    probe = Probe(accelerated=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(CoreSightTarget, "halt", lambda self: None)
    monkeypatch.setattr(CoreSightTarget, "resume", lambda self: None)
    monkeypatch.setattr(CoreSightTarget, "read_core_register", lambda self, name: 0x18572)
    report = attach_check.main(probe.unique_id, "AMA4B2KP-KXR")
    assert probe.wedged == []
    assert report["profile"] == "apollo4" and report["guarded_words"] == 5
    assert report["chippn"] == "0x08342050" and report["halted_pc"] == "0x18572"
    assert report["components"] == ["SCS", "DWT", "FPB", "ETM", "???"]
    # An unmeasured part needs an explicit profile to collect its first evidence.
    with pytest.raises(ValueError, match="No pyOCD connect profile"):
        attach_check.main(probe.unique_id, "AMA4B2KP-KBR")
    probe = Probe(accelerated=True)
    report = attach_check.main(probe.unique_id, "AMA4B2KP-KBR", family="apollo4")
    assert probe.wedged == [] and report["guarded_words"] == 5
    with pytest.raises(SystemExit, match="already has a connect profile"):
        attach_check.main(probe.unique_id, "AMA3B2KK-KBR", family="apollo4")

    def fail(self, name):
        raise TimeoutError("core register")

    resumed = []
    monkeypatch.setattr(CoreSightTarget, "read_core_register", fail)
    monkeypatch.setattr(CoreSightTarget, "resume", lambda self: resumed.append(True))
    with pytest.raises(TimeoutError):
        attach_check.main(Probe().unique_id, "AMA4B2KP-KXR")
    assert resumed == [True]


class FlakyProbe(Probe):
    """Fails the first ``failures`` probe connects, as an AP510 does after failed boots."""

    def __init__(self, failures: int) -> None:
        super().__init__()
        self.failures = failures
        self.connects = 0

    def open(self):
        self.connects += 1
        super().open()

    def read_dp(self, addr, now=True):
        if addr == 0x0 and self.connects <= self.failures:
            raise exceptions.TransferError("no SWD response")
        return super().read_dp(addr, now)


@pytest.mark.parametrize(
    ("profile", "failures", "opened"),
    [(APOLLO5, 3, True), (APOLLO5, 4, False), (APOLLO4, 1, False)],
)
def test_open_session_retries_an_undetected_target(
    tmp_path, monkeypatch, profile, failures, opened
):
    """A fresh real session on the same probe attaches once the target answers again."""
    sleeps = []
    monkeypatch.setattr(device, "sleep", sleeps.append)
    probe = FlakyProbe(failures)
    if opened:
        session, delegate = device.open_session(
            probe, "cortex_m", profile, tmp_path, None, 4_000_000
        )
        try:
            assert session.target.read32(0x40020000) == 0x08342050
        finally:
            session.close()
    else:
        with pytest.raises(exceptions.Error, match="Target not detected"):
            device.open_session(probe, "cortex_m", profile, tmp_path, None, 4_000_000)
    attempts = min(failures + 1, profile.connect_attempts)
    assert probe.connects == attempts
    assert sleeps == [RETRY_SECONDS] * (attempts - 1)
    assert not probe.is_open


def test_open_session_does_not_retry_other_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(device, "sleep", lambda s: pytest.fail("retried"))
    session = MagicMock()
    session.open.side_effect = exceptions.Error("Unexpected DP IDR")
    monkeypatch.setattr(device, "guarded_session", lambda *a: (session, None))
    with pytest.raises(exceptions.Error, match="Unexpected DP IDR"):
        device.open_session(object(), "k", APOLLO5, tmp_path, None, 4_000_000)
    session.close.assert_called_once()


def test_open_session_closes_after_any_failure(tmp_path, monkeypatch):
    """A discovery-guard RuntimeError or KeyboardInterrupt still closes the session."""
    monkeypatch.setattr(device, "sleep", lambda s: pytest.fail("retried"))
    for error in (RuntimeError("found no memory access port to guard"), KeyboardInterrupt()):
        session = MagicMock()
        session.open.side_effect = error
        monkeypatch.setattr(device, "guarded_session", lambda *a, s=session: (s, None))
        with pytest.raises(type(error)):
            device.open_session(object(), "k", APOLLO4, tmp_path, None, 4_000_000)
        session.close.assert_called_once()


def test_apollo5_retry_bound():
    # Documented: up to four attaches, 2 s apart (at most 6 s of waiting).
    assert (APOLLO5.connect_attempts, RETRY_SECONDS) == (4, 2.0)


class CswProbe(Probe):
    """Counts CSW writes on AP 0."""

    csw_writes = 0

    def write_ap(self, addr, data):
        if addr >> 24 == 0 and addr & 0xFC == 0x00:
            self.csw_writes += 1
        super().write_ap(addr, data)


def test_reset_notification_rewrites_the_ap_csw(tmp_path, monkeypatch):
    """Apollo4's nRST clears the AHB-AP CSW; after the notification pyOCD rewrites it (#400)."""
    from pyocd.core.target import Target

    probe = CswProbe()
    session, _ = device.guarded_session(probe, "cortex_m", APOLLO3, tmp_path)
    session.open()
    try:
        ap = session.target.selected_core.ap
        ap.read32(0x40020000)
        before = probe.csw_writes
        ap.read32(0x40020000)
        assert probe.csw_writes == before  # cached
        session.notify(Target.Event.POST_RESET, session.target)
        assert ap.read32(0x40020000) == 0x08342050
        assert probe.csw_writes == before + 1
    finally:
        session.close()


class ResettingProbe(Probe):
    """nRST clears the AHB-AP CSW to byte size, as on Apollo4, and DRW reads then fault
    ``faults`` times, each fault clearing the CSW again. A byte-size DRW read returns
    one valid byte lane and three stale bytes."""

    def __init__(self, faults: int) -> None:
        super().__init__()
        self.faults = faults
        self.asserted = False
        self.pending = 0

    def assert_reset(self, asserted):
        if self.asserted and not asserted:
            self._csw = 0
            self.pending = self.faults
        self.asserted = asserted

    def is_reset_asserted(self):
        return self.asserted

    def write_dp(self, addr, data):
        if self.pending and addr == 0x0:  # the sticky-error ABORT write faults too
            raise exceptions.TransferFaultError("Unspecified error.")
        super().write_dp(addr, data)

    def read(self, address: int) -> int:
        # DHCSR reads return status (running, retired), not the last DBGKEY write.
        return 0x01010001 if address & ~3 == 0xE000EDF0 else super().read(address)

    def read_ap(self, addr, now=True):
        if addr >> 24 == 0 and addr & 0xFC == 0x0C:
            if self.pending:
                self.pending -= 1
                self._csw = 0
                raise exceptions.TransferFaultError("Unspecified error.")
            if self._csw & 0x7 != 0x2:
                value = (self.read(self._tar) & 0xFF) | 0xFE80FA00
                if self._csw & 0x30 == 0x10:
                    self._tar += 4
                return value if now else (lambda: value)
        return super().read_ap(addr, now)


@pytest.mark.parametrize("faults", [0, 3])
@pytest.mark.parametrize("announce", [True, False])
def test_hardware_reset_then_dhcsr_reads_a_whole_word(tmp_path, monkeypatch, faults, announce):
    """The real reset and wait read DHCSR, not a byte with stale upper bytes (#400).

    Without the reset notification and without faults, the cached CSW gives a byte read."""
    from neuralspotx._pyocd import _dhcsr

    now = [0.0]
    monkeypatch.setattr(device, "sleep", lambda s: None)
    monkeypatch.setattr(_dhcsr, "monotonic", lambda: now[0])
    monkeypatch.setattr(_dhcsr, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    probe = ResettingProbe(faults)
    session, _ = device.guarded_session(probe, "cortex_m", APOLLO3, tmp_path)
    session.open()
    try:
        target = session.target
        ap = target.selected_core.ap
        assert ap.read32(0xE000EDF0) == 0x01010001  # CSW written and cached
        if not announce:  # sensitivity: the base commit's reset
            monkeypatch.setattr(session, "notify", lambda *args: None)
        device.hardware_reset(session, probe)
        dhcsr, fault = _dhcsr.wait_left_halt(ap, target.dp)
        if announce or faults:  # a fault also drops the cached CSW
            assert (dhcsr, fault) == (0x01010001, None)
            device.check_reset(dhcsr)
        else:
            assert dhcsr is not None and dhcsr & 0xFFFFFF00 == 0xFE80FA00
    finally:
        session.close()


class UnreachableProbe(ResettingProbe):
    """Faults while ``unreachable``; byte-size reads return stale upper bytes."""

    unreachable = False
    lost = False

    def __init__(self) -> None:
        super().__init__(faults=0)

    def read_ap(self, addr, now=True):
        if self.lost:
            raise exceptions.ProbeError("J-Link disconnected")
        if self.unreachable and addr & 0xFC == 0x0C:
            raise exceptions.TransferFaultError("Unspecified error.")
        return super().read_ap(addr, now)

    def write_dp(self, addr, data):
        if self.unreachable:
            raise exceptions.TransferFaultError("Unspecified error.")
        super().write_dp(addr, data)


def test_a_guarded_fault_drops_the_cached_csw(tmp_path):
    """pyOCD drops its cached CSW only after its DP handler returns; a nested fault skips
    that, and a reset that clears CSW afterwards would leave byte reads (#400)."""
    from neuralspotx._pyocd import _dhcsr

    probe = UnreachableProbe()
    session, _ = device.guarded_session(probe, "cortex_m", APOLLO3, tmp_path)
    session.open()
    try:
        ap, dp = session.target.selected_core.ap, session.target.dp
        ap.read32(0xE000EDF0)
        probe.unreachable = True
        with _dhcsr.flat_fault_handling(dp):
            assert isinstance(_dhcsr.read(ap, dp, 0xE000EDF0), exceptions.TransferFaultError)
        probe.unreachable = False
        probe._csw = 0  # cleared again by a reset
        assert ap.read32(0xE000EDF0) == 0x01010001
    finally:
        session.close()


def test_a_lost_probe_is_not_waited_out(tmp_path, monkeypatch):
    """Only transfer faults mean "not ready"; a probe error surfaces at once."""
    from neuralspotx._pyocd import _dhcsr

    monkeypatch.setattr(_dhcsr, "sleep", lambda s: pytest.fail("waited"))
    probe = UnreachableProbe()
    session, _ = device.guarded_session(probe, "cortex_m", APOLLO3, tmp_path)
    session.open()
    try:
        probe.lost = True
        with pytest.raises(exceptions.ProbeError, match="disconnected"):
            _dhcsr.wait_left_halt(session.target.selected_core.ap, session.target.dp)
    finally:
        probe.lost = False
        session.close()


class ClockProbe(Probe):
    """Records clock settings and the first AP access after connect; like pylink,
    connecting with a named device selects J-Link's automatic speed."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[object] = []
        self._wire = None

    @property
    def wire_protocol(self):
        return self._wire  # unconnected until connect(), so pyOCD calls it

    def connect(self, protocol=None):
        self._wire = DebugProbe.Protocol.SWD
        if self.session.options.get("jlink.device"):
            self.calls.append("auto")

    def disconnect(self):
        self._wire = None

    def set_clock(self, frequency):
        self.calls.append(frequency)

    def read_ap(self, addr, now=True):
        if self._wire and "ap" not in self.calls:
            self.calls.append("ap")
        return super().read_ap(addr, now)


@pytest.mark.parametrize(
    ("profile", "device_name"),
    [(APOLLO3, "Cortex-M4"), (APOLLO4, "Cortex-M4"), (APOLLO5, None)],
)
def test_jlink_device_option_and_clock_by_profile(tmp_path, profile, device_name):
    """AP3/AP4 name a generic core so pyOCD can use J-Link's block memory path; Apollo5
    (ADIv6) does not. After pylink's connect selects J-Link's automatic speed, the profile
    clock is set again before discovery's first AP access."""
    probe = ClockProbe()
    session, _ = device.open_session(probe, "cortex_m", profile, tmp_path, None, 4_000_000)
    try:
        assert session.options.get("jlink.device") == device_name
        if device_name:
            after = probe.calls[probe.calls.index("auto") + 1 :]
            assert after[:2] == [4_000_000, "ap"]
        else:
            assert "auto" not in probe.calls
    finally:
        session.close()


class FaultingBlockMemory(Probe):
    """A J-Link-like block memory interface that raises pylink errors."""

    def __init__(self, error) -> None:
        super().__init__(accelerated=True)
        self.error = error
        self.armed = False

    def get_memory_interface_for_ap(self, ap_address):
        inner = super().get_memory_interface_for_ap(ap_address)
        probe = self

        class Raising:
            def __getattr__(self, name):
                attr = getattr(inner, name)

                def call(*args, **kwargs):
                    if probe.armed:
                        raise probe.error
                    return attr(*args, **kwargs)

                return call

        return Raising()


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Unspecified error.", exceptions.TransferFaultError),
        ("No connection to emulator", exceptions.ProbeError),
    ],
)
def test_block_memory_errors_reach_pyocd_as_its_own(tmp_path, message, expected):
    """pyOCD's own fault handling (flash algorithm polling, ROM table walk) and NSX's
    post-reset wait see TransferFaultError, as on pyOCD's CoreSight path (#399)."""
    from pylink.errors import JLinkException

    probe = FaultingBlockMemory(JLinkException(message))
    session, _ = device.open_session(probe, "cortex_m", APOLLO3, tmp_path, None, 400_000)
    try:
        ap = session.target.selected_core.ap
        assert ap._accelerated_memory_interface is not None
        probe.armed = True
        for access in (
            lambda: ap.read32(0x40020000),
            lambda: ap.read_memory(0x40020000, 32, now=False)(),
            lambda: ap.write_memory(0x20000000, 0),
            lambda: ap.read_memory_block32(0x20000000, 4),
            lambda: ap.write_memory_block32(0x20000000, [0] * 4),
            lambda: ap.read_memory_block8(0x20000000, 16),
            lambda: ap.write_memory_block8(0x20000000, [0] * 16),
        ):
            with pytest.raises(expected, match=message):
                access()
        probe.armed = False
    finally:
        session.close()


def test_a_second_session_on_the_probe_does_not_stack_wrappers(tmp_path):
    """Connect retries reuse the probe object: one clock set per connect, one conversion."""
    probe = ClockProbe()
    for _ in range(2):
        session, _ = device.open_session(probe, "cortex_m", APOLLO3, tmp_path, None, 400_000)
        session.close()
    assert probe.calls.count("auto") == 2
    after = [probe.calls[i + 1] for i, call in enumerate(probe.calls) if call == "auto"]
    assert after == [400_000, 400_000]
    clocks_after_connect = [
        call for i, call in enumerate(probe.calls[1:], 1) if probe.calls[i - 1] == 400_000
    ]
    assert 400_000 not in clocks_after_connect  # never set twice in a row
