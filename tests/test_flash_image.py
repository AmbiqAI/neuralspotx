"""Runner-independent Apollo build handoff. All fixtures are local and hardware-free."""

import hashlib
import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from neuralspotx._errors import NSXConfigError
from neuralspotx.operations import _flash_image as handoff
from neuralspotx.operations._flash_image._elf import LoadSpan, check_binary, load_spans
from neuralspotx.subprocess_utils import timeout_budget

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
    (build / "CMakeCache.txt").write_text(
        f"CMAKE_HOME_DIRECTORY:INTERNAL={app}\nCMAKE_CACHEFILE_DIR:INTERNAL={build}\n"
        f"NSX_BOARD:STRING={BOARD}\nCMAKE_BUILD_TYPE:STRING=Release\n"
        "CMAKE_GENERATOR:INTERNAL=Ninja\n"
    )
    (build / "build.ninja").write_text("-DGENERATION=" + "a" * 32)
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
            f"-DGENERATION={'a' * 32}",
            f"-DPOLICY={PACKAGE}/cmake/flash/apollo3p/{BOARD}.json",
            f"-DBOARD={BOARD}",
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
    assert image.policy.part == "AMA3B2KK-KBR"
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
        ("elf", r"\outside"),
        ("elf", r"C:outside"),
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


def test_wrong_descriptor(built: tuple[Path, Path]):
    (built[0] / "boards" / BOARD / "board.yaml").write_text("board: {revision: other}")
    with pytest.raises(NSXConfigError, match="descriptor"):
        handoff.capture_flash_image(*built, BOARD, "led")


@pytest.mark.parametrize("version", [1, 3, True, None])
def test_policy_schema_version(built: tuple[Path, Path], version):
    policy = json.loads((PACKAGE / "cmake/flash/apollo3p" / f"{BOARD}.json").read_bytes())
    policy["schema_version"] = version
    with pytest.raises(NSXConfigError, match="expected 2"):
        handoff._verified_policy(built[0], BOARD, json.dumps(policy).encode(), {})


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
    # objcopy zero-fills the hole; the hole is not part of the spans that are programmed.
    check_binary(b"ABCD\0\0\0\0xy", START, sparse)
    for data in (b"ABCD\0\0\x01\0xy", b"ABCD\0\0\0xy", b"ABCD\0\0\0\0\0xy"):
        with pytest.raises(NSXConfigError):
            check_binary(data, START, sparse)
    with pytest.raises(NSXConfigError, match="sparse"):
        check_binary(b"ABCD\0\0\x01\0xy", START, sparse)
    spans = load_spans(arm_elf(), START, END)
    for base, data in [
        (START + 4, b"ABCDxy"),
        (START - 4, b"\0\0\0\0ABCDxy"),
        (START, b"ABCDxy!"),
        (START, b"ABCDXY"),
    ]:
        with pytest.raises(NSXConfigError):
            check_binary(data, base, spans)


@pytest.mark.skipif(
    not shutil.which("cc") or not shutil.which("ninja"), reason="host C/Ninja required"
)
def test_ninja_publishes_named_target_and_invalidates_removed_target(tmp_path):
    app, build = tmp_path / "app", tmp_path / "build"
    board = app / "boards" / BOARD
    board.mkdir(parents=True)
    shutil.copy(PACKAGE / "boards" / BOARD / "board.yaml", board)
    (app / "main.c").write_text("int main(void) {return 0;}\n")
    # 'generation' is a legal app name and must not collide with protocol state.
    cmakelists = app / "CMakeLists.txt"
    cmakelists.write_text(
        "cmake_minimum_required(VERSION 3.24)\nproject(fixture C)\n"
        "set(NSX_BOARD apollo3p_evb)\nset(NSX_TOOLCHAIN_FAMILY gcc)\nset(NSX_SOC_FAMILY apollo3p)\n"
        f'include("{(PACKAGE / "cmake/flash/handoff.cmake").as_posix()}")\n'
        "set(CMAKE_OBJCOPY OFF)\nadd_executable(generation main.c)\n"
        "nsx_register_flash_image(generation)\n"
    )
    configure = ["cmake", "-S", str(app), "-B", str(build), "-G", "Ninja"]
    subprocess.run(configure, check=True)
    subprocess.run(["cmake", "--build", str(build), "--target", "generation"], check=True)
    path = build / "nsx/flash/generation/image.json"
    record = json.loads(path.read_bytes())
    assert "bin" not in record
    assert record["generation"] in (build / "build.ninja").read_text()
    cmakelists.write_text(cmakelists.read_text().split("add_executable")[0])
    subprocess.run(configure, check=True)
    assert record["generation"] not in (build / "build.ninja").read_text()


def test_missing_bin_recovery(built: tuple[Path, Path]):
    (built[1] / "app.bin").unlink()
    with pytest.raises(NSXConfigError, match="remove nsx/flash/led/image.json"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_legacy_reconfigure_invalidates_receipt(built: tuple[Path, Path]):
    (built[1] / "build.ninja").write_text("build led: phony legacy-output")
    with pytest.raises(NSXConfigError, match="Stale flash"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_abandoned_ninja_graph(built: tuple[Path, Path]):
    cache = built[1] / "CMakeCache.txt"
    cache.write_text(cache.read_text().replace("INTERNAL=Ninja", "INTERNAL=Unix Makefiles"))
    with pytest.raises(NSXConfigError, match="Stale flash"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_wrong_elf_origin_without_bin(built: tuple[Path, Path]):
    build = built[1]
    data = bytearray(arm_elf(START + 0x2004))
    struct.pack_into("<I", data, 52 + 12, START + 0x2000)
    elf = build / "app.elf"
    elf.write_bytes(data)
    path = build / "nsx/flash/led/image.json"
    record = json.loads(path.read_bytes())
    record.pop("bin")
    record.pop("bin_sha256")
    record["elf_sha256"] = hashlib.sha256(data).hexdigest()
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(NSXConfigError, match="application origin"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_reader_rejects_wrong_policy_board(built: tuple[Path, Path], monkeypatch):
    policy_root = built[0].parent / "policies"
    policy = policy_root / "apollo3p" / f"{BOARD}.json"
    policy.parent.mkdir(parents=True)
    source_policy = PACKAGE / "cmake/flash/apollo3p" / policy.name
    policy.write_text(
        json.dumps(json.loads(source_policy.read_bytes()) | {"board": "other"}), encoding="utf-8"
    )
    monkeypatch.setattr(handoff, "_POLICY_ROOT", policy_root)
    receipt = built[1] / "nsx/flash/led/image.json"
    record = json.loads(receipt.read_bytes())
    record["policy_sha256"] = hashlib.sha256(policy.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(NSXConfigError, match="wrong board"):
        handoff.capture_flash_image(*built, BOARD, "led")


def test_producer_rejects_wrong_policy_board(tmp_path):
    flash = tmp_path / "flash"
    shutil.copytree(PACKAGE / "cmake/flash", flash)
    policy = flash / "apollo3p" / f"{BOARD}.json"
    policy.write_text(
        json.dumps(json.loads(policy.read_bytes()) | {"board": "other"}), encoding="utf-8"
    )
    board_dir = tmp_path / "boards" / BOARD
    board_dir.mkdir(parents=True)
    shutil.copy(PACKAGE / "boards" / BOARD / "board.yaml", board_dir)
    (tmp_path / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.24)\nproject(fixture NONE)\n"
        "set(NSX_BOARD apollo3p_evb)\nset(NSX_TOOLCHAIN_FAMILY gcc)\nset(NSX_SOC_FAMILY apollo3p)\n"
        'include("flash/handoff.cmake")\nnsx_register_flash_image(led)\n',
        encoding="utf-8",
    )
    result = subprocess.run(
        ["cmake", "-G", "Ninja", "-S", str(tmp_path), "-B", str(tmp_path / "out")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "declares board 'other'" in " ".join(result.stderr.split())


def test_pyocd_program_uses_snapshot_during_worker_scope(built, monkeypatch):
    from types import SimpleNamespace

    from neuralspotx.operations import _pyocd_flash as driver
    from neuralspotx.operations._debug_backend import DebugBuild, ProbeRequest
    from neuralspotx.subprocess_utils import timeout_budget

    app, build = built
    paths = []

    def flash(request, *, timeout):
        assert timeout == 7
        assert request.probe_uid == "00:ID"
        for address, path, size, digest in request.spans:
            capture = Path(path)
            paths.append(capture)
            payload = capture.read_bytes()
            assert hashlib.sha256(payload).hexdigest() == digest
            assert (address, size, payload) in [(START, 4, b"ABCD"), (START + 4, 2, b"xy")]
        return SimpleNamespace(
            probe_uid=request.probe_uid,
            part="AMA3B2KK-KBR",
            interface="swd",
            verified_image_bytes=6,
            verified_sector_bytes=8192,
            programmed_sectors=1,
            reset="hardware",
        )

    worker = SimpleNamespace(
        FlashSpan=lambda *args: args, FlashRequest=SimpleNamespace, flash=flash
    )
    monkeypatch.setattr(driver, "_pyocd", worker)
    with timeout_budget(7):
        with driver.PyOcdFlash().capture(DebugBuild(app, BOARD, build, "led")) as program:
            (build / "app.elf").write_bytes(b"replacement")
            result = program(ProbeRequest("00:ID", False), None)
    assert result.artifact == build / "app.elf"
    assert len(paths) == 2 and all(not p.exists() for p in paths)


POLICIES = sorted((PACKAGE / "cmake/flash").glob("*/*.json"), key=Path.as_posix)


def test_policies_are_packaged_for_each_qualified_board():
    assert [p.relative_to(PACKAGE / "cmake/flash").as_posix() for p in POLICIES] == [
        "apollo330P/apollo330mP_evb.json",
        "apollo3p/apollo3p_evb.json",
        "apollo4l/apollo4l_blue_evb.json",
        "apollo4p/apollo4p_blue_kxr_evb.json",
        "apollo4p/apollo4p_evb.json",
        "apollo510/apollo510_evb.json",
        "apollo510L/apollo510dL_evb.json",
        "apollo510b/apollo510b_evb.json",
    ]


@pytest.mark.parametrize("path", POLICIES, ids=lambda p: p.stem)
def test_packaged_policy_invariants(path: Path):
    from neuralspotx._pyocd._connect import connect_profile
    from neuralspotx._pyocd._flash_profile import flash_profile
    from neuralspotx.board_descriptors import load_board

    policy = json.loads(path.read_bytes())
    assert policy.keys() == {
        "schema_version",
        "board",
        "part",
        "application_start",
        "application_end",
        "descriptor_sha256",
    }
    assert policy["schema_version"] == 2
    board = path.stem
    descriptor = load_board(board)
    assert policy["board"] == board and descriptor is not None
    assert path.parent.name == descriptor.soc
    descriptor_bytes = (PACKAGE / "boards" / board / "board.yaml").read_bytes()
    assert policy["descriptor_sha256"] == hashlib.sha256(descriptor_bytes).hexdigest()
    connect_profile(policy["part"])
    profile = flash_profile(policy["part"])
    assert profile.floor <= policy["application_start"] < policy["application_end"]
    assert policy["application_start"] % profile.sector_size == 0
    assert policy["application_end"] % profile.sector_size == 0


def test_apollo4_blue_plus_kbr_has_no_flash_policy(tmp_path: Path):
    with pytest.raises(NSXConfigError, match="No qualified flash image policy"):
        handoff.preflight_policy(tmp_path, "apollo4p_blue_kbr_evb")


@pytest.mark.parametrize(
    ("part", "spans", "seconds"),
    [
        # One byte, one sector.
        ("AMA4B2KP-KXR", [(0x18000, 1)], 60 + 3),
        # 300 KiB + 100 B from the origin: 38 sectors, as on the bench.
        ("AMA4B2KP-KXR", [(0x18000, 300 * 1024 + 100)], 60 + 3 * 38),
        # A span crossing one boundary and a second span in a sector already counted.
        ("AMA4B2KP-KXR", [(0x19FFE, 4), (0x1A010, 4)], 60 + 3 * 2),
        ("AMA3B2KK-KBR", [(0xC000, 6)], 60 + 5),
        # The AP510 bench image: 300 KiB + 100 B from 0x410000.
        ("AP510NFA-CBR", [(0x410000, 300 * 1024 + 100)], 60 + 3 * 38),
    ],
)
def test_worker_timeout_scales_with_touched_sectors(part, spans, seconds):
    from neuralspotx.operations._pyocd_flash import worker_timeout

    loads = tuple(LoadSpan(address, bytes(size)) for address, size in spans)
    assert worker_timeout(image_for(part, loads)) == seconds


def test_worker_timeout_needs_a_flash_profile():
    from neuralspotx.operations._pyocd_flash import worker_timeout

    with pytest.raises(NSXConfigError, match="No pyOCD flash profile"):
        worker_timeout(image_for("AMA4B2KP-KBR", ()))


def image_for(part: str, spans: tuple[LoadSpan, ...]) -> handoff.FlashImage:
    policy = handoff.FlashPolicy("board", part, 0, 0x200000)
    return handoff.FlashImage(Path("app.elf"), policy, "0" * 64, "app", "", spans)


@pytest.mark.parametrize(("explicit", "expected"), [(None, 65), (30.0, 30)])
def test_pyocd_worker_timeout_is_an_actionable_error(built, monkeypatch, explicit, expected):
    from types import SimpleNamespace

    from neuralspotx._errors import NSXTimeoutError
    from neuralspotx.operations import _pyocd_flash as driver
    from neuralspotx.operations._debug_backend import DebugBuild, ProbeRequest

    app, build = built
    budgets = []

    def flash(request, *, timeout):
        budgets.append(timeout)
        raise subprocess.TimeoutExpired(["python", "-m", "worker"], timeout)

    worker = SimpleNamespace(
        FlashSpan=lambda *args: args, FlashRequest=SimpleNamespace, flash=flash
    )
    monkeypatch.setattr(driver, "_pyocd", worker)
    with (
        timeout_budget(explicit),
        driver.PyOcdFlash().capture(DebugBuild(app, BOARD, build, "led")) as program,
        pytest.raises(
            NSXTimeoutError, match=rf"stopped after {expected} s\. Retry the same image"
        ) as caught,
    ):
        program(ProbeRequest("00:ID", False), None)
    assert budgets == [expected]  # default: one AP3 sector, 60 s + 5 s
    assert (caught.value.command, caught.value.timeout_s) == ("python -m worker", expected)
