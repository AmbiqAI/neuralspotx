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
from ._protocol import FlashRequest, FlashResult, FlashSpan

__all__ = ["FlashRequest", "FlashResult", "FlashSpan", "flash", "list_probe_ids"]


def flash(request: FlashRequest, *, timeout: float = 60) -> FlashResult:
    """Return the verified flash result or raise on failure, cancellation or timeout."""
    return FlashResult(**_run(asdict(request), timeout))


def list_probe_ids(*, timeout: float = 10) -> tuple[str, ...]:
    """Enumerate eligible USB probe UIDs without opening a target session."""
    return tuple(_run({"operation": "list-probes"}, timeout))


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
            raise RuntimeError(
                f"Flash incomplete (worker exit {exc.returncode}): {exc.stderr.strip()}"
            ) from exc
    return json.loads(result.stdout)
