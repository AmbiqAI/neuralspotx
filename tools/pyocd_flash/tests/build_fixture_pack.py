"""Stage an installable CI pack whose data the production worker must reject."""

import hashlib
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

# Run with PYTHONPATH=tools/apollo_pack to exercise the normal release staging code.
import build_wheel
from ambiq_device_packs import APOLLO_DFP

if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        data = b"CI fixture pack"
        path = Path(tmp) / APOLLO_DFP.filename
        path.write_bytes(data)
        build_wheel.APOLLO_DFP = replace(
            APOLLO_DFP, size=len(data), sha256=hashlib.sha256(data).hexdigest()
        )
        build_wheel.build(path, Path(sys.argv[1]))
