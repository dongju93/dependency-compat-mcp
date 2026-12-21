"""Whether nodejs.org publishes an official build of a Node.js release for a platform.

``https://nodejs.org/dist/index.json`` lists, per release, the ``files`` the project
builds: ``linux-x64``, ``osx-arm64-tar``, ``win-arm64-zip``, ``linux-x64-musl`` and so
on. A Node.js release with no entry for a platform has no official binary there: Node.js
16.0.0 is the first with ``osx-arm64-tar``, so 14.21.3 on an Apple Silicon Mac has to be
built from source or run under Rosetta. This module reads those names against the
platform an npm target's ``environment`` states, in npm's own vocabulary (Node's
``process.platform``, ``process.arch`` and ``glibc``/``musl``).

Only a stated ``os`` is judged; a platform without one is left open, because the build
list says nothing about a platform nobody named. ``headers`` and ``src`` are not builds.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

__all__ = ["NodeBuilds", "has_build", "render_builds"]

# npm `os` (Node's process.platform) -> the prefix nodejs.org gives its files.
_OS: Final[Mapping[str, str]] = {
    "linux": "linux",
    "darwin": "osx",
    "win32": "win",
    "aix": "aix",
    "sunos": "sunos",
}
# npm `cpu` (Node's process.arch) -> the architectures nodejs.org names for it.
_CPU: Final[Mapping[str, frozenset[str]]] = {
    "x64": frozenset({"x64"}),
    "arm64": frozenset({"arm64"}),
    "ia32": frozenset({"x86"}),
    "arm": frozenset({"armv6l", "armv7l"}),
    "ppc64": frozenset({"ppc64", "ppc64le"}),
    "s390x": frozenset({"s390x"}),
}
_NOT_BUILDS: Final = frozenset({"headers", "src"})


@dataclass(frozen=True, slots=True)
class NodeBuilds:
    """The ``files`` the Node.js release index lists for one release, and when it was read."""

    version: str
    files: frozenset[str]
    retrieved_at: datetime


def _platforms(files: Iterable[str]) -> set[tuple[str, str, str]]:
    """``osx-arm64-tar`` -> ``(osx, arm64, glibc)``; ``linux-x64-musl`` -> ``musl``."""
    platforms: set[tuple[str, str, str]] = set()
    for name in files:
        if name in _NOT_BUILDS:
            continue
        parts = name.split("-")
        if len(parts) < 2:
            continue
        libc = "musl" if "musl" in parts[2:] else "glibc"
        platforms.add((parts[0], parts[1], libc))
    return platforms


def has_build(files: frozenset[str], environment: Mapping[str, str]) -> bool | None:
    """``False`` when no listed build fits the stated platform, ``True`` when one does,
    and ``None`` when no ``os`` is stated or the release lists no builds at all."""
    stated_os = environment.get("os")
    platforms = _platforms(files)
    if stated_os is None or not platforms:
        return None
    prefix = _OS.get(stated_os)
    if prefix is None:
        return False
    stated_cpu = environment.get("cpu")
    arches = _CPU.get(stated_cpu, frozenset()) if stated_cpu is not None else None
    stated_libc = environment.get("libc") if stated_os == "linux" else None
    for os_name, arch, libc in platforms:
        if os_name != prefix:
            continue
        if arches is not None and arch not in arches:
            continue
        if stated_libc is not None and libc != stated_libc:
            continue
        return True
    return False


def render_builds(files: frozenset[str]) -> str:
    """``linux-arm64, linux-x64, osx-x64, win-x64``: the platforms with an official build."""
    rendered = sorted(
        {
            f"{os_name}-{arch}" + ("-musl" if libc == "musl" else "")
            for os_name, arch, libc in _platforms(files)
        }
    )
    return ", ".join(rendered)
