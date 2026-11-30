"""Report exact catalog matches and the provider selected by the pinned pyOCD."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from dataclasses import asdict, dataclass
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

CATALOG_REV = "2226fde786e39e3dea198b837673de4372c7a627"
PYOCD_VERSION = "0.46.1"
AP3_PLUS_KBR = "AMA3B2KK-KBR"
POLICY_ROOT = Path(__file__).resolve().parents[2] / "src/neuralspotx/cmake/flash"


@dataclass(frozen=True)
class FlashAlgorithm:
    name: str
    start: int
    size: int


@dataclass(frozen=True)
class Device:
    provider: str
    algorithms: tuple[FlashAlgorithm, ...] = ()


@dataclass(frozen=True)
class Catalog:
    part_socs: dict[str, str]
    board_parts: dict[str, str]


def read_catalog(repo: Path) -> Catalog:
    """Read committed catalog objects even when the checkout is on another revision."""

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    folder = "src/helia_platforms/data/socs"
    parts = {}
    boards = {}
    for filename in git("ls-tree", "--name-only", f"{CATALOG_REV}:{folder}").splitlines():
        soc = Path(filename).stem
        if not soc.startswith("apollo") or soc in {"apollo1", "apollo2"}:
            continue
        data = yaml.safe_load(git("show", f"{CATALOG_REV}:{folder}/{filename}"))
        for part in data["parts"]:
            if part in parts:
                raise ValueError(f"Duplicate catalog part {part}")
            parts[part] = soc
        for board, binding in data.get("boards", {}).items():
            if board in boards:
                raise ValueError(f"Duplicate catalog board {board}")
            boards[board] = binding["part"]
    return Catalog(parts, boards)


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
    return devices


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
        and ram.is_executable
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
                if dev.part_number == AP3_PLUS_KBR:
                    verify_programmable_region(dev, region)
                algos.add(
                    FlashAlgorithm(dev.algorithm_names[region.flm], region.start, region.length)
                )
        return Device("pack", tuple(sorted(algos, key=lambda a: (a.start, a.size, a.name))))
    finally:
        TARGET.pop(key, None)


def verify_board_policies(catalog: Catalog, devices: dict[str, Device]) -> None:
    policies = sorted(POLICY_ROOT.glob("*/*.json"))
    if not policies:
        raise ValueError("Missing NSX flash board policies")
    for path in policies:
        policy = json.loads(path.read_bytes())
        board = path.stem
        part = catalog.board_parts.get(board)
        if (
            type(policy.get("schema_version")) is not int
            or policy["schema_version"] != 1
            or policy.get("board") != board
            or policy.get("part") != part
            or catalog.part_socs.get(part or "") != path.parent.name
        ):
            raise ValueError(
                f"{board}: flash policy does not match the pinned board and fitted part"
            )
        # Only this part has passed the workspace and full sector-coverage checks above.
        if part != AP3_PLUS_KBR:
            raise ValueError(f"{board}: no qualified flash algorithm for {part}")
        start, end = policy.get("application_start"), policy.get("application_end")
        if (
            type(start) is not int
            or type(end) is not int
            or not any(
                algo.start <= start < end <= algo.start + algo.size
                for algo in devices[part].algorithms
            )
        ):
            raise ValueError(f"{board}: application interval is outside the programmable range")


def report(archive: Path, repo: Path) -> dict:
    devices = inspect_devices(archive)
    catalog = read_catalog(repo)
    part = AP3_PLUS_KBR
    expected = Device("pack", (FlashAlgorithm("Flash/Apollo3p.FLM", 0xC000, 0x1F4000),))
    if catalog.part_socs.get(part) != "apollo3p" or devices.get(part) != expected:
        raise ValueError(f"Intake failed for {part}: expected the Apollo3 Plus pack FLM and range")
    verify_board_policies(catalog, devices)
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
