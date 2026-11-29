"""Build the optional worker with the same board policy bytes as NSX."""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
POLICY = ROOT.parents[1] / "src/neuralspotx/cmake/flash/apollo3p/apollo3p_evb.json"


def build(output: Path) -> Path:
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory() as tmp:
        stage = Path(tmp)
        package = stage / "ambiq_pyocd_flash"
        shutil.copytree(ROOT / package.name, package, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(POLICY, package / POLICY.name)
        shutil.copyfile(ROOT / "wheel.toml", stage / "pyproject.toml")
        subprocess.run(
            [
                "uv",
                "build",
                "--wheel",
                "--offline",
                "--no-build-isolation",
                "--python",
                sys.executable,
                str(stage),
            ],
            check=True,
        )
        (wheel,) = (stage / "dist").glob("*.whl")
        with ZipFile(wheel) as bundle:
            if bundle.read(f"{package.name}/{POLICY.name}") != POLICY.read_bytes():
                raise ValueError("Worker wheel and NSX board policies differ")
        return Path(shutil.copy(wheel, output))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    print(build(parser.parse_args().destination))
