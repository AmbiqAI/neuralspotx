"""Structured outcomes for deterministic target hardware operations."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal


@dataclass(frozen=True, slots=True)
class FlashResult:
    """Outcome of flashing one executable from an NSX app.

    ``programming_verified`` records that J-Link confirmed the target holds
    the loaded image -- bytes freshly programmed, or programming skipped
    because the contents already matched. It does not mean bytes moved.
    """

    target: str
    artifact: Path
    recipe: Path
    probe_serial: str | None
    programming_verified: bool


class FlashRunner(StrEnum):
    """Host tool used for a flash operation."""

    JLINK = "jlink"
    PYOCD = "pyocd"


@dataclass(frozen=True, slots=True)
class PyOcdFlashResult:
    """Directly verified image, complete-sector readback and reset outcome."""

    target: str
    artifact: Path
    probe_id: str
    part: str
    interface: str
    verified_image_bytes: int
    verified_sector_bytes: int
    programmed_sectors: int
    reset: str  # "hardware" (nRST) or "system" (SYSRESETREQ, Apollo510)
    runner: Literal[FlashRunner.PYOCD] = FlashRunner.PYOCD


@dataclass(frozen=True, slots=True)
class ResetResult:
    """Outcome of an explicit J-Link reset operation."""

    device: str
    kind: Literal["debug", "swpoi"]
    probe_serial: str | None
    interface: str
    speed_khz: int
    expected_disconnect: bool
    reconnect_verified: bool | None
