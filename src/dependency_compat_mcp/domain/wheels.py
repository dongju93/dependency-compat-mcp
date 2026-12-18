"""Which CPython versions a release's published wheels can be installed on.

``requires_python`` is what a release *declares*; the wheels it ships are what an installer
can actually pick without compiling anything. numpy 1.26.4 declares ``>=3.9`` yet publishes
no wheel for CPython 3.13, so ``pip install numpy==1.26.4`` there builds from the source
distribution - which needs a compiler and, for numpy 1.26, does not succeed. That fact does
not move a verdict about the declaration, but it is the first thing a caller acting on a
``supported`` would trip over, so it is reported next to it.

Only the interpreter and ABI tags of a wheel's file name are read (PEP 427 / PEP 425). The
platform tag is ignored on purpose: the question here is whether any wheel exists for the
Python version, not whether one exists for the caller's machine, which the request does
not name.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

__all__ = [
    "WheelTag",
    "fits_cpython",
    "parse_wheel_filename",
]

# `cp312`, `py3`, `py310`; anything else (`pp310`, `ip27`, `graalpy311`) is another
# interpreter and never satisfies CPython.
_PYTHON_TAG: Final = re.compile(r"(?P<kind>py|cp)(?P<major>\d)(?P<minor>\d*)")


@dataclass(frozen=True, slots=True)
class WheelTag:
    """One interpreter/ABI pair a wheel declares, lower-cased."""

    python: str
    abi: str


def parse_wheel_filename(filename: str) -> tuple[WheelTag, ...]:
    """The interpreter/ABI pairs of one wheel file, or nothing if it is not a wheel.

    ``{name}-{version}(-{build})?-{python}-{abi}-{platform}.whl``; the python and ABI parts
    may be compressed tag sets such as ``py2.py3``, which expand to one pair each.
    """
    if not filename.lower().endswith(".whl"):
        return ()
    parts = filename[: -len(".whl")].split("-")
    if len(parts) not in (5, 6):
        return ()
    pythons, abis = parts[-3].lower().split("."), parts[-2].lower().split(".")
    return tuple(WheelTag(python, abi) for python in pythons for abi in abis)


def fits_cpython(tags: Iterable[WheelTag], major: int, minor: int) -> bool:
    """Whether pip on CPython ``major.minor`` (default build) would accept any of ``tags``.

    Mirrors the tags ``packaging.tags`` generates for that interpreter: ``cpXY`` only for
    the exact version and only with the ABIs that build loads (``cpXY``, the pre-3.8
    ``cpXYm``, or ``none``), ``cpXY-abi3`` for ``XY`` at or below it, and the generic
    ``pyX`` / ``pyXY`` with ABI ``none`` for ``XY`` at or below it. A debug (``cp313d``)
    or free-threaded (``cp313t``) ABI never fits the default build.
    """
    return any(_fits(tag, major, minor) for tag in tags)


def _fits(tag: WheelTag, major: int, minor: int) -> bool:
    match = _PYTHON_TAG.fullmatch(tag.python)
    if match is None or int(match["major"]) != major:
        return False
    if match["kind"] == "py":
        return tag.abi == "none" and (
            not match["minor"] or int(match["minor"]) <= minor
        )
    if not match["minor"]:
        return False
    tag_minor = int(match["minor"])
    if tag.abi == "abi3":
        return tag_minor <= minor
    return tag_minor == minor and tag.abi in {
        "none",
        f"cp{major}{minor}",
        f"cp{major}{minor}m",
    }
