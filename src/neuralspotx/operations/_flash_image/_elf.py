"""Decode the bytes a stock Apollo GCC executable programs."""

from dataclasses import dataclass
from io import BytesIO

from elftools.common.exceptions import ELFError
from elftools.elf.elffile import ELFFile

from ..._errors import NSXConfigError


@dataclass(frozen=True, slots=True)
class LoadSpan:
    address: int
    data: bytes


def load_spans(image: bytes, start: int, end: int) -> tuple[LoadSpan, ...]:
    try:
        elf = ELFFile(BytesIO(image))
        if (
            elf.elfclass != 32
            or not elf.little_endian
            or elf["e_machine"] != "EM_ARM"
            or elf["e_type"] != "ET_EXEC"
        ):
            raise NSXConfigError("Expected a linked 32-bit little-endian Arm executable.")
        spans = []
        for segment in elf.iter_segments(type="PT_LOAD"):
            size = segment["p_filesz"]
            if not size:
                continue
            address = segment["p_paddr"]
            offset = segment["p_offset"]
            if size > segment["p_memsz"] or offset + size > len(image):
                raise NSXConfigError("Invalid file-backed ELF load segment.")
            if address < start or address + size > end:
                raise NSXConfigError("ELF load segment exceeds the board application interval.")
            spans.append(LoadSpan(address, image[offset : offset + size]))
    except (ELFError, ValueError, OSError) as exc:
        raise NSXConfigError(f"Cannot decode flash ELF: {exc}") from exc
    spans.sort(key=lambda span: span.address)
    if not spans:
        raise NSXConfigError("ELF has no file-backed load segments.")
    if spans[0].address != start:
        raise NSXConfigError("First ELF load address differs from the board application origin.")
    for a, b in zip(spans, spans[1:], strict=False):
        if a.address + len(a.data) > b.address:
            raise NSXConfigError("Overlapping ELF load segments.")
    return tuple(spans)


def check_binary(binary: bytes, base: int, spans: tuple[LoadSpan, ...]) -> None:
    # The stock raw image starts at the board application origin. Do not infer an
    # offset by searching for bytes. objcopy zero-fills holes between load segments,
    # such as the alignment after Apollo510's ITCM code; holes are not programmed.
    if not spans or spans[0].address != base:
        raise NSXConfigError("Raw BIN base or sparse layout conflicts with the linked ELF.")
    cursor = base
    for span in spans:
        offset = cursor - base
        hole = span.address - cursor
        if hole < 0 or binary[offset : offset + hole] != bytes(hole):
            raise NSXConfigError("Raw BIN base or sparse layout conflicts with the linked ELF.")
        cursor = span.address
        offset = cursor - base
        if binary[offset : offset + len(span.data)] != span.data:
            raise NSXConfigError("Raw BIN bytes differ from the linked ELF.")
        cursor += len(span.data)
    if len(binary) != cursor - base:
        raise NSXConfigError("Raw BIN length differs from the linked ELF.")
