"""Runner-independent AP3 build handoff. All fixtures are local and hardware-free."""

import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from neuralspotx._errors import NSXConfigError
from neuralspotx.operations import _flash_image as handoff
from neuralspotx.operations._flash_image._elf import LoadSpan, check_binary, load_spans

PACKAGE = Path(handoff.__file__).resolve().parents[2]
BOARD = "apollo3p_evb"
START, END = 0xC000, 0x200000


def arm_elf(second: int = START + 4) -> bytes:
    # .text in flash, .data at a RAM VMA with flash LMA, then a zero-fill .bss.
    payload = 52 + 3 * 32
    header = (
        b"\x7fELF\x01\x01\x01"
        + bytes(9)
        + struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, START + 1, 52, 0, 0, 52, 32, 3, 0, 0, 0)
    )
    segments = [
        (1, payload, START, START, 4, 4, 5, 1),
        (1, payload + 4, 0x10011000, second, 2, 2, 6, 1),
        (1, 0, 0x10011004, 0x10011004, 0, 8, 6, 1),
    ]
    return header + b"".join(struct.pack("<8I", *s) for s in segments) + b"ABCDxy"


@pytest.fixture
def built(tmp_path: Path) -> tuple[Path, Path]:
    app, build = tmp_path / "app", tmp_path / "build"
    board = app / "boards" / BOARD
    board.mkdir(parents=True)
    shutil.copy(PACKAGE / "boards" / BOARD / "board.yaml", board)
    flash = build / "nsx/flash"
    flash.mkdir(parents=True)
    (flash / "generation").write_text("a" * 32)
    (build / "CMakeCache.txt").write_text(
        f"CMAKE_HOME_DIRECTORY:INTERNAL={app}\nCMAKE_CACHEFILE_DIR:INTERNAL={build}\n"
        f"NSX_BOARD:STRING={BOARD}\nCMAKE_BUILD_TYPE:STRING=Release\n"
    )
    (build / "app.elf").write_bytes(arm_elf())
    (build / "app.bin").write_bytes(b"ABCDxy")
    subprocess.run(
        [
            "cmake",
            f"-DOUTPUT_DIR={flash}",
            "-DTARGET_NAME=led",
            f"-DAPP={app}",
            f"-DBUILD={build}",
            "-DCONFIG=Release",
            f"-DPOLICY={PACKAGE}/cmake/flash/apollo3p_evb.json",
            f"-DELF={build}/app.elf",
            f"-DBIN={build}/app.bin",
            "-P",
            str(PACKAGE / "cmake/flash/write_image.cmake"),
        ],
        check=True,
    )
    return app, build


def test_capture_from_cmake(built: tuple[Path, Path]):
    image = handoff.capture_flash_image(*built, BOARD, "led")
    assert image.spans == (LoadSpan(START, b"ABCD"), LoadSpan(START + 4, b"xy"))
    assert (image.policy.part, image.policy.revision, image.policy.sector_size) == (
        "AMA3B2KK-KBR",
        "AMA3B2EVB-rev2",
        8192,
    )
    (built[1] / "app.bin").write_bytes(b"changed")
    assert image.spans[-1].data == b"xy"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("configuration", "Debug"),
        ("board", "apollo3_evb"),
        ("target", "wrong"),
        ("schema_version", 2),
        ("generation", "f" * 32),
        ("elf", "../outside"),
        ("bin_sha256", ""),
        ("policy_sha256", "0" * 64),
    ],
)
def test_reject_changed_manifest(built: tuple[Path, Path], key, value):
    path = built[1] / "nsx/flash/led/image.json"
    record = json.loads(path.read_bytes())
    record[key] = value
    path.write_text(json.dumps(record))
    with pytest.raises(NSXConfigError):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_wrong_revision(built: tuple[Path, Path]):
    (built[0] / "boards" / BOARD / "board.yaml").write_text("board: {revision: other}")
    with pytest.raises(NSXConfigError, match="revision"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_changed_during_capture(built: tuple[Path, Path], monkeypatch):
    original = handoff.check_binary

    def replace(binary, base, spans):
        original(binary, base, spans)
        (built[1] / "app.elf").write_bytes(b"relinked")

    monkeypatch.setattr(handoff, "check_binary", replace)
    with pytest.raises(NSXConfigError, match="changed during capture"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_missing_legacy_manifest(built: tuple[Path, Path]):
    (built[1] / "nsx/flash/led/image.json").unlink()
    with pytest.raises(NSXConfigError, match="nsx sync"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_invalid_or_sparse_elf():
    for second in (START - 1, START + 2, END - 1):
        with pytest.raises(NSXConfigError):
            load_spans(arm_elf(second), START, END)
    with pytest.raises(NSXConfigError):
        load_spans(arm_elf()[:-1], START, END)
    sparse = load_spans(arm_elf(START + 8), START, END)
    assert sparse[-1] == LoadSpan(START + 8, b"xy")
    with pytest.raises(NSXConfigError, match="sparse"):
        check_binary(b"ABCD\0\0\0\0xy", START, sparse)
    spans = load_spans(arm_elf(), START, END)
    for base, data in [(START + 4, b"ABCDxy"), (START, b"ABCDxy!"), (START, b"ABCDXY")]:
        with pytest.raises(NSXConfigError):
            check_binary(data, base, spans)
