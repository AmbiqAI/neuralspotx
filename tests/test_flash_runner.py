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
    with pytest.raises(NSXConfigError, match=r"pyocd==.*neuralspotx\[pyocd\]"):
        driver.list_pyocd_probes()


def test_probe_cli_reports_opaque_ids(monkeypatch, capsys):
    import json

    from neuralspotx import cli
    from neuralspotx.operations import _pyocd_flash as driver

    monkeypatch.setattr(driver, "list_pyocd_probes", lambda: ("00:A", "00:a"))
    assert cli.main(["probes", "--runner", "pyocd", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"probe_id": "00:A"}, {"probe_id": "00:a"}]
