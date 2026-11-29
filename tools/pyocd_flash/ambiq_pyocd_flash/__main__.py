"""Private child process used by flash()."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> int:
    try:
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
