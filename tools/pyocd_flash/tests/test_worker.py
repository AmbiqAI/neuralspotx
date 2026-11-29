"""Exercise the installed optional worker without opening a probe."""

import hashlib
import subprocess
from dataclasses import asdict, replace
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from ambiq_pyocd_flash import FlashRequest, FlashSpan, flash
from ambiq_pyocd_flash import _device as device
from ambiq_pyocd_flash._image import read_request


@pytest.fixture
def request_v1(tmp_path):
    path = tmp_path / "app.bin"
    path.write_bytes(b"blinky")
    policy = files("ambiq_pyocd_flash").joinpath("apollo3p_evb.json").read_bytes()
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


@pytest.fixture
def board():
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
            selected_core=SimpleNamespace(ap=SimpleNamespace(read_memory_block8=read))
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
    assert device.transfer(session, image, region) == (16384, 2)
    assert data == expected
    assert device.transfer(session, image, region) == (16384, 0)
    assert loader.commit.call_count == 1


def test_sector_boundary_rejected_before_read(request_v1, board, monkeypatch):
    image = replace(read_request(wire(request_v1)), start=0xC002)
    session, region, _ = board
    read = MagicMock()
    session.target.selected_core.ap.read_memory_block8 = read
    with pytest.raises(ValueError, match="Complete erase sector"):
        device.transfer(session, image, region)
    read.assert_not_called()


def test_mismatch_fails_even_if_loader_reports_success(request_v1, board):
    session, region, _ = board
    with patch.object(device, "MemoryLoader"), pytest.raises(ValueError, match="readback mismatch"):
        device.transfer(session, read_request(wire(request_v1)), region)


def test_existing_target_rejected(monkeypatch):
    monkeypatch.setitem(device.TARGET, "ama3b2kk_kbr", object())
    with pytest.raises(ValueError, match="already contains"):
        device.register(Path("unused"), "AMA3B2KK-KBR")


def test_ambient_project_not_used(request_v1, tmp_path, monkeypatch):
    # The child rejects an unknown revision before enumerating probes.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyocd_user.py").write_text(
        "raise RuntimeError('unexpected user script')", encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="Unknown board revision"):
        flash(replace(request_v1, revision="unknown"))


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


def test_wrong_chip_or_reset_failure(request_v1, tmp_path, monkeypatch):
    from contextlib import nullcontext

    image = read_request(wire(request_v1))
    target = MagicMock()
    probe = MagicMock(unique_id=image.probe_uid, product_name="J-Link-OB-Apollo4-CortexM")
    session = MagicMock(target=target)
    session.__enter__.return_value = session
    monkeypatch.setattr(
        device, "verified_pack", lambda **kwargs: nullcontext(tmp_path / "verified.pack")
    )
    monkeypatch.setattr(
        device, "register", lambda pack, part: ("ama3b2kk_kbr", type(target), object())
    )
    monkeypatch.setattr(device.JLinkProbe, "get_all_connected_probes", lambda: [probe])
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
    probe.reset.assert_not_called()
    target.selected_core.ap.read32.return_value = 0x077811A0
    probe.is_reset_asserted.return_value = True
    with pytest.raises(ValueError, match="reset line"):
        device.program(image, tmp_path)
    transfer.assert_called_once()
    probe.reset.assert_called_once()
    opts = make_session.call_args.kwargs["options"]
    assert opts["project_dir"] == str(tmp_path) and opts["no_config"]
    assert opts["connect_mode"] == "attach" and opts["auto_unlock"] is False
    assert opts["load.pre_reset"] == opts["load.post_reset"] == "off"
