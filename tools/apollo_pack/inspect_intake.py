"""Report exact catalog matches and the provider selected by the pinned pyOCD."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from importlib.metadata import version
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import yaml
from pyocd.core.memory_map import FlashRegion
from pyocd.target.builtin import BUILTIN_TARGETS
from pyocd.target.pack.cmsis_pack import CmsisPack, CmsisPackDevice
from pyocd.target.pack.flm_region_builder import FlmFlashRegionBuilder
from pyocd.target.pack.pack_target import TARGET, PackTargets, normalise_target_type_name

from neuralspotx._device_packs import APOLLO_DFP
from neuralspotx._pyocd import _apollo5
from neuralspotx._pyocd._flash_profile import CHIPID0, CHIPPN, FLASH_PROFILES, FlashProfile

CATALOG_REV = "2226fde786e39e3dea198b837673de4372c7a627"
PYOCD_VERSION = "0.46.1"
POLICY_ROOT = Path(__file__).resolve().parents[2] / "src/neuralspotx/cmake/flash"


@dataclass(frozen=True)
class FlashAlgorithm:
    name: str
    start: int
    size: int


# The reviewed pack loader for each pack part a flash profile uses.
EXPECTED_LOADERS = {
    "AMA3B2KK-KBR": FlashAlgorithm("Flash/Apollo3p.FLM", 0xC000, 0x1F4000),
    "AMA4B2KP-KBR": FlashAlgorithm("Flash/Apollo4.FLM", 0x18000, 0x1E8000),
    "AP330MPA-CBR": FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x1F0000),
    "AP510NFA-CBR": FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x3F0000),
    "AMA4B2KL-KXR": FlashAlgorithm("Flash/Apollo4.FLM", 0x18000, 0x1E8000),
    "AP510BFA-CBR": FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x3F0000),
    "AP510DLA-CBR": FlashAlgorithm("Flash/Apollo330P_510L.FLM", 0x410000, 0x1F0000),
}

# Loader workspaces in RAM the PDSC does not mark executable, where the loader ran on
# silicon. The AP510 and AP330P algorithm entries place their RAM in DTCM, declared "rwn" (#387).
EXECUTED_ON_SILICON = {
    "AP330MPA-CBR": ("DTCM", 0x20000000, 0x40000),
    "AP510NFA-CBR": ("DTCM", 0x20000000, 0x80000),
    "AP510BFA-CBR": ("DTCM", 0x20000000, 0x80000),
    "AP510DLA-CBR": ("DTCM", 0x20000000, 0x40000),
}


@dataclass(frozen=True)
class Device:
    provider: str
    algorithms: tuple[FlashAlgorithm, ...] = ()


@dataclass(frozen=True)
class Catalog:
    part_socs: dict[str, str]
    board_parts: dict[str, str]
    # [start, end) each board's application may occupy: after the default boot
    # configuration's reserved area, below every image slot in the same memory.
    board_windows: dict[str, tuple[int, int]]
    # The same window for every catalog part, fitted on a catalog board or not.
    part_windows: dict[str, tuple[int, int]] = field(default_factory=dict)


_UNITS = {"K": 1 << 10, "M": 1 << 20}


def _value(field: object) -> object:
    return field["value"] if isinstance(field, dict) else field


def _quantity(field: object) -> int:
    value = _value(field)
    if type(value) is int:
        return value
    if isinstance(value, str) and value[:-1].isdigit() and value[-1] in _UNITS:
        return int(value[:-1]) * _UNITS[value[-1]]
    raise ValueError(f"Unsupported catalog quantity {value!r}")


def application_window(soc: dict, part: dict) -> tuple[int, int]:
    """The application interval the catalog allows; part image slots replace the SoC's."""
    boot = soc["boot_configs"][_value(soc["default_boot"])]
    region = boot["app_start"]["region"]
    memory = soc["memories"][region]
    base = _quantity(memory["base"])
    top = base + _quantity(memory["size"])
    start = base + _quantity(boot["app_start"]["offset"])
    areas = [
        *boot.get("reserved", {}).values(),
        *(soc.get("image_slots", {}) | part.get("image_slots", {})).values(),
    ]
    taken = [
        (base + _quantity(a["offset"]), base + _quantity(a["offset"]) + _quantity(a["size"]))
        for a in areas
        if a["region"] == region
    ]
    end = min((low for low, _ in taken if low >= start), default=top)
    if not base <= start < end <= top or any(
        not base <= low < high <= top or (low < end and start < high) for low, high in taken
    ):
        raise ValueError(f"Catalog application window {start:#x}-{end:#x} is not free")
    return start, end


def read_catalog(repo: Path) -> Catalog:
    """Read committed catalog objects even when the checkout is on another revision."""

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    folder = "src/helia_platforms/data/socs"
    parts = {}
    boards = {}
    windows = {}
    part_windows = {}
    for filename in git("ls-tree", "--name-only", f"{CATALOG_REV}:{folder}").splitlines():
        soc = Path(filename).stem
        if not soc.startswith("apollo") or soc in {"apollo1", "apollo2"}:
            continue
        data = yaml.safe_load(git("show", f"{CATALOG_REV}:{folder}/{filename}"))
        for part in data["parts"]:
            if part in parts:
                raise ValueError(f"Duplicate catalog part {part}")
            parts[part] = soc
            part_windows[part] = application_window(data["socs"][soc], data["parts"][part] or {})
        for board, binding in data.get("boards", {}).items():
            if board in boards:
                raise ValueError(f"Duplicate catalog board {board}")
            boards[board] = part = _value(binding["part"])
            windows[board] = application_window(data["socs"][soc], data["parts"][part] or {})
    return Catalog(parts, boards, windows, part_windows)


def inspect_devices(path: Path) -> dict[str, Device]:
    """Use the pinned loader's effective registry and region-to-algorithm selection."""
    if version("pyocd") != PYOCD_VERSION:
        raise ValueError(f"Install pyocd=={PYOCD_VERSION} to reproduce this intake")
    data = path.read_bytes()
    if len(data) != APOLLO_DFP.size or hashlib.sha256(data).hexdigest() != APOLLO_DFP.sha256:
        raise ValueError("Archive does not match pinned release")
    devices = {}
    keys = set()
    for original in CmsisPack(BytesIO(data)).devices:
        dev = IntakeDevice(original)
        key = normalise_target_type_name(dev.part_number)
        if key in keys:
            raise ValueError(f"Ambiguous pyOCD target name {key}")
        keys.add(key)
        devices[dev.part_number] = inspect_device(dev, key)
        for profile in FLASH_PROFILES.values():
            if profile.pack_part == dev.part_number:
                svd = dev.svd
                verify_registers(profile, svd.read() if svd else None)
    return devices


def _field_bits(field: ET.Element) -> tuple[int, int]:
    """(lsb, width) from any of the SVD bit-range forms."""
    if (bit_range := field.findtext("bitRange")) is not None:
        msb, lsb = (int(x, 0) for x in bit_range.strip("[]").split(":"))
    elif (offset := field.findtext("bitOffset")) is not None:
        lsb = int(offset, 0)
        msb = lsb + int(field.findtext("bitWidth") or "", 0) - 1
    else:
        lsb, msb = int(field.findtext("lsb") or "", 0), int(field.findtext("msb") or "", 0)
    return lsb, msb - lsb + 1


def verify_registers(profile: FlashProfile, svd: bytes | None) -> None:
    """The MCUCTRL addresses and boot-status test the worker uses must match the pack SVD."""
    part = profile.pack_part
    peripherals = (
        []
        if svd is None
        else [p for p in ET.fromstring(svd).iter("peripheral") if p.findtext("name") == "MCUCTRL"]
    )
    if len(peripherals) != 1 or peripherals[0].get("derivedFrom"):
        raise ValueError(f"{part}: the pack SVD does not define MCUCTRL")
    mcuctrl = peripherals[0]
    registers = {r.findtext("name"): r for r in mcuctrl.findall("registers/register")}

    def offset(name: str) -> int | None:
        register = registers.get(name)
        return None if register is None else int(register.findtext("addressOffset") or "", 0)

    expected = {"CHIPPN": CHIPPN, "CHIPID0": CHIPID0, "CHIPID1": CHIPID0 + 4}
    if profile.bootloader_handoff:
        expected |= {"BOOTLOADER": _apollo5.BOOTLOADER, "SCRATCH0": _apollo5.SCRATCH0}
    if int(mcuctrl.findtext("baseAddress") or "", 0) != profile.mcuctrl or any(
        offset(name) != value for name, value in expected.items()
    ):
        raise ValueError(f"{part}: MCUCTRL addresses differ from the pack SVD")
    if profile.bootloader_handoff:
        fields = registers["BOOTLOADER"].findall("fields/field")
        feature = [f for f in fields if f.findtext("name") == "SECBOOTFEATURE"]
        enabled = (
            []
            if len(feature) != 1
            else [
                int(e.findtext("value") or "", 0)
                for e in feature[0].iter("enumeratedValue")
                if e.findtext("name") == "ENABLED"
            ]
        )
        if len(enabled) != 1:
            raise ValueError(f"{part}: the pack SVD does not define SECBOOTFEATURE")
        lsb, width = _field_bits(feature[0])
        if ((1 << width) - 1) << lsb != _apollo5.SECURE_MASK or enabled[
            0
        ] << lsb != _apollo5.SECURE:
            raise ValueError(f"{part}: the secure-boot test differs from the pack SVD")


class IntakeDevice(CmsisPackDevice):
    """Remember which archive member produced each actual pyOCD region FLM."""

    def __init__(self, source: CmsisPackDevice) -> None:
        # _info and the loader hook are specific to the pinned pyOCD release.
        super().__init__(source.pack_description, source._info, source.get_file)
        self.algorithm_names = {}

    def _load_flash_algo(self, filename: str):
        algo = super()._load_flash_algo(filename)
        if algo is not None:
            self.algorithm_names[algo] = filename
        return algo


def verify_programmable_region(dev: IntakeDevice, region: FlashRegion) -> None:
    # With an in-memory FLM the pinned builder only needs the part name and session options.
    target = SimpleNamespace(part_number=dev.part_number, session=SimpleNamespace(options={}))
    builder = FlmFlashRegionBuilder(target, dev.memory_map)
    if not builder.finalise_region(region) or not region.algo:
        raise ValueError(f"{dev.part_number}: could not finalize flash algorithm for {region.name}")

    # The pinned allocator places stack, page buffers, then instructions contiguously.
    # An explicit PDSC RAMstart/RAMsize can be accepted even outside the device map.
    algo = region.algo
    bottom = algo["end_stack"]
    top = algo["load_address"] + 4 * len(algo["instructions"])
    ram = dev.memory_map.get_region_for_address(bottom)
    if not (
        ram
        and ram.is_ram
        and ram.is_writable
        and (
            ram.is_executable
            or EXECUTED_ON_SILICON.get(dev.part_number) == (ram.name, ram.start, ram.length)
        )
        and ram.attributes.get("defined", True)
        and top > bottom
        and ram.contains_range(start=bottom, length=top - bottom)
    ):
        raise ValueError(f"{dev.part_number}: flash workspace is outside declared RAM")

    # A uniform sector map can be finalized directly on the parent. An empty
    # intersection also has no children, but leaves the parent's sector size zero.
    cursor = region.start
    for span in list(region.submap) or [region]:
        if span.start != cursor or span.sector_size <= 0 or span.page_size <= 0 or not span.algo:
            raise ValueError(f"{dev.part_number}: invalid programmable coverage for {region.name}")
        # pyOCD aligns erase/program addresses down to absolute sector/page boundaries.
        if (
            span.start % span.sector_size
            or span.length % span.sector_size
            or span.sector_size % span.page_size
        ):
            raise ValueError(
                f"{dev.part_number}: unsupported erase/program geometry in {span.name}"
            )
        cursor = span.end + 1
    if cursor != region.end + 1:
        raise ValueError(f"{dev.part_number}: incomplete programmable coverage for {region.name}")


def inspect_device(dev: IntakeDevice, key: str) -> Device:
    if key in TARGET:
        target = TARGET[key]
        if target is not BUILTIN_TARGETS.get(key):
            return Device("shadowed")
        algorithms = tuple(
            FlashAlgorithm(f"{target.__module__}.{target.__qualname__}:{r.name}", r.start, r.length)
            for r in target.MEMORY_MAP
            if r.is_flash and r.algo
        )
        return Device("builtin", algorithms)
    try:
        PackTargets.populate_device(dev)
        if getattr(TARGET.get(key), "_pack_device", None) is not dev:
            return Device("unavailable")
        # Use the same inherited algorithm selection as this pinned loader.
        algos = set()
        for region in dev.memory_map:
            if region.is_flash and region.flm is not None:
                if dev.part_number in EXPECTED_LOADERS:
                    verify_programmable_region(dev, region)
                algos.add(
                    FlashAlgorithm(dev.algorithm_names[region.flm], region.start, region.length)
                )
        return Device("pack", tuple(sorted(algos, key=lambda a: (a.start, a.size, a.name))))
    finally:
        TARGET.pop(key, None)


def verify_soc_policies(catalog: Catalog, devices: dict[str, Device]) -> None:
    policies = sorted(POLICY_ROOT.glob("*.json"), key=Path.as_posix)
    if not policies:
        raise ValueError("Missing NSX flash SoC policies")
    for path in policies:
        policy = json.loads(path.read_bytes())
        soc = path.stem
        parts = policy.get("parts")
        if (
            type(policy.get("schema_version")) is not int
            or policy["schema_version"] != 3
            or policy.get("soc") != soc
            or not isinstance(parts, list)
            or not parts
            or len(set(parts)) != len(parts)
        ):
            raise ValueError(f"{soc}: flash policy does not name this SoC and its parts")
        start, end = policy.get("application_start"), policy.get("application_end")
        if type(start) is not int or type(end) is not int:
            raise ValueError(f"{soc}: application interval is outside the programmable range")
        for part in parts:
            profile = FLASH_PROFILES.get(part)
            # Only these pack parts passed the workspace and full sector-coverage checks above.
            if profile is None or profile.pack_part not in EXPECTED_LOADERS:
                raise ValueError(f"{soc}: no qualified flash algorithm for {part}")
            if catalog.part_socs.get(part) != soc:
                raise ValueError(f"{soc}: catalog part {part} is not this SoC")
            if catalog.part_socs.get(profile.pack_part) != soc:
                raise ValueError(f"{soc}: pack part {profile.pack_part} is not the same SoC")
            if start < profile.floor or not any(
                algo.name == profile.algorithm
                and algo.start <= start < end <= algo.start + algo.size
                for algo in devices[profile.pack_part].algorithms
            ):
                raise ValueError(f"{soc}: application interval is outside the programmable range")
            if profile.floor != start:
                raise ValueError(f"{soc}: the {part} profile floor differs from the policy start")
            windows = {
                catalog.board_windows.get(board)
                for board, fitted in catalog.board_parts.items()
                if fitted == part
            }
            if windows != {(start, end)}:
                raise ValueError(
                    f"{soc}: application interval differs from the catalog window of a "
                    f"{part} board, or no catalog board is fitted with it"
                )
        # Any board naming this SoC can flash through the policy, and the CHIPPN check does
        # not see every variant (radio firmware, for one), so the interval must fit inside
        # the window of every catalog part of the SoC.
        for other, other_soc in catalog.part_socs.items():
            if other_soc != soc:
                continue
            window = catalog.part_windows.get(other)
            if window is None or not window[0] <= start < end <= window[1]:
                raise ValueError(
                    f"{soc}: application interval is outside the catalog window of {other}"
                )


def report(archive: Path, repo: Path) -> dict:
    devices = inspect_devices(archive)
    catalog = read_catalog(repo)
    if {p.pack_part for p in FLASH_PROFILES.values()} != EXPECTED_LOADERS.keys():
        raise ValueError("Each flash profile's pack part needs a reviewed expected loader")
    for part, loader in EXPECTED_LOADERS.items():
        if part not in catalog.part_socs or devices.get(part) != Device("pack", (loader,)):
            raise ValueError(f"Intake failed for {part}: expected {loader.name} and its range")
    verify_soc_policies(catalog, devices)
    return {
        "archive": asdict(APOLLO_DFP),
        "upstream_url": APOLLO_DFP.upstream_url,
        "catalog_revision": CATALOG_REV,
        "pyocd": PYOCD_VERSION,
        "parts": {
            name: {
                "catalog_soc": catalog.part_socs.get(name),
                **asdict(devices.get(name, Device("missing"))),
            }
            for name in sorted(catalog.part_socs.keys() | devices.keys())
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    print(json.dumps(report(args.archive, args.catalog), indent=2))
