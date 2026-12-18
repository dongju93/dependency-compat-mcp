"""Which CPython versions a release's published wheels can be installed on.

``requires_python`` is what a release *declares*; the wheels it ships are what an installer
can actually pick without compiling anything. numpy 1.26.4 declares ``>=3.9`` yet publishes
no wheel for CPython 3.13, so ``pip install numpy==1.26.4`` there builds from the source
distribution - which needs a compiler and, for numpy 1.26, does not succeed. That fact does
not move a verdict about the declaration, but it is the first thing a caller acting on a
``supported`` would trip over, so it is reported next to it.

A wheel's file name carries interpreter, ABI and platform tags (PEP 427 / PEP 425). The
interpreter and ABI decide whether a wheel exists for a Python version; the platform tag is
read only when the caller's install environment names a platform (``sys_platform``, and
optionally ``platform_machine``), and then only to rule wheels out: an operating system or
architecture this module cannot map, or a macOS or glibc version it cannot see, leaves the
wheel counted as fitting, so a gap is never claimed on a guess.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

__all__ = [
    "IndexFile",
    "StatedPlatform",
    "WheelCoverage",
    "WheelTag",
    "cpython_coverage",
    "earliest_uploads",
    "fits_cpython",
    "parse_wheel_filename",
    "pip_pick",
    "stated_platform",
]

# `cp312`, `py3`, `py310`; anything else (`pp310`, `ip27`, `graalpy311`) is another
# interpreter and never satisfies CPython.
_PYTHON_TAG: Final = re.compile(r"(?P<kind>py|cp)(?P<major>\d)(?P<minor>\d*)")


@dataclass(frozen=True, slots=True)
class WheelTag:
    """One interpreter/ABI/platform triple a wheel declares, lower-cased.

    ``platform`` defaults to ``any``, the tag of a wheel that installs everywhere.
    """

    python: str
    abi: str
    platform: str = "any"


# `sys_platform` values whose wheel platform tags this module can read, with the
# `platform_system` value that names the same operating system.
_SYSTEMS: Final = {"linux": "Linux", "darwin": "Darwin", "win32": "Windows"}
# How a summary names each system.
_NAMES: Final = {"linux": "Linux", "darwin": "macOS", "win32": "Windows"}

# The architectures each `platform_machine` value can install wheels for. A value missing
# here is not mapped, and the platform is then matched by operating system alone.
# Linux: a 32-bit interpreter on a 64-bit kernel still reports the kernel's machine, and
# `packaging.tags` then offers the 32-bit tags, so those are accepted too.
_LINUX_ARCHES: Final = {
    "x86_64": ("x86_64", "i686"),
    "aarch64": ("aarch64", "armv8l", "armv7l"),
    "i686": ("i686",),
    "armv7l": ("armv7l",),
    "ppc64le": ("ppc64le",),
    "s390x": ("s390x",),
    "riscv64": ("riscv64",),
}
# macOS: the multi-architecture tags `packaging.tags` offers on each machine.
_DARWIN_ARCHES: Final = {
    "x86_64": ("x86_64", "intel", "fat64", "fat32", "universal2", "universal"),
    "arm64": ("arm64", "universal2"),
}
# Windows: `platform.machine()` names the OS, not the interpreter, and an ARM64 or AMD64
# machine can run a 32-bit or emulated interpreter, so their wheels are accepted too.
_WINDOWS_ARCHES: Final = {
    "amd64": ("win_amd64", "win32"),
    "arm64": ("win_arm64", "win_amd64", "win32"),
    "x86": ("win32",),
}


@dataclass(frozen=True, slots=True)
class StatedPlatform:
    """The operating system, and the machine if mapped, an install environment names."""

    system: str
    machine: str | None

    def render(self) -> str:
        """``Linux x86_64`` or ``Windows`` - for a summary sentence."""
        name = _NAMES[self.system]
        return name if self.machine is None else f"{name} {self.machine}"

    def accepts(self, platform: str) -> bool:
        """Whether pip on this platform could pick a wheel with ``platform`` as its tag.

        Generous by design: the macOS deployment target and the Linux libc and glibc
        version are not part of an environment, so any version is taken to fit.
        """
        if platform == "any":
            return True
        machine = None if self.machine is None else self.machine.lower()
        if self.system == "linux":
            if not platform.startswith(("manylinux", "musllinux", "linux_")):
                return False
            arches = _LINUX_ARCHES.get(machine or "")
            return arches is None or platform.endswith(
                tuple(f"_{arch}" for arch in arches)
            )
        if self.system == "darwin":
            if not platform.startswith("macosx_"):
                return False
            arches = _DARWIN_ARCHES.get(machine or "")
            # `macosx_{major}_{minor}_{arch}`; the arch itself may hold an underscore.
            return arches is None or platform.split("_", 3)[-1] in arches
        if not platform.startswith("win"):
            return False
        arches = _WINDOWS_ARCHES.get(machine or "")
        return platform in (arches or ("win32", "win_amd64", "win_arm64"))


def stated_platform(environment: dict[str, str]) -> StatedPlatform | None:
    """The platform an install environment names, or ``None`` when it names none this
    module can read (FreeBSD, Emscripten, iOS) or names two that disagree."""
    system = environment.get("sys_platform")
    named = environment.get("platform_system")
    if system is None:
        system = next((key for key, value in _SYSTEMS.items() if value == named), None)
    if system not in _SYSTEMS or (named is not None and named != _SYSTEMS[system]):
        return None
    machine = environment.get("platform_machine") or None
    arches = {"linux": _LINUX_ARCHES, "darwin": _DARWIN_ARCHES}.get(
        system, _WINDOWS_ARCHES
    )
    lookup = machine if system != "win32" or machine is None else machine.lower()
    return StatedPlatform(system=system, machine=machine if lookup in arches else None)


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
    """The interpreter/ABI/platform triples of one wheel file, or nothing if it is not a
    wheel.

    ``{name}-{version}(-{build})?-{python}-{abi}-{platform}.whl``; each part may be a
    compressed tag set such as ``py2.py3``, which expands to one triple per combination.
    """
    if not filename.lower().endswith(".whl"):
        return ()
    parts = filename[: -len(".whl")].split("-")
    if len(parts) not in (5, 6):
        return ()
    pythons, abis = parts[-3].lower().split("."), parts[-2].lower().split(".")
    platforms = parts[-1].lower().split(".")
    return tuple(
        WheelTag(python, abi, platform)
        for python in pythons
        for abi in abis
        for platform in platforms
    )


def fits_cpython(
    tags: Iterable[WheelTag],
    major: int,
    minor: int,
    platform: StatedPlatform | None = None,
) -> bool:
    """Whether pip on CPython ``major.minor`` (default build) would accept any of ``tags``,
    on ``platform`` when one is given and on any platform when it is not.

    Mirrors the tags ``packaging.tags`` generates for that interpreter: ``cpXY`` only for
    the exact version and only with the ABIs that build loads (``cpXY``, the pre-3.8
    ``cpXYm``, or ``none``), ``cpXY-abi3`` for ``XY`` at or below it, and the generic
    ``pyX`` / ``pyXY`` with ABI ``none`` for ``XY`` at or below it. A debug (``cp313d``)
    or free-threaded (``cp313t``) ABI never fits the default build.
    """
    return any(
        _fits(tag, major, minor)
        and (platform is None or platform.accepts(tag.platform))
        for tag in tags
    )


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


@dataclass(frozen=True, slots=True)
class IndexFile:
    """One file the JSON simple index lists for a project (PEP 691, PEP 700).

    ``version`` is the normalised version its wheel or sdist name carries. ``tags`` is
    ``None`` for a source distribution, which pip can try to build anywhere.
    ``requires_python`` is the file's ``requires-python`` verbatim, ``None`` when absent.
    """

    version: str
    uploaded: datetime | None
    requires_python: str | None
    yanked: bool
    tags: tuple[WheelTag, ...] | None


def earliest_uploads(files: Iterable[IndexFile]) -> Mapping[str, datetime]:
    """Each version's first upload: when the release itself appeared on the index."""
    earliest: dict[str, datetime] = {}
    for file in files:
        if file.uploaded is None:
            continue
        seen = earliest.get(file.version)
        if seen is None or file.uploaded < seen:
            earliest[file.version] = file.uploaded
    return earliest


def pip_pick(
    files: Iterable[IndexFile],
    python: Version,
    platform: StatedPlatform | None = None,
) -> str | None:
    """The release ``pip install <project>`` picks on CPython ``python``, or ``None``.

    pip's order: the newest final release with a file that is not yanked, whose
    ``requires-python`` admits the interpreter, and that it can install there - a source
    distribution, or a wheel :func:`fits_cpython` accepts on ``platform`` (any platform
    when it is ``None``). A ``requires-python`` pip could not read rules its file out, so a
    release is never named on a reading this module did not make. Pre-releases are left
    out, as pip leaves them out while any final release qualifies.
    """
    # pip checks Requires-Python against ``sys.version_info[:3]``, so 3.14.0rc1 counts
    # as 3.14.0 there.
    interpreter = Version(".".join(str(part) for part in (*python.release, 0, 0)[:3]))
    best: Version | None = None
    for file in files:
        if file.yanked:
            continue
        try:
            version = Version(file.version)
        except InvalidVersion:
            continue
        if version.is_prerelease or (best is not None and version <= best):
            continue
        if file.requires_python:
            try:
                admitted = SpecifierSet(file.requires_python).contains(
                    interpreter, prereleases=True
                )
            except InvalidSpecifier:
                continue
            if not admitted:
                continue
        if file.tags is not None and not fits_cpython(
            file.tags, python.major, python.minor, platform
        ):
            continue
        best = version
    return None if best is None else str(best)
