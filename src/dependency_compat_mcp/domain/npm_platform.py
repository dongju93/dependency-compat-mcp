"""Whether an npm release's ``os``, ``cpu`` and ``libc`` fields admit a stated platform.

npm runs ``checkPlatform`` from npm-install-checks before it installs a release: each
field that the manifest lists must accept the platform, or npm stops with
``EBADPLATFORM`` (and skips the release when it is an optional dependency). This module
repeats that check for the platform a caller states, field by field:

* ``"any"`` alone accepts every value.
* A negated entry (``!win32``) rejects its value; if the field lists any plain entry, the
  value must be one of them.
* ``libc`` is detected only on Linux. On another stated ``os`` it has no value, and a
  manifest that lists ``libc`` at all is refused there, ``any`` included.

A field the manifest lists but the caller left out is open, unless another field already
refuses the platform; then the answer is a refusal whatever the open field holds.
"""

from collections.abc import Mapping, Sequence
from typing import Literal

__all__ = ["PlatformFit", "fit"]

type PlatformFit = Literal["installs", "refused"]


def fit(
    os: Sequence[str],
    cpu: Sequence[str],
    libc: Sequence[str],
    environment: Mapping[str, str],
) -> PlatformFit | None:
    """``refused`` when a listed field rejects the stated platform, ``installs`` when every
    listed field accepts it, and ``None`` when a listed field it needs is not stated."""
    stated_os = environment.get("os")
    stated_libc = environment.get("libc")
    if stated_libc is None and stated_os is not None and stated_os != "linux":
        # npm-install-checks reads no libc outside Linux; an empty value fails a
        # manifest that lists libc, even as "any".
        libc_value: str | None = ""
    else:
        libc_value = stated_libc
    open_field = False
    for entries, value in (
        (os, stated_os),
        (cpu, environment.get("cpu")),
        (libc, libc_value),
    ):
        if not entries:
            continue
        if value is None:
            open_field = True
        elif not _accepts(value, entries):
            return "refused"
    return None if open_field else "installs"


def _accepts(value: str, entries: Sequence[str]) -> bool:
    """npm-install-checks' ``checkList``, with an empty value failing every list."""
    if not value:
        return False
    if len(entries) == 1 and entries[0] == "any":
        return True
    negated = 0
    match = False
    for entry in entries:
        if entry.startswith("!"):
            negated += 1
            if value == entry[1:]:
                return False
        else:
            match = match or value == entry
    return match or negated == len(entries)
