"""Check the resolver-installed flash API and CLI without opening a USB probe."""

import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from neuralspotx import AppFlashRequest, FlashRunner, NSXConfigError, flash_app


def main() -> None:
    assert version("ambiq-pyocd-flash") == "0.1.0.dev1"
    nsx = Path(sys.executable).with_name("nsx")
    with TemporaryDirectory() as tmp:
        app = Path(tmp) / "demo"
        subprocess.run(
            [nsx, "create-app", app, "--no-bootstrap", "--board", "apollo510_evb"], check=True
        )
        for _ in range(2):
            try:
                flash_app(AppFlashRequest(app, runner=FlashRunner.PYOCD))
            except NSXConfigError as exc:
                assert "No qualified flash image policy for apollo510_evb" in str(exc), str(exc)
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
        assert not (app / "build").exists()


if __name__ == "__main__":
    main()
