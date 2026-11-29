"""Report exact catalog matches and the provider selected by the pinned pyOCD."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path

import yaml
from ambiq_device_packs import APOLLO_DFP
from pyocd.target.builtin import BUILTIN_TARGETS
from pyocd.target.pack.cmsis_pack import CmsisPack, CmsisPackDevice
from pyocd.target.pack.pack_target import TARGET, PackTargets, normalise_target_type_name

CATALOG_REV = "2226fde786e39e3dea198b837673de4372c7a627"
PYOCD_VERSION = "0.46.1"


@dataclass(frozen=True)
class Device:
    provider: str
    algorithms: tuple[str, ...] = ()


def catalog_parts(repo: Path) -> dict[str, str]:
    """Read committed catalog objects even when the checkout is on another revision."""

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    folder = "src/helia_platforms/data/socs"
    parts = {}
    for filename in git("ls-tree", "--name-only", f"{CATALOG_REV}:{folder}").splitlines():
        soc = Path(filename).stem
        if not soc.startswith("apollo") or soc in {"apollo1", "apollo2"}:
            continue
        data = yaml.safe_load(git("show", f"{CATALOG_REV}:{folder}/{filename}"))
        for part in data["parts"]:
            if part in parts:
                raise ValueError(f"Duplicate catalog part {part}")
            parts[part] = soc
    return parts


def inspect_devices(path: Path) -> dict[str, Device]:
    """Use the pinned loader's effective registry and region-to-algorithm selection."""
    if version("pyocd") != PYOCD_VERSION:
        raise ValueError(f"Install pyocd=={PYOCD_VERSION} to reproduce this intake")
    APOLLO_DFP.verify(path, APOLLO_DFP.sha256)
    devices = {}
    keys = set()
    for dev in CmsisPack(path).devices:
        key = normalise_target_type_name(dev.part_number)
        if key in keys:
            raise ValueError(f"Ambiguous pyOCD target name {key}")
        keys.add(key)
        devices[dev.part_number] = inspect_device(dev, key)
    return devices


def inspect_device(dev: CmsisPackDevice, key: str) -> Device:
    if key in TARGET:
        provider = "builtin" if TARGET[key] is BUILTIN_TARGETS.get(key) else "shadowed"
        return Device(provider)
    try:
        PackTargets.populate_device(dev)
        if getattr(TARGET.get(key), "_pack_device", None) is not dev:
            return Device("unavailable")
        # Use the same inherited algorithm selection as this pinned loader.
        algos = {
            dev._find_matching_algo(region).attrib["name"]
            for region in dev.memory_map
            if region.is_flash and region.flm is not None
        }
        return Device("pack", tuple(sorted(algos)))
    finally:
        TARGET.pop(key, None)


def report(archive: Path, repo: Path) -> dict:
    devices = inspect_devices(archive)
    catalog = catalog_parts(repo)
    return {
        "archive": asdict(APOLLO_DFP),
        "upstream_url": APOLLO_DFP.upstream_url,
        "catalog_revision": CATALOG_REV,
        "pyocd": PYOCD_VERSION,
        "parts": {
            name: {"catalog_soc": catalog.get(name), **asdict(devices.get(name, Device("missing")))}
            for name in sorted(catalog.keys() | devices.keys())
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    print(json.dumps(report(args.archive, args.catalog), indent=2))
