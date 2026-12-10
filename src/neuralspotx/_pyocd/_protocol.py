"""Version-three inputs and verified outcomes shared by the optional callers."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FlashSpan:
    address: int
    path: str
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class FlashRequest:
    board: str  # a label for messages; the SoC policy selects everything else
    soc: str
    policy_sha256: str
    start: int
    end: int
    spans: tuple[FlashSpan, ...]
    probe_uid: str | None = None
    probe_class: str = "jlink"
    schema_version: int = 3


@dataclass(frozen=True, slots=True)
class FlashResult:
    schema_version: int
    board: str
    soc: str
    part: str  # identified from the connected chip's CHIPPN
    pack_part: str
    policy_sha256: str
    probe_class: str
    probe_uid: str
    probe_model: str
    chippn: int
    runner: str
    algorithm: str
    pack_sha256: str
    interface: str
    verified_image_bytes: int
    verified_sector_bytes: int
    programmed_sectors: int
    reset: str
