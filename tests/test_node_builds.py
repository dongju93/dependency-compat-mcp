"""Reading nodejs.org's build list against the platform an npm install states."""

import pytest

from dependency_compat_mcp.domain.node_builds import has_build, render_builds

# Node.js 15.14.0's `files`, as the release index lists them.
NODE_15: frozenset[str] = frozenset(
    {
        "aix-ppc64",
        "headers",
        "linux-arm64",
        "linux-armv7l",
        "linux-ppc64le",
        "linux-s390x",
        "linux-x64",
        "osx-x64-pkg",
        "osx-x64-tar",
        "src",
        "win-x64-zip",
        "win-x86-zip",
    }
)


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"os": "darwin", "cpu": "arm64"}, False),
        ({"os": "darwin", "cpu": "x64"}, True),
        ({"os": "darwin"}, True),
        ({"os": "win32", "cpu": "arm64"}, False),
        ({"os": "win32", "cpu": "ia32"}, True),
        ({"os": "linux", "cpu": "arm"}, True),
        ({"os": "linux", "cpu": "ppc64"}, True),
        ({"os": "linux", "cpu": "x64", "libc": "musl"}, False),
        ({"os": "linux", "cpu": "x64", "libc": "glibc"}, True),
        ({"os": "freebsd", "cpu": "x64"}, False),
        ({"os": "linux", "cpu": "riscv64"}, False),
        ({"os": "darwin", "libc": "musl"}, True),
        ({"cpu": "arm64"}, None),
        ({}, None),
    ],
)
def test_a_stated_platform_is_read_against_the_build_list(
    environment: dict[str, str], expected: bool | None
) -> None:
    assert has_build(NODE_15, environment) is expected


def test_a_musl_build_counts_only_for_musl() -> None:
    files = frozenset({"linux-x64-musl"})

    assert has_build(files, {"os": "linux", "libc": "musl"}) is True
    assert has_build(files, {"os": "linux", "libc": "glibc"}) is False
    assert has_build(files, {"os": "linux"}) is True


def test_a_release_with_no_builds_is_left_open() -> None:
    assert has_build(frozenset({"src", "headers"}), {"os": "linux"}) is None


def test_the_build_list_renders_one_name_per_platform() -> None:
    assert render_builds(NODE_15 | {"linux-x64-musl"}) == (
        "aix-ppc64, linux-arm64, linux-armv7l, linux-ppc64le, linux-s390x, linux-x64, "
        "linux-x64-musl, osx-x64, win-x64, win-x86"
    )
