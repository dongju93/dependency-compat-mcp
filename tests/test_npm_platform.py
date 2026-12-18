"""npm-install-checks' checkPlatform, repeated for a stated platform."""

import pytest

from dependency_compat_mcp.domain.npm_platform import PlatformFit, fit


@pytest.mark.parametrize(
    ("os", "cpu", "libc", "environment", "expected"),
    [
        # fsevents 2.3.3: macOS only.
        (("darwin",), (), (), {"os": "darwin"}, "installs"),
        (("darwin",), (), (), {"os": "linux"}, "refused"),
        (("darwin",), (), (), {"cpu": "x64"}, None),
        # @esbuild/linux-x64: both fields must fit; one refusal settles it.
        (("linux",), ("x64",), (), {"os": "linux", "cpu": "x64"}, "installs"),
        (("linux",), ("x64",), (), {"os": "linux"}, None),
        (("linux",), ("x64",), (), {"cpu": "arm64"}, "refused"),
        # Negations reject their value; a list of negations alone admits the rest.
        (("!win32",), (), (), {"os": "linux"}, "installs"),
        (("!win32",), (), (), {"os": "win32"}, "refused"),
        (("linux", "!linux"), (), (), {"os": "linux"}, "refused"),
        # "any" alone admits every value.
        (("any",), (), (), {"os": "aix"}, "installs"),
        # libc is read on Linux only; another os has none, which fails even "any".
        ((), (), ("musl",), {"os": "linux", "libc": "musl"}, "installs"),
        ((), (), ("musl",), {"os": "linux", "libc": "glibc"}, "refused"),
        ((), (), ("musl",), {"os": "linux"}, None),
        ((), (), ("any",), {"os": "darwin"}, "refused"),
        ((), (), ("musl",), {}, None),
        # A field the manifest leaves out restricts nothing.
        ((), (), (), {"os": "win32"}, "installs"),
    ],
)
def test_fit_follows_npm_install_checks(
    os: tuple[str, ...],
    cpu: tuple[str, ...],
    libc: tuple[str, ...],
    environment: dict[str, str],
    expected: PlatformFit | None,
) -> None:
    assert fit(os, cpu, libc, environment) == expected
