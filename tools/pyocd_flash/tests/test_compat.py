"""The installed pyOCD provides every internal the Apollo runner relies on."""

import sys
from importlib.metadata import version

import pytest

from neuralspotx._pyocd import _compat


def test_installed_pyocd_is_supported_and_complete():
    _compat.require_pyocd(version("pyocd"))
    assert _compat.missing_internals() == []


def test_missing_internal_is_named_before_probe_access(monkeypatch):
    from pyocd.core.soc_target import SoCTarget

    def init(self):  # pyOCD that stopped calling the delegate
        self.create_init_sequence().invoke()

    monkeypatch.setattr(SoCTarget, "init", init)
    with pytest.raises(_compat.UnsupportedPyOCDError) as error:
        _compat.require_pyocd(version("pyocd"))
    message = str(error.value)
    assert "will_init_target delegate call" in message
    # Reinstalling the range could pick the same broken patch; name the bench release.
    assert "pyocd==0.46.1" in message and "pyocd>=" not in message


def test_unsupported_version_rejected_before_internals(monkeypatch):
    monkeypatch.setattr(_compat, "missing_internals", lambda: pytest.fail("checked internals"))
    with pytest.raises(ValueError, match=r"found 0\.47\.0"):
        _compat.require_pyocd("0.47.0")


def test_missing_pyocd_module_is_named_not_raised(monkeypatch):
    # A 0.46.x release that moved a module must still produce the named remedy.
    monkeypatch.setitem(sys.modules, "pyocd.utility.sequencer", None)
    assert _compat.missing_internals() == ["the pyOCD module pyocd.utility.sequencer"]
    with pytest.raises(
        _compat.UnsupportedPyOCDError, match=r"pyocd\.utility\.sequencer.*==0\.46\.1"
    ):
        _compat.require_pyocd(version("pyocd"))


def test_failing_internal_probe_counts_as_missing(monkeypatch):
    def broken(*args):
        raise AttributeError("init")

    monkeypatch.setattr(_compat, "_mentions", broken)
    assert "the will_init_target delegate call in SoCTarget.init" in _compat.missing_internals()


@pytest.mark.parametrize(
    ("installed", "expected", "text"),
    [
        (None, RuntimeError, "Install the neuralspotx[pyocd] extra"),
        ("0.47.0", _compat.UnsupportedPyOCDError, "found 0.47.0"),
        ("0.46.1", _compat.UnsupportedPyOCDError, "pyOCD module pyocd.flash.loader"),
    ],
)
def test_runner_import_failure_names_the_remedy(monkeypatch, installed, expected, text):
    from importlib.metadata import PackageNotFoundError

    def fake_version(name):
        if installed is None:
            raise PackageNotFoundError(name)
        return installed

    monkeypatch.setattr(_compat, "version", fake_version)
    error = _compat.pyocd_import_error(ImportError("gone", name="pyocd.flash.loader"))
    assert type(error) is expected and text in str(error)
