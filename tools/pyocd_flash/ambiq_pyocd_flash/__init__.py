"""Invoke the optional board worker in the caller's installed Python environment."""

import json
import math
import os
import signal
import site
import subprocess
import sys
from dataclasses import asdict
from tempfile import TemporaryDirectory

from ._protocol import FlashRequest, FlashResult, FlashSpan

__all__ = ["FlashRequest", "FlashResult", "FlashSpan", "flash"]


def flash(request: FlashRequest, *, timeout: float = 60) -> FlashResult:
    """Return the verified flash result or raise on failure, cancellation or timeout."""
    if sys.platform != "linux":
        raise RuntimeError("The Apollo3 Plus worker is qualified on Linux")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Specify a finite positive flash timeout in seconds")
    payload = json.dumps(asdict(request))
    with TemporaryDirectory(prefix="ambiq-pyocd-") as directory:
        with subprocess.Popen(
            [
                sys.executable,
                "-E",
                "-P",
                *([] if site.ENABLE_USER_SITE else ["-s"]),
                "-m",
                "ambiq_pyocd_flash",
                str(os.getpid()),
            ],
            cwd=directory,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as child:
            try:
                output, errors = child.communicate(payload, timeout=timeout)
            except BaseException:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.communicate()
                raise
            if child.returncode:
                raise RuntimeError(
                    f"Flash incomplete (worker exit {child.returncode}): {errors.strip()}"
                )
    return FlashResult(**json.loads(output))
