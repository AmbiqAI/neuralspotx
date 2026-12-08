"""Read-only bench attach through the NSX pyOCD session factory.

Opens the session exactly as the flash worker does, including the part's connect
profile, then reads CHIPPN, halts, resumes and disconnects. It writes no memory.
Use it to collect attach evidence for a part before adding flash support (#387).

usage: python attach_check.py PROBE_ID PART [--pack-part PACK_PART] [--profile FAMILY]

--pack-part selects a device from the pinned Apollo DFP as the pyOCD target, for a part
whose own pack entry is missing. Without it, the generic cortex_m target is used.
--profile selects a connect profile (apollo3, apollo4) for a part that has none yet;
it is refused for a part that already has one.
Choose the guarded profile of the nearest measured part, and expect a power cycle if
the new part has a different quirk.
"""

import argparse
import json
import tempfile
from contextlib import closing
from importlib.metadata import version
from io import BytesIO
from pathlib import Path

from neuralspotx._device_packs import APOLLO_DFP
from neuralspotx._pyocd import _device, _recovery
from neuralspotx._pyocd._compat import require_pyocd
from neuralspotx._pyocd._connect import APOLLO3, APOLLO4, connect_profile
from neuralspotx._pyocd._flash_profile import CHIPPN, FLASH_PROFILES

PROFILES = {profile.family: profile for profile in (APOLLO3, APOLLO4)}
# MCUCTRL base in every Apollo3 and Apollo4 SVD of the pinned DFP, for --profile parts.
APOLLO3_4_MCUCTRL = 0x40020000


def main(probe_id: str, part: str, pack_part: str | None = None, family: str | None = None) -> dict:
    require_pyocd(version("pyocd"))
    if family:
        try:
            connect_profile(part)
        except ValueError:
            profile = PROFILES[family]
        else:
            raise SystemExit(f"{part} already has a connect profile; omit --profile")
    else:
        profile = connect_profile(part)
    key, target_class = "cortex_m", None
    if pack_part:
        key, target_class, _ = _device.register(BytesIO(APOLLO_DFP.cached_bytes()), pack_part)
    probe = _device.JLinkProbe.get_probe_with_id(probe_id)
    if probe is None or probe.unique_id != probe_id:
        raise SystemExit(f"Probe {probe_id} is not connected")
    with tempfile.TemporaryDirectory() as project:
        session, delegate = _device.guarded_session(
            probe, key, profile, Path(project), target_class
        )
        with _recovery.probe_lock(probe_id), closing(session):
            session.open()
            delegate.confirm_applied()
            target = session.target
            core = target.selected_core
            profiled = FLASH_PROFILES.get(part)
            mcuctrl = profiled.mcuctrl if profiled else APOLLO3_4_MCUCTRL
            chippn = core.ap.read32(mcuctrl + CHIPPN)
            components = [c.name or "?" for c in core.ap.rom_table.components]
            target.halt()
            try:
                pc = target.read_core_register("pc")
            finally:
                target.resume()  # The session does not resume on disconnect.
            return {
                "pyocd": version("pyocd"),
                "part": part,
                "target": key,
                "profile": profile.family,
                "guarded_words": delegate.guarded_words,
                "chippn": f"{chippn:#010x}",
                "components": components,
                "halted_pc": f"{pc:#x}",
                "resumed": target.get_state().name,
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("probe_id")
    parser.add_argument("part")
    parser.add_argument("--pack-part")
    parser.add_argument("--profile", choices=sorted(PROFILES))
    args = parser.parse_args()
    print(json.dumps(main(args.probe_id, args.part, args.pack_part, args.profile), indent=2))
