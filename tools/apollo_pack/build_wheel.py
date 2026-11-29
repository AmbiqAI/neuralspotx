"""Stage a private candidate wheel from a separately supplied, pinned archive."""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from ambiq_device_packs import APOLLO_DFP


def build(archive: Path, destination: Path) -> Path:
    root = Path(__file__).resolve().parent
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as directory:
        stage = Path(directory)
        package = stage / "ambiq_device_packs"
        package.mkdir()
        shutil.copyfile(root / "wheel.toml", stage / "pyproject.toml")
        shutil.copyfile(root / package.name / "__init__.py", package / "__init__.py")
        staged_archive = package / APOLLO_DFP.filename
        shutil.copyfile(archive, staged_archive)
        APOLLO_DFP.verify(staged_archive, APOLLO_DFP.sha256)
        subprocess.run(
            [
                "uv",
                "build",
                "--offline",
                "--wheel",
                "--no-build-isolation",
                "--python",
                sys.executable,
                str(stage),
            ],
            check=True,
        )
        (wheel,) = (stage / "dist").glob("*.whl")
        with ZipFile(wheel) as built:
            if built.read(f"{package.name}/{APOLLO_DFP.filename}") != staged_archive.read_bytes():
                raise ValueError("Built wheel does not contain the verified source bytes")
        name, version, _ = wheel.name.split("-", 2)
        with wheel.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        result = Path(shutil.copy(wheel, destination))
        result.with_suffix(".requirements.txt").write_text(
            f"{name}=={version} --hash=sha256:{digest}\n", encoding="utf-8"
        )
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(build(args.archive, args.destination))
