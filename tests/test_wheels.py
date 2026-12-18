"""Wheel tags: which CPython versions a release's built files can be installed on."""

import pytest

from dependency_compat_mcp.domain.wheels import (
    StatedPlatform,
    WheelCoverage,
    WheelTag,
    cpython_coverage,
    fits_cpython,
    parse_wheel_filename,
    stated_platform,
)


def test_a_wheel_filename_expands_its_compressed_tag_sets() -> None:
    assert parse_wheel_filename("six-1.16.0-py2.py3-none-any.whl") == (
        WheelTag("py2", "none"),
        WheelTag("py3", "none"),
    )
    assert parse_wheel_filename(
        "pkg-1.0-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"
    ) == (
        WheelTag("cp312", "cp312", "manylinux_2_17_x86_64"),
        WheelTag("cp312", "cp312", "manylinux2014_x86_64"),
    )


def test_a_build_tag_does_not_shift_the_interpreter_tags() -> None:
    assert parse_wheel_filename("pkg-1.0-1-cp312-cp312-manylinux_2_17_x86_64.whl") == (
        WheelTag("cp312", "cp312", "manylinux_2_17_x86_64"),
    )


@pytest.mark.parametrize(
    "filename", ["numpy-1.26.4.tar.gz", "broken.whl", "a-b-c-d-e-f-g.whl"]
)
def test_anything_but_a_wheel_filename_has_no_tags(filename: str) -> None:
    assert parse_wheel_filename(filename) == ()


@pytest.mark.parametrize(
    ("tag", "fits"),
    [
        (WheelTag("cp313", "cp313"), True),
        (WheelTag("cp312", "cp312"), False),
        (WheelTag("cp314", "cp314"), False),
        (WheelTag("cp313", "cp313t"), False),
        # A debug build's ABI; the default interpreter cannot load it.
        (WheelTag("cp313", "cp313d"), False),
        (WheelTag("cp313", "none"), True),
        (WheelTag("cp39", "abi3"), True),
        (WheelTag("cp314", "abi3"), False),
        (WheelTag("py3", "none"), True),
        (WheelTag("py310", "none"), True),
        (WheelTag("py314", "none"), False),
        (WheelTag("py2", "none"), False),
        # packaging pairs the generic tags with ABI `none` only.
        (WheelTag("py3", "abi3"), False),
        (WheelTag("pp310", "pypy310_pp73"), False),
    ],
)
def test_which_tags_cpython_3_13_accepts(tag: WheelTag, fits: bool) -> None:
    assert fits_cpython([tag], 3, 13) is fits


def test_the_pre_3_8_m_abi_fits_its_own_version() -> None:
    assert fits_cpython([WheelTag("cp37", "cp37m")], 3, 7) is True
    assert fits_cpython([WheelTag("cp37", "cp37dm")], 3, 7) is False


def _tags(*pairs: str) -> tuple[WheelTag, ...]:
    return tuple(WheelTag(*pair.split("-")) for pair in pairs)


@pytest.mark.parametrize(
    ("tags", "coverage"),
    [
        (
            _tags("cp312-cp312", "cp311-cp311", "pp39-pypy39_pp73", "cp313-cp313t"),
            WheelCoverage(minors=(11, 12), from_minor=None),
        ),
        (_tags("cp37-cp37m", "cp39-abi3"), WheelCoverage(minors=(7,), from_minor=9)),
        (_tags("cp310-cp310", "cp38-abi3"), WheelCoverage(minors=(), from_minor=8)),
        (_tags("py310-none"), WheelCoverage(minors=(), from_minor=10)),
        (_tags("cp313-none"), WheelCoverage(minors=(13,), from_minor=None)),
    ],
)
def test_which_cpython_versions_the_wheels_cover(
    tags: tuple[WheelTag, ...], coverage: WheelCoverage
) -> None:
    assert cpython_coverage(tags) == coverage


@pytest.mark.parametrize(
    "tags",
    [
        (),
        _tags("py3-none"),
        _tags("cp312-cp312", "py3-none"),
        _tags("cp27-cp27mu", "pp310-pypy310_pp73", "cp313-cp313d"),
    ],
)
def test_pure_or_no_cpython_3_wheels_cover_nothing_to_list(
    tags: tuple[WheelTag, ...],
) -> None:
    assert cpython_coverage(tags) is None


def test_coverage_renders_open_ended_floors_with_a_plus() -> None:
    assert WheelCoverage(minors=(7,), from_minor=9).render() == "3.7, 3.9+"
    assert WheelCoverage(minors=(11, 12), from_minor=None).render() == "3.11, 3.12"


def _platform(**values: str) -> StatedPlatform:
    platform = stated_platform(values)
    assert platform is not None
    return platform


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"sys_platform": "linux"}, StatedPlatform("linux", None)),
        (
            {"sys_platform": "linux", "platform_machine": "aarch64"},
            StatedPlatform("linux", "aarch64"),
        ),
        ({"platform_system": "Darwin"}, StatedPlatform("darwin", None)),
        (
            {"sys_platform": "win32", "platform_machine": "AMD64"},
            StatedPlatform("win32", "AMD64"),
        ),
        # A machine with no mapping narrows nothing.
        (
            {"sys_platform": "linux", "platform_machine": "mips"},
            StatedPlatform("linux", None),
        ),
    ],
)
def test_the_stated_platform_is_read_from_the_environment(
    environment: dict[str, str], expected: StatedPlatform
) -> None:
    assert stated_platform(environment) == expected


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"sys_platform": "freebsd14"},
        {"sys_platform": "emscripten"},
        {"platform_system": "Java"},
        # Two values that disagree say nothing reliable.
        {"sys_platform": "linux", "platform_system": "Darwin"},
    ],
)
def test_an_unreadable_platform_narrows_nothing(environment: dict[str, str]) -> None:
    assert stated_platform(environment) is None


@pytest.mark.parametrize(
    ("platform", "tag", "accepted"),
    [
        (_platform(sys_platform="linux"), "manylinux_2_17_aarch64", True),
        (_platform(sys_platform="linux"), "musllinux_1_2_x86_64", True),
        (_platform(sys_platform="linux"), "macosx_11_0_arm64", False),
        (_platform(sys_platform="linux"), "any", True),
        (
            _platform(sys_platform="linux", platform_machine="x86_64"),
            "manylinux2014_aarch64",
            False,
        ),
        # A 32-bit interpreter on a 64-bit kernel reports the kernel's machine.
        (
            _platform(sys_platform="linux", platform_machine="x86_64"),
            "manylinux2014_i686",
            True,
        ),
        (
            _platform(sys_platform="darwin", platform_machine="arm64"),
            "macosx_10_9_universal2",
            True,
        ),
        (
            _platform(sys_platform="darwin", platform_machine="arm64"),
            "macosx_10_9_x86_64",
            False,
        ),
        (
            _platform(sys_platform="darwin", platform_machine="x86_64"),
            "macosx_14_0_x86_64",
            True,
        ),
        (_platform(sys_platform="win32"), "win_arm64", True),
        (_platform(sys_platform="win32"), "manylinux2014_x86_64", False),
        (
            _platform(sys_platform="win32", platform_machine="AMD64"),
            "win32",
            True,
        ),
        (
            _platform(sys_platform="win32", platform_machine="x86"),
            "win_amd64",
            False,
        ),
    ],
)
def test_a_platform_accepts_only_wheels_built_for_it(
    platform: StatedPlatform, tag: str, accepted: bool
) -> None:
    assert platform.accepts(tag) is accepted


def test_fits_cpython_narrows_to_the_stated_platform() -> None:
    tags = [WheelTag("cp312", "cp312", "manylinux_2_17_x86_64")]
    assert fits_cpython(tags, 3, 12) is True
    assert fits_cpython(tags, 3, 12, _platform(sys_platform="linux")) is True
    assert fits_cpython(tags, 3, 12, _platform(sys_platform="darwin")) is False
