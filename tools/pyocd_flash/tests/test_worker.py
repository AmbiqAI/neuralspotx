"""Exercise the installed optional worker without opening a probe."""

import hashlib
import subprocess
from dataclasses import asdict, fields, replace
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from neuralspotx._pyocd import FlashRequest, FlashSpan, ProbeInfo, _recovery, flash
from neuralspotx._pyocd import _device as device
from neuralspotx._pyocd._connect import APOLLO3, APOLLO4, APOLLO5, connect_profile
from neuralspotx._pyocd._flash_profile import flash_profile
from neuralspotx._pyocd._image import packaged_policies, read_request

OB_APOLLO4, OB_K22 = "J-Link-OB-Apollo4-CortexM", "J-Link-OB-K22-CortexM"
AP3 = flash_profile("AMA3B2KK-KBR")
KXR = flash_profile("AMA4B2KP-KXR")
AP510 = flash_profile("AP510NFA-CBR")
AP330 = flash_profile("AP330MPA-CBR")


def board_request(tmp_path, soc, board, start, end):
    """A blinky request at the application origin under the SoC's packaged policy."""
    path = tmp_path / f"{board}.bin"
    path.write_bytes(b"blinky")
    policy = files("neuralspotx").joinpath(f"cmake/flash/{soc}.json").read_bytes()
    return FlashRequest(
        board=board,
        soc=soc,
        policy_sha256=hashlib.sha256(policy).hexdigest(),
        start=start,
        end=end,
        spans=(FlashSpan(start, str(path), 6, hashlib.sha256(b"blinky").hexdigest()),),
        probe_uid="01234",
    )


@pytest.fixture
def request_v1(tmp_path):
    request = board_request(tmp_path, "apollo3p", "apollo3p_evb", 0xC000, 0x200000)
    return replace(request, spans=(replace(request.spans[0], address=0xC003),))


@pytest.fixture
def request_kxr(tmp_path):
    return board_request(tmp_path, "apollo4p", "apollo4p_blue_kxr_evb", 0x18000, 0x200000)


@pytest.fixture
def request_ap510(tmp_path):
    return board_request(tmp_path, "apollo510", "apollo510_evb", 0x410000, 0x800000)


@pytest.fixture
def request_ap330(tmp_path):
    return board_request(tmp_path, "apollo330P", "apollo330mP_evb", 0x410000, 0x594000)


def check_chip(value, *parts, soc="apollo"):
    """Identify ``value`` among ``parts`` as the worker does for a SoC policy."""
    return device.identify_part(value, SimpleNamespace(soc=soc, parts=parts))


def wire(request):
    data = asdict(request)
    data["spans"] = list(data["spans"])
    return data


def test_wheel_policy_matches_nsx(request_v1):
    original = Path(__file__).resolve().parents[3] / "src/neuralspotx/cmake/flash/apollo3p.json"
    assert request_v1.policy_sha256 == hashlib.sha256(original.read_bytes()).hexdigest()
    assert read_request(wire(request_v1)).spans == ((0xC003, b"blinky"),)


@pytest.mark.parametrize(
    "changes",
    [
        {"soc": "apollo4p"},
        {"board": None},
        {"schema_version": 1},
        {"schema_version": 2},
        {"policy_sha256": "old"},
        {"policy_sha256": ["unhashable"]},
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


def test_request_without_revision(request_v1):
    # Schema 2 dropped the board revision; a request that still carries one is refused.
    with pytest.raises(ValueError, match="Invalid flash request schema"):
        read_request(wire(request_v1) | {"revision": "AMA3B2EVB-rev2"})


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
    check_chip(0x077811A0, "AMA3B2KK-KBR")
    for bit in (24, 20, 16, 6):
        with pytest.raises(ValueError, match="is not exactly one qualified"):
            check_chip(0x077811A0 ^ 1 << bit, "AMA3B2KK-KBR")


def test_kxr_chip_identity():
    # Bench KXR: PN 8, MRAM 2 MiB, SRAM code 4, REVMAJ C, REVMIN 0, package SIP2.
    for value in (0x08342050, 0x08342150):  # REVMIN is free
        check_chip(value, "AMA4B2KP-KXR")
    # PN, MRAM, SRAM, REVMAJ (B and D) and package bits are each checked.
    for value in (0x07342050, 0x08242050, 0x08352050, 0x08341050, 0x08343050, 0x08342090):
        with pytest.raises(ValueError, match="is not exactly one qualified"):
            check_chip(value, "AMA4B2KP-KXR")
    # The AP3 Plus identity is not a KXR.
    with pytest.raises(ValueError):
        check_chip(0x077811A0, "AMA4B2KP-KXR")


def test_apollo4_plus_parts_are_told_apart_by_the_chip(request_kxr):
    """One apollo4p policy covers the KXR (SIP2) and the Apollo4 Plus (BGA); the package
    field of the bench CHIPPN picks the part."""
    image = read_request(wire(request_kxr))
    assert device.identify_part(0x08342050, image) == "AMA4B2KP-KXR"
    assert device.identify_part(0x08342098, image) == "AMAP42KP-KBR"
    # The Apollo4 Blue Lite and the Apollo3 Plus are not Apollo4 Plus parts.
    for value in (0x09310218, 0x077811A0):
        with pytest.raises(
            ValueError,
            match=rf"CHIPPN {value:#010x}\) is not exactly one qualified apollo4p part "
            r"\(AMA4B2KP-KXR, AMAP42KP-KBR\)",
        ):
            device.identify_part(value, image)


def test_ambiguous_chip_is_refused(request_kxr, monkeypatch):
    """Two candidate parts whose CHIPPN checks both pass are refused, not guessed."""
    image = read_request(wire(request_kxr))
    loose = replace(flash_profile("AMAP42KP-KBR"), chippn_mask=0xFFFF0000, chippn_value=0x08340000)
    profiles = {"AMA4B2KP-KXR": flash_profile("AMA4B2KP-KXR"), "AMAP42KP-KBR": loose}
    monkeypatch.setattr(device, "flash_profile", profiles.__getitem__)
    assert device.identify_part(0x08342098, image) == "AMAP42KP-KBR"
    with pytest.raises(ValueError, match="CHIPPN 0x08342050.*is not exactly one"):
        device.identify_part(0x08342050, image)


@pytest.mark.parametrize(
    "change",
    [
        {"frequency": 400_000},
        {"system_reset": False},
        {"pack_part": "AMAP42KP-KBR"},
        {"floor": 0xC000},
        {"sector_size": 0x1000},
        {"mcuctrl": 0x4000A800},
        {"algorithm": "Flash/Apollo4b.FLM"},
        {"bootloader_handoff": True},
    ],
)
def test_soc_parts_must_share_their_session_settings(request_kxr, monkeypatch, change):
    """The session opens before the chip is read, so a policy's parts may differ only in
    their CHIPPN check."""
    from neuralspotx._pyocd import _image

    profiles = dict(_image_profiles())
    profiles["AMAP42KP-KBR"] = replace(profiles["AMAP42KP-KBR"], **change)
    monkeypatch.setattr(_image, "flash_profile", profiles.__getitem__)
    with pytest.raises(ValueError, match="AMAP42KP-KBR differs from AMA4B2KP-KXR"):
        read_request(wire(request_kxr))


def test_soc_parts_must_share_their_connect_profile(request_kxr, monkeypatch):
    from neuralspotx._pyocd import _image

    connects = {"AMA4B2KP-KXR": APOLLO4, "AMAP42KP-KBR": APOLLO3}
    monkeypatch.setattr(_image, "connect_profile", connects.__getitem__)
    with pytest.raises(ValueError, match="AMAP42KP-KBR differs from AMA4B2KP-KXR"):
        read_request(wire(request_kxr))


def _image_profiles():
    return {part: flash_profile(part) for part in ("AMA4B2KP-KXR", "AMAP42KP-KBR")}


def test_kxr_request_selects_its_policy(request_kxr, request_v1):
    image = read_request(wire(request_kxr))
    assert (image.board, image.soc, image.parts, image.start) == (
        "apollo4p_blue_kxr_evb",
        "apollo4p",
        ("AMA4B2KP-KXR", "AMAP42KP-KBR"),
        0x18000,
    )
    assert read_request(wire(request_v1)).parts == ("AMA3B2KK-KBR",)
    # The board is a label: another Apollo4 Plus board flashes under the same policy.
    other = read_request(wire(replace(request_kxr, board="apollo4p_evb_disp_shield_rev2")))
    assert (other.board, other.parts) == ("apollo4p_evb_disp_shield_rev2", image.parts)
    # Another SoC is not accepted under this digest.
    for changes in ({"soc": "apollo3p"}, {"start": 0x16000}):
        with pytest.raises(ValueError):
            read_request(wire(replace(request_kxr, **changes)))


def test_ap510_chip_identity():
    # Bench AP510: PN 0x10, MRAM 3, SRAM 3, REVMAJ 1, REVMIN 2, package BGA, pins BGA225.
    for value in (0x103312A0, 0x103310A0, 0x103313A6):  # REVMIN, TEMP and RSVD are free
        check_chip(value, "AP510NFA-CBR")
    # PN (Apollo330P), MRAM, SRAM, REVMAJ, package and pins are each checked.
    for value in (0x113312A0, 0x102312A0, 0x103212A0, 0x103322A0, 0x103312E0, 0x103312A8):
        with pytest.raises(ValueError, match="is not exactly one qualified"):
            check_chip(value, "AP510NFA-CBR")


def test_ap510_request_selects_its_policy(request_ap510):
    image = read_request(wire(request_ap510))
    assert (image.board, image.parts, image.start) == (
        "apollo510_evb",
        ("AP510NFA-CBR",),
        0x410000,
    )
    assert connect_profile(image.parts[0]) is APOLLO5
    # The secure bootloader region below 0x410000 is outside the policy.
    for changes in ({"start": 0x400000}, {"end": 0x800004}):
        with pytest.raises(ValueError):
            read_request(wire(replace(request_ap510, **changes)))


def test_ap330_chip_identity():
    # Bench AP330P boards: PN 0x11, MRAM 1, SRAM 1, REVMAJ 0, BGA, pins code 4; DEVTYPE 0 and
    # REVMIN 0 on CHIPREV 0x0E9511, DEVTYPE 1 and REVMIN 1 on 0x0E9512.
    for value in (0x111100A0, 0x119101A0, 0x111100A7):  # DEVTYPE, REVMIN, TEMP and RSVD free
        check_chip(value, "AP330MPA-CBR")
    # PN (Apollo510), MRAM, SRAM, REVMAJ, package and pins are each checked.
    for value in (
        0x101100A0,
        0x115100A0,
        0x112100A0,
        0x111200A0,
        0x111110A0,
        0x111100E0,
        0x111100A8,
    ):
        with pytest.raises(ValueError, match="is not exactly one qualified"):
            check_chip(value, "AP330MPA-CBR")


def test_ap330_request_selects_its_policy(request_ap330):
    image = read_request(wire(request_ap330))
    assert (image.board, image.parts, image.start) == (
        "apollo330mP_evb",
        ("AP330MPA-CBR",),
        0x410000,
    )
    assert connect_profile(image.parts[0]) is APOLLO5
    # The secure bootloader below 0x410000 and the vendor radio firmware from 0x594000
    # are outside the policy.
    for changes in (
        {"start": 0x400000},
        {"end": 0x594004},
        {"end": 0x600000},
    ):
        with pytest.raises(ValueError):
            read_request(wire(replace(request_ap330, **changes)))
    radio = replace(
        request_ap330,
        spans=(replace(request_ap330.spans[0], address=0x593FFC),),
    )
    with pytest.raises(ValueError):
        read_request(wire(radio))


def ap330_request(request_ap330, tmp_path, address, size, end=0x594000):
    path = tmp_path / f"span-{address:x}-{size}.bin"
    data = bytes(range(256)) * (size // 256) + bytes(size % 256)
    path.write_bytes(data)
    span = FlashSpan(address, str(path), size, hashlib.sha256(data).hexdigest())
    return replace(request_ap330, end=end, spans=(span,))


def test_ap330_radio_firmware_boundary(request_ap330, tmp_path):
    """The pack loader reaches 0x5FFFFF; only the policy keeps the runner below 0x594000."""
    region = SimpleNamespace(
        is_flash=True,
        algo=True,
        sector_size=0x2000,
        page_size=0x2000,
        flash=SimpleNamespace(
            get_sector_info=lambda a: SimpleNamespace(base_addr=a - a % 0x2000, size=0x2000),
            get_page_info=lambda a: SimpleNamespace(base_addr=a - a % 0x2000, size=0x2000),
        ),
        contains_range=lambda start, length: 0x410000 <= start < start + length <= 0x600000,
    )
    # The last sector below the radio firmware is accepted, whole.
    last = read_request(wire(ap330_request(request_ap330, tmp_path, 0x592000, 0x2000)))
    assert list(device.plan_sectors(last, region, 0x2000)) == [0x592000]
    # Payloads at or across 0x594000 are refused before any probe access.
    for address, size in ((0x594000, 4), (0x593FFE, 4), (0x592000, 0x2004)):
        with pytest.raises(ValueError):
            read_request(wire(ap330_request(request_ap330, tmp_path, address, size)))
    # With a narrowed request end, a payload inside it whose sector reaches past it is
    # refused while planning, before the target is prepared, read or programmed.
    narrowed = read_request(wire(ap330_request(request_ap330, tmp_path, 0x592000, 4, 0x593000)))
    session = MagicMock()
    prepare = MagicMock()
    with (
        _recovery.journal((1, 2)) as pending,
        pytest.raises(ValueError, match="Complete erase sector exceeds"),
    ):
        device.transfer(session, narrowed, region, pending, 0x2000, prepare=prepare)
    prepare.assert_not_called()
    session.target.selected_core.ap.read_memory_block8.assert_not_called()


def test_blue_plus_kbr_is_not_a_listed_part():
    """Its boards flash through `apollo4p` only if the chip passes a listed part's check."""
    for part in ("AMA4B2KP-KBR", "ama4b2kp_kbr"):
        with pytest.raises(ValueError, match="No pyOCD flash profile"):
            flash_profile(part)
        with pytest.raises(ValueError, match="No pyOCD connect profile"):
            connect_profile(part)
    assert all("AMA4B2KP-KBR" not in p["parts"] for p in packaged_policies().values())


def test_policy_below_the_floor_is_refused(request_kxr, monkeypatch):
    digest = request_kxr.policy_sha256
    policy = packaged_policies()[digest] | {"application_start": 0x10000}
    monkeypatch.setattr("neuralspotx._pyocd._image.packaged_policies", lambda: {digest: policy})
    with pytest.raises(ValueError, match="protected boot region"):
        read_request(wire(replace(request_kxr, start=0x18000)))


def test_policy_for_a_part_without_profiles_is_refused(request_kxr, monkeypatch):
    digest = request_kxr.policy_sha256
    policy = packaged_policies()[digest] | {"parts": ["AMA4B2KP-KXR", "AMA4B2KP-KBR"]}
    monkeypatch.setattr("neuralspotx._pyocd._image.packaged_policies", lambda: {digest: policy})
    with pytest.raises(ValueError, match="No pyOCD flash profile"):
        read_request(wire(request_kxr))


def test_pack_region_below_the_floor_is_refused_before_the_probe(request_kxr, monkeypatch):
    image = read_request(wire(request_kxr))

    def pack(start, is_flash=True):
        region = SimpleNamespace(start=start, is_flash=is_flash)
        return SimpleNamespace(memory_map=SimpleNamespace(get_region_for_address=lambda a: region))

    device.check_pack_region(image, pack(0x18000), KXR)
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "probe_ids", _no_probe)
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", _no_probe)
    for bad, match in (
        (pack(0x10000), "below the apollo4p protected boot region"),
        (pack(0x18000, False), "no pack flash"),
    ):
        monkeypatch.setattr(device, "register", lambda pack, part, bad=bad: ("k", object, bad))
        with pytest.raises(ValueError, match=f"Refused before opening the probe.*{match}"):
            device.program(image, Path("unused"))


# board: SoC, the part its bench chip identifies as, pack part, bench CHIPPN, probe, reset.
PROGRAM_BOARDS = {
    # Apollo3 keeps the pin reset.
    "apollo3p_evb": ("apollo3p", "AMA3B2KK-KBR", "AMA3B2KK-KBR", 0x077811A0)
    + (OB_APOLLO4, "hardware"),
    # Every Apollo4 part boots with SYSRESETREQ. Both Apollo4 Plus parts use the pack's
    # AMA4B2KP-KBR entry.
    "apollo4p_blue_kxr_evb": ("apollo4p", "AMA4B2KP-KXR", "AMA4B2KP-KBR", 0x08342050)
    + (OB_APOLLO4, "system"),
    "apollo4l_blue_evb": ("apollo4l", "AMA4B2KL-KXR", "AMA4B2KL-KXR", 0x09310218)
    + (OB_APOLLO4, "system"),
    "apollo4p_evb": ("apollo4p", "AMAP42KP-KBR", "AMA4B2KP-KBR", 0x08342098) + (OB_K22, "system"),
    # A board without bench evidence of its own flashes through its SoC's policy.
    "apollo4p_evb_disp_shield_rev2": ("apollo4p", "AMAP42KP-KBR", "AMA4B2KP-KBR", 0x08342098)
    + (OB_K22, "system"),
}
# SoC: application window, connect profile, SWD clock, loader.
PROGRAM_SOCS = {
    "apollo3p": (0xC000, 0x200000, APOLLO3, 400_000, "Flash/Apollo3p.FLM"),
    "apollo4p": (0x18000, 0x200000, APOLLO4, 4_000_000, "Flash/Apollo4.FLM"),
    "apollo4l": (0x18000, 0x200000, APOLLO4, 4_000_000, "Flash/Apollo4.FLM"),
}
HALTED, RUNNING = 0x00030003, 0x01000001


def board_program(tmp_path, monkeypatch, board, dhcsr, model=None):
    """Run program() for an Apollo3 or Apollo4 board with the transfer, the probe's reset
    line, pyOCD reset notices and target writes recorded in order."""
    soc, part, pack_part, chippn, board_model, reset = PROGRAM_BOARDS[board]
    model = model or board_model
    start, end = PROGRAM_SOCS[soc][:2]
    image = read_request(wire(board_request(tmp_path, soc, board, start, end)))
    key = pack_part.lower().replace("-", "_")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pack_device = object()
    events = []
    probe = MagicMock(spec=device.JLinkProbe, unique_id=image.probe_uid, product_name=model)
    probe.is_reset_asserted.side_effect = [True, False]
    probe.assert_reset.side_effect = lambda on: events.append(("nRST", on))
    core = MagicMock(spec=device.CortexM)
    # Bench CHIPPN, DEMCR for the system reset, then DHCSR.
    reads = [chippn, 0x01000000] if reset == "system" else [chippn]
    core.ap.read32.side_effect = [*reads, *dhcsr]
    core.ap.write32.side_effect = lambda address, value: events.append((address, value))
    core.ap.read_memory_block32.return_value = [1, 2]
    session = MagicMock()
    session.target.selected_core = core
    session.notify.side_effect = lambda event, target: events.append(event)
    calls = {}

    def guarded(*args):
        calls["session"] = args
        return session, MagicMock()

    def check_loader(region, dev, algorithm):
        calls["loader"] = (dev, algorithm)

    def transfer(session, image, region, pending, sector_size):
        calls["sector_size"] = sector_size
        events.append("transfer")
        return 8192, 1

    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", lambda pack, part: (key, object, pack_device))
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
    monkeypatch.setattr(device, "probe_ids", lambda: [image.probe_uid])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(device, "guarded_session", guarded)
    monkeypatch.setattr(device, "check_loader", check_loader)
    monkeypatch.setattr(device, "transfer", transfer)
    monkeypatch.setattr(device, "sleep", lambda _: None)
    monkeypatch.setattr(device._apollo5, "sleep", lambda _: None)
    monkeypatch.setattr(device._dhcsr, "sleep", lambda _: None)
    return lambda: device.program(image, tmp_path), calls, events, key, pack_device


@pytest.mark.parametrize("board", PROGRAM_BOARDS)
def test_program_uses_the_soc_profile(tmp_path, monkeypatch, board):
    """The flash reaches the session with the SoC's pack part, clock and loader, identifies
    the part from the chip, then resets as its profile says, announced to pyOCD, and waits
    for the core to leave halt."""
    soc, part, pack_part, chippn, _, reset = PROGRAM_BOARDS[board]
    _, _, connect, clock, loader = PROGRAM_SOCS[soc]
    program, calls, events, key, pack_device = board_program(
        tmp_path, monkeypatch, board, [HALTED, RUNNING]
    )
    result = program()
    _, _, profile, _, _, frequency = calls["session"]
    assert (calls["session"][1], profile, frequency) == (key, connect, clock)
    assert calls["loader"] == (pack_device, loader)
    assert calls["sector_size"] == 0x2000
    assert (result["board"], result["soc"], result["schema_version"]) == (board, soc, 3)
    assert (result["part"], result["pack_part"], result["chippn"], result["reset"]) == (
        part,
        pack_part,
        chippn,
        reset,
    )
    if reset == "system":
        steps = [
            (0xE000EDFC, 0x01000000),  # no reset vector catch
            (0xE000EDF0, 0xA05F0001),  # run
            (0xE000ED0C, 0x05FA0004),  # SYSRESETREQ
        ]
    else:
        steps = [("nRST", True), ("nRST", False)]
    pre, post = device.Target.Event.PRE_RESET, device.Target.Event.POST_RESET
    assert events == ["transfer", pre, *steps, post]


@pytest.mark.parametrize("board", ["apollo3p_evb", "apollo4p_blue_kxr_evb"])
def test_any_jlink_model_flashes(tmp_path, monkeypatch, board):
    """A general-purpose J-Link takes the same path as the on-board probes, and the result
    names it."""
    program, _, events, _, _ = board_program(
        tmp_path, monkeypatch, board, [HALTED, RUNNING], model="J-Link PLUS"
    )
    result = program()
    assert (result["probe_model"], result["reset"]) == ("J-Link PLUS", PROGRAM_BOARDS[board][5])
    assert events[0] == "transfer"


def test_apollo4_plus_core_left_halted_fails(tmp_path, monkeypatch):
    """The bench failure this board's system reset fixes: a core still halted after the
    reset is reported, not taken for a boot."""
    now = [0.0]
    monkeypatch.setattr(device._dhcsr, "monotonic", lambda: now[0])
    program, _, events, _, _ = board_program(tmp_path, monkeypatch, "apollo4p_evb", [HALTED] * 200)
    monkeypatch.setattr(device._dhcsr, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    with pytest.raises(ValueError, match=r"did not leave halt.*DHCSR 0x00030003"):
        program()
    assert ("nRST", True) not in events


def test_program_registers_the_profile_pack_part(request_kxr, monkeypatch):
    image = read_request(wire(request_kxr))
    seen = []

    def register(pack, part):
        seen.append(part)
        raise RuntimeError("stop after registration")

    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", register)
    with pytest.raises(RuntimeError, match="stop after registration"):
        device.program(image, Path("unused"))
    assert seen == ["AMA4B2KP-KBR"]


def ap510_program(
    image,
    tmp_path,
    monkeypatch,
    *,
    transfer_error=None,
    dhcsr=0x01110001,
    fault=None,
    calls=None,
    chippn=0x103312A0,
    key="ap510nfa_cbr",
):
    """Run program() for the AP510 with the handoff, transfer and boot recorded in order."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    probe = MagicMock(spec=device.JLinkProbe, unique_id=image.probe_uid, product_name=OB_APOLLO4)
    core = MagicMock(spec=device.CortexM)
    core.ap.read32.return_value = chippn  # bench CHIPPN
    core.ap.read_memory_block32.return_value = [1, 2]
    session = MagicMock()
    session.target.selected_core = core
    calls = [] if calls is None else calls
    opened = {}

    def open_session(probe, key, profile, project, target_class, frequency):
        opened.update(key=key, profile=profile, frequency=frequency)
        return session, MagicMock()

    def transfer(session, image, region, pending, sector_size, prepare=None, restart=None):
        prepare()
        calls.append(("transfer", sector_size))
        if transfer_error:
            restart()
            raise transfer_error
        return 8192, 1

    def boot(ap, dp):
        calls.append(("boot", ap, dp))
        return dhcsr, fault

    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", lambda pack, part: (key, object, object()))
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
    monkeypatch.setattr(device, "probe_ids", lambda: [image.probe_uid])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(device, "open_session", open_session)
    monkeypatch.setattr(
        device, "check_loader", lambda region, dev, algorithm: calls.append(algorithm)
    )
    monkeypatch.setattr(device, "transfer", transfer)
    core.halt.side_effect = lambda: calls.append("halt")
    monkeypatch.setattr(
        device._apollo5,
        "halt_after_bootloader",
        lambda ap, dp, mcuctrl: calls.append(("handoff", ap, dp, mcuctrl)),
    )
    monkeypatch.setattr(device._apollo5, "boot", boot)
    monkeypatch.setattr(device, "hardware_reset", lambda *a: pytest.fail("pulsed nRST"))
    try:
        return device.program(image, tmp_path), calls, opened, core, session
    finally:
        session.close.assert_called_once()


def test_ap510_program_hands_off_to_the_bootloader(request_ap510, tmp_path, monkeypatch):
    image = read_request(wire(request_ap510))
    result, calls, opened, core, session = ap510_program(image, tmp_path, monkeypatch)
    ap, dp = core.ap, session.target.dp
    assert opened == {"key": "ap510nfa_cbr", "profile": APOLLO5, "frequency": 4_000_000}
    # The loader is checked while the application runs; the core is then halted and
    # reset into the bootloader before programming, and booted by system reset after.
    assert calls == [
        "Flash/Apollo330P_510L.FLM",
        "halt",
        ("handoff", ap, dp, 0x40020000),
        ("transfer", 0x2000),
        ("boot", ap, dp),
    ]
    assert (result["part"], result["pack_part"], result["reset"]) == (
        "AP510NFA-CBR",
        "AP510NFA-CBR",
        "system",
    )


def test_ap330_program_uses_its_mcuctrl(request_ap330, tmp_path, monkeypatch):
    image = read_request(wire(request_ap330))
    result, calls, opened, core, session = ap510_program(
        image, tmp_path, monkeypatch, chippn=0x111100A0, key="ap330mpa_cbr"
    )
    ap, dp = core.ap, session.target.dp
    assert opened == {"key": "ap330mpa_cbr", "profile": APOLLO5, "frequency": 4_000_000}
    # CHIPPN, CHIPID0/1 and the bootloader handoff use MCUCTRL at 0x4000A800.
    core.ap.read32.assert_called_once_with(0x4000A800)
    core.ap.read_memory_block32.assert_called_once_with(0x4000A804, 2)
    assert calls == [
        "Flash/Apollo330P_510L.FLM",
        "halt",
        ("handoff", ap, dp, 0x4000A800),
        ("transfer", 0x2000),
        ("boot", ap, dp),
    ]
    assert (result["part"], result["pack_part"], result["reset"]) == (
        "AP330MPA-CBR",
        "AP330MPA-CBR",
        "system",
    )


@pytest.mark.parametrize(
    ("soc", "board", "end", "part", "chippn", "mcuctrl"),
    [
        ("apollo510b", "apollo510b_evb", 0x800000, "AP510BFA-CBR", 0x10331220, 0x40020000),
        ("apollo510L", "apollo510dL_evb", 0x594000, "AP510DLA-CBR", 0x111101A0, 0x4000A800),
    ],
)
def test_new_apollo5_program_hands_off_to_the_bootloader(
    tmp_path, monkeypatch, soc, board, end, part, chippn, mcuctrl
):
    image = read_request(wire(board_request(tmp_path, soc, board, 0x410000, end)))
    key = part.lower().replace("-", "_")
    result, calls, opened, core, session = ap510_program(
        image, tmp_path, monkeypatch, chippn=chippn, key=key
    )
    ap, dp = core.ap, session.target.dp
    assert opened == {"key": key, "profile": APOLLO5, "frequency": 4_000_000}
    core.ap.read32.assert_called_once_with(mcuctrl)
    core.ap.read_memory_block32.assert_called_once_with(mcuctrl + 4, 2)
    assert calls == [
        "Flash/Apollo330P_510L.FLM",
        "halt",
        ("handoff", ap, dp, mcuctrl),
        ("transfer", 0x2000),
        ("boot", ap, dp),
    ]
    assert (result["part"], result["pack_part"], result["reset"]) == (part, part, "system")


def test_ap510_boot_must_leave_halt(request_ap510, tmp_path, monkeypatch):
    image = read_request(wire(request_ap510))
    lost = device.exceptions.ProbeError("J-Link lost")
    for dhcsr, state, fault in ((0x00130003, "0x00130003", None), (None, "unreadable", lost)):
        with pytest.raises(
            ValueError, match=rf"did not leave halt after reset \(DHCSR {state}\)"
        ) as caught:
            ap510_program(image, tmp_path, monkeypatch, dhcsr=dhcsr, fault=fault)
        assert caught.value.__cause__ is fault


def test_ap510_failure_before_programming_boots_the_application(
    request_ap510, tmp_path, monkeypatch
):
    image = read_request(wire(request_ap510))
    calls = []
    with pytest.raises(OSError, match="sector read"):
        ap510_program(
            image, tmp_path, monkeypatch, transfer_error=OSError("sector read"), calls=calls
        )
    assert [c if isinstance(c, str) else c[0] for c in calls] == [
        "Flash/Apollo330P_510L.FLM",
        "halt",
        "handoff",
        "transfer",
        "boot",  # through restart, before the error propagates
    ]


def test_refusals_come_before_the_handoff(request_v1, board, monkeypatch):
    """A stale recovery journal or bad geometry is refused while the application runs."""
    session, region, _ = board
    prepare, restart = MagicMock(), MagicMock()
    image = read_request(wire(request_v1))

    def refuse(*args):
        raise ValueError("holds an interrupted flash of another image")

    monkeypatch.setattr(_recovery, "recover", refuse)
    with _recovery.journal((1, 2)) as pending, pytest.raises(ValueError, match="interrupted"):
        device.transfer(session, image, region, pending, 8192, prepare, restart)
    with _recovery.journal((1, 2)) as pending, pytest.raises(ValueError, match="geometry"):
        device.transfer(session, image, region, pending, 4096, prepare, restart)
    prepare.assert_not_called()
    restart.assert_not_called()


@pytest.mark.parametrize(
    ("dhcsr", "ok"),
    [
        (0x01000001, True),  # bench KXR after reset: running, instructions retired
        (0x01040001, True),  # sleeping after it ran
        (0x00040001, True),  # sleeping; another debugger's read cleared S_RETIRE_ST
        (0x01090001, True),  # locked up: left halt; the image is not judged
        (0x00030003, False),  # halted
        (0x01030003, False),  # halted after retiring
        (0x00000001, False),  # neither retired nor sleeping
    ],
)
def test_reset_check(dhcsr, ok):
    if ok:
        device.check_reset(dhcsr)
    else:
        with pytest.raises(ValueError, match="did not leave halt"):
            device.check_reset(dhcsr)


def transfer(session, image, region):
    with _recovery.journal((1, 2)) as pending:
        return device.transfer(session, image, region, pending, 8192)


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


def test_profile_sector_size_must_match_the_session(request_v1, board):
    session, region, _ = board
    with _recovery.journal((1, 2)) as pending, pytest.raises(ValueError, match="geometry"):
        device.transfer(session, read_request(wire(request_v1)), region, pending, 4096)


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
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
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
    requested = []
    dev = SimpleNamespace(get_file=lambda name: requested.append(name) or BytesIO(b"qualified FLM"))
    device.check_loader(region, dev, "Flash/Apollo4.FLM")
    assert stream.tell() == 4 and requested == ["Flash/Apollo4.FLM"]
    dev.get_file = lambda name: BytesIO(b"other FLM")
    with pytest.raises(ValueError, match="algorithm differs"):
        device.check_loader(region, dev, "Flash/Apollo4.FLM")
    # A pyOCD release that stops retaining the selected FLM fails before any write.
    region.flm = SimpleNamespace(elf=SimpleNamespace())
    with pytest.raises(ValueError, match=r"lacks internals.*ELF stream.*pyocd==0\.46\.1"):
        device.check_loader(region, dev, "Flash/Apollo4.FLM")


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
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", lambda: object())
    monkeypatch.setattr(
        device.JLinkProbe,
        "get_all_connected_probes",
        lambda: [probe, MagicMock(unique_id="801000001", product_name="J-Link PLUS")],
    )
    monkeypatch.setattr(device, "sleep", lambda _: None)
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    make_session = MagicMock(return_value=session)
    monkeypatch.setattr(device, "Session", make_session)
    monkeypatch.setattr(device, "check_loader", MagicMock())
    transfer = MagicMock(return_value=(8192, 0))
    monkeypatch.setattr(device, "transfer", transfer)
    target.selected_core.ap.read32.return_value = 0x067811A0
    with pytest.raises(ValueError, match="CHIPPN 0x067811a0"):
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
    assert opts["frequency"] == AP3.frequency == 400_000
    assert session.delegate.profile is APOLLO3

    # The reset line works, but the core stays halted: the flash is not reported as done.
    monkeypatch.setattr(device._dhcsr, "BOOT_DEADLINE", 0)  # one post-reset read
    probe.is_reset_asserted.side_effect = [True, False]
    target.selected_core.ap.read32.side_effect = [0x077811A0, 0x00030003]
    session.delegate = None
    with pytest.raises(ValueError, match=r"did not leave halt after reset \(DHCSR 0x00030003\)"):
        device.program(image, tmp_path)
    target.selected_core.ap.read32.side_effect = [0x077811A0, 0x01000001]
    probe.is_reset_asserted.side_effect = [True, False]
    session.delegate = None
    result = device.program(image, tmp_path)
    assert (result["part"], result["pack_part"], result["algorithm"]) == (
        "AMA3B2KK-KBR",
        "AMA3B2KK-KBR",
        "Flash/Apollo3p.FLM",
    )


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
    with pytest.raises(ValueError, match=r"\.pending holds an interrupted flash of another image"):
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


def test_failed_snapshot_calls_the_given_restart(request_v1, board):
    """A target halted for programming (the AP510 handoff) restarts through the caller."""
    session, region, _ = board
    target = session.target
    target.resume = MagicMock()
    restart = MagicMock()
    order = []
    prepare = MagicMock(side_effect=lambda: order.append("prepare"))

    def failed_read(*args):
        order.append("read")
        raise OSError("failed sector read")

    target.selected_core.ap.read_memory_block8 = failed_read
    with (
        _recovery.journal((1, 2)) as pending,
        patch.object(device, "MemoryLoader"),
        pytest.raises(OSError, match="failed sector read"),
    ):
        device.transfer(
            session, read_request(wire(request_v1)), region, pending, 8192, prepare, restart
        )
    assert order == ["prepare", "read"]  # the handoff precedes the snapshot
    restart.assert_called_once_with()
    target.resume.assert_not_called()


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


def test_inventory_lists_every_jlink_without_open(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(device.JLinkProbe, "_get_jlink", lambda: object())
    monkeypatch.setattr(
        device.JLinkProbe,
        "get_all_connected_probes",
        lambda: [
            SimpleNamespace(unique_id="00:A", product_name=OB_APOLLO4),
            SimpleNamespace(unique_id="801000001", product_name="J-Link PLUS"),
            SimpleNamespace(unique_id="00:K", product_name=OB_K22),
        ],
    )
    monkeypatch.setattr(
        device.JLinkProbe, "get_probe_with_id", lambda *args: pytest.fail("probe opened")
    )
    assert device.probe_ids() == ["00:A", "801000001", "00:K"]
    assert device.probes()[1] == {"probe_id": "801000001", "product": "J-Link PLUS"}
    assert set(device.probes()[1]) == {f.name for f in fields(ProbeInfo)}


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
    image = replace(read_request(wire(request_v1)), parts=("AMA4B2KP-KBR",))
    monkeypatch.setattr(device.JLinkProbe, "get_all_connected_probes", _no_probe)
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", _no_probe)
    with pytest.raises(ValueError, match="No pyOCD connect profile for part AMA4B2KP-KBR"):
        device.program(image, Path("unused"))


def test_program_stops_when_the_guard_did_not_run(request_v1, tmp_path, monkeypatch):
    from neuralspotx._pyocd._connect import ConnectDelegate

    image = replace(read_request(wire(request_v1)), parts=("AMA4B2KP-KXR",))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    probe = MagicMock(
        spec=device.JLinkProbe, unique_id=image.probe_uid, product_name="J-Link-OB-Apollo4-CortexM"
    )
    session = MagicMock()  # open() attaches without ever calling the delegate
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", lambda pack, part: ("k", object, object()))
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
    monkeypatch.setattr(device, "probe_ids", lambda: [image.probe_uid])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(device, "guarded_session", lambda *a: (session, ConnectDelegate(APOLLO4)))
    with pytest.raises(RuntimeError, match="without the apollo4 discovery guard"):
        device.program(image, tmp_path)
    session.open.assert_called_once()
    session.target.selected_core.ap.read32.assert_not_called()


def test_system_reset_is_announced_to_pyocd(monkeypatch):
    """Apollo4 parts boot by SYSRESETREQ; pyOCD must drop its cached CSW (#400)."""
    events = []
    session = MagicMock()
    session.notify.side_effect = lambda event, target: events.append(event)
    core = MagicMock(spec=device.CortexM)
    core.ap.read32.side_effect = lambda a: (
        events.append(("read", a)) or (0x01000001 if a == 0xE000EDFC else 0x03010001)
    )
    handler = session.target.dp._handle_error
    # Each write records whether pyOCD's DP fault handler is wrapped to handle a fault once.
    core.ap.write32.side_effect = lambda a, v: events.append(
        ("write", a, v) if session.target.dp._handle_error is not handler else "unguarded"
    )
    monkeypatch.setattr(device._apollo5, "sleep", lambda _: None)
    assert device.system_reset(session, core) == (0x03010001, None)
    assert events == [
        device.Target.Event.PRE_RESET,
        ("read", 0xE000EDFC),
        ("write", 0xE000EDFC, 0x01000000),  # no reset vector catch
        ("write", 0xE000EDF0, 0xA05F0001),  # run
        ("write", 0xE000ED0C, 0x05FA0004),  # SYSRESETREQ
        device.Target.Event.POST_RESET,
        ("read", 0xE000EDF0),
    ]


def test_hardware_reset_is_announced_to_pyocd():
    """Apollo4's nRST clears the AHB-AP CSW; pyOCD must drop its cached CSW (#400)."""
    events = []
    session = MagicMock()
    session.options.get.return_value = 0
    session.notify.side_effect = lambda event, target: events.append(event)
    probe = MagicMock(spec=device.JLinkProbe)
    probe.assert_reset.side_effect = lambda on: events.append(f"nRST {on}")
    probe.is_reset_asserted.side_effect = [True, False]
    with patch.object(device, "sleep"):
        device.hardware_reset(session, probe)
    assert events == [
        device.Target.Event.PRE_RESET,
        "nRST True",
        "nRST False",
        device.Target.Event.POST_RESET,
    ]
    session.notify.assert_called_with(device.Target.Event.POST_RESET, session.target)


def test_post_reset_check_waits_out_unreadable_debug(request_v1, tmp_path, monkeypatch):
    """An AP3 that locks up after nRST faults debug reads for about 5 s (#400)."""
    image = read_request(wire(request_v1))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    now = [0.0]
    monkeypatch.setattr(device._dhcsr, "monotonic", lambda: now[0])
    monkeypatch.setattr(device._dhcsr, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    fault = device.exceptions.TransferFaultError("Unspecified error.")
    reads = iter([0x077811A0, *[fault] * 45, 0x03010001])

    def read32(address):
        value = next(reads)
        if isinstance(value, BaseException):
            raise value
        return value

    core = MagicMock(spec=device.CortexM)
    core.ap.read32.side_effect = read32
    core.ap.read_memory_block32.return_value = [1, 2]
    session = MagicMock()
    session.target.selected_core = core
    probe = MagicMock(spec=device.JLinkProbe, unique_id=image.probe_uid, product_name=OB_APOLLO4)
    monkeypatch.setattr("neuralspotx._device_packs.PackRelease.cached_bytes", lambda self: b"x")
    monkeypatch.setattr(device, "register", lambda pack, part: ("k", object, object()))
    monkeypatch.setattr(device, "check_pack_region", lambda *args: None)
    monkeypatch.setattr(device, "probe_ids", lambda: [image.probe_uid])
    monkeypatch.setattr(device.JLinkProbe, "get_probe_with_id", lambda uid: probe)
    monkeypatch.setattr(device, "open_session", lambda *a: (session, MagicMock()))
    monkeypatch.setattr(device, "check_loader", lambda *a: None)
    monkeypatch.setattr(device, "transfer", lambda *a, **k: (8192, 1))
    monkeypatch.setattr(device, "hardware_reset", lambda *a: None)
    assert device.program(image, tmp_path)["reset"] == "hardware"
    assert 4 < now[0] < device._dhcsr.BOOT_DEADLINE

    # Never readable: reported with the last fault as the cause, no RecursionError.
    reads = iter([0x077811A0, *[fault] * 200])
    with pytest.raises(ValueError, match=r"DHCSR unreadable") as caught:
        device.program(image, tmp_path)
    assert caught.value.__cause__ is fault


# Bench CHIPPN, values that differ only in unchecked fields, and one rejected value per
# checked field (PN, MRAM, SRAM, REVMAJ, package, pins where checked).
NEW_PARTS = {
    # Apollo4 Plus EVB bench: PN 8, MRAM 3, SRAM 4, REVMAJ 2, package BGA. The KXR's bench
    # value, the same die in SIP2, is rejected.
    "AMAP42KP-KBR": (
        (0x08342098, 0x08342080, 0x08342FBF),
        (0x09342098, 0x08442098, 0x08352098, 0x08343098, 0x08342058, 0x08342050),
    ),
    # Apollo4 Blue Lite KXR bench: PN 9, MRAM 3, SRAM 1, REVMAJ 0, REVMIN 2, package SIP.
    "AMA4B2KL-KXR": (
        (0x09310218, 0x09310000, 0x09310F3F),
        (0x08310218, 0x09410218, 0x09320218, 0x09311218, 0x09310258),
    ),
    # Apollo510B bench: the Apollo510's fields but package SIP; REVMIN 2.
    "AP510BFA-CBR": (
        (0x10331220, 0x10331020, 0x10331F27),
        (0x11331220, 0x10431220, 0x10321220, 0x10332220, 0x103312A0, 0x10331228),
    ),
    # Apollo510 Lite bench: the Apollo330P's fields with DEVTYPE 0 and REVMIN 1.
    "AP510DLA-CBR": (
        (0x111101A0, 0x111100A0, 0x119101A0),
        (0x101101A0, 0x115101A0, 0x112101A0, 0x111201A0, 0x111111A0, 0x111101E0, 0x111101A8),
    ),
}


@pytest.mark.parametrize("part", NEW_PARTS)
def test_new_part_chip_identity(part):
    accepted, rejected = NEW_PARTS[part]
    for value in accepted:
        assert check_chip(value, part) == part
    for value in rejected:
        with pytest.raises(ValueError, match="is not exactly one qualified"):
            check_chip(value, part)


@pytest.mark.parametrize(
    ("soc", "board", "part", "start", "end", "profile"),
    [
        ("apollo4l", "apollo4l_blue_evb", "AMA4B2KL-KXR", 0x18000, 0x200000, APOLLO4),
        ("apollo4p", "apollo4p_evb", "AMAP42KP-KBR", 0x18000, 0x200000, APOLLO4),
        ("apollo510b", "apollo510b_evb", "AP510BFA-CBR", 0x410000, 0x800000, APOLLO5),
        # Ends below the vendor radio firmware at 0x594000, as on the Apollo330P.
        ("apollo510L", "apollo510dL_evb", "AP510DLA-CBR", 0x410000, 0x594000, APOLLO5),
    ],
)
def test_new_board_request_selects_its_policy(tmp_path, soc, board, part, start, end, profile):
    request = board_request(tmp_path, soc, board, start, end)
    image = read_request(wire(request))
    assert (image.board, image.soc, image.start, image.end) == (board, soc, start, end)
    assert part in image.parts
    assert connect_profile(part) is profile
    assert flash_profile(part).floor == start
    for changes in ({"start": start - 0x2000}, {"end": end + 4}, {"soc": "apollo3p"}):
        with pytest.raises(ValueError):
            read_request(wire(replace(request, **changes)))
