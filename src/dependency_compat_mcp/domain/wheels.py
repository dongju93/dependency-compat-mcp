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
    "WheelCoverage",
    "WheelTag",
    "cpython_coverage",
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


@dataclass(frozen=True, slots=True)
class WheelCoverage:
    """The CPython 3 minors a release's wheels are built for (default build only).

    ``minors`` are exact versions (``cp312-cp312``); ``from_minor`` is the floor of an
    open-ended tag (``cp39-abi3``, ``py310-none``) that also fits every later minor. A minor
    at or above ``from_minor`` is folded into it, so the two never overlap.
    """

    minors: tuple[int, ...]
    from_minor: int | None

    def render(self) -> str:
        """``3.9, 3.10`` or ``3.8, 3.10+`` - the form a notice's ``detail`` carries."""
        items = [f"3.{minor}" for minor in self.minors]
        if self.from_minor is not None:
            items.append(f"3.{self.from_minor}+")
        return ", ".join(items)


def cpython_coverage(tags: Iterable[WheelTag]) -> WheelCoverage | None:
    """Which CPython 3 versions ``tags`` are built for, or ``None`` when that says nothing.

    ``None`` covers a release with no CPython 3 wheel and a pure one (``py3-none``), whose
    wheel fits every CPython 3 and so leaves nothing to list. Tags for other interpreters
    and for debug or free-threaded ABIs are skipped, as :func:`fits_cpython` skips them.
    """
    exact: set[int] = set()
    floor: int | None = None
    for tag in tags:
        match = _PYTHON_TAG.fullmatch(tag.python)
        if match is None or match["major"] != "3":
            continue
        if not match["minor"]:
            if match["kind"] == "py" and tag.abi == "none":
                return None
            continue
        minor = int(match["minor"])
        if match["kind"] == "py":
            if tag.abi == "none":
                floor = minor if floor is None else min(floor, minor)
        elif tag.abi == "abi3":
            floor = minor if floor is None else min(floor, minor)
        elif tag.abi in {"none", f"cp3{minor}", f"cp3{minor}m"}:
            exact.add(minor)
    if not exact and floor is None:
        return None
    return WheelCoverage(
        minors=tuple(sorted(m for m in exact if floor is None or m < floor)),
        from_minor=floor,
    )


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
