"""Exercise the installed optional worker without opening a probe."""

import hashlib
import subprocess
from dataclasses import asdict, replace
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from neuralspotx._pyocd import FlashRequest, FlashSpan, _recovery, flash
from neuralspotx._pyocd import _device as device
from neuralspotx._pyocd._connect import APOLLO3
from neuralspotx._pyocd._image import read_request


@pytest.fixture
def request_v1(tmp_path):
    path = tmp_path / "app.bin"
    path.write_bytes(b"blinky")
    policy = files("neuralspotx").joinpath("cmake/flash/apollo3p/apollo3p_evb.json").read_bytes()
    return FlashRequest(
        board="apollo3p_evb",
        revision="AMA3B2EVB-rev2",
        policy_sha256=hashlib.sha256(policy).hexdigest(),
        start=0xC000,
        end=0x200000,
        spans=(FlashSpan(0xC003, str(path), 6, hashlib.sha256(b"blinky").hexdigest()),),
        probe_uid="01234",
    )


def wire(request):
    data = asdict(request)
    data["spans"] = list(data["spans"])
    return data


def test_wheel_policy_matches_nsx(request_v1):
    original = (
        Path(__file__).resolve().parents[3]
        / "src/neuralspotx/cmake/flash/apollo3p/apollo3p_evb.json"
    )
    assert request_v1.policy_sha256 == hashlib.sha256(original.read_bytes()).hexdigest()
    assert read_request(wire(request_v1)).spans == ((0xC003, b"blinky"),)


@pytest.mark.parametrize(
    "changes",
    [
        {"board": "apollo3"},
        {"revision": "unknown"},
        {"policy_sha256": "old"},
        {"start": 0xA000},
        {"end": 0x202000},
        {"schema_version": True},
        {"probe_class": "unknown"},
        {"probe_uid": ""},
    ],
)
def test_bad_policy(request_v1, changes):
    with pytest.raises(ValueError):
        read_request(wire(replace(request_v1, **changes)))


def test_file_capture(request_v1):
    (s,) = request_v1.spans
    p = Path(s.path)
    alias = p.with_suffix(".link")
    alias.symlink_to(p)
    for bad in (
        replace(s, path=str(alias)),
        replace(s, sha256="0" * 64),
        replace(s, size=s.size - 1),
        replace(s, address=0x1FFFFE),
    ):
        with pytest.raises(ValueError):
            read_request(wire(replace(request_v1, spans=(bad,))))
    with pytest.raises(ValueError, match="Overlapping"):
        read_request(wire(replace(request_v1, spans=(s, s))))


def test_exact_uid_and_chip():
    assert device.choose_uid(["12", "012"], "012") == "012"
    for uids, selector in [
        (["12", "012"], None),
        (["012"], "12"),
        (["012", "012"], "012"),
        ([], None),
    ]:
        with pytest.raises(ValueError):
            device.choose_uid(uids, selector)
    device.check_chip(0x077811A0)
    for bit in (24, 20, 16, 6):
        with pytest.raises(ValueError):
            device.check_chip(0x077811A0 ^ 1 << bit)


def transfer(session, image, region):
    with _recovery.journal((1, 2)) as pending:
        return device.transfer(session, image, region, pending)


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    size = 8192

    def geometry(address):
        return SimpleNamespace(base_addr=address - address % size, size=size)

    region = SimpleNamespace(
        is_flash=True,
        algo=True,
        sector_size=size,
        page_size=size,
        flash=SimpleNamespace(get_sector_info=geometry, get_page_info=geometry),
        contains_range=lambda start, length: 0xC000 <= start < start + length <= 0x200000,
    )
    data = bytearray(range(256)) * 64

    def read(address, length):
        return data[address - 0xC000 : address - 0xC000 + length]

    session = SimpleNamespace(
        target=SimpleNamespace(
            halt=MagicMock(),
            get_state=lambda: device.Target.State.HALTED,
            selected_core=SimpleNamespace(
                ap=SimpleNamespace(
                    read_memory_block8=read, read_memory_block32=lambda *args: [1, 2]
                )
            ),
        )
    )
    return session, region, data


def test_sparse_sectors_and_repeat(request_v1, board, monkeypatch):
    image = replace(read_request(wire(request_v1)), spans=((0xC001, b"abc"), (0xDFFE, b"XYZ")))
    session, region, data = board
    expected = data[:]
    expected[1:4] = b"abc"
    expected[8190:8193] = b"XYZ"
    loader = MagicMock()

    def commit():
        for call in loader.add_data.call_args_list:
            base, after = call.args
            offset = base - 0xC000
            data[offset : offset + len(after)] = after

    loader.commit.side_effect = commit
    monkeypatch.setattr(device, "MemoryLoader", lambda *a, **kw: loader)
    assert transfer(session, image, region) == (16384, 2)
    assert data == expected
    assert transfer(session, image, region) == (16384, 0)
    assert loader.commit.call_count == 1


def test_sector_boundary_rejected_before_read(request_v1, board, monkeypatch):
    image = replace(read_request(wire(request_v1)), start=0xC002)
    session, region, _ = board
    read = MagicMock()
    session.target.selected_core.ap.read_memory_block8 = read
    with pytest.raises(ValueError, match="Complete erase sector"):
        transfer(session, image, region)
    read.assert_not_called()


def test_mismatch_fails_even_if_loader_reports_success(request_v1, board):
    session, region, _ = board
    with patch.object(device, "MemoryLoader"), pytest.raises(ValueError, match="readback mismatch"):
        transfer(session, read_request(wire(request_v1)), region)


def test_existing_target_rejected(monkeypatch):
    monkeypatch.setitem(device.TARGET, "ama3b2kk_kbr", object())
    with pytest.raises(ValueError, match="already contains"):
        device.register(Path("unused"), "AMA3B2KK-KBR")


def test_ambient_project_not_used(request_v1, tmp_path, monkeypatch):

    from neuralspotx._pyocd.__main__ import execute

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYOCD_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    marker = tmp_path / "script-loaded"
    (tmp_path / "pyocd_user.py").write_text(f"open({str(marker)!r}, 'w').close()", encoding="utf-8")
    (tmp_path / "pyocd.yaml").write_text("reset.hold_time: 17.0\n", encoding="utf-8")
    target = object()
    probe = MagicMock(unique_id=request_v1.probe_uid, product_name="J-Link-OB-Apollo4-CortexM")
    probe.create_associated_board.return_value = SimpleNamespace(target=target)
    monkeypatch.setattr(
        "neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"fixture"
    )
    monkeypatch.setattr(device, "register", lambda *args: ("ama3b2kk_kbr", type(target), object()))
    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", lambda: object())
    monkeypatch.setattr(device.JLinkProbe, "get_all_connected_probes", lambda: [probe])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)

    def stop_at_open():
        # Configuration and user scripts are read by the real Session constructor.
        assert Path(probe.session.project_dir) != tmp_path
        assert probe.session.options.get("reset.hold_time") != 17.0
        assert not marker.exists()
        raise RuntimeError("Reached probe open")

    probe.open.side_effect = stop_at_open
    with pytest.raises(RuntimeError, match="Reached probe open"):
        execute(wire(request_v1))
    probe.open.assert_called_once()


def test_bounded_child(request_v1):
    with pytest.raises(subprocess.TimeoutExpired):
        flash(request_v1, timeout=0.000001)


def test_effective_loader_checked():
    from io import BytesIO

    stream = BytesIO(b"qualified FLM")
    stream.seek(4)
    region = SimpleNamespace(
        is_flash=True,
        algo=True,
        flm=SimpleNamespace(elf=SimpleNamespace(_elf=SimpleNamespace(stream=stream))),
    )
    dev = SimpleNamespace(get_file=lambda name: BytesIO(b"qualified FLM"))
    device.check_loader(region, dev)
    assert stream.tell() == 4
    dev.get_file = lambda name: BytesIO(b"other FLM")
    with pytest.raises(ValueError, match="algorithm differs"):
        device.check_loader(region, dev)
    # A pyOCD release that stops retaining the selected FLM fails before any write.
    region.flm = SimpleNamespace(elf=SimpleNamespace())
    with pytest.raises(ValueError, match=r"lacks internals.*ELF stream.*pyocd==0\.46\.1"):
        device.check_loader(region, dev)


def test_wrong_chip_or_reset_failure(request_v1, tmp_path, monkeypatch):

    image = read_request(wire(request_v1))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    target = MagicMock()
    target.selected_core = MagicMock(spec=device.CortexM)
    target.selected_core.ap.read_memory_block32.return_value = [1, 2]
    probe = MagicMock(
        spec=device.JLinkProbe, unique_id=image.probe_uid, product_name="J-Link-OB-Apollo4-CortexM"
    )
    session = MagicMock(target=target, delegate=None)
    monkeypatch.setattr(
        "neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"fixture"
    )
    monkeypatch.setattr(
        device, "register", lambda pack, part: ("ama3b2kk_kbr", type(target), object())
    )
    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", lambda: object())
    monkeypatch.setattr(
        device.JLinkProbe,
        "get_all_connected_probes",
        lambda: [probe, MagicMock(product_name="unqualified")],
    )
    monkeypatch.setattr(device, "sleep", lambda _: None)
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    make_session = MagicMock(return_value=session)
    monkeypatch.setattr(device, "Session", make_session)
    monkeypatch.setattr(device, "check_loader", MagicMock())
    transfer = MagicMock(return_value=(8192, 0))
    monkeypatch.setattr(device, "transfer", transfer)
    target.selected_core.ap.read32.return_value = 0x067811A0
    with pytest.raises(ValueError, match="CHIPPN"):
        device.program(image, tmp_path)
    transfer.assert_not_called()
    probe.assert_reset.assert_not_called()
    target.selected_core.ap.read32.return_value = 0x077811A0

    def check_during_reset():
        for guard in (_recovery.probe_lock(probe.unique_id), _recovery.journal((1, 2))):
            with pytest.raises(BlockingIOError), guard:
                pass
        return True

    probe.is_reset_asserted.side_effect = check_during_reset
    session.delegate = None  # The mock session is reused; a fresh Session has none.
    with pytest.raises(ValueError, match="reset line"):
        device.program(image, tmp_path)
    transfer.assert_called_once()
    assert [args.args[0] for args in probe.assert_reset.call_args_list] == [True, False]
    opts = make_session.call_args.kwargs["options"]
    assert opts["project_dir"] == str(tmp_path) and opts["no_config"]
    assert opts["connect_mode"] == "attach" and opts["auto_unlock"] is False
    assert opts["load.pre_reset"] == opts["load.post_reset"] == "off"
    assert session.delegate.profile is APOLLO3


def test_retry_restores_nonimage_bytes_from_interrupted_erase(request_v1, board):
    session, region, data = board
    image = read_request(wire(request_v1))
    original = bytes(data)
    loader = MagicMock()

    def interrupt():
        session.target.halt.assert_called_once()
        data[:8192] = b"\xff" * 8192
        raise RuntimeError("power lost after erase")

    loader.commit.side_effect = interrupt
    with (
        patch.object(device, "MemoryLoader", return_value=loader),
        pytest.raises(RuntimeError, match="power lost"),
    ):
        transfer(session, image, region)
    with pytest.raises(ValueError, match="another image"):
        transfer(session, replace(image, spans=((0xC010, b"different"),)), region)

    def program():
        base, after = loader.add_data.call_args.args
        assert base == 0xC000
        data[:8192] = after

    loader.commit.side_effect = program
    with patch.object(device, "MemoryLoader", return_value=loader):
        assert transfer(session, image, region) == (8192, 1)
    assert data[:3] == original[:3] and data[3:9] == b"blinky" and data[9:] == original[9:]


def test_installed_child_opens_fixture_pack(request_v1, tmp_path, monkeypatch):
    from neuralspotx._device_packs import APOLLO_DFP

    monkeypatch.setenv("NSX_CACHE_DIR", str(tmp_path))
    resource = APOLLO_DFP.cache_path
    resource.parent.mkdir(parents=True)
    resource.write_bytes(b"CI fixture pack")
    with pytest.raises(RuntimeError, match="Pack size or SHA-256 mismatch"):
        flash(request_v1)


def test_worker_stops_if_caller_disappears():
    import os
    import signal
    import sys
    import time

    # Keep the input pipe open in this test. Loss of the real parent must stop
    # the waiting worker even without EOF, Python unwinding or a probe attached.
    script = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-I', '-m', 'neuralspotx._pyocd', str(os.getpid()), os.getcwd()],
                         start_new_session=True, stdout=subprocess.DEVNULL)
print(child.pid, flush=True)
time.sleep(30)
"""
    with subprocess.Popen(
        [sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as caller:
        assert caller.stdout is not None
        pid = int(caller.stdout.readline())
        try:
            state = Path(f"/proc/{pid}/stat")
            wait_channel = Path(f"/proc/{pid}/wchan")
            deadline = time.monotonic() + 5
            while wait_channel.read_text(encoding="ascii").strip() != "pipe_read":
                if time.monotonic() >= deadline:
                    break  # The parent-death setup race must also terminate the child.
                time.sleep(0.02)
            caller.terminate()
            caller.wait(timeout=5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    if state.read_text(encoding="ascii").split(") ", 1)[1].startswith("Z"):
                        break
                except (FileNotFoundError, ProcessLookupError):
                    break
                time.sleep(0.02)
            else:
                pytest.fail("Worker survived caller termination")
        finally:
            caller.kill()
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_recovery_survives_different_working_directories(tmp_path, monkeypatch):
    from neuralspotx._pyocd import _recovery

    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("first", "retry"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.chdir(directory)
        with _recovery.journal((1, 2)) as path:
            assert path.parent == tmp_path / ".local/state/ambiq-pyocd-flash"
            if name == "first":
                _recovery.save(path, b"x" * 32, b"preserved")
            else:
                assert _recovery.recover(path, b"x" * 32, 9) == b"preserved"


def test_failed_snapshot_restores_running_state(request_v1, board):
    session, region, _ = board
    target = session.target
    target.get_state = MagicMock(
        side_effect=[device.Target.State.RUNNING, device.Target.State.HALTED]
    )
    target.resume = MagicMock()
    target.selected_core.ap.read_memory_block8 = MagicMock(
        side_effect=OSError("failed sector read")
    )
    with (
        patch.object(device, "MemoryLoader") as loader,
        pytest.raises(OSError, match="failed sector read"),
    ):
        transfer(session, read_request(wire(request_v1)), region)
    loader.return_value.commit.assert_not_called()
    target.resume.assert_called_once()


def test_unmodified_image_readback_error_resumes_application(request_v1, board):
    session, region, data = board
    target = session.target
    target.get_state = MagicMock(
        side_effect=[device.Target.State.RUNNING, device.Target.State.HALTED]
    )
    target.resume = MagicMock()
    image = replace(read_request(wire(request_v1)), spans=((0xC001, bytes(data[1:4])),))
    target.selected_core.ap.read_memory_block8 = MagicMock(
        side_effect=[bytes(data[:8192]), OSError("verification read failed")]
    )
    with (
        patch.object(device, "MemoryLoader") as loader,
        pytest.raises(OSError, match="verification read failed"),
    ):
        transfer(session, image, region)
    loader.return_value.commit.assert_not_called()
    target.resume.assert_called_once()


def test_inventory_returns_only_eligible_opaque_ids_without_open(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", lambda: object())
    monkeypatch.setattr(
        device.JLinkProbe,
        "get_all_connected_probes",
        lambda: [
            SimpleNamespace(unique_id="00:A", product_name=device._PROBE_MODEL),
            SimpleNamespace(unique_id="unqualified", product_name="J-Link PRO"),
        ],
    )
    monkeypatch.setattr(
        device.JLinkProbe, "get_probe_with_id", lambda *args: pytest.fail("probe opened")
    )
    assert device.probe_ids() == ["00:A"]


def _no_probe(*args, **kwargs):
    pytest.fail("touched the probe layer")


def test_program_and_probe_listing_check_pyocd_before_the_probe(request_v1, monkeypatch):
    from neuralspotx._pyocd._compat import UnsupportedPyOCDError

    image = read_request(wire(request_v1))
    monkeypatch.setattr(device, "version", lambda name: "0.47.0")
    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", _no_probe)
    monkeypatch.setattr(device.JLinkProbe, "get_all_connected_probes", _no_probe)
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", _no_probe)
    for call in (device.probe_ids, lambda: device.program(image, Path("unused"))):
        with pytest.raises(UnsupportedPyOCDError, match=r"found 0\.47\.0"):
            call()


def test_program_resolves_the_connect_profile_before_the_probe(request_v1, monkeypatch):
    image = replace(read_request(wire(request_v1)), part="AMA4B2KL-KXR")
    monkeypatch.setattr(device.JLinkProbe, "get_all_connected_probes", _no_probe)
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", _no_probe)
    with pytest.raises(ValueError, match="No pyOCD connect profile for part AMA4B2KL-KXR"):
        device.program(image, Path("unused"))


def test_program_stops_when_the_guard_did_not_run(request_v1, tmp_path, monkeypatch):
    from neuralspotx._pyocd._connect import APOLLO4, ConnectDelegate

    image = replace(read_request(wire(request_v1)), part="AMA4B2KP-KXR")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    probe = MagicMock(
        spec=device.JLinkProbe, unique_id=image.probe_uid, product_name="J-Link-OB-Apollo4-CortexM"
    )
    session = MagicMock()  # open() attaches without ever calling the delegate
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", lambda pack, part: ("k", object, object()))
    monkeypatch.setattr(device, "probe_ids", lambda: [image.probe_uid])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(device, "guarded_session", lambda *a: (session, ConnectDelegate(APOLLO4)))
    with pytest.raises(RuntimeError, match="without the apollo4 discovery guard"):
        device.program(image, tmp_path)
    session.open.assert_called_once()
    session.target.selected_core.ap.read32.assert_not_called()
