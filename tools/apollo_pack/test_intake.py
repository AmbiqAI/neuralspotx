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
    pin = packs.PackRelease("fixture.pack", "0", len(payload), hashlib.sha256(payload).hexdigest())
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
    path.write_bytes(payload[::-1])
    with pytest.raises(ValueError, match="size or SHA"):
        with packs.verified_pack(expected_sha256=pin.sha256):
            pytest.fail()


def test_exact_provider_and_algorithm(monkeypatch):
    import xml.etree.ElementTree as et

    region = SimpleNamespace(is_flash=True, flm=object())
    dev = SimpleNamespace(
        memory_map=[region],
        _find_matching_algo=lambda r: et.Element("algorithm", name="Flash/Fixture.FLM"),
    )
    key = "fixture_plus"
    monkeypatch.setattr(intake, "TARGET", {})
    monkeypatch.setattr(intake, "BUILTIN_TARGETS", {})
    monkeypatch.setattr(
        intake.PackTargets,
        "populate_device",
        lambda dev: intake.TARGET.update({key: SimpleNamespace(_pack_device=dev)}),
    )
    assert intake.inspect_device(dev, key) == intake.Device("pack", ("Flash/Fixture.FLM",))
    assert key not in intake.TARGET
    intake.TARGET[key] = object()
    assert intake.inspect_device(dev, key) == intake.Device("shadowed")
    intake.BUILTIN_TARGETS[key] = intake.TARGET[key]
    assert intake.inspect_device(dev, key) == intake.Device("builtin")
    monkeypatch.setattr(intake, "inspect_devices", lambda _: {})
    monkeypatch.setattr(intake, "catalog_parts", lambda _: {"unknown-part": "apollo3"})
    assert intake.report(Path(), Path())["parts"]["unknown-part"]["provider"] == "missing"


def test_fixture_wheel(tmp_path):
    # Build the real packaging code with a synthetic release pin in a disposable project.
    source = tmp_path / "source"
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    archive = tmp_path / "candidate.pack"
    with ZipFile(archive, "w") as out:
        out.writestr("Fixture.pdsc", "<package/>")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    module = source / "ambiq_device_packs" / "__init__.py"
    with module.open("a", encoding="utf-8") as f:
        f.write(
            f'\nAPOLLO_DFP = PackRelease("test.pack", "0", {archive.stat().st_size}, "{digest}")\n'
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
    spec = tmp_path / "requirements.txt"
    spec.write_text(
        f"ambiq-device-packs==0.1.0.dev0 --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n",
        encoding="utf-8",
    )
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
