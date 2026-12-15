import re
import sys
from typing import assert_type

import pytest

from neuralspotx import AppFlashRequest, FlashResult, FlashRunner, PyOcdFlashResult, flash_app


def _public_types() -> None:
    assert_type(flash_app("."), FlashResult)
    assert_type(flash_app(".", runner=FlashRunner.PYOCD), PyOcdFlashResult)
    request = AppFlashRequest(".")
    assert_type(flash_app(request), FlashResult)
    assert_type(
        flash_app(AppFlashRequest(".", runner=FlashRunner.PYOCD)), FlashResult | PyOcdFlashResult
    )


@pytest.mark.parametrize(
    "runner,serial,discover,uid",
    [
        (FlashRunner.JLINK, None, False, "probe-A"),
        (FlashRunner.PYOCD, "123", False, None),
        (FlashRunner.PYOCD, None, True, None),
        (FlashRunner.PYOCD, None, False, ""),
    ],
)
def test_selectors_stop_before_update(monkeypatch, tmp_path, runner, serial, discover, uid):
    from neuralspotx import cli

    monkeypatch.setattr(cli.api, "update_app", lambda *args, **kwargs: pytest.fail("updated"))
    args = ["flash", "--app-dir", str(tmp_path), "--runner", runner.value, "--update"]
    if serial is not None:
        args.extend(["--probe-serial", serial])
    if uid is not None:
        args.extend(["--probe-id", uid])
    if discover:
        args.append("--discover-probe")
    assert cli.main(args) != 0


def test_worker_is_optional_and_actionable(monkeypatch):
    from importlib.metadata import PackageNotFoundError

    from neuralspotx import NSXConfigError
    from neuralspotx.operations import _pyocd_flash as driver

    monkeypatch.setattr(driver.sys, "platform", "linux")

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(driver, "version", missing)
    with pytest.raises(
        NSXConfigError,
        match=r"pyocd>=0\.46\.1,<0\.47 \(found no installation\).*neuralspotx\[pyocd\]",
    ):
        driver.list_pyocd_probes()


@pytest.mark.parametrize(
    ("worker_error", "remedy"),
    [
        ("UnsupportedPyOCDError: pyOCD 0.46.2 lacks internals", None),
        ("OSError: USB", "Check SEGGER installation and USB permissions"),
    ],
)
def test_probe_discovery_remedy_matches_failure(monkeypatch, worker_error, remedy):
    from neuralspotx import NSXConfigError, NSXError
    from neuralspotx.operations import _pyocd_flash as driver

    monkeypatch.setattr(driver, "_require_runner", lambda: None)

    def fail(**_):
        raise RuntimeError(f"worker exit 1: {worker_error}")

    monkeypatch.setattr(driver._pyocd, "list_probes", fail)
    with pytest.raises(NSXError) as caught:
        driver.list_pyocd_probes()
    message = str(caught.value)
    assert worker_error in message
    if remedy is None:
        assert isinstance(caught.value, NSXConfigError) and "SEGGER" not in message
    else:
        assert not isinstance(caught.value, NSXConfigError) and remedy in message


def test_probe_inventory_reads_the_worker_rows(monkeypatch):
    import json

    from neuralspotx import _pyocd

    rows = [{"probe_id": "852003282", "product": "J-Link Compact PLUS"}]
    monkeypatch.setattr(_pyocd, "_run", lambda request, timeout: json.loads(json.dumps(rows)))
    assert _pyocd.list_probes() == (_pyocd.ProbeInfo("852003282", "J-Link Compact PLUS"),)


def test_probe_cli_reports_opaque_ids_and_products(monkeypatch, capsys):
    import json

    from neuralspotx import _pyocd, cli
    from neuralspotx.operations import _pyocd_flash as driver

    found = (
        _pyocd.ProbeInfo("00:A", "J-Link-OB-Apollo4-CortexM"),
        _pyocd.ProbeInfo("852003282", "J-Link Compact PLUS"),
    )
    monkeypatch.setattr(driver, "list_pyocd_probes", lambda: found)
    assert cli.main(["probes", "--runner", "pyocd", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"probe_id": "00:A", "product": "J-Link-OB-Apollo4-CortexM"},
        {"probe_id": "852003282", "product": "J-Link Compact PLUS"},
    ]
    assert cli.main(["probes", "--runner", "pyocd"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "PROBE ID   PRODUCT",
        "00:A       J-Link-OB-Apollo4-CortexM",
        "852003282  J-Link Compact PLUS",
    ]
    monkeypatch.setattr(driver, "list_pyocd_probes", lambda: ())
    assert cli.main(["probes", "--runner", "pyocd"]) == 0
    assert capsys.readouterr().out.startswith("No J-Link probes found.")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only flash worker")
def test_shutdown_stops_background_worker_and_refuses_restart(monkeypatch, tmp_path):
    import os
    import signal
    import subprocess
    import time
    from concurrent.futures import ThreadPoolExecutor

    from neuralspotx import _pyocd
    from neuralspotx.subprocess_utils import (
        _runner,
        allow_child_starts,
        run_capture,
        terminate_live_children,
    )
    from neuralspotx.subprocess_utils._runner import ChildStartRefused

    # Stand in for the Python worker, reading the same pipe before marking itself active.
    ready = tmp_path / "request.json"
    worker = tmp_path / "worker"
    worker.write_text(
        f"#!{sys.executable}\nimport sys, time\nfrom pathlib import Path\n"
        f"Path({str(ready)!r}).write_text(sys.stdin.read())\ntime.sleep(30)\n"
    )
    worker.chmod(0o700)
    real_python = sys.executable
    monkeypatch.setattr(sys, "executable", str(worker))
    signals_sent = []
    killpg = os.killpg

    def record_signal(pgid, signum):
        if signum:
            signals_sent.append(signum)
        killpg(pgid, signum)

    monkeypatch.setattr(os, "killpg", record_signal)

    def wait_for_registered_child(marker, executable):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with _runner._LIVE_LOCK:
                registered = any(
                    isinstance(proc.args, list) and proc.args[0] == executable
                    for _, proc in _runner._LIVE.values()
                )
            if marker.exists() and registered:
                return
            time.sleep(0.01)
        pytest.fail(f"Child {executable} did not become ready and register with NSX")

    ordinary_ready = tmp_path / "ordinary"
    ordinary_script = (
        "import signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(ordinary_ready)!r}).touch(); time.sleep(15)"
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        ordinary = pool.submit(run_capture, [real_python, "-c", ordinary_script], timeout=10)
        wait_for_registered_child(ordinary_ready, real_python)
        pending = pool.submit(_pyocd.list_probes, timeout=10)
        try:
            wait_for_registered_child(ready, str(worker))
            terminate_live_children()
            with pytest.raises(RuntimeError, match="worker exit"):
                pending.result(timeout=3)
            with pytest.raises(subprocess.CalledProcessError):
                ordinary.result(timeout=3)
            assert signals_sent == [signal.SIGKILL, signal.SIGTERM, signal.SIGKILL]
            with pytest.raises(ChildStartRefused):
                _pyocd.list_probes()
        finally:
            allow_child_starts()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux-only flash worker")
def test_worker_interrupt_propagates_after_child_cleanup(monkeypatch, tmp_path):
    import signal
    import subprocess

    from neuralspotx import _pyocd

    worker = tmp_path / "worker"
    worker.write_text("#!/bin/sh\nexec sleep 30\n")
    worker.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(worker))
    children = []
    interrupt = KeyboardInterrupt()

    def interrupt_wait(proc, *args, **kwargs):
        children.append(proc)
        raise interrupt

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupt_wait)
    with pytest.raises(KeyboardInterrupt) as caught:
        _pyocd.list_probes()
    assert caught.value is interrupt
    assert len(children) == 1
    assert children[0].returncode == -signal.SIGKILL


@pytest.mark.parametrize(
    ("installed", "accepted"),
    [
        ("0.46.1", True),
        ("0.46.2", True),
        ("0.46.10", True),
        ("0.46.1.post1", True),
        ("0.46.0", False),
        ("0.46.2rc1", False),
        ("0.46.2.dev1", False),
        ("0.46.1+local", False),
        ("0.47.0", False),
        ("0.47.0rc1", False),
        ("1.0.0", False),
        ("not-a-version", False),
    ],
)
def test_worker_accepts_qualified_pyocd_patch_releases(monkeypatch, installed, accepted):
    from neuralspotx import NSXConfigError
    from neuralspotx.operations import _pyocd_flash as driver

    monkeypatch.setattr(driver.sys, "platform", "linux")
    monkeypatch.setattr(driver, "version", lambda name: installed)
    if accepted:
        driver._require_runner()
        return
    with pytest.raises(
        NSXConfigError, match=rf"pyocd>=0\.46\.1,<0\.47 \(found {re.escape(installed)}\)"
    ):
        driver._require_runner()
