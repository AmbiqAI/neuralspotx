"""Qualified Apollo programming through the pinned pack and a J-Link probe."""

from contextlib import closing, suppress
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from time import sleep

try:
    from pylink.errors import JLinkException
    from pyocd.core import exceptions
    from pyocd.core.session import Session
    from pyocd.core.target import Target
    from pyocd.coresight.coresight_target import CoreSightTarget
    from pyocd.coresight.cortex_m import CortexM
    from pyocd.flash.loader import MemoryLoader
    from pyocd.probe.jlink_probe import JLinkProbe
    from pyocd.target.pack.cmsis_pack import CmsisPack
    from pyocd.target.pack.pack_target import TARGET, PackTargets, normalise_target_type_name
except ImportError as exc:
    from ._compat import pyocd_import_error

    raise pyocd_import_error(exc) from exc

from .._device_packs import APOLLO_DFP
from . import _apollo5, _dhcsr, _recovery
from ._compat import UnsupportedPyOCDError, require_pyocd, unsupported_internals
from ._connect import (
    NOT_DETECTED,
    RETRY_SECONDS,
    ConnectDelegate,
    ConnectProfile,
    connect_profile,
)
from ._flash_profile import CHIPID0, CHIPPN, FlashProfile, flash_profile
from ._image import Image

_SESSION_OPTIONS = {
    "no_config": True,
    "connect_mode": "attach",
    "auto_unlock": False,
    "dap_protocol": "swd",
    "load.pre_reset": "off",
    "load.post_reset": "off",
    "resume_on_disconnect": False,
    "hide_programming_progress": True,
}


def probes() -> list[dict[str, str]]:
    """List connected J-Links by ID and product without opening or connecting to the target.

    Any J-Link model can flash: each flash checks the chip, the write window, the
    readback and the reset outcome itself, whatever probe carries it.
    """
    require_pyocd(version("pyocd"))
    if JLinkProbe._get_jlink() is None:
        raise ValueError("Install the SEGGER J-Link host library")
    return [
        {"probe_id": p.unique_id, "product": p.product_name}
        for p in JLinkProbe.get_all_connected_probes()
    ]


def probe_ids() -> list[str]:
    return [p["probe_id"] for p in probes()]


def choose_uid(available: list[str], requested: str | None) -> str:
    matches = available if requested is None else [uid for uid in available if uid == requested]
    if len(matches) != 1:
        raise ValueError("Select exactly one connected J-Link by its complete UID")
    return matches[0]


def register(pack: Path | BytesIO, part: str):
    key = normalise_target_type_name(part)
    if key in TARGET:
        raise ValueError(f"Target registry already contains {key}")
    matches = [
        dev for dev in CmsisPack(pack).devices if normalise_target_type_name(dev.part_number) == key
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Refused before opening the probe: Apollo DFP {APOLLO_DFP.version} has no single "
            f"device entry for {part}"
        )
    (device,) = matches
    if device.part_number != part:
        raise ValueError("Device pack part differs from the flash profile")
    PackTargets.populate_device(device)
    cls = TARGET.get(key)
    if cls is None or getattr(cls, "_pack_device", None) is not device:
        raise ValueError("Device pack target registration failed")
    return key, cls, device


def identify_part(value: int, image: Image) -> str:
    """The one listed part whose CHIPPN check the connected chip passes.

    A check names a class of chips: it does not see every variant of a die (the
    Apollo330P and Apollo510 Lite read alike), so pack intake requires the SoC policy's
    interval to fit every catalog part of the SoC."""
    matches = [
        part
        for part in image.parts
        if value & flash_profile(part).chippn_mask == flash_profile(part).chippn_value
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Connected chip (CHIPPN {value:#010x}) is not exactly one qualified {image.soc} "
            f"part ({', '.join(image.parts)})"
        )
    return matches[0]


def check_pack_region(image: Image, device, profile: FlashProfile) -> None:
    """Refuse, before the probe is opened, a pack flash region that reaches below the floor."""
    region = device.memory_map.get_region_for_address(image.start)
    if region is None or not region.is_flash:
        raise ValueError(
            f"Refused before opening the probe: {profile.pack_part} has no pack flash region "
            f"at {image.start:#x}"
        )
    if region.start < profile.floor:
        raise ValueError(
            f"Refused before opening the probe: the {profile.pack_part} pack flash region "
            f"starts at {region.start:#x}, below the {image.soc} protected boot region"
        )


def plan_sectors(image: Image, region, sector_size: int) -> dict[int, list[tuple[int, bytes]]]:
    if not region or not region.is_flash or not region.flash or not region.algo:
        raise ValueError("No finalized flash algorithm for this interval")
    if region.sector_size != sector_size:
        raise ValueError("Unexpected pack erase or program geometry")
    sectors: dict[int, list[tuple[int, bytes]]] = {}
    for address, payload in image.spans:
        pos = 0
        while pos < len(payload):
            cursor = address + pos
            sector = region.flash.get_sector_info(cursor)
            page = region.flash.get_page_info(cursor)
            if (
                not sector
                or not page
                or not (
                    sector.size == page.size == region.sector_size == region.page_size
                    and sector.size > 0
                    and sector.base_addr == page.base_addr == cursor - cursor % sector.size
                )
            ):
                raise ValueError("Unexpected pack erase or program geometry")
            base = sector.base_addr
            stop = base + sector.size
            if (
                base < image.start
                or stop > image.end
                or not region.contains_range(start=base, length=sector.size)
            ):
                raise ValueError("Complete erase sector exceeds the permitted interval")
            length = min(stop - cursor, len(payload) - pos)
            sectors.setdefault(base, []).append((cursor - base, payload[pos : pos + length]))
            pos += length
    return sectors


def transfer(
    session, image: Image, region, pending: Path, sector_size: int, prepare=None, restart=None
) -> tuple[int, int]:
    """Program and verify the sectors the image touches.

    ``prepare`` runs after the sector plan and recovery checks pass, so their refusals
    leave the application running. If programming fails before it starts and no sector
    recovery is pending, ``restart`` (default: resume a target that was running) returns
    the application to service.
    """
    sectors = plan_sectors(image, region, sector_size)
    target = session.target
    ap = target.selected_core.ap
    bases = list(sectors)
    size = region.sector_size
    key = _recovery.fingerprint(image, bases, size)
    saved = _recovery.recover(pending, key, size * len(bases))
    if restart is None and target.get_state() in (Target.State.RUNNING, Target.State.SLEEPING):
        restart = target.resume
    commit_started = False
    try:
        if prepare is not None:
            prepare()
        target.halt()
        if target.get_state() != Target.State.HALTED:
            raise ValueError("Target did not halt before flash snapshot")
        loader = MemoryLoader(
            session, chip_erase="sector", smart_flash=False, trust_crc=False, keep_unwritten=True
        )
        expected = {}
        changed = 0
        for i, (base, patches) in enumerate(sectors.items()):
            before = bytes(ap.read_memory_block8(base, size))
            if len(before) != size:
                raise ValueError("Incomplete pre-flash sector read")
            after = bytearray(before if saved is None else saved[i * size : (i + 1) * size])
            for offset, data in patches:
                after[offset : offset + len(data)] = data
            expected[base] = after
            if after != before:
                loader.add_data(base, after)
                changed += 1
        if changed:
            if saved is None:
                _recovery.save(pending, key, b"".join(expected.values()))
            commit_started = True
            loader.commit()
        for base, after in expected.items():
            if bytes(ap.read_memory_block8(base, len(after))) != after:
                raise ValueError(
                    f"Direct sector readback mismatch at {base:#x}; retry the same image"
                )
        _recovery.complete(pending)
    except Exception:
        if restart is not None and saved is None and not commit_started:
            restart()
        raise
    return size * len(bases), changed


def check_loader(region, device, algorithm: str) -> None:
    if not region or not region.is_flash or not region.flm or not region.algo:
        raise ValueError("Missing pack flash loader")
    # pyOCD 0.46 retains the selected pack member in its ELF reader.
    stream = getattr(getattr(getattr(region.flm, "elf", None), "_elf", None), "stream", None)
    if stream is None:
        raise UnsupportedPyOCDError(
            unsupported_internals(version("pyocd"), ["the selected flash algorithm's ELF stream"])
        )
    position = stream.tell()
    try:
        stream.seek(0)
        selected = sha256(stream.read()).digest()
    finally:
        stream.seek(position)
    if selected != sha256(device.get_file(algorithm).read()).digest():
        raise ValueError("Effective flash algorithm differs from the qualified pack member")


def guarded_session(
    probe,
    target_key: str,
    profile: ConnectProfile,
    project: Path,
    target_class=None,
    frequency: int = 400_000,
) -> tuple[Session, ConnectDelegate]:
    """Create the unopened session NSX attaches with, carrying the part's connect profile."""
    options = {
        "project_dir": str(project),
        "target_override": target_key,
        "frequency": frequency,
        **_SESSION_OPTIONS,
    }
    if profile.jlink_device is not None:
        options["jlink.device"] = profile.jlink_device
        _use_jlink_block_memory(probe, frequency)
    session = Session(probe, options=options)
    if target_class is not None and type(session.target) is not target_class:
        raise ValueError("Session selected a different target provider")
    if session.delegate is not None:
        raise ValueError("pyOCD loaded a user script or delegate, which NSX's runner does not use")
    delegate = ConnectDelegate(profile)
    target_init = getattr(type(session.target), "init", None)
    if profile.discovery_guards and target_init is not CoreSightTarget.init:
        # Only CoreSightTarget.init is known to call will_init_target before discovery.
        hook = f"the will_init_target call in {type(session.target).__name__}.init"
        raise UnsupportedPyOCDError(unsupported_internals(version("pyocd"), [hook]))
    if profile.discovery_guards and getattr(session.target, "delegate", None) is not None:
        # SoCTarget.init uses the session delegate only when the target has none.
        raise ValueError(
            f"Target {type(session.target).__name__} installs its own delegate, so the "
            f"{profile.family} discovery guard would not run; refusing to attach"
        )
    session.delegate = delegate
    return session, delegate


def _converted(exc: JLinkException) -> Exception:
    # As pyOCD converts J-Link errors on its CoreSight path (JLinkProbe._convert_exception).
    if str(exc) == "Unspecified error.":
        return exceptions.TransferFaultError(str(exc))
    return exceptions.ProbeError(str(exc))


def _converting(call):
    def wrapper(*args, **kwargs):
        try:
            result = call(*args, **kwargs)
        except JLinkException as exc:
            raise _converted(exc) from exc
        return _converting(result) if callable(result) else result  # deferred reads

    return wrapper


class _ConvertingMemory:
    """pyOCD's J-Link block memory interface raises pylink errors unconverted, so pyOCD's
    own transfer-fault handling (flash algorithm polling, ROM table walk) would miss them.
    This wrapper raises pyOCD's errors instead."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        return _converting(attr) if callable(attr) else attr


def _use_jlink_block_memory(probe, frequency: int) -> None:
    """Prepare a J-Link probe for pyOCD's block memory path (#399).

    pylink's connect selects J-Link's automatic speed, so the profile clock is set again
    straight after it, before target discovery. Block-path errors are converted.
    """
    probe._nsx_frequency = frequency
    if getattr(probe, "_nsx_block_memory", False):
        return
    connect, get_interface = probe.connect, probe.get_memory_interface_for_ap

    def connect_at_profile_clock(protocol=None):
        connect(protocol)
        probe.set_clock(probe._nsx_frequency)

    def converting_interface(ap_address):
        interface = get_interface(ap_address)
        return None if interface is None else _ConvertingMemory(interface)

    probe.connect = connect_at_profile_clock
    probe.get_memory_interface_for_ap = converting_interface
    probe._nsx_block_memory = True


def open_session(
    probe, target_key: str, profile: ConnectProfile, project: Path, target_class, frequency: int
) -> tuple[Session, ConnectDelegate]:
    """Open a guarded session, retrying "Target not detected" as the profile allows."""
    for attempt in range(1, profile.connect_attempts + 1):
        session, delegate = guarded_session(
            probe, target_key, profile, project, target_class, frequency
        )
        try:
            session.open()
        except BaseException as exc:
            with suppress(Exception):  # report the open failure, not the close
                session.close()
            retry = isinstance(exc, exceptions.Error) and str(exc).startswith(NOT_DETECTED)
            if not retry or attempt == profile.connect_attempts:
                raise
            sleep(RETRY_SECONDS)
            continue
        return session, delegate
    raise AssertionError("unreachable")


def check_reset(dhcsr: int | None) -> None:
    # The core left halt: S_HALT clear, and it retired instructions or now sleeps.
    # Another debugger's DHCSR read clears S_RETIRE_ST, so S_SLEEP also counts.
    # This does not judge the image: a core that later locks up has still left halt.
    if not _dhcsr.left_halt(dhcsr):
        state = "unreadable" if dhcsr is None else f"{dhcsr:#010x}"
        raise ValueError(
            "The image was programmed and verified, but the target did not leave halt "
            f"after reset (DHCSR {state}); power-cycle the board"
        )


def hardware_reset(session, probe) -> None:
    """Pulse nRST. pyOCD is told of the reset, as its own resets do: on Apollo4 the reset
    clears the AHB-AP CSW, and a cached CSW would turn word reads into byte reads (#400)."""
    target = session.target
    session.notify(Target.Event.PRE_RESET, target)
    try:
        probe.assert_reset(True)
        sleep(session.options.get("reset.hold_time"))
        if not probe.is_reset_asserted():
            raise ValueError("Hardware reset line did not assert")
    finally:
        probe.assert_reset(False)
    sleep(session.options.get("reset.post_delay"))
    session.notify(Target.Event.POST_RESET, target)
    if probe.is_reset_asserted():
        raise ValueError("Hardware reset line remained asserted")


def system_reset(session, core) -> tuple[int | None, BaseException | None]:
    """Boot with SYSRESETREQ, announced to pyOCD as ``hardware_reset`` is (#400), and wait
    for the core to leave halt."""
    target = session.target
    session.notify(Target.Event.PRE_RESET, target)
    with _dhcsr.flat_fault_handling(target.dp):
        _apollo5.request_boot(core.ap)
    session.notify(Target.Event.POST_RESET, target)
    return _dhcsr.wait_left_halt(core.ap, target.dp)


def program(image: Image, project: Path) -> dict:
    require_pyocd(version("pyocd"))
    # The image's parts share these settings (``_image.soc_parts``); the chip is read later.
    profile = connect_profile(image.parts[0])
    flash = flash_profile(image.parts[0])
    with BytesIO(APOLLO_DFP.cached_bytes()) as archive:
        key, target_class, device = register(archive, flash.pack_part)
        check_pack_region(image, device, flash)
        # Enumeration objects share native library state. Reopen only the selected probe.
        available = probe_ids()
        uid = choose_uid(available, image.probe_uid)
        probe = JLinkProbe.get_probe_with_id(uid)
        if probe is None or probe.unique_id != uid:
            raise ValueError("Selected J-Link probe is no longer available")
        with _recovery.probe_lock(uid):
            # Per-SoC discovery guards apply during open(); see _connect (#394).
            session, delegate = open_session(
                probe, key, profile, project, target_class, flash.frequency
            )
            with closing(session):
                return _program_open(image, session, delegate, probe, uid, device, flash)


def _program_open(image: Image, session, delegate, probe, uid: str, device, flash) -> dict:
    """Program through an open session; the caller holds the probe lock and closes it."""
    delegate.confirm_applied()
    target = session.target
    if target is None or not isinstance(core := target.selected_core, CortexM):
        raise ValueError("The qualified target has no selected core access port")
    chip = core.ap.read32(flash.mcuctrl + CHIPPN)
    part = identify_part(chip, image)
    region = target.memory_map.get_region_for_address(image.spans[0][0], core.node_name)
    check_loader(region, device, flash.algorithm)
    # MCUCTRL CHIPID0/1 bind recovery to the physical chip.
    chip_id = tuple(core.ap.read_memory_block32(flash.mcuctrl + CHIPID0, 2))
    if len(chip_id) != 2:
        raise ValueError("Incomplete physical chip ID")
    with _recovery.journal(chip_id) as pending:
        if flash.bootloader_handoff:
            dp = target.dp

            def handoff() -> None:
                core.halt()
                _apollo5.halt_after_bootloader(core.ap, dp, flash.mcuctrl)

            verified, changed = transfer(
                session,
                image,
                region,
                pending,
                flash.sector_size,
                prepare=handoff,
                restart=lambda: _apollo5.restart(core.ap, dp),
            )
            dhcsr, fault = _apollo5.boot(core.ap, dp)
            try:
                check_reset(dhcsr)
            except ValueError as exc:
                raise exc from fault
        else:
            verified, changed = transfer(session, image, region, pending, flash.sector_size)
            if flash.system_reset:
                dhcsr, fault = system_reset(session, core)
            else:
                hardware_reset(session, probe)
                dhcsr, fault = _dhcsr.wait_left_halt(core.ap, target.dp)
            try:
                check_reset(dhcsr)
            except ValueError as exc:
                raise exc from fault
    return {
        "schema_version": 3,
        "board": image.board,
        "soc": image.soc,
        "part": part,
        "pack_part": flash.pack_part,
        "policy_sha256": image.policy_sha256,
        "probe_class": "jlink",
        "probe_uid": uid,
        "probe_model": probe.product_name,
        "chippn": chip,
        "runner": "pyocd",
        "algorithm": flash.algorithm,
        "pack_sha256": APOLLO_DFP.sha256,
        "interface": "swd",
        "verified_image_bytes": sum(len(data) for _, data in image.spans),
        "verified_sector_bytes": verified,
        "programmed_sectors": changed,
        "reset": "system" if flash.bootloader_handoff or flash.system_reset else "hardware",
    }
