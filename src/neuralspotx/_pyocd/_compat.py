"""pyOCD releases and internals the Apollo runner relies on.

The runner accepts final patch releases of the qualified pyOCD minor version. Before
opening a probe, the worker checks that the installed release still provides the
internals below; a release that removed or renamed one stops with a message naming it.
These checks cover the interfaces NSX calls, not flash, erase or reset behavior, which
only hardware qualification establishes. Moving to a new minor version is a deliberate
change with hardware requalification.
"""

from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

QUALIFIED_PYOCD = ">=0.46.1,<0.47"
# The release with hardware evidence; a broken patch release falls back to it.
BENCH_QUALIFIED_PYOCD = "0.46.1"
_SUPPORTED = SpecifierSet(QUALIFIED_PYOCD)
_REMEDY = f"Install a supported pyOCD with the neuralspotx[pyocd] extra (pyocd{QUALIFIED_PYOCD})."
INTERNALS_REMEDY = (
    f"Install the bench-qualified pyOCD into the same environment as NSX "
    f"(pyocd=={BENCH_QUALIFIED_PYOCD})."
)


class UnsupportedPyOCDError(ValueError):
    """The installed pyOCD is outside the supported range or lacks a required internal."""


def supported_version(installed: str | None) -> bool:
    """Accept only published final releases (post releases included) within the range."""
    if installed is None:
        return False
    try:
        candidate = Version(installed)
    except InvalidVersion:
        return False
    return not (candidate.is_prerelease or candidate.local) and candidate in _SUPPORTED


def unsupported_message(installed: str | None) -> str:
    return (
        f"NSX's pyOCD runner supports pyocd{QUALIFIED_PYOCD} "
        f"(found {installed or 'no installation'}). {_REMEDY}"
    )


def _mentions(function: object, *names: str) -> bool:
    code = getattr(function, "__code__", None)
    return code is not None and all(name in code.co_consts for name in names)


def _requirements() -> list[tuple[str, Callable[[], bool]]]:
    from pyocd.core.session import Session
    from pyocd.core.soc_target import SoCTarget
    from pyocd.coresight.coresight_target import CoreSightTarget
    from pyocd.coresight.discovery import ADIv5Discovery, ADIv6Discovery
    from pyocd.probe.jlink_probe import JLinkProbe
    from pyocd.utility.sequencer import CallSequence

    delegate = Session.__dict__.get("delegate")
    return [
        (
            "a settable Session.delegate",
            lambda: isinstance(delegate, property) and delegate.fset is not None,
        ),
        (
            "the will_init_target delegate call in SoCTarget.init",
            lambda: _mentions(SoCTarget.init, "will_init_target"),
        ),
        (
            "the 'discovery' init task",
            lambda: _mentions(CoreSightTarget.create_init_sequence, "discovery"),
        ),
        (
            "the 'find_components' discovery task",
            lambda: (
                _mentions(ADIv5Discovery.discover, "find_components")
                and _mentions(ADIv6Discovery.discover, "find_components")
            ),
        ),
        (
            "CallSequence task editing",
            lambda: all(
                callable(getattr(CallSequence, name, None))
                for name in ("has_task", "get_task", "wrap_task", "replace_task")
            ),
        ),
        (
            "JLinkProbe._get_jlink",
            lambda: callable(getattr(JLinkProbe, "_get_jlink", None)),
        ),
    ]


def _missing_import(exc: ImportError) -> str:
    return f"the pyOCD module {exc.name}" if exc.name else f"a pyOCD import ({exc})"


def missing_internals() -> list[str]:
    try:
        requirements = _requirements()
    except ImportError as exc:
        return [_missing_import(exc)]
    missing = []
    for name, present in requirements:
        try:
            found = present()
        except (AttributeError, TypeError):
            found = False
        if not found:
            missing.append(name)
    return missing


def pyocd_import_error(exc: ImportError) -> Exception:
    """Name the remedy when the runner's own pyOCD imports fail."""
    try:
        installed = version("pyocd")
    except PackageNotFoundError:
        return RuntimeError("Install the neuralspotx[pyocd] extra to use the pyOCD runner.")
    if not supported_version(installed):
        return UnsupportedPyOCDError(unsupported_message(installed))
    return UnsupportedPyOCDError(unsupported_internals(installed, [_missing_import(exc)]))


def require_pyocd(installed: str | None) -> None:
    """Raise before any probe access unless this pyOCD is supported and complete."""
    if not supported_version(installed):
        raise UnsupportedPyOCDError(unsupported_message(installed))
    if missing := missing_internals():
        raise UnsupportedPyOCDError(unsupported_internals(installed, missing))


def unsupported_internals(installed: str | None, missing: list[str]) -> str:
    return (
        f"pyOCD {installed} lacks internals NSX's Apollo runner relies on: "
        f"{', '.join(missing)}. {INTERNALS_REMEDY}"
    )
