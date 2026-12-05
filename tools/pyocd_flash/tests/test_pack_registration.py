"""Drive installed target registration and FLM selection using an inert host ELF."""

import struct
import subprocess
import sys
from zipfile import ZipFile

from pyocd.target.pack.flash_algo import PackFlashInfo


def test_installed_registration(tmp_path):
    descriptor = struct.pack(
        PackFlashInfo.FLASH_DEVICE_STRUCT,
        1,
        b"Fixture",
        1,
        0xC000,
        0x1F4000,
        8192,
        0,
        255,
        100,
        100,
    )
    (tmp_path / "descriptor.bin").write_bytes(
        descriptor + struct.pack("<4I", 8192, 0, 0xFFFFFFFF, 0xFFFFFFFF)
    )
    # The parser needs four function symbols. The section holds inert bytes and is never run.
    asm = ['.section PrgCode,"ax"']
    for symbol in ("Init", "UnInit", "EraseSector", "ProgramPage"):
        asm.extend((
            f".global {symbol}",
            f".type {symbol},@function",
            f"{symbol}: .byte 0",
            f".size {symbol},.-{symbol}",
        ))
    asm.extend((
        '.section DevDscr,"a"',
        ".global FlashDevice",
        ".type FlashDevice,@object",
        'FlashDevice: .incbin "descriptor.bin"',
        ".size FlashDevice,.-FlashDevice",
    ))
    (tmp_path / "fixture.s").write_text("\n".join(asm) + "\n", encoding="ascii")
    subprocess.run(["as", "-o", "fixture.o", "fixture.s"], cwd=tmp_path, check=True)
    subprocess.run(
        [
            "ld",
            "-e",
            "Init",
            "--section-start=PrgCode=0",
            "--section-start=DevDscr=0x100",
            "-o",
            "fixture.elf",
            "fixture.o",
        ],
        cwd=tmp_path,
        check=True,
    )
    pdsc = """<package schemaVersion="1.4"><name>Fixture</name><vendor>NSX</vendor>
<releases><release version="1.0.0"/></releases><devices><family Dfamily="Fixture" Dvendor="NSX">
<processor Dcore="Cortex-M4"/><device Dname="PART-FIXTURE">
<memory id="IROM1" start="0xc000" size="0x1f4000" startup="1"/>
<memory id="IRAM1" start="0x10000000" size="0xc0000" default="1"/>
<algorithm name="Flash/Apollo3p.FLM" start="0xc000" size="0x1f4000" default="1"
 RAMstart="0x10000000" RAMsize="0x4000"/></device></family></devices></package>"""
    with ZipFile(tmp_path / "fixture.pack", "w") as bundle:
        bundle.writestr("NSX.Fixture.pdsc", pdsc)
        bundle.write(tmp_path / "fixture.elf", "Flash/Apollo3p.FLM")
    check = """
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from neuralspotx._pyocd._device import register, check_loader
from pyocd.target.pack.flm_region_builder import FlmFlashRegionBuilder
archive = BytesIO(Path("fixture.pack").read_bytes())
key, cls, device=register(archive,"PART-FIXTURE")
assert key=="part_fixture" and cls._pack_device is device
target=SimpleNamespace(part_number=device.part_number, session=SimpleNamespace(options={}))
region=device.memory_map.get_region_for_address(0xc000)
assert FlmFlashRegionBuilder(target, device.memory_map).finalise_region(region)
check_loader(region,device,"Flash/Apollo3p.FLM")
assert region.page_size == region.sector_size == 8192
try:
    register(BytesIO(Path("fixture.pack").read_bytes()), "AMA4B2KP-KBR")
except ValueError as exc:
    assert "Apollo DFP 1.6.0 has no single device entry for AMA4B2KP-KBR" in str(exc), exc
else:
    raise AssertionError("a part missing from the pack registered")
"""
    subprocess.run([sys.executable, "-I", "-c", check], cwd=tmp_path, check=True)
