"""Wheel tags: which CPython versions a release's built files can be installed on."""

import pytest

from dependency_compat_mcp.domain.wheels import (
    WheelTag,
    fits_cpython,
    parse_wheel_filename,
)


def test_a_wheel_filename_expands_its_compressed_tag_sets() -> None:
    assert parse_wheel_filename("six-1.16.0-py2.py3-none-any.whl") == (
        WheelTag("py2", "none"),
        WheelTag("py3", "none"),
    )


def test_a_build_tag_does_not_shift_the_interpreter_tags() -> None:
    assert parse_wheel_filename("pkg-1.0-1-cp312-cp312-manylinux_2_17_x86_64.whl") == (
        WheelTag("cp312", "cp312"),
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
