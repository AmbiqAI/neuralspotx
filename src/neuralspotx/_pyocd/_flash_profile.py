"""Flash profiles for parts with pyOCD programming evidence (#387).

A part is flashed only when it has both a connect profile (``_connect``) and a flash
profile. Profiles are keyed by the exact part in the board policy. This module does not
import pyOCD, so the host can size the worker timeout from it.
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
    # Halt after the secure bootloader before programming and boot with SYSRESETREQ
    # (``_apollo5``), instead of programming in place and pulsing nRST.
    bootloader_handoff: bool = False


# Add a part only with flash, readback and boot evidence from that part (#387).
FLASH_PROFILES: Mapping[str, FlashProfile] = {
    # Apollo3 Blue Plus KBR. Apollo3p.h CHIPPN: PN 7, flash 2 MiB, SRAM 768 KiB, BGA.
    "AMA3B2KK-KBR": FlashProfile(
        "AMA3B2KK-KBR", "Flash/Apollo3p.FLM", 0xFFFF00C0, 0x07780080, 0xC000, 0x2000, 400_000, 5.0
    ),
    # Apollo4 Blue Plus KXR. DFP 1.6.0 has no KXR entry; the KBR entry has the same die,
    # MRAM interval, 8 KiB geometry and loader. apollo4p.h CHIPPN: PN 8, MRAM 2 MiB,
    # SRAM code 4 (observed), REVMAJ C, package SIP2; REVMIN is not checked.
    "AMA4B2KP-KXR": FlashProfile(
        "AMA4B2KP-KBR", "Flash/Apollo4.FLM", 0xFFFFF0C0, 0x08342040, 0x18000, 0x2000, 4_000_000, 3.0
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
