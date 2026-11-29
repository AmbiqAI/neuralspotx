"""Private child process used by flash()."""

import ctypes
import json
import os
import signal
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> int:
    try:
        # Linux clears the worker on abrupt parent death, including SIGTERM/SIGKILL.
        # Recheck the parent after arming to cover exit between fork and exec.
        expected_parent = int(sys.argv[1])
        if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "Cannot arm worker parent-death signal")
        if os.getppid() != expected_parent:
            raise RuntimeError("Flash caller exited before the worker started")
        from ._image import read_request

        request = read_request(json.load(sys.stdin))
        from ._device import program

        with TemporaryDirectory() as tmp:
            result = program(request, Path(tmp))
        print(json.dumps(result))
        return 0
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
