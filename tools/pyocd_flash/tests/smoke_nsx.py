"""Check the resolver-installed flash API and CLI without opening a USB probe."""

import os
import shutil
import subprocess
import sys
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import neuralspotx
from neuralspotx import AppFlashRequest, FlashRunner, NSXConfigError, NSXError, flash_app
from neuralspotx._pyocd._compat import supported_version


def exercise_fixture(nsx: Path, app: Path) -> None:
    """Run the installed CLI and API through real GCC, Ninja and the fixture worker."""

    # A dedicated cache with invalid bytes exercises the worker and stops before USB.
    from neuralspotx._device_packs import APOLLO_DFP

    os.environ["NSX_CACHE_DIR"] = str(app.parent / "cache")
    resource = APOLLO_DFP.cache_path
    resource.parent.mkdir(parents=True)
    resource.write_bytes(b"CI fixture pack")
    root = Path(neuralspotx.__file__).parent
    app.mkdir()
    board = "apollo3p_evb"
    shutil.copytree(root / "boards" / board, app / "boards" / board)
    shutil.copytree(root / "cmake", app / "cmake/nsx")
    (app / "nsx.yml").write_text(
        "schema_version: 2\nproject: {name: led}\nbaseline: none\n"
        "target: {board: apollo3p_evb, soc: apollo3p}\n",
        encoding="utf-8",
    )
    (app / "start.c").write_text("void _start(void) { for (;;) {} }", encoding="utf-8")
    # Give the tiny fixture the same first load address across GNU ld versions.
    # The default hosted linker script can emit a second PT_LOAD for ELF headers.
    (app / "fixture.ld").write_text(
        "ENTRY(_start)\nPHDRS { flash PT_LOAD FLAGS(5); }\n"
        "SECTIONS { .text 0xc000 : { *(.text*) *(.rodata*) } :flash }\n",
        encoding="utf-8",
    )
    (app / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(led C)\n"
        "set(NSX_TOOLCHAIN_FAMILY gcc)\nset(NSX_SOC_FAMILY apollo3p)\n"
        "include(cmake/nsx/flash/handoff.cmake)\nadd_executable(led start.c)\n"
        "target_link_options(led PRIVATE -nostdlib -T${CMAKE_CURRENT_SOURCE_DIR}/fixture.ld -Wl,--build-id=none)\n"
        'set(CMAKE_OBJCOPY "")\nnsx_register_flash_image(led)\n'
        'add_custom_target(led_flash COMMAND ${CMAKE_COMMAND} -E touch "${CMAKE_BINARY_DIR}/wrong-target")\n',
        encoding="utf-8",
    )
    subprocess.run([nsx, "lock", "--app-dir", app], check=True)
    build = app / "out"
    subprocess.run(
        [
            "cmake",
            "-S",
            app,
            "-B",
            build,
            "-G",
            "Ninja",
            "-DNSX_BOARD=" + board,
            "-DCMAKE_TOOLCHAIN_FILE=" + str(app / "cmake/nsx/toolchains/arm-none-eabi-gcc.cmake"),
            "-DNSX_JLINK_SERIAL=stale-jlink-preference",
        ],
        check=True,
    )
    expected = "Pack size or SHA-256 mismatch"
    request = AppFlashRequest(app, build_dir=build, runner=FlashRunner.PYOCD, probe_id="00:test")
    for _ in range(2):
        try:
            flash_app(request)
        except NSXError as exc:
            assert expected in str(exc), str(exc)
        else:
            raise AssertionError("Synthetic pack was accepted")
    cmd = [
        str(nsx),
        "flash",
        "--probe-id",
        "00:test",
        "--runner",
        "pyocd",
        "--app-dir",
        str(app),
        "--build-dir",
        str(build),
    ]
    for args, message in (
        ([], expected),
        (["--update"], expected),
        (["--target", "led_flash", "--update"], "registered flash image"),
    ):
        result = subprocess.run(cmd + args, capture_output=True, text=True)
        assert result.returncode and message in result.stdout + result.stderr, (
            result.stdout,
            result.stderr,
        )
    # CMake inputs can change between configure and flash. An update preflight
    # must inspect the regenerated graph before dependency resolution.
    cmake = app / "CMakeLists.txt"
    cmake.write_text(
        cmake.read_text(encoding="utf-8").replace("nsx_register_flash_image(led)", ""),
        encoding="utf-8",
    )
    removed = subprocess.run(cmd + ["--update"], capture_output=True, text=True)
    assert removed.returncode and "registered flash image" in removed.stdout + removed.stderr
    assert not (build / "wrong-target").exists()


def main() -> None:
    assert find_spec("ambiq_pyocd_flash") is None, (
        "Expected a clean consumer without the old worker"
    )
    assert find_spec("ambiq_device_packs") is None
    assert supported_version(version("pyocd"))
    nsx = Path(sys.executable).with_name("nsx")
    with TemporaryDirectory() as tmp:
        exercise_fixture(nsx, Path(tmp) / "offline")
        app = Path(tmp) / "demo"
        subprocess.run(
            [nsx, "create-app", app, "--no-bootstrap", "--board", "apollo4p_blue_kbr_evb"],
            check=True,
        )
        for _ in range(2):
            try:
                flash_app(AppFlashRequest(app, runner=FlashRunner.PYOCD))
            except NSXConfigError as exc:
                assert "No qualified flash image policy for apollo4p_blue_kbr_evb" in str(exc), str(
                    exc
                )
            else:
                raise AssertionError("Unexpected board accepted")
        result = subprocess.run(
            [
                nsx,
                "flash",
                "--app-dir",
                app,
                "--runner",
                "pyocd",
                "--probe-serial",
                "123",
                "--update",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode and "--probe-id" in result.stdout + result.stderr
        assert not list((app / "build").rglob("CMakeCache.txt"))


if __name__ == "__main__":
    main()
