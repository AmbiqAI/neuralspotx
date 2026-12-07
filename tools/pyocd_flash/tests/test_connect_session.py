"""The production session factory guards real pyOCD discovery on a simulated Apollo4 ROM."""

from unittest.mock import MagicMock

import pytest
from pyocd.core import exceptions
from pyocd.coresight.coresight_target import CoreSightTarget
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
        attach_check.main(probe.unique_id, "AMA4B2KL-KXR")
    probe = Probe(accelerated=True)
    report = attach_check.main(probe.unique_id, "AMA4B2KL-KXR", family="apollo4")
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
