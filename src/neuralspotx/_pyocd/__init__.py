"""Invoke the optional board worker in the caller's installed Python environment."""

import json
import math
import os
import site
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .._cache_paths import nsx_cache_root
from ..subprocess_utils import run_capture
from ._protocol import FlashRequest, FlashResult, FlashSpan, ProbeInfo

__all__ = ["FlashRequest", "FlashResult", "FlashSpan", "ProbeInfo", "flash", "list_probes"]


def flash(request: FlashRequest, *, timeout: float = 60) -> FlashResult:
    """Return the verified flash result or raise on failure, cancellation or timeout."""
    return FlashResult(**_run(asdict(request), timeout))


def list_probes(*, timeout: float = 10) -> tuple[ProbeInfo, ...]:
    """Enumerate connected USB J-Links without opening a target session."""
    return tuple(ProbeInfo(**probe) for probe in _run({"operation": "list-probes"}, timeout))


def _run(request: dict, timeout: float):
    if sys.platform != "linux":
        raise RuntimeError("The Apollo pyOCD worker is qualified on Linux")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Specify a finite positive flash timeout in seconds")
    payload = json.dumps(request)
    with TemporaryDirectory(prefix="ambiq-pyocd-") as directory:
        cmd = [
            sys.executable,
            "-E",
            "-P",
            *([] if site.ENABLE_USER_SITE else ["-s"]),
            "-m",
            "neuralspotx._pyocd",
            str(os.getpid()),
            str(nsx_cache_root().resolve()),
        ]
        try:
            result = run_capture(
                cmd, cwd=Path(directory), input_text=payload, timeout=timeout, kill_immediately=True
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"worker exit {exc.returncode}: {exc.stderr.strip()}") from exc
    return json.loads(result.stdout)
