"""Flash profiles for parts with pyOCD programming evidence (#387).

A part is flashed only when it has both a connect profile (``_connect``) and a flash
profile. Profiles are keyed by exact part; a SoC policy lists its parts, and the worker
identifies the fitted one by its CHIPPN. This module does not import pyOCD, so the host
can size the worker timeout from it.
"""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FlashProfile:
    pack_part: str  # Apollo DFP device whose memory map and loader are used
    algorithm: str  # pack member the effective loader must equal
    chippn_mask: int
    chippn_value: int  # MCUCTRL CHIPPN fields that identify the part
    floor: int  # lowest address the runner may erase; the secure bootloader is below
    sector_size: int  # pack erase sector, checked against the session geometry
    frequency: int  # SWD clock in Hz
    sector_seconds: float  # worker timeout budget per touched sector
    mcuctrl: int  # MCUCTRL base address; pack intake checks it against the pack SVD
    # Halt after the secure bootloader before programming and boot with SYSRESETREQ
    # (``_apollo5``), instead of programming in place and pulsing nRST.
    bootloader_handoff: bool = False
    # Boot with SYSRESETREQ instead of pulsing nRST. On Apollo4 it is a software POR, and it
    # does not depend on how a board wires the probe's reset line.
    system_reset: bool = False


# MCUCTRL register offsets the worker reads; pack intake checks them against the SVD.
CHIPPN = 0x0
CHIPID0 = 0x4  # CHIPID1 follows

# Add a part only with flash, readback and boot evidence from that part (#387).
FLASH_PROFILES: Mapping[str, FlashProfile] = {
    # Apollo3 Blue Plus KBR. Apollo3p.h CHIPPN: PN 7, flash 2 MiB, SRAM 768 KiB, BGA.
    "AMA3B2KK-KBR": FlashProfile(
        "AMA3B2KK-KBR",
        "Flash/Apollo3p.FLM",
        0xFFFF00C0,
        0x07780080,
        0xC000,
        0x2000,
        400_000,
        5.0,
        mcuctrl=0x40020000,
    ),
    # Apollo4 Blue Plus KXR. DFP 1.6.0 has no AMA4B2KP-KXR entry; the KBR entry has the same
    # die, MRAM interval, 8 KiB geometry and loader. apollo4p.h CHIPPN: PN 8, MRAM 2 MiB,
    # SRAM code 4 (observed), REVMAJ C, package SIP2; REVMIN is not checked.
    "AMA4B2KP-KXR": FlashProfile(
        "AMA4B2KP-KBR",
        "Flash/Apollo4.FLM",
        0xFFFFF0C0,
        0x08342040,
        0x18000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x40020000,
        system_reset=True,
    ),
    # Apollo4 Plus. apollo4p.h CHIPPN: as the KXR but package BGA. The Apollo4 Plus EVB's
    # OB-K22 reset line does not reach the chip. The DFP's AMAP42KP-KBR entry has the same
    # memory map and loader as the AMA4B2KP-KBR entry the KXR uses, so both share it.
    "AMAP42KP-KBR": FlashProfile(
        "AMA4B2KP-KBR",
        "Flash/Apollo4.FLM",
        0xFFFFF0C0,
        0x08342080,
        0x18000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x40020000,
        system_reset=True,
    ),
    # Apollo4 Blue Lite KXR. apollo4p.svd CHIPPN: PN 9 (Apollo4 Lite), MRAM code 3, SRAM
    # code 1, REVMAJ A, package SIP; REVMIN is not checked. The Apollo4 loader.
    "AMA4B2KL-KXR": FlashProfile(
        "AMA4B2KL-KXR",
        "Flash/Apollo4.FLM",
        0xFFFFF0C0,
        0x09310000,
        0x18000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x40020000,
        system_reset=True,
    ),
    # Apollo510 BGA225. apollo510.h CHIPPN: PN 0x10, MRAM 4 MiB, SRAM code 3, REVMAJ field 1,
    # package BGA, pins BGA225; REVMIN is not checked. The loader calls boot-ROM helpers
    # that are unreachable while an application runs, hence the bootloader handoff.
    "AP510NFA-CBR": FlashProfile(
        "AP510NFA-CBR",
        "Flash/Apollo330P_510L.FLM",
        0xFFFFF0F8,
        0x103310A0,
        0x410000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x40020000,
        bootloader_handoff=True,
    ),
    # Apollo510B SiP. apollo510.svd CHIPPN: as the Apollo510 but package SIP; REVMIN is not
    # checked. The Apollo510 loader and bootloader handoff.
    "AP510BFA-CBR": FlashProfile(
        "AP510BFA-CBR",
        "Flash/Apollo330P_510L.FLM",
        0xFFFFF0F8,
        0x10331020,
        0x410000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x40020000,
        bootloader_handoff=True,
    ),
    # Apollo330P BGA169. apollo330P.svd CHIPPN: PN 0x11, MRAM 2 MiB, SRAM code 1, REVMAJ A,
    # package BGA, pins code 4. DEVTYPE and REVMIN are not checked: boards read DEVTYPE 0
    # (CHIPREV 0x0E9511) and 1 (0x0E9512). The Apollo510 loader and bootloader handoff;
    # MCUCTRL moved to 0x4000A800.
    "AP330MPA-CBR": FlashProfile(
        "AP330MPA-CBR",
        "Flash/Apollo330P_510L.FLM",
        0xFF7FF0F8,
        0x111100A0,
        0x410000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x4000A800,
        bootloader_handoff=True,
    ),
    # Apollo510 Lite. The Apollo330P's die and CHIPPN fields: the check reads it as the
    # Apollo330P and cannot tell the two apart, and both share the loader and window.
    "AP510DLA-CBR": FlashProfile(
        "AP510DLA-CBR",
        "Flash/Apollo330P_510L.FLM",
        0xFF7FF0F8,
        0x111100A0,
        0x410000,
        0x2000,
        4_000_000,
        3.0,
        mcuctrl=0x4000A800,
        bootloader_handoff=True,
    ),
}


def flash_profile(part: str) -> FlashProfile:
    try:
        return FLASH_PROFILES[part]
    except KeyError:
        raise ValueError(
            f"No pyOCD flash profile for part {part}; it has not been qualified for flashing"
        ) from None
