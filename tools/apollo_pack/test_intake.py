"""Offline intake tests. Only fixture bytes enter a test wheel."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import ambiq_device_packs as packs
import inspect_intake as intake
import pytest

ROOT = Path(__file__).resolve().parent


def test_resource_checks(tmp_path, monkeypatch):
    payload = b"synthetic pack"
    pin = packs.PackRelease(
        "fixture.pack", "0", len(payload), hashlib.sha256(payload).hexdigest(), (), "fixture"
    )
    monkeypatch.setattr(packs, "APOLLO_DFP", pin)
    monkeypatch.setattr(packs, "files", lambda _: tmp_path)
    with pytest.raises(FileNotFoundError):
        with packs.verified_pack(expected_sha256=pin.sha256):
            pytest.fail()
    path = tmp_path / pin.filename
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="Consumer"):
        with packs.verified_pack(expected_sha256="0" * 64):
            pytest.fail()
    with packs.verified_pack(expected_sha256=pin.sha256) as stable:
        path.write_bytes(payload[::-1])
        assert stable.read_bytes() == payload
    assert not stable.exists()
    with pytest.raises(ValueError, match="size or SHA"):
        with packs.verified_pack(expected_sha256=pin.sha256):
            pytest.fail()


def test_exact_provider_and_algorithm(monkeypatch):

    region = SimpleNamespace(is_flash=True, flm=object(), start=0x1000, length=0x2000)
    dev = SimpleNamespace(
        part_number="Fixture-PLUS",
        memory_map=[region],
        algorithm_names={region.flm: "Flash/Fixture.FLM"},
    )
    key = "fixture_plus"
    monkeypatch.setattr(intake, "TARGET", {})
    monkeypatch.setattr(intake, "BUILTIN_TARGETS", {})
    monkeypatch.setattr(
        intake.PackTargets,
        "populate_device",
        lambda dev: intake.TARGET.update({key: SimpleNamespace(_pack_device=dev)}),
    )
    assert intake.inspect_device(dev, key) == intake.Device(
        "pack", (intake.FlashAlgorithm("Flash/Fixture.FLM", 0x1000, 0x2000),)
    )
    assert key not in intake.TARGET
    intake.TARGET[key] = object()
    assert intake.inspect_device(dev, key) == intake.Device("shadowed")

    class BuiltinTarget:
        MEMORY_MAP = [
            SimpleNamespace(
                is_flash=True, algo={"instructions": [1]}, name="flash", start=0x1000, length=0x2000
            )
        ]

    intake.BUILTIN_TARGETS[key] = intake.TARGET[key] = BuiltinTarget
    builtin = intake.inspect_device(dev, key)
    assert builtin.provider == "builtin"
    assert builtin.algorithms[0].name.endswith("BuiltinTarget:flash")


def test_intake_requires_documented_apollo3_plus_match(monkeypatch):
    required = intake.Device(
        "pack", (intake.FlashAlgorithm("Flash/Apollo3p.FLM", 0xC000, 0x1F4000),)
    )
    devices = {"AMA3B2KK-KBR": required}
    monkeypatch.setattr(intake, "inspect_devices", lambda _: devices)
    monkeypatch.setattr(
        intake,
        "read_catalog",
        lambda _: intake.Catalog(
            {"unknown-part": "apollo3", "AMA3B2KK-KBR": "apollo3p"},
            {"apollo3p_evb": "AMA3B2KK-KBR"},
        ),
    )
    assert intake.report(Path(), Path())["parts"]["unknown-part"]["provider"] == "missing"
    devices["AMA3B2KK-KBR"] = intake.Device("builtin")
    with pytest.raises(ValueError, match="Intake failed"):
        intake.report(Path(), Path())


def test_fixture_wheel(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_OFFLINE", "1")
    # Build the real packaging code with a synthetic release pin in a disposable project.
    source = tmp_path / "source"
    shutil.copytree(
        ROOT, source, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".venv")
    )
    archive = tmp_path / "candidate.pack"
    with ZipFile(archive, "w") as out:
        out.writestr("Fixture.pdsc", "<package/>")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    module = source / "ambiq_device_packs" / "__init__.py"
    with module.open("a", encoding="utf-8") as f:
        f.write(
            f'\nAPOLLO_DFP = PackRelease("test.pack", "0", {archive.stat().st_size}, "{digest}", (), "fixture")\n'
        )
    wheels = tmp_path / "wheels"
    subprocess.run([sys.executable, str(source / "build_wheel.py"), archive, wheels], check=True)
    (wheel,) = wheels.glob("*.whl")
    # Exercise zipimport's temporary-resource lifetime and a hash-locked offline installation.
    verify = (
        "from ambiq_device_packs import verified_pack\n"
        f"with verified_pack(expected_sha256='{digest}') as path:\n"
        " assert path.is_absolute() and path.read_bytes() == open('candidate.pack','rb').read()\n"
    )
    subprocess.run(
        [
            sys.executable,
            "-Ic",
            f"import sys; sys.path.insert(0, {json.dumps(str(wheel))})\n"
            + verify
            + "assert not path.exists()",
        ],
        cwd=tmp_path,
        check=True,
    )
    env = tmp_path / "env"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(env)], check=True)
    python = env / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    spec = wheel.with_suffix(".requirements.txt")
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-index",
            "--find-links",
            str(wheels),
            "--require-hashes",
            "--python",
            str(python),
            "-r",
            str(spec),
        ],
        check=True,
    )
    subprocess.run([str(python), "-Ic", verify], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    ("layout", "error"),
    [
        ("complete", None),
        ("adjacent sectors", None),
        ("short FLM", "coverage"),
        ("cross-boundary erase", "geometry"),
        ("cross-boundary page", "geometry"),
        ("no sectors", "coverage"),
        ("no workspace", "finalize"),
        ("unmapped workspace", "declared RAM"),
    ],
)
def test_pinned_git_tree_and_cmsis_loader(tmp_path, monkeypatch, layout, error):
    from pyocd.target.pack import cmsis_pack

    # Exercise the real registry, PDSC selection, memory map and catalog join.
    # Replace only binary decoding so the fixture contains no vendor machine code.
    class SyntheticFLM(cmsis_pack.PackFlashAlgo):
        def __init__(self, stream):
            name = stream.read()
            self.flash_info = SimpleNamespace(name=name, value_empty=255)
            self.flash_start = 0x800 if name == b"B" else 0xC000
            self.flash_size = 0x1000 if name == b"B" else 0x1F4000
            if layout == "short FLM":
                self.flash_size -= 0x2000
            self.sector_sizes = [(0, 0x2000)]
            if layout == "adjacent sectors":
                self.sector_sizes.append((0x4000, 0x1000))
            if layout == "no sectors":
                self.sector_sizes.clear()
            if layout == "cross-boundary erase":
                self.sector_sizes = [(0, 0x10000)]
            self.page_size = 0x1800 if layout == "cross-boundary page" else 0x2000
            self.algo_data = bytes(64)
            self.rw_start = 0
            self.symbols = {}

    monkeypatch.setattr(cmsis_pack, "PackFlashAlgo", SyntheticFLM)
    archive = tmp_path / "fixture.pack"
    with ZipFile(archive, "w") as z:
        z.writestr("Flash/Apollo3p.FLM", b"fixture")
        z.writestr("Flash/B.FLM", b"B")
        z.writestr(
            "Fixture.pdsc",
            f"""<package schemaVersion="1.6.0"><name>Fixture</name><vendor>NSX</vendor>
<releases><release version="1.0.0"/></releases><devices><family Dfamily="Fixture" Dvendor="NSX">
<processor Dcore="Cortex-M4"/><device Dname="AMA3B2KK-KBR">
<memory id="IROM1" start="0xc000" size="0x1f4000" startup="1"/>
<memory id="IRAM1" start="0x10000000" size="0xc0000" default="1"/>
<algorithm name="Flash/Apollo3p.FLM" start="0xc000" size="0x1f4000" default="1"
 RAMstart="{0x20000000 if layout == "unmapped workspace" else 0x10000000:#x}"
 RAMsize="{0x40 if layout == "no workspace" else 0x4000:#x}"/>
</device><device Dname="Fixture-PLUS"><memory id="IROM1" start="0" size="0x1000" startup="1"/>
<algorithm name="Flash/Apollo3p.FLM" start="0" size="0x1000" default="1"/>
<algorithm name="Flash/B.FLM" start="0x800" size="0x1000" default="1"/>
</device><device Dname="AMA3B1KK-KBR"/></family></devices></package>""",
        )
    monkeypatch.setattr(
        intake,
        "APOLLO_DFP",
        packs.PackRelease(
            archive.name,
            "0",
            archive.stat().st_size,
            hashlib.sha256(archive.read_bytes()).hexdigest(),
            (),
            "fixture",
        ),
    )
    repo = tmp_path / "catalog"
    folder = repo / "src/helia_platforms/data/socs"
    folder.mkdir(parents=True)
    catalog = folder / "apollo3p.yaml"
    catalog.write_text(
        "parts: {AMA3B2KK-KBR: {}, unmatched: {}}\nboards: {apollo3p_evb: {part: AMA3B2KK-KBR}}\n",
        encoding="utf-8",
    )

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    monkeypatch.setattr(intake, "CATALOG_REV", git("rev-parse", "HEAD"))
    catalog.write_text("parts: {}\n", encoding="utf-8")
    if error:
        with pytest.raises(ValueError, match=error):
            intake.report(archive, repo)
        return
    rows = intake.report(archive, repo)["parts"]
    assert rows["AMA3B2KK-KBR"]["provider"] == "pack"
    assert rows["AMA3B1KK-KBR"]["provider"] == "builtin"
    assert rows["unmatched"]["provider"] == "missing"
    assert [algo["name"] for algo in rows["Fixture-PLUS"]["algorithms"]] == [
        "Flash/Apollo3p.FLM",
        "Flash/B.FLM",
    ]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"application_start": 0xE000, "application_end": 0x10000}, None),
        ({"board": "apollo3_evb"}, "board and fitted part"),
        ({"part": "AMA3B1KK-KBR"}, "board and fitted part"),
        ({"application_start": 0xBFFF}, "programmable range"),
        ({"application_end": 0x200001}, "programmable range"),
        ({"application_end": 0xC000}, "programmable range"),
    ],
)
def test_board_binding_against_pack(tmp_path, monkeypatch, change, error):
    policy = next(intake.POLICY_ROOT.glob("apollo3p/*.json"))
    path = tmp_path / "apollo3p" / policy.name
    path.parent.mkdir()
    path.write_text(json.dumps(json.loads(policy.read_bytes()) | change), encoding="utf-8")
    monkeypatch.setattr(intake, "POLICY_ROOT", tmp_path)
    catalog = intake.Catalog({"AMA3B2KK-KBR": "apollo3p"}, {"apollo3p_evb": "AMA3B2KK-KBR"})
    devices = {
        "AMA3B2KK-KBR": intake.Device(
            "pack", (intake.FlashAlgorithm("Flash/Apollo3p.FLM", 0xC000, 0x1F4000),)
        )
    }
    if error:
        with pytest.raises(ValueError, match=error):
            intake.verify_board_policies(catalog, devices)
    else:
        intake.verify_board_policies(catalog, devices)
