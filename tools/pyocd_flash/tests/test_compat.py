"""The installed pyOCD provides every internal the Apollo runner relies on."""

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
