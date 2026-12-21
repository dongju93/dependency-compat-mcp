"""End-to-end behaviour of the orchestration layer, without a socket.

These tests are the ones that would catch a seam splitting: the adapters, the decision
procedure and the assembler are each tested in isolation elsewhere, so what is left is
whether the *composition* still answers 04's question. Every case below is stated as a
caller-visible outcome - verdict, reason, direction, limitations - not as an internal call.
"""

import asyncio
import hashlib
from collections.abc import Mapping
from typing import Any, Final, override

import pytest

from dependency_compat_mcp.adapters.runtimes import (
    NODE_RELEASE_INDEX_URL,
    PYTHON_RELEASE_CYCLE_URL,
    PYTHON_RELEASE_INDEX_URL,
)
from dependency_compat_mcp.domain.targets import parse_target
from dependency_compat_mcp.infra.http import HttpFailed, HttpResult
from dependency_compat_mcp.service import CompatibilityService
from tests.conftest import (
    FakeFetcher,
    build_service,
    node_release_index,
    npm_manifest,
    npm_packument,
    npm_packument_url,
    npm_url,
    pypi_project,
    pypi_project_url,
    pypi_release,
    pypi_url,
    python_release_index,
)


class SlowFetcher(FakeFetcher):
    """A cancellable registry stub for the call-level budget contract."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = 0

    @override
    async def get_json(
        self, url: str, *, keep: frozenset[str] | None = None
    ) -> HttpResult:
        self.calls.append(url)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise AssertionError("the request budget did not cancel the registry lookup")


class StallingFetcher(FakeFetcher):
    """Hangs on the named URLs and answers every other one at once.

    :class:`SlowFetcher` stalls the whole request, so every lookup is unfinished when the
    budget expires. This one stalls a single document, which is the case where the server
    holds a completed answer it must not throw away with the cancelled task.
    """

    def __init__(self, stalled: set[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stalled = stalled
        self.cancelled = 0

    @override
    async def get_json(
        self, url: str, *, keep: frozenset[str] | None = None
    ) -> HttpResult:
        if url not in self.stalled:
            return await super().get_json(url)
        self.calls.append(url)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise AssertionError("the request budget did not cancel the stalled lookup")


def _check(
    service: CompatibilityService,
    subject: tuple[Any, ...],
    counterpart: tuple[Any, ...],
) -> dict[str, Any]:
    return asyncio.run(
        service.check_compatibility(parse_target(*subject), parse_target(*counterpart))
    ).model_dump(mode="json")


def _context(service: CompatibilityService, target: tuple[Any, ...]) -> dict[str, Any]:
    return asyncio.run(
        service.get_compatibility_context(parse_target(*target))
    ).model_dump(mode="json")


def _codes(result: dict[str, Any], key: str) -> list[str]:
    return [item["code"] for item in result[key]]


def _row(result: dict[str, Any], source: str) -> dict[str, Any]:
    """The single ``sources_checked`` row for ``source``."""
    rows = [check for check in result["sources_checked"] if check["source"] == source]
    assert len(rows) == 1, f"expected exactly one {source} row, got {rows}"
    return rows[0]


def _outcome(
    result: dict[str, Any], source: str, name: str | None = None
) -> str | None:
    """The outcome of one lookup, optionally narrowed to the target it was made for.

    Both sides of a same-registry comparison produce a row for the same source, so a test
    that means one of them has to say which.
    """
    for check in result["sources_checked"]:
        if check["source"] == source and (
            name is None or check["target"]["name"] == name
        ):
            return check["outcome"]
    return None


def _kinds(result: dict[str, Any]) -> list[str]:
    return [cause["kind"] for cause in result["decision_causes"]]


# --------------------------------------------------------------------------------------
# check_compatibility
# --------------------------------------------------------------------------------------


def test_closed_upper_bound_admitting_the_version_is_supported() -> None:
    """A declared ceiling means the author enumerated a range, so 3.13 was in scope."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10,<3.14"
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.2"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "supported"
    assert len(result["verdict_evidence_ids"]) >= 1
    assert set(result["verdict_evidence_ids"]) <= {e["id"] for e in result["evidence"]}
    assert result["relation"]["rule"] == "requires_python"
    assert result["relation"]["direction"] == "as_given"
    assert result["summary"].endswith(" Declared range: >=3.10,<3.14.")
    # Every source the answer rests on was read for this request, so an ordinary decided
    # verdict has nothing to disclaim.
    assert result["limitations"] == []


_NUMPY_1_26_FILES: Final = (
    ("numpy-1.26.4-cp312-cp312-manylinux_2_17_x86_64.whl", "bdist_wheel"),
    ("numpy-1.26.4-cp311-cp311-win_amd64.whl", "bdist_wheel"),
    ("numpy-1.26.4-pp39-pypy39_pp73-win_amd64.whl", "bdist_wheel"),
)


def test_no_wheel_for_the_runtime_is_noticed_next_to_the_verdict() -> None:
    """numpy 1.26.4 admits 3.13 by requires_python yet ships no wheel for it."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.14",
                files=(*_NUMPY_1_26_FILES, ("numpy-1.26.4.tar.gz", "sdist")),
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "numpy", "1.26.4"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "supported"
    (notice,) = result["notices"]
    assert notice["code"] == "no_wheel_for_runtime"
    (evidence,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert "CPython 3.13" in evidence["substantiates"]
    assert result["summary"].endswith(
        "None of pypi:numpy 1.26.4's wheels is built for runtime:python 3.13.0, "
        "so pip would build it from the source distribution."
    )


def _numpy_on_runtime(environment: dict[str, str]) -> dict[str, Any]:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.14",
                files=_NUMPY_1_26_FILES,
            )
        }
    )
    return asyncio.run(
        build_service(fetcher).check_compatibility(
            parse_target("pypi", "numpy", "1.26.4", None, environment),
            parse_target("runtime", "python", "3.12.0"),
        )
    ).model_dump(mode="json")


def test_no_wheel_for_the_runtime_on_the_stated_platform_is_noticed() -> None:
    """numpy here has a CPython 3.12 wheel for Linux x86_64 only, and no sdist."""
    result = _numpy_on_runtime({"sys_platform": "darwin", "platform_machine": "arm64"})

    assert result["verdict"] == "supported"
    (notice,) = result["notices"]
    assert notice["code"] == "no_distribution_for_runtime"
    (evidence,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert "CPython 3.12 on macOS arm64" in evidence["substantiates"]
    assert result["summary"].endswith(
        "None of pypi:numpy 1.26.4's wheels is built for runtime:python 3.12.0 on macOS "
        "arm64, and no source distribution is published, so pip cannot install it there."
    )


@pytest.mark.parametrize(
    "environment",
    [
        {},
        {"sys_platform": "linux"},
        {"platform_system": "Linux", "platform_machine": "x86_64"},
    ],
)
def test_a_wheel_for_the_runtime_on_the_stated_platform_adds_no_notice(
    environment: dict[str, str],
) -> None:
    assert _numpy_on_runtime(environment)["notices"] == []


def test_context_names_the_cpython_versions_the_wheels_cover() -> None:
    """numpy 1.26.4 ships CPython wheels for 3.11 and 3.12 here; PyPy is not CPython."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.14",
                files=(*_NUMPY_1_26_FILES, ("numpy-1.26.4.tar.gz", "sdist")),
            )
        }
    )
    result = _context(build_service(fetcher), ("pypi", "numpy", "1.26.4"))

    (notice,) = result["notices"]
    assert notice["code"] == "wheels_built_for_cpython"
    assert notice["detail"] == "3.11, 3.12"
    (evidence,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert "CPython 3.11, 3.12" in evidence["substantiates"]
    assert result["summary"].endswith(
        " Its wheels are built for CPython 3.11 and 3.12 on at least one platform; "
        "other CPython versions build it from the source distribution."
    )


def test_context_says_when_no_sdist_backs_the_other_versions() -> None:
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.7",
        files=(
            ("pkg-1.0-cp37-cp37m-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0-cp39-abi3-win_amd64.whl", "bdist_wheel"),
        ),
    )
    fetcher = FakeFetcher(payloads={pypi_url("pkg", "1.0"): payload})
    result = _context(build_service(fetcher), ("pypi", "pkg", "1.0"))

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("wheels_built_for_cpython_only", "3.7, 3.9+")
    ]
    assert result["summary"].endswith(
        " Its wheels are built for CPython 3.7, plus 3.9 and later on at least one "
        "platform, and no source distribution is published for other CPython versions."
    )


@pytest.mark.parametrize(
    "files",
    [
        (("pkg-1.0-py3-none-any.whl", "bdist_wheel"), ("pkg-1.0.tar.gz", "sdist")),
        (("pkg-1.0.tar.gz", "sdist"),),
    ],
)
def test_context_lists_no_versions_for_pure_or_source_only_releases(
    files: tuple[tuple[str, str], ...],
) -> None:
    payload = pypi_release("pkg", "1.0", requires_python=">=3.9", files=files)
    fetcher = FakeFetcher(payloads={pypi_url("pkg", "1.0"): payload})
    result = _context(build_service(fetcher), ("pypi", "pkg", "1.0"))

    assert result["notices"] == []
    assert "wheels" not in result["summary"]


def test_context_counts_a_yanked_sdist_as_a_source_to_build_from() -> None:
    """Same rule as the verdict path: an exact pin still builds from a yanked sdist."""
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9",
        files=(
            ("pkg-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0.tar.gz", "sdist"),
        ),
    )
    fetcher = FakeFetcher(
        payloads={pypi_url("pkg", "1.0"): _yank(payload, "pkg-1.0.tar.gz")}
    )
    result = _context(build_service(fetcher), ("pypi", "pkg", "1.0"))

    assert [n["code"] for n in result["notices"]] == ["wheels_built_for_cpython"]


def test_context_reports_wheels_for_a_release_that_declares_nothing() -> None:
    """No requires_python and no dependencies leave no constraint, but the files remain."""
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_dist=[],
        files=(("pkg-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel"),),
    )
    fetcher = FakeFetcher(payloads={pypi_url("pkg", "1.0"): payload})
    result = _context(build_service(fetcher), ("pypi", "pkg", "1.0"))

    (notice,) = result["notices"]
    assert (notice["code"], notice["detail"]) == (
        "wheels_built_for_cpython_only",
        "3.12",
    )
    assert [e["id"] for e in result["evidence"]] == notice["evidence_ids"]
    assert result["summary"].endswith(
        " Its wheels are built for CPython 3.12 on at least one platform, and no source "
        "distribution is published for other CPython versions."
    )


def test_context_leaves_yanked_wheels_out_of_the_list() -> None:
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9",
        files=(
            ("pkg-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0-cp313-cp313-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0.tar.gz", "sdist"),
        ),
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("pkg", "1.0"): _yank(payload, "pkg-1.0-cp313-cp313-win_amd64.whl")
        }
    )
    result = _context(build_service(fetcher), ("pypi", "pkg", "1.0"))

    assert [n["detail"] for n in result["notices"]] == ["3.12"]
    assert "CPython 3.12 on at least one platform" in result["summary"]


def test_no_wheel_and_no_sdist_means_nothing_to_install() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.14",
                files=_NUMPY_1_26_FILES,
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("runtime", "python", "3.13.0"),
        ("pypi", "numpy", "1.26.4"),
    )

    assert [n["code"] for n in result["notices"]] == ["no_distribution_for_runtime"]
    assert "pip cannot install it there" in result["summary"]


def _yank(payload: dict[str, Any], *filenames: str) -> dict[str, Any]:
    for entry in payload["urls"]:
        if entry.get("filename") in filenames:
            entry["yanked"] = True
    return payload


def _check_pkg_on_3_13(payload: dict[str, Any]) -> dict[str, Any]:
    fetcher = FakeFetcher(payloads={pypi_url("pkg", "1.0"): payload})
    return _check(
        build_service(fetcher), ("pypi", "pkg", "1.0"), ("runtime", "python", "3.13.0")
    )


def test_a_yanked_wheel_that_fits_still_installs_on_an_exact_pin() -> None:
    """pip uses yanked files for `==1.0` when every file that fits is yanked."""
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9,<3.14",
        files=(
            ("pkg-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0-cp313-cp313-win_amd64.whl", "bdist_wheel"),
        ),
    )
    result = _check_pkg_on_3_13(_yank(payload, "pkg-1.0-cp313-cp313-win_amd64.whl"))

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_a_live_sdist_outranks_a_yanked_wheel() -> None:
    """With a live sdist, not every fitting file is yanked, so pip builds from source."""
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9,<3.14",
        files=(
            ("pkg-1.0-cp313-cp313-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0.tar.gz", "sdist"),
        ),
    )
    result = _check_pkg_on_3_13(_yank(payload, "pkg-1.0-cp313-cp313-win_amd64.whl"))

    assert [n["code"] for n in result["notices"]] == ["no_wheel_for_runtime"]


def test_a_yanked_sdist_is_still_a_source_to_build_from() -> None:
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9,<3.14",
        files=(
            ("pkg-1.0-cp312-cp312-win_amd64.whl", "bdist_wheel"),
            ("pkg-1.0.tar.gz", "sdist"),
        ),
    )
    result = _check_pkg_on_3_13(_yank(payload, "pkg-1.0.tar.gz"))

    assert [n["code"] for n in result["notices"]] == ["no_wheel_for_runtime"]


def test_a_debug_abi_wheel_is_no_wheel_for_the_default_build() -> None:
    payload = pypi_release(
        "pkg",
        "1.0",
        requires_python=">=3.9,<3.14",
        files=(("pkg-1.0-cp313-cp313d-win_amd64.whl", "bdist_wheel"),),
    )
    result = _check_pkg_on_3_13(payload)

    assert [n["code"] for n in result["notices"]] == ["no_distribution_for_runtime"]


@pytest.mark.parametrize(
    "files",
    [
        (("numpy-2.1.0-cp313-cp313-win_amd64.whl", "bdist_wheel"),),
        (("pkg-1.0-cp39-abi3-manylinux_2_17_x86_64.whl", "bdist_wheel"),),
        (("pkg-1.0-py3-none-any.whl", "bdist_wheel"),),
        # A source-only release builds from source on every version alike.
        (("pkg-1.0.tar.gz", "sdist"),),
    ],
)
def test_a_fitting_wheel_or_no_wheel_at_all_adds_nothing(
    files: tuple[tuple[str, str], ...],
) -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("pkg", "1.0"): pypi_release(
                "pkg", "1.0", requires_python=">=3.9,<3.14", files=files
            )
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "pkg", "1.0"), ("runtime", "python", "3.13.0")
    )

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_an_excluded_runtime_gets_no_wheel_notice() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.13",
                files=_NUMPY_1_26_FILES,
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "numpy", "1.26.4"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unsupported"
    # No wheel notice: pip never reaches the files once Requires-Python excludes 3.13.
    assert [n["code"] for n in result["notices"]] == [
        "pip_skips_release",
        "newest_admitted",
    ]
    assert all(
        n["evidence_ids"] == result["verdict_evidence_ids"] for n in result["notices"]
    )
    assert result["summary"].endswith(
        " Declared range: >=3.9,<3.13. pip does not install pypi:numpy 1.26.4 on "
        "runtime:python 3.13.0: a pinned install finds no matching distribution, and an "
        "unpinned one picks another numpy release: the newest whose Requires-Python "
        "admits it and that has a file installable there, if any. The newest "
        "runtime:python release that pypi:numpy 1.26.4's range admits is 3.12.0."
    )


def test_an_excluded_runtime_names_the_release_pip_takes_instead() -> None:
    def listed(filename: str, requires_python: str) -> dict[str, object]:
        return {
            "filename": filename,
            "upload-time": "2024-02-05T00:00:00Z",
            "requires-python": requires_python,
        }

    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.13",
                files=_NUMPY_1_26_FILES,
            ),
            _status_url("numpy"): {
                "name": "numpy",
                "versions": ["1.26.4", "2.1.3", "2.2.0"],
                "files": [
                    listed("numpy-1.26.4-cp312-cp312-win_amd64.whl", ">=3.9,<3.13"),
                    listed("numpy-2.1.3-cp313-cp313-win_amd64.whl", ">=3.10"),
                    listed("numpy-2.2.0-cp313-cp313-win_amd64.whl", ">=3.10"),
                    {
                        "filename": "numpy-2.2.0.tar.gz",
                        "upload-time": "2024-12-08T00:00:00Z",
                        "requires-python": ">=3.10",
                        "yanked": True,
                    },
                ],
            },
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "numpy", "1.26.4"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unsupported"
    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("pip_skips_release", None),
        ("pip_picks_release", "2.2.0"),
        ("newest_admitted", "3.12.0"),
    ]
    assert (
        "if any. On PyPI's index now, that is pypi:numpy 2.2.0. The newest"
        in (result["summary"])
    )
    row = _row(result, "pypi_index_files")
    assert (row["role"], row["outcome"], row["required"]) == ("declaring", "ok", False)
    assert result["limitations"] == []


def test_a_platform_without_a_wheel_moves_the_pick_back() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy",
                "1.26.4",
                requires_python=">=3.9,<3.13",
                files=_NUMPY_1_26_FILES,
            ),
            _status_url("numpy"): {
                "name": "numpy",
                "files": [
                    {
                        "filename": "numpy-2.1.3-cp313-cp313-manylinux_2_17_x86_64.whl",
                        "requires-python": ">=3.10",
                    },
                    {
                        "filename": "numpy-2.2.0-cp313-cp313-win_amd64.whl",
                        "requires-python": ">=3.10",
                    },
                ],
            },
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "numpy", "1.26.4", None, {"sys_platform": "linux"}),
        ("runtime", "python", "3.13.0"),
    )

    notice = next(n for n in result["notices"] if n["code"] == "pip_picks_release")
    assert notice["detail"] == "2.1.3"


def test_an_unread_file_list_names_no_pick() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.26.4"): pypi_release(
                "numpy", "1.26.4", requires_python=">=3.9,<3.13"
            ),
        },
        failures={_status_url("numpy"): "response_too_large"},
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "numpy", "1.26.4"),
        ("runtime", "python", "3.13.0"),
    )

    assert "pip_picks_release" not in [n["code"] for n in result["notices"]]
    assert _row(result, "pypi_index_files")["outcome"] == "failed"


def test_the_pip_fallback_is_noted_with_the_runtime_given_first() -> None:
    """The note follows the relation, not the argument order."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "4.0"): pypi_release(
                "Django", "4.0", requires_python=">=3.8,<3.12"
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("runtime", "python", "3.13.0"),
        ("pypi", "django", "4.0"),
    )

    assert result["verdict"] == "unsupported"
    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("pip_skips_release", None),
        ("newest_admitted", "3.11.0"),
    ]
    assert "picks another django release" in result["summary"]


def test_a_rejected_release_names_the_newest_the_closed_range_admits() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.1.4"): pypi_release(
                "Django", "5.1.4", requires_dist=["asgiref<4,>=3.8.1"]
            ),
            pypi_url("asgiref", "3.6.0"): pypi_release("asgiref", "3.6.0"),
            pypi_url("asgiref", "3.8.1"): pypi_release("asgiref", "3.8.1"),
            _status_url("asgiref"): {
                "name": "asgiref",
                "versions": ["3.6.0", "3.8.1", "3.9.0rc1", "4.0.0"],
            },
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.4"),
        ("pypi", "asgiref", "3.6.0"),
    )

    assert result["verdict"] == "unsupported"
    notice = next(n for n in result["notices"] if n["code"] == "newest_admitted")
    assert notice["detail"] == "3.8.1"
    assert notice["evidence_ids"] == result["verdict_evidence_ids"]
    assert result["summary"].endswith(
        " The newest pypi:asgiref release that pypi:django 5.1.4's range admits is "
        "3.8.1."
    )
    # A closed range settles it without dates, so the file list is not read.
    assert all(c["source"] != "pypi_index_files" for c in result["sources_checked"])


def _asgiref_fetcher(**candidates: dict[str, object]) -> FakeFetcher:
    return FakeFetcher(
        payloads={
            pypi_url("django", "5.1.4"): pypi_release(
                "Django", "5.1.4", requires_dist=["asgiref<4,>=3.8.1"]
            ),
            pypi_url("asgiref", "3.6.0"): pypi_release("asgiref", "3.6.0"),
            _status_url("asgiref"): {
                "name": "asgiref",
                "versions": ["3.6.0", "3.8.1", "3.9.0", "3.9.1", "4.0.0"],
            },
            **{
                pypi_url("asgiref", version.replace("_", ".")[1:]): payload
                for version, payload in candidates.items()
            },
        }
    )


def test_a_yanked_release_gives_way_to_the_next_admitted_one() -> None:
    """pip passes over a yanked release, so the pointer does too."""
    fetcher = _asgiref_fetcher(
        v3_9_1=pypi_release("asgiref", "3.9.1", yanked=True),
        v3_9_0=pypi_release("asgiref", "3.9.0"),
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.4"),
        ("pypi", "asgiref", "3.6.0"),
    )

    assert ("newest_admitted", "3.9.0") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]
    rows = [
        (c["target"]["version"], c["outcome"], c["required"])
        for c in result["sources_checked"]
        if c["source"] == "pypi_json" and c["role"] == "declared_about"
    ]
    # Rows come out in a fixed order, not the order they were read in.
    assert sorted(rows) == [
        ("3.6.0", "ok", True),
        ("3.9.0", "ok", False),
        ("3.9.1", "ok", False),
    ]
    assert result["limitations"] == []


def test_an_unreadable_candidate_is_still_named() -> None:
    """The check only prefers a clean release; it never takes the pointer away."""
    fetcher = _asgiref_fetcher()
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.4"),
        ("pypi", "asgiref", "3.6.0"),
    )

    assert result["verdict"] == "unsupported"
    assert ("newest_admitted", "3.9.1") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]
    row = next(
        c
        for c in result["sources_checked"]
        if c["source"] == "pypi_json" and c["target"]["version"] == "3.9.1"
    )
    assert (row["outcome"], row["required"]) == ("not_found", False)


def test_the_newest_is_named_when_no_checked_candidate_is_clean() -> None:
    fetcher = _asgiref_fetcher(
        v3_9_1=pypi_release("asgiref", "3.9.1", yanked=True),
        v3_9_0=pypi_release("asgiref", "3.9.0", yanked=True),
        v3_8_1=pypi_release("asgiref", "3.8.1", yanked=True),
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.4"),
        ("pypi", "asgiref", "3.6.0"),
    )

    assert ("newest_admitted", "3.9.1") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]
    # No more than three release documents are read for the pointer.
    assert (
        sum(
            1
            for c in result["sources_checked"]
            if c["source"] == "pypi_json" and not c["required"]
        )
        == 3
    )


def test_a_deprecated_npm_release_gives_way_to_the_next_admitted_one() -> None:
    deprecated = npm_manifest("react", "18.3.1")
    deprecated["deprecated"] = "Use 18.3.0."
    fetcher = FakeFetcher(
        payloads={
            npm_url("react-dom", "18.3.1"): npm_manifest(
                "react-dom", "18.3.1", peer_dependencies={"react": "^18.0.0"}
            ),
            npm_url("react", "17.0.2"): npm_manifest("react", "17.0.2"),
            npm_url("react", "18.3.1"): deprecated,
            npm_url("react", "18.3.0"): npm_manifest("react", "18.3.0"),
            npm_packument_url("react"): npm_packument(
                "react",
                {
                    "17.0.2": "2021-03-22T00:00:00.000Z",
                    "18.3.0": "2024-04-25T00:00:00.000Z",
                    "18.3.1": "2024-04-26T00:00:00.000Z",
                },
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react-dom", "18.3.1"),
        ("npm", "react", "17.0.2"),
    )

    assert ("newest_admitted", "18.3.0") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]


def _numpy_index(**extra: object) -> dict[str, object]:
    return {
        "name": "numpy",
        "versions": ["1.21.0", "1.26.4", "2.5.5"],
        **extra,
    }


def _open_range_fetcher(index: dict[str, object]) -> FakeFetcher:
    return FakeFetcher(
        payloads={
            # Uploaded 2024-04-08, by the fixture's default.
            pypi_url("pandas", "2.2.3"): pypi_release(
                "pandas", "2.2.3", requires_dist=["numpy>=1.26.0"]
            ),
            pypi_url("numpy", "1.21.0"): pypi_release("numpy", "1.21.0"),
            pypi_url("numpy", "1.26.4"): pypi_release("numpy", "1.26.4"),
            _status_url("numpy"): index,
        }
    )


def test_an_open_pypi_range_counts_releases_uploaded_before_the_declaring_one() -> None:
    """The index's file list dates each version; 2.5.5 came after pandas 2.2.3."""
    index = _numpy_index(
        files=[
            {
                "filename": "numpy-1.26.4.tar.gz",
                "upload-time": "2024-02-05T00:00:00Z",
            },
            {
                "filename": "numpy-1.26.4-cp312-cp312-win_amd64.whl",
                "upload-time": "2024-02-06T00:00:00Z",
            },
            {
                "filename": "numpy-2.5.5.tar.gz",
                "upload-time": "2025-06-01T00:00:00Z",
            },
        ]
    )
    result = _check(
        build_service(_open_range_fetcher(index)),
        ("pypi", "pandas", "2.2.3"),
        ("pypi", "numpy", "1.21.0"),
    )

    assert result["verdict"] == "unsupported"
    notice = next(n for n in result["notices"] if n["code"] == "newest_admitted")
    assert notice["detail"] == "1.26.4"
    assert {
        "role": "declared_about",
        "outcome": "ok",
        "required": False,
    }.items() <= _row(result, "pypi_index_files").items()


def test_an_open_range_names_no_release_it_cannot_date() -> None:
    """Without the file list, an open range could point past its author."""
    result = _check(
        build_service(_open_range_fetcher(_numpy_index())),
        ("pypi", "pandas", "2.2.3"),
        ("pypi", "numpy", "1.21.0"),
    )

    assert result["verdict"] == "unsupported"
    assert all(n["code"] != "newest_admitted" for n in result["notices"])
    row = _row(result, "pypi_index_files")
    assert (row["outcome"], row["detail"]) == ("failed", "invalid_document")


def test_a_rejected_npm_peer_names_the_newest_release_from_the_packument() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react-dom", "18.3.1"): npm_manifest(
                "react-dom", "18.3.1", peer_dependencies={"react": "^18.3.1"}
            ),
            npm_url("react", "17.0.2"): npm_manifest("react", "17.0.2"),
            npm_url("react", "18.3.1"): npm_manifest("react", "18.3.1"),
            npm_packument_url("react"): npm_packument(
                "react",
                {
                    "17.0.2": "2021-03-22T00:00:00.000Z",
                    "18.3.1": "2024-04-26T00:00:00.000Z",
                    "19.0.0": "2024-12-05T00:00:00.000Z",
                },
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react-dom", "18.3.1"),
        ("npm", "react", "17.0.2"),
    )

    assert result["verdict"] == "unsupported"
    assert ("newest_admitted", "18.3.1") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]
    assert {
        "source": "npm_publish_time",
        "outcome": "ok",
        "required": False,
    }.items() <= next(
        row for row in result["sources_checked"] if row["source"] == "npm_publish_time"
    ).items()


def test_a_suggested_release_satisfies_every_range_not_only_the_broken_one() -> None:
    """1.0 breaks only `>=2`; 3.0 would still break `<3`, which 1.0 satisfies."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=["child>=2", "child<3"]
            ),
            pypi_url("child", "1.0"): pypi_release("child", "1.0"),
            pypi_url("child", "2.9"): pypi_release("child", "2.9"),
            _status_url("child"): {
                "name": "child",
                "versions": ["1.0", "2.0", "2.9", "3.0"],
            },
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "child", "1.0")
    )

    assert result["verdict"] == "unsupported"
    notice = next(n for n in result["notices"] if n["code"] == "newest_admitted")
    assert notice["detail"] == "2.9"
    assert len(notice["evidence_ids"]) == 2


def test_an_open_npm_range_counts_releases_out_before_the_declaring_one() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"child": ">=2.0.0"}
            ),
            npm_url("child", "1.0.0"): npm_manifest("child", "1.0.0"),
            npm_url("child", "2.1.0"): npm_manifest("child", "2.1.0"),
            npm_packument_url("app"): npm_packument(
                "app", {"1.0.0": "2023-01-01T00:00:00.000Z"}
            ),
            npm_packument_url("child"): npm_packument(
                "child",
                {
                    "1.0.0": "2020-01-01T00:00:00.000Z",
                    "2.1.0": "2022-01-01T00:00:00.000Z",
                    "3.0.0": "2024-01-01T00:00:00.000Z",
                },
            ),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "child", "1.0.0")
    )

    assert result["verdict"] == "unsupported"
    assert ("newest_admitted", "2.1.0") in [
        (n["code"], n["detail"]) for n in result["notices"]
    ]
    assert {
        (row["source"], row["role"])
        for row in result["sources_checked"]
        if not row["required"]
    } >= {("npm_publish_time", "declaring"), ("npm_publish_time", "declared_about")}


def test_an_open_runtime_range_names_no_release() -> None:
    """Whether a runtime release is supported also turns on its lifecycle."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_python=">=3.11")
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("runtime", "python", "3.8.0")
    )

    assert result["verdict"] == "unsupported"
    assert all(n["code"] != "newest_admitted" for n in result["notices"])


def test_a_violated_installation_gate_is_unsupported() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "4.0"): pypi_release(
                "Django", "4.0", requires_python=">=3.8,<3.12"
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "4.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unsupported"
    gate = next(
        e for e in result["evidence"] if e["id"] in result["verdict_evidence_ids"]
    )
    # 04: the caller must not have to re-parse the applied range out of English.
    assert gate["expression"] == ">=3.8,<3.12"
    assert gate["scheme"] == "pep440"


def test_an_open_ceiling_on_a_later_runtime_is_unknown_not_supported() -> None:
    """Installable is not the same as supported, and the response says which one it is."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): pypi_release(
                "example-pkg",
                "1.0",
                requires_python=">=3.10",
                classifiers=["Programming Language :: Python :: 3.12"],
                uploaded="2023-01-01T00:00:00.000000Z",
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert _kinds(result) == ["open_upper_bound"]
    # The cause cites the gate itself, so the caller can read the open range it names.
    assert result["decision_causes"][0]["evidence_ids"] == ["evidence-1"]
    assert result["decision_causes"][0]["next_actions"] == [
        "check_newer_declaring_release"
    ]
    # The gate is still returned: "it installs" is exactly the fact the caller needs.
    assert any(e.get("expression") == ">=3.10" for e in result["evidence"])
    classifier = next(
        e for e in result["evidence"] if e["source_type"] == "registry_classifier"
    )
    # A missing 3.13 classifier is not negative evidence and must not become causal.
    assert classifier["id"] not in result["decision_causes"][0]["evidence_ids"]
    assert "verdict_evidence_ids" not in result


def _open_ceiling_fetcher(**extra: object) -> FakeFetcher:
    return FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): pypi_release(
                "example-pkg",
                "1.0",
                requires_python=">=3.10",
                uploaded="2023-01-01T00:00:00.000000Z",
            ),
            **extra,
        }
    )


def test_an_open_ceiling_names_the_newer_declaring_release_to_ask_about() -> None:
    fetcher = _open_ceiling_fetcher(
        **{pypi_project_url("example-pkg"): pypi_project("example-pkg", "2.0")}
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    cause = result["decision_causes"][0]
    assert cause["kind"] == "open_upper_bound"
    assert cause["next_actions"] == ["check_newer_declaring_release"]
    assert cause["latest_declaring_version"] == "2.0"
    row = _row(result, "pypi_latest")
    assert (row["outcome"], row["required"], row["role"]) == ("ok", False, "declaring")
    assert "latest release" not in result["summary"]


def test_pypi_latest_alone_never_withdraws_the_action() -> None:
    """PyPI's latest skips pre-releases, so it cannot prove no newer release exists."""
    fetcher = _open_ceiling_fetcher(
        **{pypi_project_url("example-pkg"): pypi_project("Example_Pkg", "1.0")}
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unknown"
    cause = result["decision_causes"][0]
    assert cause["next_actions"] == ["check_newer_declaring_release"]
    assert cause["latest_declaring_version"] == "1.0"
    assert "latest release" not in result["summary"]


@pytest.mark.parametrize(
    ("extra", "detail"),
    [
        pytest.param({}, "not_found", id="no-project"),
        pytest.param(
            {pypi_project_url("example-pkg"): pypi_project("other-pkg", "2.0")},
            "invalid_document",
            id="another-project",
        ),
        pytest.param(
            {pypi_project_url("example-pkg"): {"info": {"name": "example-pkg"}}},
            "invalid_document",
            id="no-version",
        ),
    ],
)
def test_an_unread_latest_release_keeps_the_action_and_says_why(
    extra: dict[str, object], detail: str
) -> None:
    result = _check(
        build_service(_open_ceiling_fetcher(**extra)),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    cause = result["decision_causes"][0]
    assert cause["next_actions"] == ["check_newer_declaring_release"]
    assert "latest_declaring_version" not in cause or (
        cause["latest_declaring_version"] is None
    )
    row = _row(result, "pypi_latest")
    assert (row["outcome"], row["required"], row["detail"]) == (
        "failed",
        False,
        detail,
    )
    # Reported like every other optional source that could not be read.
    assert "source_unavailable" in _codes(result, "limitations")


def test_a_read_latest_release_adds_no_limitation() -> None:
    fetcher = _open_ceiling_fetcher(
        **{pypi_project_url("example-pkg"): pypi_project("example-pkg", "2.0")}
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert "source_unavailable" not in _codes(result, "limitations")


def test_the_latest_release_is_only_read_for_an_open_upper_bound() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): pypi_release(
                "example-pkg", "1.0", requires_python=">=3.10,<3.14"
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "supported"
    assert pypi_project_url("example-pkg") not in fetcher.calls
    assert all(row["source"] != "pypi_latest" for row in result["sources_checked"])


def test_classifiers_alone_never_produce_supported() -> None:
    """03's absolute rule 3, observed from outside: tier C corroborates, it never decides."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): pypi_release(
                "example-pkg",
                "1.0",
                requires_python=None,
                classifiers=[
                    "Programming Language :: Python :: 3",
                    "Programming Language :: Python :: 3.13",
                ],
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unknown"
    assert _kinds(result) == ["tier_c_only"]


def test_a_reversed_question_is_answered_and_says_so() -> None:
    """ "Does Python 3.13 run Django 5.2?" is the same question with the arguments swapped.

    The rule is `canonicalizable`, so the server answers it - and reports `reversed` plus
    the real declaring side, which is the only way the caller can notice the swap.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10,<3.14"
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("runtime", "python", "3.13.0"),
        ("pypi", "django", "5.2"),
    )

    assert result["verdict"] == "supported"
    assert result["relation"]["direction"] == "reversed"
    assert result["relation"]["declaring"]["name"] == "django"
    assert result["subject"]["namespace"] == "runtime"


def _requirement_check(requirement: str, version: str) -> dict[str, Any]:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=[requirement]
            ),
            pypi_url("library", version): pypi_release(
                "library", version, requires_dist=[]
            ),
        }
    )
    return _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", version)
    )


def test_an_excluding_requirement_is_a_conflict_pip_refuses() -> None:
    """One environment holds one copy, so there is no nested copy to fall back on."""
    result = _requirement_check("library<2.1,>=1.26", "2.1")

    assert result["verdict"] == "unsupported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_resolution_conflict"
    assert notice["evidence_ids"] == result["verdict_evidence_ids"]
    assert result["summary"].endswith(
        " Declared range: <2.1,>=1.26. A Python environment holds one copy of library, "
        "so pip and uv cannot install pypi:app 1.0 together with pypi:library 2.1; pip "
        "20.3 and later stop with ResolutionImpossible."
    )


def test_a_satisfied_requirement_gets_no_resolution_conflict_notice() -> None:
    result = _requirement_check("library<2.1,>=1.26", "2.0")

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_a_conditional_exclusion_gets_no_resolution_conflict_notice() -> None:
    """Under an extra the requirement may never apply, so nothing is refused yet."""
    result = _requirement_check('library<2.1; extra == "fast"', "2.1")

    assert result["verdict"] == "unknown"
    assert all(
        notice["code"] != "counterpart_resolution_conflict"
        for notice in result["notices"]
    )


def test_a_directional_rule_is_never_flipped() -> None:
    """`A -> B` and `B -> A` read different declarations and may disagree."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=["library>=2.0"]
            ),
            # An empty list, not `null`: only a recorded dependency list can show that
            # `library` declares nothing about `app`.
            pypi_url("library", "2.5"): pypi_release(
                "library", "2.5", requires_dist=[]
            ),
        }
    )
    service = build_service(fetcher)

    forward = _check(service, ("pypi", "app", "1.0"), ("pypi", "library", "2.5"))
    backward = _check(service, ("pypi", "library", "2.5"), ("pypi", "app", "1.0"))

    assert forward["relation"]["direction"] == "as_given"
    assert forward["relation"]["declaring"]["name"] == "app"
    assert forward["verdict"] == "supported"

    assert backward["relation"]["direction"] == "as_given"
    assert backward["relation"]["declaring"]["name"] == "library"
    assert backward["verdict"] == "unknown"
    # "these two are unrelated" is a different answer from "we found nothing".
    assert backward["reason"] == "no_declared_relationship"
    # The flipped declaration is pointed at, never evaluated: the verdict stays open.
    (notice,) = backward["notices"]
    assert notice["code"] == "counterpart_declares_subject"
    (evidence,) = backward["evidence"]
    assert notice["evidence_ids"] == [evidence["id"]]
    assert evidence["expression"] == ">=2.0"
    assert backward["summary"].endswith(
        "pypi:app 1.0 does declare a requirement on pypi:library 2.5; swap the two "
        "arguments to have that declaration evaluated."
    )
    assert forward["notices"] == []


def _setuptools_fetcher() -> FakeFetcher:
    return FakeFetcher(
        payloads={
            pypi_url("pip", "24.3.1"): pypi_release("pip", "24.3.1", requires_dist=[]),
            pypi_url("setuptools", "75.6.0"): pypi_release(
                "setuptools", "75.6.0", requires_dist=['pip>=19.1; extra == "test"']
            ),
        }
    )


def test_a_conditional_reverse_declaration_carries_its_marker() -> None:
    """setuptools 75.6.0 names pip only for its test extra."""
    result = _check(
        build_service(_setuptools_fetcher()),
        ("pypi", "pip", "24.3.1"),
        ("pypi", "setuptools", "75.6.0"),
    )

    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_declares_subject"
    assert notice["detail"] == 'extra == "test"'
    assert result["summary"].endswith(
        " pypi:setuptools 75.6.0 does declare a requirement on pypi:pip 24.3.1, but "
        'only where extra == "test" holds; swap the two arguments and state the '
        "extras or environment it reads to have that declaration evaluated."
    )


def test_a_reverse_declaration_the_stated_extras_settle_is_unconditional() -> None:
    result = _check(
        build_service(_setuptools_fetcher()),
        ("pypi", "pip", "24.3.1"),
        ("pypi", "setuptools", "75.6.0", ["test"]),
    )

    (notice,) = result["notices"]
    assert notice["detail"] is None
    assert result["summary"].endswith("to have that declaration evaluated.")
    assert "only where" not in result["summary"]


def test_no_pointer_to_a_reverse_declaration_the_stated_extras_rule_out() -> None:
    result = _check(
        build_service(_setuptools_fetcher()),
        ("pypi", "pip", "24.3.1"),
        ("pypi", "setuptools", "75.6.0", []),
    )

    assert result["reason"] == "no_declared_relationship"
    assert result["notices"] == []


def test_a_peer_declared_only_by_the_counterpart_is_pointed_at() -> None:
    """react declares nothing about react-dom; react-dom names react as a peer."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "18.3.1"): npm_manifest(
                "react", "18.3.1", dependencies={"loose-envify": "^1.1.0"}
            ),
            npm_url("react-dom", "18.3.1"): npm_manifest(
                "react-dom", "18.3.1", peer_dependencies={"react": "^18.3.1"}
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "18.3.1"),
        ("npm", "react-dom", "18.3.1"),
    )
    assert result["verdict"] == "unknown"
    assert result["reason"] == "no_declared_relationship"
    assert [n["code"] for n in result["notices"]] == ["counterpart_declares_subject"]
    (evidence,) = result["evidence"]
    assert evidence["substantiates"].startswith("react-dom 18.3.1 declares")
    assert "swap the two arguments" in result["summary"]


_CLIUI_DEPENDENCIES: Final = {
    "string-width": "^5.1.2",
    "string-width-cjs": "npm:string-width@^4.2.0",
    "strip-ansi-cjs": "npm:strip-ansi@^6.0.1",
}


def test_an_aliased_copy_of_the_counterpart_is_noticed_beside_the_gate() -> None:
    """@isaacs/cliui requires string-width ^5 and installs 4.x as string-width-cjs."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("@isaacs/cliui", "8.0.2"): npm_manifest(
                "@isaacs/cliui", "8.0.2", dependencies=_CLIUI_DEPENDENCIES
            ),
            npm_url("string-width", "4.2.3"): npm_manifest("string-width", "4.2.3"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "@isaacs/cliui", "8.0.2"),
        ("npm", "string-width", "4.2.3"),
    )

    assert result["verdict"] == "unsupported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_installed_under_alias"
    (aliased,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert 'dependencies["string-width-cjs"]' in aliased["substantiates"]
    assert len(result["evidence"]) == 2
    assert result["summary"].endswith(
        " npm:@isaacs/cliui 8.0.2 also installs a separate copy of string-width under an "
        "alias; the package reaches that copy only by the alias, so it does not answer "
        "this check."
    )


def test_an_optional_peer_without_a_range_is_noticed_on_no_relationship() -> None:
    """typescript-eslint 8.15.0 lists typescript in peerDependenciesMeta only."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("typescript-eslint", "8.15.0"): npm_manifest(
                "typescript-eslint",
                "8.15.0",
                peer_dependencies={"eslint": "^8.57.0 || ^9.0.0"},
                optional_peers=("typescript",),
            ),
            npm_url("typescript", "5.7.2"): npm_manifest("typescript", "5.7.2"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "typescript-eslint", "8.15.0"),
        ("npm", "typescript", "5.7.2"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "no_declared_relationship"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_optional_peer_without_range"
    (evidence,) = result["evidence"]
    assert evidence["id"] in notice["evidence_ids"]
    assert "peerDependenciesMeta" in evidence["substantiates"]
    assert result["summary"].endswith(
        " npm:typescript-eslint 8.15.0 marks typescript as an optional peer in "
        "peerDependenciesMeta but gives it no range in peerDependencies, so npm checks "
        "no version of it."
    )


def test_a_dev_dependency_is_noticed_on_no_relationship() -> None:
    """express 4.21.0 lists mocha only in devDependencies."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("express", "4.21.0"): npm_manifest(
                "express",
                "4.21.0",
                dependencies={"debug": "2.6.9"},
                dev_dependencies={"mocha": "10.2.0"},
            ),
            npm_url("mocha", "10.7.3"): npm_manifest("mocha", "10.7.3"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "express", "4.21.0"),
        ("npm", "mocha", "10.7.3"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "no_declared_relationship"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_dev_dependency"
    assert notice["detail"] == "10.2.0"
    (evidence,) = result["evidence"]
    assert notice["evidence_ids"] == [evidence["id"]]
    assert evidence["substantiates"].endswith(
        'lists "mocha" in devDependencies as "10.2.0".'
    )
    assert result["summary"].endswith(
        " npm:express 4.21.0 lists mocha in devDependencies, which npm installs only "
        "when npm:express 4.21.0 itself is the project being installed, never for a "
        "project that depends on it, so its range there is not a requirement."
    )


def test_a_peer_with_a_dev_copy_is_judged_on_the_peer_alone() -> None:
    """eslint-plugin-react lists eslint as a peer and a dev dependency; the peer decides."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("eslint-plugin-react", "7.37.2"): npm_manifest(
                "eslint-plugin-react",
                "7.37.2",
                peer_dependencies={"eslint": "^8 || ^9.7"},
                dev_dependencies={"eslint": "^8.57.0"},
            ),
            npm_url("eslint", "9.17.0"): npm_manifest("eslint", "9.17.0"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "eslint-plugin-react", "7.37.2"),
        ("npm", "eslint", "9.17.0"),
    )

    assert result["verdict"] == "supported"
    assert result["notices"] == []
    assert "devDependencies" not in result["summary"]
    assert all(
        "devDependencies" not in item["substantiates"] for item in result["evidence"]
    )


def test_a_ranged_declaration_leaves_no_optional_peer_notice() -> None:
    """A real gate decides; the meta-only mention adds nothing to a decided verdict."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("typescript-eslint", "8.15.0"): npm_manifest(
                "typescript-eslint",
                "8.15.0",
                dependencies={"typescript": ">=4.8.4 <5.8.0"},
                optional_peers=("typescript",),
            ),
            npm_url("typescript", "5.7.2"): npm_manifest("typescript", "5.7.2"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "typescript-eslint", "8.15.0"),
        ("npm", "typescript", "5.7.2"),
    )

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_an_empty_npm_range_that_rejects_a_prerelease_is_not_called_any_version() -> (
    None
):
    """npm's `""` still passes over a prerelease, so the summary must not say otherwise."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"lib": ""}
            ),
            npm_url("lib", "2.0.0-beta.1"): npm_manifest("lib", "2.0.0-beta.1"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "lib", "2.0.0-beta.1")
    )

    assert result["verdict"] == "unsupported"
    assert (
        " Declared range: none; the requirement names no version specifier."
        in result["summary"]
    )
    assert "any version" not in result["summary"]


def _prerelease_check(range_: str, version: str) -> dict[str, Any]:
    fetcher = FakeFetcher(
        payloads={
            # A peer, as typescript is for ts-api-utils: a plain dependency would add
            # the nested-copy notice as well.
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", peer_dependencies={"lib": range_}
            ),
            npm_url("lib", version): npm_manifest("lib", version),
        }
    )
    return _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "lib", version)
    )


def test_a_prerelease_rejected_only_by_npms_tag_rule_is_explained() -> None:
    """`>=1.0.0` holds 2.0.0-beta.1 by number; npm still skips it as a pre-release."""
    result = _prerelease_check(">=1.0.0", "2.0.0-beta.1")

    assert result["verdict"] == "unsupported"
    notices = {notice["code"]: notice for notice in result["notices"]}
    # A peer, so npm stops on the conflict as well: both notices stand.
    assert set(notices) == {
        "counterpart_prerelease_excluded",
        "counterpart_peer_conflict",
    }
    notice = notices["counterpart_prerelease_excluded"]
    assert notice["evidence_ids"] == result["verdict_evidence_ids"]
    assert (
        " Declared range: >=1.0.0. npm:lib 2.0.0-beta.1 is a pre-release; its version "
        "number is within the range, but npm matches a pre-release only against a range "
        "that names a pre-release of the same major.minor.patch."
    ) in result["summary"]


@pytest.mark.parametrize(
    ("range_", "version"),
    [
        # Before the range starts: 19.0.0-rc.1 precedes 19.0.0.
        ("^19.0.0", "19.0.0-rc.1"),
        # Past the range by number as well.
        ("^1.0.0", "2.0.0-rc.1"),
    ],
)
def test_a_prerelease_outside_the_range_by_number_gets_no_tag_rule_notice(
    range_: str, version: str
) -> None:
    result = _prerelease_check(range_, version)

    assert result["verdict"] == "unsupported"
    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_peer_conflict"
    ]
    assert "pre-release" not in result["summary"]


def test_a_bundled_counterpart_is_noticed_beside_the_verdict() -> None:
    """npm 10.9.0 bundles semver, so semver 6 is excluded yet never what npm runs."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("npm", "10.9.0"): {
                **npm_manifest("npm", "10.9.0", dependencies={"semver": "^7.6.3"}),
                "bundleDependencies": ["semver"],
            },
            npm_url("semver", "6.3.1"): npm_manifest("semver", "6.3.1"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "npm", "10.9.0"), ("npm", "semver", "6.3.1")
    )

    assert result["verdict"] == "unsupported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_bundled"
    (bundled,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert 'lists "semver" in bundleDependencies' in bundled["substantiates"]
    assert result["summary"].endswith(
        " npm:npm 10.9.0 ships its own copy of semver (bundleDependencies), so npm uses "
        "that copy rather than installing a semver release from the registry."
    )


def _nested_copy_check(section: str, range_: str, version: str) -> dict[str, Any]:
    declared = {"debug": range_}
    manifest = npm_manifest(
        "express",
        "4.21.0",
        dependencies=declared if section == "dependencies" else None,
        optional_dependencies=declared if section == "optional_dependencies" else None,
        peer_dependencies=declared if section == "peer_dependencies" else None,
    )
    fetcher = FakeFetcher(
        payloads={
            npm_url("express", "4.21.0"): manifest,
            npm_url("debug", version): npm_manifest("debug", version),
        }
    )
    return _check(
        build_service(fetcher), ("npm", "express", "4.21.0"), ("npm", "debug", version)
    )


@pytest.mark.parametrize("section", ["dependencies", "optional_dependencies"])
def test_an_excluded_plain_dependency_notes_that_npm_nests_its_own_copy(
    section: str,
) -> None:
    """express 4.21.0 pins debug 2.6.9; a project on debug 4.3.4 still installs both."""
    result = _nested_copy_check(section, "2.6.9", "4.3.4")

    assert result["verdict"] == "unsupported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_nested_copy"
    assert notice["evidence_ids"] == result["verdict_evidence_ids"]
    assert result["summary"].endswith(
        " Declared range: 2.6.9. npm:express 4.21.0 lists debug as a regular dependency "
        "rather than a peer, so npm installs a debug release within that range for "
        "npm:express 4.21.0 alone, nested beside a different debug the project uses; "
        "the two do not share one copy."
    )


def test_an_excluded_peer_is_a_conflict_npm_refuses() -> None:
    """A peer is shared with the project, so npm cannot nest a second copy."""
    result = _nested_copy_check("peer_dependencies", "2.6.9", "4.3.4")

    assert result["verdict"] == "unsupported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_peer_conflict"
    assert notice["evidence_ids"] == result["verdict_evidence_ids"]
    assert "nested" not in result["summary"]
    assert result["summary"].endswith(
        " Declared range: 2.6.9. npm:express 4.21.0 lists debug as a peer, so it uses "
        "the project's own debug; npm 7 and later stop the install with ERESOLVE when "
        "the project depends on npm:debug 4.3.4 directly, unless --legacy-peer-deps or "
        "--force is set."
    )


def test_a_satisfied_peer_gets_no_conflict_notice() -> None:
    result = _nested_copy_check("peer_dependencies", "2.6.9", "2.6.9")

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_an_excluded_optional_peer_is_a_conflict_too() -> None:
    """npm checks an optional peer that is present, so the conflict is the same."""
    manifest = {
        **npm_manifest("app", "1.0.0", peer_dependencies={"lib": "^1.0.0"}),
        "peerDependenciesMeta": {"lib": {"optional": True}},
    }
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): manifest,
            npm_url("lib", "2.0.0"): npm_manifest("lib", "2.0.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "lib", "2.0.0")
    )

    assert result["verdict"] == "unsupported"
    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_peer_conflict"
    ]


def test_a_satisfied_plain_dependency_gets_no_nested_copy_notice() -> None:
    result = _nested_copy_check("dependencies", "2.6.9", "2.6.9")

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_context_explains_how_npm_installs_each_kind_of_dependency() -> None:
    """A plain dependency gets its own copy; a peer is the copy installed beside it."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("@tanstack/react-query", "5.59.0"): npm_manifest(
                "@tanstack/react-query",
                "5.59.0",
                dependencies={"@tanstack/query-core": "5.59.0"},
                peer_dependencies={"react": "^18 || ^19"},
            )
        }
    )
    context = _context(
        build_service(fetcher), ("npm", "@tanstack/react-query", "5.59.0")
    )
    explanations = {
        c["counterpart"]["name"]: c["explanation"] for c in context["constraints"]
    }

    assert explanations == {
        "@tanstack/query-core": (
            "Declared as a dependency by the release metadata: npm installs a copy "
            "within this range for this package, nested under it when the project "
            "uses a release outside the range."
        ),
        "react": (
            "Declared as a peer by the release metadata: the package uses the copy "
            "installed beside it, which must satisfy this range."
        ),
    }


def test_context_marks_a_requirement_the_release_bundles() -> None:
    """npm 10.9.0 requires semver ^7.6.3 but installs the copy in its own tarball."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("npm", "10.9.0"): {
                **npm_manifest(
                    "npm",
                    "10.9.0",
                    dependencies={"semver": "^7.6.3", "abbrev": "^3.0.0"},
                ),
                "bundleDependencies": ["semver"],
            },
        }
    )
    result = _context(build_service(fetcher), ("npm", "npm", "10.9.0"))

    by_name = {c["counterpart"]["name"]: c for c in result["constraints"]}
    semver, abbrev = by_name["semver"], by_name["abbrev"]
    assert semver["version_expression"] == "^7.6.3"
    assert semver["explanation"].endswith(
        " The release also ships its own copy in its tarball (bundleDependencies), so "
        "npm installs that copy rather than resolving this range against the registry."
    )
    evidence = {e["id"]: e for e in result["evidence"]}
    (bundled,) = [
        evidence[i]
        for i in semver["evidence_ids"]
        if "bundleDependencies" in evidence[i]["substantiates"]
    ]
    assert 'lists "semver" in bundleDependencies' in bundled["substantiates"]
    assert "bundleDependencies" not in abbrev["explanation"]
    assert len(abbrev["evidence_ids"]) == 1


def test_context_names_the_platforms_an_npm_release_installs_on() -> None:
    """fsevents 2.3.3 installs on macOS only; npm refuses it elsewhere."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("fsevents", "2.3.3"): {
                **npm_manifest("fsevents", "2.3.3", engines={"node": ">=11.0.0"}),
                "os": ["darwin"],
            },
        }
    )
    result = _context(build_service(fetcher), ("npm", "fsevents", "2.3.3"))

    (notice,) = [n for n in result["notices"] if n["code"] == "platform_restricted"]
    assert notice["detail"] == "os: darwin"
    evidence = {e["id"]: e for e in result["evidence"]}
    (evidence_id,) = notice["evidence_ids"]
    assert (
        "limits the platforms it installs on: os darwin."
        in (evidence[evidence_id]["substantiates"])
    )
    assert result["summary"].endswith(
        " Its manifest limits installation to os darwin; npm refuses to install it on "
        "other platforms, and skips it when it is an optional dependency."
    )


def test_a_platform_restricted_counterpart_is_noticed_beside_the_verdict() -> None:
    """esbuild needs @esbuild/linux-x64 0.24.0, which installs on Linux x64 only."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("esbuild", "0.24.0"): npm_manifest(
                "esbuild",
                "0.24.0",
                optional_dependencies={"@esbuild/linux-x64": "0.24.0"},
            ),
            npm_url("@esbuild/linux-x64", "0.24.0"): {
                **npm_manifest("@esbuild/linux-x64", "0.24.0"),
                "os": ["linux"],
                "cpu": ["x64"],
            },
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "esbuild", "0.24.0"),
        ("npm", "@esbuild/linux-x64", "0.24.0"),
    )

    assert result["verdict"] == "supported"
    (notice,) = [
        n for n in result["notices"] if n["code"] == "counterpart_platform_restricted"
    ]
    assert notice["detail"] == "os: linux; cpu: x64"
    evidence = {e["id"]: e for e in result["evidence"]}
    (evidence_id,) = notice["evidence_ids"]
    assert (
        "@esbuild/linux-x64 0.24.0 limits the platforms"
        in (evidence[evidence_id]["substantiates"])
    )
    assert result["summary"].endswith(
        " npm:@esbuild/linux-x64 0.24.0 installs only on os linux and cpu x64; npm "
        "refuses it on other platforms, and skips it when it is an optional dependency."
    )


def test_a_platform_restricted_subject_is_not_the_verdicts_concern() -> None:
    """Only the release the verdict is about carries the platform notice."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("fsevents", "2.3.3"): {
                **npm_manifest("fsevents", "2.3.3", dependencies={"ms": "^2.1.0"}),
                "os": ["darwin"],
            },
            npm_url("ms", "2.1.3"): npm_manifest("ms", "2.1.3"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "fsevents", "2.3.3"), ("npm", "ms", "2.1.3")
    )
    assert result["verdict"] == "supported"
    assert not any("platform" in n["code"] for n in result["notices"])


def _fsevents_fetcher() -> FakeFetcher:
    return FakeFetcher(
        payloads={
            npm_url("fsevents", "2.3.3"): {
                **npm_manifest("fsevents", "2.3.3", dependencies={"ms": "^2.1.0"}),
                "os": ["darwin"],
            },
            npm_url("ms", "2.1.3"): npm_manifest("ms", "2.1.3"),
        }
    )


def _node_builds_fetcher() -> FakeFetcher:
    return FakeFetcher(
        payloads={
            npm_url("left-pad", "1.3.0"): npm_manifest(
                "left-pad", "1.3.0", engines={"node": ">=4.0.0 <23.0.0"}
            ),
            NODE_RELEASE_INDEX_URL: [
                {
                    "version": "v15.14.0",
                    "date": "2021-04-06",
                    "files": [
                        "headers",
                        "linux-x64",
                        "osx-x64-tar",
                        "src",
                        "win-x64-zip",
                    ],
                },
                {
                    "version": "v22.17.0",
                    "date": "2025-06-24",
                    "files": ["linux-x64", "osx-arm64-tar", "osx-x64-tar", "src"],
                },
            ],
        }
    )


def test_a_node_release_without_a_build_for_the_stated_platform_is_noticed() -> None:
    """nodejs.org lists no osx-arm64 file for Node.js 15.14.0: no official binary there."""
    result = _check(
        build_service(_node_builds_fetcher()),
        ("npm", "left-pad", "1.3.0", None, {"os": "darwin", "cpu": "arm64"}),
        ("runtime", "node", "15.14.0"),
    )

    assert result["verdict"] == "supported"
    (notice,) = [
        n for n in result["notices"] if n["code"] == "runtime_no_build_for_environment"
    ]
    assert notice["detail"] == "linux-x64, osx-x64, win-x64"
    (evidence,) = [e for e in result["evidence"] if e["id"] in notice["evidence_ids"]]
    assert evidence["url"] == NODE_RELEASE_INDEX_URL
    assert evidence["source_type"] == "official_release_index"
    assert result["summary"].endswith(
        " nodejs.org publishes no official build of runtime:node 15.14.0 for the stated "
        "platform, os darwin and cpu arm64."
    )


@pytest.mark.parametrize(
    ("version", "environment"),
    [
        ("22.17.0", {"os": "darwin", "cpu": "arm64"}),
        ("15.14.0", {"os": "darwin", "cpu": "x64"}),
        ("15.14.0", {"cpu": "arm64"}),
        ("15.14.0", None),
    ],
)
def test_a_node_release_with_a_build_for_the_stated_platform_gets_no_notice(
    version: str, environment: dict[str, str] | None
) -> None:
    result = _check(
        build_service(_node_builds_fetcher()),
        ("npm", "left-pad", "1.3.0", None, environment),
        ("runtime", "node", version),
    )

    assert "runtime_no_build_for_environment" not in {
        n["code"] for n in result["notices"]
    }


def test_a_node_index_without_files_gives_no_build_notice() -> None:
    """The shared fixture's index lists no files: that is no statement about builds."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("left-pad", "1.3.0"): npm_manifest(
                "left-pad", "1.3.0", engines={"node": ">=4.0.0 <23.0.0"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "left-pad", "1.3.0", None, {"os": "freebsd"}),
        ("runtime", "node", "22.17.0"),
    )

    assert "runtime_no_build_for_environment" not in {
        n["code"] for n in result["notices"]
    }


def _status_url(name: str) -> str:
    return f"https://pypi.org/simple/{name}/?format=application/vnd.pypi.simple.v1+json"


def _archived_fetcher(**failures: str) -> FakeFetcher:
    return FakeFetcher(
        payloads={
            pypi_url("aioredis", "2.0.1"): pypi_release(
                "aioredis", "2.0.1", requires_dist=["async-timeout"]
            ),
            pypi_url("async-timeout", "4.0.3"): pypi_release("async-timeout", "4.0.3"),
            _status_url("aioredis"): {
                "name": "aioredis",
                "project-status": {"status": "archived"},
            },
            _status_url("async-timeout"): {
                "name": "async-timeout",
                "project-status": {"status": "deprecated", "reason": "Use asyncio."},
            },
        },
        failures={_status_url(name): detail for name, detail in failures.items()},
    )


def test_an_archived_project_is_noticed_on_both_sides_of_a_check() -> None:
    """aioredis is archived on PyPI: no release will follow 2.0.1."""
    result = _check(
        build_service(_archived_fetcher()),
        ("pypi", "aioredis", "2.0.1"),
        ("pypi", "async-timeout", "4.0.3"),
    )

    notices = {n["code"]: n for n in result["notices"]}
    assert notices["subject_project_status"]["detail"] == "archived"
    assert notices["counterpart_project_status"]["detail"] == (
        "deprecated: Use asyncio."
    )
    (evidence,) = [
        e
        for e in result["evidence"]
        if e["id"] in notices["subject_project_status"]["evidence_ids"]
    ]
    assert evidence["url"] == _status_url("aioredis")
    assert evidence["substantiates"] == (
        "PyPI's index marks the project aioredis as archived (PEP 792 project status)."
    )
    assert result["summary"].endswith(
        " PyPI marks the aioredis project as archived: its maintainers expect no "
        "further releases. PyPI marks the async-timeout project as deprecated: its "
        "maintainers consider it obsolete."
    )
    rows = [
        r for r in result["sources_checked"] if r["source"] == "pypi_project_status"
    ]
    assert [(r["role"], r["outcome"], r["required"]) for r in rows] == [
        ("declaring", "ok", False),
        ("declared_about", "ok", False),
    ]
    assert result["limitations"] == []


def test_an_unread_project_status_is_a_coverage_limitation() -> None:
    result = _check(
        build_service(_archived_fetcher(aioredis="timeout")),
        ("pypi", "aioredis", "2.0.1"),
        ("pypi", "async-timeout", "4.0.3"),
    )

    assert "subject_project_status" not in {n["code"] for n in result["notices"]}
    (row,) = [
        r
        for r in result["sources_checked"]
        if r["source"] == "pypi_project_status" and r["outcome"] == "failed"
    ]
    assert row["detail"] == "timeout"
    assert {"code": "source_unavailable"} in result["limitations"]


def test_context_notices_a_quarantined_project() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("sample", "1.0"): pypi_release(
                "sample", "1.0", requires_python=">=3.9"
            ),
            _status_url("sample"): {"project-status": {"status": "quarantined"}},
        }
    )
    result = _context(build_service(fetcher), ("pypi", "sample", "1.0", ["x"]))

    (notice,) = [n for n in result["notices"] if n["code"] == "subject_project_status"]
    assert notice["detail"] == "quarantined"
    assert result["summary"].endswith(
        " PyPI has quarantined the sample project: it holds the project unsafe and "
        "serves none of its files, so pip cannot install it."
    )
    (row,) = [
        r for r in result["sources_checked"] if r["source"] == "pypi_project_status"
    ]
    assert row["target"] == {"namespace": "pypi", "name": "sample", "version": "1.0"}


def test_an_active_project_gets_no_status_notice_and_is_read_once() -> None:
    fetcher = _archived_fetcher()
    fetcher.payloads = {**fetcher.payloads, _status_url("aioredis"): {}}
    service = build_service(fetcher)
    for _ in range(2):
        result = _context(service, ("pypi", "aioredis", "2.0.1"))
        assert "subject_project_status" not in {n["code"] for n in result["notices"]}

    assert fetcher.calls.count(_status_url("aioredis")) == 1


def test_a_stalled_status_page_leaves_the_budget_to_the_core_metadata() -> None:
    """The status joins last, so the wheel's METADATA still settles the verdict."""
    body = _metadata("app", "1.0", "library>=2,<3")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), body
    )
    fetcher = StallingFetcher(
        {_status_url("app")},
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files={metadata_url: body},
    )
    result = _check(
        build_service(fetcher, request_budget_seconds=0.2),
        ("pypi", "app", "1.0"),
        ("pypi", "library", "2.5"),
    )

    assert result["verdict"] == "supported"
    assert _core_rows(result) == [("declaring", "ok", False, None)]
    (row,) = [
        r
        for r in result["sources_checked"]
        if r["source"] == "pypi_project_status" and r["role"] == "declaring"
    ]
    assert (row["outcome"], row["detail"]) == ("failed", "timeout")
    assert fetcher.cancelled == 1


def test_context_keeps_a_quarantine_when_the_release_is_missing() -> None:
    """The status describes the whole project, so a missing release does not hide it."""
    fetcher = FakeFetcher(
        payloads={
            pypi_project_url("sample"): pypi_project("sample", "1.0"),
            _status_url("sample"): {"project-status": {"status": "quarantined"}},
        }
    )
    result = _context(build_service(fetcher), ("pypi", "sample", "9.9"))

    assert result["reason"] == "release_not_found"
    (notice,) = [n for n in result["notices"] if n["code"] == "subject_project_status"]
    assert notice["detail"] == "quarantined"
    assert any(e["id"] in notice["evidence_ids"] for e in result["evidence"])


def test_a_missing_project_index_page_is_not_a_coverage_limitation() -> None:
    """PyPI answers 404 for a name it does not serve; that is a fact, not an outage."""
    fetcher = FakeFetcher(serve_runtime_documents=False)
    result = _context(build_service(fetcher), ("pypi", "reqeusts", "1.0"))

    (row,) = [
        r for r in result["sources_checked"] if r["source"] == "pypi_project_status"
    ]
    assert (row["outcome"], row["detail"]) == ("not_found", None)
    assert result["limitations"] == []
    assert [n["code"] for n in result["notices"]] == ["subject_package_not_found"]


def test_a_supported_runtime_past_its_end_of_life_is_noticed() -> None:
    """Node.js 20 left support on 2026-04-30; a range admitting it is still right."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("tool", "1.0.0"): npm_manifest(
                "tool", "1.0.0", engines={"node": "^18.0.0 || ^20.0.0"}
            )
        }
    )
    service = build_service(fetcher)
    result = _check(service, ("npm", "tool", "1.0.0"), ("runtime", "node", "20.0.0"))

    assert result["verdict"] == "supported"
    (notice,) = [n for n in result["notices"] if n["code"] == "runtime_end_of_life"]
    assert notice["detail"] == "2026-04-30"
    assert result["summary"].endswith(
        " runtime:node 20.0.0's release line reached end of life on 2026-04-30, so its "
        "maintainers no longer publish fixes for it."
    )

    # Argument order does not change which side is the runtime.
    swapped = _check(service, ("runtime", "node", "20.0.0"), ("npm", "tool", "1.0.0"))
    assert "runtime_end_of_life" in {n["code"] for n in swapped["notices"]}


def test_a_supported_python_line_past_its_end_of_life_is_noticed() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("lib", "1.0"): pypi_release(
                "lib", "1.0", requires_python=">=3.8,<3.14"
            )
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "lib", "1.0"), ("runtime", "python", "3.8.0")
    )

    assert result["verdict"] == "supported"
    (notice,) = [n for n in result["notices"] if n["code"] == "runtime_end_of_life"]
    assert notice["detail"] == "2024-10-07"


def test_a_runtime_line_still_supported_gets_no_end_of_life_notice() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("tool", "1.0.0"): npm_manifest(
                "tool", "1.0.0", engines={"node": "^22.0.0"}
            )
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "tool", "1.0.0"), ("runtime", "node", "22.17.0")
    )

    assert result["verdict"] == "supported"
    assert "runtime_end_of_life" not in {n["code"] for n in result["notices"]}


def test_an_unsupported_runtime_gets_no_end_of_life_notice() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("lib", "1.0"): pypi_release("lib", "1.0", requires_python=">=3.11")
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "lib", "1.0"), ("runtime", "python", "3.8.0")
    )

    assert result["verdict"] == "unsupported"
    assert "runtime_end_of_life" not in {n["code"] for n in result["notices"]}


def test_an_npm_target_reads_no_pypi_project_status() -> None:
    result = _context(build_service(_fsevents_fetcher()), ("npm", "fsevents", "2.3.3"))

    assert "pypi_project_status" not in {r["source"] for r in result["sources_checked"]}


def test_context_says_npm_refuses_a_release_on_the_stated_platform() -> None:
    """fsevents 2.3.3 lists os darwin; on a stated Linux npm stops with EBADPLATFORM."""
    service = build_service(_fsevents_fetcher())
    result = _context(
        service, ("npm", "fsevents", "2.3.3", None, {"os": "linux", "cpu": "x64"})
    )

    (notice,) = [
        n for n in result["notices"] if n["code"] == "platform_excludes_environment"
    ]
    assert notice["detail"] == "os: darwin"
    (restricted,) = [n for n in result["notices"] if n["code"] == "platform_restricted"]
    assert notice["evidence_ids"] == restricted["evidence_ids"]
    assert result["target"]["environment"] == {"os": "linux", "cpu": "x64"}
    assert result["summary"].endswith(
        " Its manifest limits installation to os darwin; npm refuses to install it on "
        "other platforms, and skips it when it is an optional dependency. The stated "
        "platform, os linux and cpu x64, is not one of them."
    )

    fitting = _context(service, ("npm", "fsevents", "2.3.3", None, {"os": "darwin"}))
    assert not any(
        n["code"] == "platform_excludes_environment" for n in fitting["notices"]
    )
    assert "stated platform" not in fitting["summary"]


def test_a_subject_refusing_the_stated_platform_is_noticed() -> None:
    """With an environment stated, npm refusing the subject itself is the caller's
    concern too: none of its requirements is installed there."""
    result = _check(
        build_service(_fsevents_fetcher()),
        ("npm", "fsevents", "2.3.3", None, {"os": "linux"}),
        ("npm", "ms", "2.1.3"),
    )

    assert result["verdict"] == "supported"
    (notice,) = [
        n
        for n in result["notices"]
        if n["code"] == "subject_platform_excludes_environment"
    ]
    assert notice["detail"] == "os: darwin"
    evidence = {e["id"]: e for e in result["evidence"]}
    (evidence_id,) = notice["evidence_ids"]
    assert (
        "fsevents 2.3.3 limits the platforms" in evidence[evidence_id]["substantiates"]
    )
    assert result["summary"].endswith(
        " npm:fsevents 2.3.3 installs only on os darwin, so npm refuses it on the "
        "stated platform, os linux."
    )


def test_a_counterpart_refusing_the_stated_platform_is_noticed() -> None:
    """esbuild's @esbuild/linux-x64 is skipped on a stated macOS."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("esbuild", "0.24.0"): {
                **npm_manifest(
                    "esbuild",
                    "0.24.0",
                    optional_dependencies={"@esbuild/linux-x64": "0.24.0"},
                ),
            },
            npm_url("@esbuild/linux-x64", "0.24.0"): {
                **npm_manifest("@esbuild/linux-x64", "0.24.0"),
                "os": ["linux"],
                "cpu": ["x64"],
            },
        }
    )
    service = build_service(fetcher)
    result = _check(
        service,
        ("npm", "esbuild", "0.24.0", None, {"os": "darwin", "cpu": "arm64"}),
        ("npm", "@esbuild/linux-x64", "0.24.0"),
    )

    codes = [n["code"] for n in result["notices"]]
    assert "counterpart_platform_excludes_environment" in codes
    assert "subject_platform_excludes_environment" not in codes
    assert result["summary"].endswith(
        " npm:@esbuild/linux-x64 0.24.0 installs only on os linux and cpu x64; npm "
        "refuses it on other platforms, and skips it when it is an optional dependency. "
        "The stated platform, os darwin and cpu arm64, is not one of them."
    )

    fitting = _check(
        service,
        ("npm", "esbuild", "0.24.0", None, {"os": "linux", "cpu": "x64"}),
        ("npm", "@esbuild/linux-x64", "0.24.0"),
    )
    assert not any("excludes_environment" in n["code"] for n in fitting["notices"])


def test_context_gives_no_platform_notice_to_an_unrestricted_release() -> None:
    fetcher = FakeFetcher(
        payloads={npm_url("chalk", "5.3.0"): npm_manifest("chalk", "5.3.0")}
    )
    result = _context(build_service(fetcher), ("npm", "chalk", "5.3.0"))
    assert not result["notices"]
    assert "limits installation" not in result["summary"]


def test_an_alias_alone_is_still_no_declared_relationship() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("@isaacs/cliui", "8.0.2"): npm_manifest(
                "@isaacs/cliui", "8.0.2", dependencies=_CLIUI_DEPENDENCIES
            ),
            npm_url("strip-ansi", "6.0.1"): npm_manifest("strip-ansi", "6.0.1"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "@isaacs/cliui", "8.0.2"),
        ("npm", "strip-ansi", "6.0.1"),
    )

    assert result["reason"] == "no_declared_relationship"
    assert [n["code"] for n in result["notices"]] == [
        "counterpart_installed_under_alias"
    ]
    (evidence,) = result["evidence"]
    assert 'installing strip-ansi "^6.0.1"' in evidence["substantiates"]


def test_an_alias_of_another_package_is_not_mentioned() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("@isaacs/cliui", "8.0.2"): npm_manifest(
                "@isaacs/cliui", "8.0.2", dependencies=_CLIUI_DEPENDENCIES
            ),
            npm_url("wrap-ansi", "8.1.0"): npm_manifest("wrap-ansi", "8.1.0"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "@isaacs/cliui", "8.0.2"),
        ("npm", "wrap-ansi", "8.1.0"),
    )

    assert result["notices"] == []
    assert "alias" not in result["summary"]


def test_an_alias_never_takes_the_id_of_the_counterparts_declaration() -> None:
    """Both would be `npm:dependencies:shim`; the counterpart's requirement keeps it."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("shim", "1.0.0"): npm_manifest(
                "shim", "1.0.0", dependencies={"shim": "npm:core@^2.0.0"}
            ),
            npm_url("core", "2.0.0"): npm_manifest(
                "core", "2.0.0", dependencies={"shim": "^1.0.0"}
            ),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "shim", "1.0.0"), ("npm", "core", "2.0.0")
    )

    assert [n["code"] for n in result["notices"]] == ["counterpart_declares_subject"]
    (evidence,) = result["evidence"]
    assert evidence["substantiates"].startswith("core 2.0.0 declares")


def test_no_pointer_when_neither_side_declares_the_other() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "18.3.1"): npm_manifest("react", "18.3.1"),
            npm_url("lodash", "4.17.21"): npm_manifest(
                "lodash", "4.17.21", dependencies={"other": "^1.0.0"}
            ),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "react", "18.3.1"), ("npm", "lodash", "4.17.21")
    )
    assert result["reason"] == "no_declared_relationship"
    assert result["notices"] == []
    assert result["evidence"] == []
    assert "swap" not in result["summary"]


def test_an_unrecorded_dependency_list_is_not_read_as_no_relationship() -> None:
    """PyPI's `requires_dist: null` means "not recorded", not "no dependencies".

    pandas 0.20.0 needs numpy, yet PyPI's JSON for it has `requires_dist: null` because
    the metadata came from a file that did not carry it. Answering "declares no
    relationship" there would state as fact something the server never saw.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_dist=None),
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "evidence_not_found"
    assert result["limitations"] == [{"code": "dependency_metadata_unrecorded"}]


def test_an_unrecorded_subject_still_points_at_the_counterparts_requirement() -> None:
    """numpy 2.1.0 has no recorded dependency list; pandas names numpy in its own."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "2.1.0"): pypi_release(
                "numpy", "2.1.0", requires_dist=None
            ),
            pypi_url("pandas", "2.2.3"): pypi_release(
                "pandas", "2.2.3", requires_dist=["numpy>=1.26.0"]
            ),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "numpy", "2.1.0"), ("pypi", "pandas", "2.2.3")
    )

    assert result["reason"] == "evidence_not_found"
    assert [n["code"] for n in result["notices"]] == ["counterpart_declares_subject"]
    assert (
        "swap the two arguments to have that declaration evaluated."
        in (result["summary"])
    )
    # "No source was found" must not read as "numpy depends on nothing".
    assert result["summary"].endswith(
        " PyPI's metadata for pypi:numpy 2.1.0 records no dependency list, so a "
        "requirement on pypi:pandas 2.2.3 is not ruled out."
    )


def _with_wheel_metadata(
    release: dict[str, Any], body: bytes, *, sha256: str | None = None
) -> tuple[dict[str, Any], str]:
    """Add one wheel whose core metadata pypi.org lists, and return the metadata URL."""
    info = release["info"]
    wheel = f"{info['name']}-{info['version']}-py3-none-any.whl"
    url = f"https://files.pythonhosted.org/packages/ab/cd/ef01/{wheel}"
    release["urls"] = [
        *release["urls"],
        {
            "filename": wheel,
            "packagetype": "bdist_wheel",
            "url": url,
            "core-metadata": {"sha256": sha256 or hashlib.sha256(body).hexdigest()},
            "upload_time_iso_8601": "2024-04-08T00:00:00.000000Z",
            "yanked": False,
        },
    ]
    return release, f"{url}.metadata"


def _metadata(name: str, version: str, *requires: str) -> bytes:
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines.extend(f"Requires-Dist: {entry}" for entry in requires)
    return ("\n".join(lines) + "\n").encode()


def _core_rows(result: Mapping[str, Any]) -> list[tuple[str, str, bool, Any]]:
    return [
        (row["role"], row["outcome"], row["required"], row["detail"])
        for row in result["sources_checked"]
        if row["source"] == "pypi_core_metadata"
    ]


def test_a_wheels_core_metadata_supplies_an_unrecorded_dependency_list() -> None:
    """boto3 1.9.0's JSON has `requires_dist: null`; its wheel's METADATA names botocore."""
    body = _metadata("app", "1.0", "library>=2,<3")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), body
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files={metadata_url: body},
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "supported"
    assert result["limitations"] == []
    assert _core_rows(result) == [("declaring", "ok", False, None)]
    [evidence] = result["evidence"]
    assert evidence["url"] == metadata_url
    assert evidence["title"] == "Core metadata of app-1.0-py3-none-any.whl"
    assert evidence["substantiates"] == "app 1.0 declares Requires-Dist: library>=2,<3."


def test_a_core_metadata_requirement_can_exclude_the_counterpart() -> None:
    body = _metadata("app", "1.0", "library (<2)")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), body
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files={metadata_url: body},
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "unsupported"
    assert "Declared range: <2." in result["summary"]


def _with_platform_wheels(
    release: dict[str, Any], bodies: Mapping[str, bytes]
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Add one wheel per platform tag in ``bodies``, and map each metadata URL to its body."""
    info = release["info"]
    files: dict[str, bytes] = {}
    for platform, body in bodies.items():
        wheel = f"{info['name']}-{info['version']}-cp38-cp38-{platform}.whl"
        url = f"https://files.pythonhosted.org/packages/ab/cd/ef01/{wheel}"
        release["urls"] = [
            *release["urls"],
            {
                "filename": wheel,
                "packagetype": "bdist_wheel",
                "url": url,
                "core-metadata": {"sha256": hashlib.sha256(body).hexdigest()},
                "upload_time_iso_8601": "2024-04-08T00:00:00.000000Z",
                "yanked": False,
            },
        ]
        files[f"{url}.metadata"] = body
    return release, files


def test_wheels_that_agree_supply_the_dependency_list() -> None:
    body = _metadata("app", "1.0", "library>=2,<3")
    release, files = _with_platform_wheels(
        pypi_release("app", "1.0", requires_dist=None),
        {"manylinux1_x86_64": body, "win_amd64": body},
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files=files,
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "supported"
    assert _core_rows(result) == [("declaring", "ok", False, None)]
    assert all(url in fetcher.calls for url in files)


def _disagreeing_wheels() -> tuple[dict[str, Any], dict[str, bytes]]:
    """pandas 0.20.0: its wheels agree on numpy, but name python-dateutil differently."""
    return _with_platform_wheels(
        pypi_release("app", "1.0", requires_dist=None),
        {
            "manylinux1_x86_64": _metadata(
                "app", "1.0", "library>=2,<3", "helper", "extra-lib<2"
            ),
            "win_amd64": _metadata("app", "1.0", "library>=2,<3", "helper (>=2)"),
        },
    )


def test_a_requirement_the_wheels_agree_on_still_settles_the_verdict() -> None:
    release, files = _disagreeing_wheels()
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files=files,
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "supported"
    assert _core_rows(result) == [("declaring", "ok", False, "wheels_disagree")]


@pytest.mark.parametrize("package", ["helper", "extra-lib"])
def test_a_requirement_the_wheels_disagree_on_settles_nothing(package: str) -> None:
    """A Linux wheel's requirement is not the release's when the Windows wheel differs."""
    release, files = _disagreeing_wheels()
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url(package, "2.5"): pypi_release(package, "2.5"),
        },
        files=files,
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", package, "2.5")
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "evidence_not_found"
    assert {"code": "dependency_metadata_unrecorded"} in result["limitations"]
    assert {"code": "source_unavailable"} not in result["limitations"]


def test_core_metadata_with_no_requirement_is_no_relationship() -> None:
    body = _metadata("numpy", "2.2.0")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("numpy", "2.2.0", requires_dist=None), body
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "2.2.0"): release,
            pypi_url("six", "1.16.0"): pypi_release("six", "1.16.0"),
        },
        files={metadata_url: body},
    )
    result = _check(
        build_service(fetcher), ("pypi", "numpy", "2.2.0"), ("pypi", "six", "1.16.0")
    )

    assert result["reason"] == "no_declared_relationship"
    assert result["limitations"] == []
    assert result["summary"] == (
        "pypi:numpy 2.2.0 declares no relationship to pypi:six 1.16.0."
    )


@pytest.mark.parametrize(
    ("files", "failure", "sha256", "detail"),
    [
        ({}, None, None, "not_found"),
        ({}, "timeout", None, "timeout"),
        (None, None, "0" * 64, "digest_mismatch"),
    ],
    ids=["missing", "failed", "digest"],
)
def test_unread_core_metadata_leaves_the_list_unrecorded(
    files: dict[str, bytes] | None,
    failure: str | None,
    sha256: str | None,
    detail: str,
) -> None:
    body = _metadata("app", "1.0", "library>=2")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), body, sha256=sha256
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files={metadata_url: body} if files is None else files,
        failures={} if failure is None else {metadata_url: failure},
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5")
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "evidence_not_found"
    assert {"code": "dependency_metadata_unrecorded"} in result["limitations"]
    assert _core_rows(result) == [("declaring", "failed", False, detail)]


def test_the_counterparts_core_metadata_is_read_for_a_reverse_declaration() -> None:
    numpy_body = _metadata("numpy", "1.19.5")
    numpy, numpy_url = _with_wheel_metadata(
        pypi_release("numpy", "1.19.5", requires_dist=None), numpy_body
    )
    plot_body = _metadata("plot", "3.3.4", "numpy>=1.15")
    plot, plot_url = _with_wheel_metadata(
        pypi_release("plot", "3.3.4", requires_dist=None), plot_body
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.19.5"): numpy,
            pypi_url("plot", "3.3.4"): plot,
        },
        files={numpy_url: numpy_body, plot_url: plot_body},
    )
    result = _check(
        build_service(fetcher), ("pypi", "numpy", "1.19.5"), ("pypi", "plot", "3.3.4")
    )

    assert result["reason"] == "no_declared_relationship"
    assert [n["code"] for n in result["notices"]] == ["counterpart_declares_subject"]
    assert _core_rows(result) == [
        ("declaring", "ok", False, None),
        ("declared_about", "ok", False, None),
    ]


def test_a_failed_counterpart_core_metadata_read_is_a_coverage_limitation() -> None:
    numpy_body = _metadata("numpy", "1.19.5")
    numpy, numpy_url = _with_wheel_metadata(
        pypi_release("numpy", "1.19.5", requires_dist=None), numpy_body
    )
    plot, plot_url = _with_wheel_metadata(
        pypi_release("plot", "3.3.4", requires_dist=None), b"unread"
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("numpy", "1.19.5"): numpy,
            pypi_url("plot", "3.3.4"): plot,
        },
        files={numpy_url: numpy_body},
        failures={plot_url: "timeout"},
    )
    result = _check(
        build_service(fetcher), ("pypi", "numpy", "1.19.5"), ("pypi", "plot", "3.3.4")
    )

    assert result["reason"] == "no_declared_relationship"
    assert _core_rows(result) == [
        ("declaring", "ok", False, None),
        ("declared_about", "failed", False, "timeout"),
    ]
    assert {"code": "source_unavailable"} in result["limitations"]


def test_a_settled_verdict_does_not_read_the_counterparts_core_metadata() -> None:
    app_body = _metadata("app", "1.0", "library>=2")
    app, app_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), app_body
    )
    library, library_url = _with_wheel_metadata(
        pypi_release("library", "2.5", requires_dist=None), b"unused"
    )
    fetcher = FakeFetcher(
        payloads={pypi_url("app", "1.0"): app, pypi_url("library", "2.5"): library},
        files={app_url: app_body},
    )
    _check(build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "library", "2.5"))

    assert app_url in fetcher.calls
    assert library_url not in fetcher.calls


def test_a_runtime_question_reads_no_core_metadata() -> None:
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_python=">=3.8", requires_dist=None),
        b"unused",
    )
    fetcher = FakeFetcher(payloads={pypi_url("app", "1.0"): release})
    _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("runtime", "python", "3.13.0")
    )

    assert metadata_url not in fetcher.calls


def test_core_metadata_is_read_once_per_file() -> None:
    body = _metadata("app", "1.0", "library>=2")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_dist=None), body
    )
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): release,
            pypi_url("library", "2.5"): pypi_release("library", "2.5"),
        },
        files={metadata_url: body},
    )
    service = build_service(fetcher)
    _check(service, ("pypi", "app", "1.0"), ("pypi", "library", "2.5"))
    _check(service, ("pypi", "app", "1.0"), ("pypi", "library", "2.5"))

    assert fetcher.calls.count(metadata_url) == 1


def test_context_lists_the_requirements_of_a_wheels_core_metadata() -> None:
    body = _metadata("app", "1.0", "library>=2")
    release, metadata_url = _with_wheel_metadata(
        pypi_release("app", "1.0", requires_python=">=3.10", requires_dist=None), body
    )
    fetcher = FakeFetcher(
        payloads={pypi_url("app", "1.0"): release}, files={metadata_url: body}
    )
    context = _context(build_service(fetcher), ("pypi", "app", "1.0"))

    assert {"code": "dependency_metadata_unrecorded"} not in context["limitations"]
    assert [
        (c["counterpart"]["name"], c["version_expression"])
        for c in context["constraints"]
    ] == [("python", ">=3.10"), ("library", ">=2")]
    assert context["summary"].startswith(
        "pypi:app 1.0: 2 declared constraint(s) from registry metadata."
    )
    assert "records no dependency list" not in context["summary"]


def test_context_says_when_the_dependency_list_was_not_recorded() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_python=">=3.10", requires_dist=None
            )
        }
    )
    context = _context(build_service(fetcher), ("pypi", "app", "1.0"))

    assert {"code": "dependency_metadata_unrecorded"} in context["limitations"]
    assert context["summary"] == (
        "pypi:app 1.0: 1 declared constraint(s) from registry metadata. It requires "
        "runtime:python >=3.10. PyPI's metadata for pypi:app 1.0 records no dependency "
        "list, so its package requirements may be missing here."
    )


def test_context_names_the_empty_fields_of_a_pypi_release_that_declares_nothing() -> (
    None
):
    fetcher = FakeFetcher(
        payloads={pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_dist=[])}
    )
    context = _context(build_service(fetcher), ("pypi", "app", "1.0"))

    assert context["reason"] == "evidence_not_found"
    assert context["summary"] == (
        "No compatibility context was found for pypi:app 1.0. Its PyPI metadata lists "
        "no Requires-Python and no Requires-Dist."
    )


def test_an_unrecorded_dependency_list_is_not_called_empty_in_context() -> None:
    """`requires_dist: null` means "not recorded", never "declares no requirements"."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_dist=None)
        }
    )
    context = _context(build_service(fetcher), ("pypi", "app", "1.0"))

    assert context["reason"] == "evidence_not_found"
    assert "lists no Requires-Python" not in context["summary"]
    assert "records no dependency list" in context["summary"]


def test_an_npm_release_with_only_an_alias_is_not_called_empty_in_context() -> None:
    """An alias of another package carries no constraint but is still a dependency."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"other-cjs": "npm:other@^1.0.0"}
            )
        }
    )
    context = _context(build_service(fetcher), ("npm", "app", "1.0.0"))

    assert context["reason"] == "evidence_not_found"
    assert context["summary"] == (
        "No compatibility context was found for npm:app 1.0.0."
    )


def test_a_recorded_dependency_list_adds_no_limitation_to_context() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_python=">=3.10", requires_dist=[]
            )
        }
    )
    context = _context(build_service(fetcher), ("pypi", "app", "1.0"))

    assert context["limitations"] == []


def test_an_unsupported_relation_costs_no_lookup() -> None:
    fetcher = FakeFetcher()
    result = _check(
        build_service(fetcher),
        ("runtime", "python", "3.13.0"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "relation_not_supported"
    assert result["relation"]["status"] == "unsupported"
    # The variant carries the input pair and nothing invented.
    assert set(result["relation"]) == {"status", "subject", "counterpart"}
    assert fetcher.calls == []
    # No lookup was planned, so there is no lookup to report. Inventing rows here would
    # have meant naming a target the server never intended to open.
    assert result["sources_checked"] == []


def test_the_summary_names_the_release_that_was_not_found() -> None:
    """Only one side is missing; the summary says which argument to correct."""
    fetcher = FakeFetcher(
        payloads={pypi_url("requests", "2.32.3"): pypi_release("requests", "2.32.3")}
    )
    service = build_service(fetcher)

    result = _check(
        service, ("pypi", "requests", "2.32.3"), ("pypi", "missing", "3.12.0")
    )
    assert result["reason"] == "release_not_found"
    assert result["summary"] == (
        "No release was found for pypi:missing 3.12.0, so the pair was not evaluated."
        " The pypi registry has no package named missing."
    )

    result = _check(service, ("pypi", "missing", "1.0"), ("pypi", "requests", "2.32.3"))
    assert result["summary"] == (
        "No release was found for pypi:missing 1.0, so the pair was not evaluated."
        " The pypi registry has no package named missing."
    )


def test_the_summary_names_both_releases_when_neither_was_found() -> None:
    result = _check(
        build_service(FakeFetcher()), ("pypi", "a", "1.0"), ("pypi", "b", "1.0")
    )
    assert result["summary"] == (
        "No release was found for pypi:a 1.0 or pypi:b 1.0, "
        "so the pair was not evaluated."
        " The pypi registry has no package named a."
        " The pypi registry has no package named b."
    )


def test_npm_node_in_an_open_answer_points_at_the_runtime() -> None:
    """`npm:node` is a package; a caller asking about engines.node meant the runtime."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("webpack", "5.96.1"): npm_manifest(
                "webpack", "5.96.1", engines={"node": ">=10.13.0"}
            ),
            npm_url("node", "20.0.0"): npm_manifest("node", "20.0.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "webpack", "5.96.1"), ("npm", "node", "20.0.0")
    )

    assert result["reason"] == "no_declared_relationship"
    assert [n["code"] for n in result["notices"]] == ["runtime_named_as_package"]
    assert result["summary"].endswith(
        "npm:node 20.0.0 names a package, not the node runtime; to check against "
        'the runtime itself, pass namespace "runtime" with name "node".'
    )


def test_two_releases_of_one_package_are_noticed() -> None:
    """requests 2.32.3 against 2.31.0 is an upgrade question, not a declaration."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("requests", "2.32.3"): pypi_release("requests", "2.32.3"),
            pypi_url("requests", "2.31.0"): pypi_release("requests", "2.31.0"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.3"),
        ("pypi", "Requests", "2.31.0"),
    )

    assert result["verdict"] == "unknown"
    assert "same_package" in [n["code"] for n in result["notices"]]
    assert result["summary"].endswith(
        " Both arguments name requests; a release declares nothing about other "
        "releases of its own package, and whether moving between two releases breaks "
        "anything is not something this check can answer."
    )


def test_two_releases_name_the_python_ranges_they_state_older_first() -> None:
    """The newer release is the subject here; the older one's range still comes first."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("requests", "2.32.3"): pypi_release(
                "requests", "2.32.3", requires_python=">=3.8"
            ),
            pypi_url("requests", "2.31.0"): pypi_release(
                "requests", "2.31.0", requires_python=">=3.7"
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.3"),
        ("pypi", "requests", "2.31.0"),
    )

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("same_package", None),
        (
            "same_package_runtime_requirement_changed",
            "Requires-Python >=3.7 in 2.31.0, >=3.8 in 2.32.3",
        ),
    ]
    assert result["summary"].endswith(
        " The two releases state different Python requirements: "
        "Requires-Python >=3.7 in 2.31.0, >=3.8 in 2.32.3."
    )


def test_a_release_that_states_no_node_range_reads_as_none() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("express", "4.21.2"): npm_manifest("express", "4.21.2"),
            npm_url("express", "5.0.0"): npm_manifest(
                "express", "5.0.0", engines={"node": ">= 18"}
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "express", "4.21.2"),
        ("npm", "express", "5.0.0"),
    )

    assert (
        "same_package_runtime_requirement_changed",
        "engines.node none in 4.21.2, >= 18 in 5.0.0",
    ) in [(n["code"], n["detail"]) for n in result["notices"]]
    assert result["summary"].endswith(
        " The two releases state different Node.js requirements: "
        "engines.node none in 4.21.2, >= 18 in 5.0.0."
    )


def test_the_same_range_in_both_releases_is_not_repeated() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("requests", "2.32.3"): pypi_release(
                "requests", "2.32.3", requires_python=">=3.8"
            ),
            pypi_url("requests", "2.32.2"): pypi_release(
                "requests", "2.32.2", requires_python=">=3.8"
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.2"),
        ("pypi", "requests", "2.32.3"),
    )

    assert [n["code"] for n in result["notices"]] == ["same_package"]


def test_two_releases_name_the_default_dependencies_that_changed() -> None:
    """Added, dropped and changed packages read older release first, one per item."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("pydantic", "2.10.4"): pypi_release(
                "pydantic",
                "2.10.4",
                requires_dist=[
                    "annotated-types>=0.6.0",
                    "pydantic-core==2.27.2",
                    "typing-extensions>=4.12.2",
                    'email-validator>=2.0.0; extra == "email"',
                ],
            ),
            pypi_url("pydantic", "1.10.19"): pypi_release(
                "pydantic",
                "1.10.19",
                requires_dist=[
                    "typing-extensions>=4.2.0",
                    'dataclasses>=0.6; python_version < "3.7"',
                    "six",
                ],
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "pydantic", "2.10.4"),
        ("pypi", "pydantic", "1.10.19"),
    )

    detail = (
        "added annotated-types >=0.6.0; added pydantic-core ==2.27.2; dropped six; "
        "changed typing-extensions >=4.2.0 to >=4.12.2"
    )
    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("same_package", None),
        ("same_package_dependencies_changed", detail),
    ]
    assert result["summary"].endswith(
        f" Their default dependencies differ, older to newer: {detail}."
    )


def test_optional_npm_dependencies_are_left_out_of_the_comparison() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("express", "4.21.2"): npm_manifest(
                "express",
                "4.21.2",
                dependencies={"debug": "2.6.9"},
                optional_dependencies={"fsevents": "^2.0.0"},
            ),
            npm_url("express", "5.0.0"): npm_manifest(
                "express",
                "5.0.0",
                dependencies={"debug": "4.3.6"},
                peer_dependencies={"typescript": ">=5"},
                optional_peers=("typescript",),
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "express", "5.0.0"),
        ("npm", "express", "4.21.2"),
    )

    assert (
        "same_package_dependencies_changed",
        "changed debug 2.6.9 to 4.3.6",
    ) in [(n["code"], n["detail"]) for n in result["notices"]]


def test_a_changed_npm_alias_is_named_with_the_package_it_installs() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("cliui", "7.0.4"): npm_manifest(
                "cliui",
                "7.0.4",
                dependencies={"string-width-cjs": "npm:string-width@^4.2.0"},
            ),
            npm_url("cliui", "8.0.1"): npm_manifest(
                "cliui",
                "8.0.1",
                dependencies={"string-width-cjs": "npm:string-width@^5.1.2"},
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "cliui", "8.0.1"),
        ("npm", "cliui", "7.0.4"),
    )

    assert (
        "same_package_dependencies_changed",
        "changed string-width-cjs npm:string-width@^4.2.0 to npm:string-width@^5.1.2",
    ) in [(n["code"], n["detail"]) for n in result["notices"]]


def test_an_extra_the_caller_selects_is_not_read_as_a_release_change() -> None:
    """Both releases guard PySocks behind the same extra; only one side selects it."""
    requires = ["urllib3<3", 'PySocks!=1.5.7,>=1.5.6; extra == "socks"']
    fetcher = FakeFetcher(
        payloads={
            pypi_url("requests", "2.31.0"): pypi_release(
                "requests", "2.31.0", requires_dist=requires
            ),
            pypi_url("requests", "2.32.3"): pypi_release(
                "requests", "2.32.3", requires_dist=requires
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.3", ["socks"]),
        ("pypi", "requests", "2.31.0"),
    )

    assert all(
        n["code"] != "same_package_dependencies_changed" for n in result["notices"]
    )


def test_a_long_dependency_change_list_is_left_to_the_notice() -> None:
    older = {f"package-{index:02d}": "^1.0.0" for index in range(12)}
    newer = {f"package-{index:02d}": "^2.0.0" for index in range(12)}
    fetcher = FakeFetcher(
        payloads={
            npm_url("express", "4.21.2"): npm_manifest(
                "express", "4.21.2", dependencies=older
            ),
            npm_url("express", "5.0.0"): npm_manifest(
                "express", "5.0.0", dependencies=newer
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "express", "4.21.2"),
        ("npm", "express", "5.0.0"),
    )

    detail = next(
        n["detail"]
        for n in result["notices"]
        if n["code"] == "same_package_dependencies_changed"
    )
    assert detail.count("; ") == 11
    assert result["summary"].endswith(
        " Their default dependencies differ too; the "
        "same_package_dependencies_changed notice lists each change."
    )


def test_a_release_without_a_recorded_dependency_list_is_not_compared() -> None:
    """PyPI's null Requires-Dist may mean the list was never recorded, not empty."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("requests", "2.31.0"): pypi_release(
                "requests", "2.31.0", requires_dist=["urllib3<3,>=1.21.1"]
            ),
            pypi_url("requests", "2.32.3"): pypi_release("requests", "2.32.3"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.3"),
        ("pypi", "requests", "2.31.0"),
    )

    assert all(
        n["code"] != "same_package_dependencies_changed" for n in result["notices"]
    )


def test_different_packages_get_no_same_package_notice() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "18.3.1"): npm_manifest("react", "18.3.1"),
            npm_url("react-dom", "18.3.1"): npm_manifest("react-dom", "18.3.1"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "18.3.1"),
        ("npm", "react-dom", "18.3.1"),
    )

    assert result["reason"] == "no_declared_relationship"
    assert all(n["code"] != "same_package" for n in result["notices"])


def test_a_missing_version_of_a_real_package_names_its_latest_release() -> None:
    """The package exists, so the caller is told which release to try instead."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("asgiref", "3.8.1"): pypi_release("asgiref", "3.8.1"),
            pypi_project_url("django"): pypi_project("django", "5.1.4"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.99"),
        ("pypi", "asgiref", "3.8.1"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "release_not_found"
    assert result["notices"] == [
        {"code": "subject_version_not_found", "evidence_ids": [], "detail": "5.1.4"}
    ]
    assert result["summary"] == (
        "No release was found for pypi:django 5.1.99, so the pair was not evaluated."
        " The pypi registry lists 5.1.4 as the latest release of django."
    )
    latest_rows = [
        row for row in result["sources_checked"] if row["source"] == "pypi_latest"
    ]
    assert [(r["role"], r["required"], r["outcome"]) for r in latest_rows] == [
        ("declaring", False, "ok")
    ]
    # The found side is never looked up again.
    assert pypi_project_url("asgiref") not in fetcher.calls


def test_a_missing_version_also_names_the_newest_release_in_its_line() -> None:
    """A mistyped patch number is pointed at the release beside it, not the next major."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("asgiref", "3.8.1"): pypi_release("asgiref", "3.8.1"),
            pypi_project_url("django"): pypi_project("django", "6.1.4"),
            _status_url("django"): {
                "name": "django",
                "versions": ["5.0", "5.1", "5.1.15", "5.2a1", "5.2", "6.1.4"],
            },
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.99"),
        ("pypi", "asgiref", "3.8.1"),
    )

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("subject_version_not_found", "6.1.4"),
        ("subject_newest_in_line", "5.1.15"),
    ]
    assert result["summary"].endswith(
        " The pypi registry lists 6.1.4 as the latest release of django."
        " Its newest release in the 5.1.x line is 5.1.15."
    )
    # The index page is read once, for the project status and the line alike.
    assert fetcher.calls.count(_status_url("django")) == 1


def test_the_line_falls_back_to_the_major_and_names_the_counterpart() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react-dom", "19.0.0"): npm_manifest(
                "react-dom", "19.0.0", peer_dependencies={"react": "^19.0.0"}
            ),
            npm_packument_url("react"): npm_packument(
                "react",
                {
                    "18.3.1": "2024-04-26T00:00:00.000Z",
                    "19.0.0": "2024-12-05T00:00:00.000Z",
                    "19.1.0": "2025-03-28T00:00:00.000Z",
                    "20.0.0": "2026-05-01T00:00:00.000Z",
                },
                latest="20.0.0",
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react-dom", "19.0.0"),
        ("npm", "react", "19.7.0"),
    )

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("counterpart_version_not_found", "20.0.0"),
        ("counterpart_newest_in_line", "19.1.0"),
    ]
    assert result["summary"].endswith(
        " The npm registry lists 20.0.0 as the latest release of react."
        " Its newest release in the 19.x line is 19.1.0."
    )


def test_no_line_notice_when_the_line_ends_at_the_latest_release() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_packument_url("express"): npm_packument(
                "express",
                {
                    "4.21.1": "2024-10-08T00:00:00.000Z",
                    "4.21.2": "2024-12-05T00:00:00.000Z",
                },
                latest="4.21.2",
            ),
        }
    )
    result = _context(build_service(fetcher), ("npm", "express", "4.21.9"))

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("subject_version_not_found", "4.21.2")
    ]


def test_the_context_names_the_newest_release_in_the_line_too() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_project_url("django"): pypi_project("django", "6.1.4"),
            _status_url("django"): {"name": "django", "versions": ["5.1.15", "6.1.4"]},
        }
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.1.99"))

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("subject_version_not_found", "6.1.4"),
        ("subject_newest_in_line", "5.1.15"),
    ]
    assert result["summary"].endswith(
        " Its newest release in the 5.1.x line is 5.1.15."
    )


def test_a_missing_runtime_release_names_the_newest_and_its_line() -> None:
    """nodejs.org has no latest tag; its newest release and the 20.x line stand in."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("pkg", "1.0.0"): npm_manifest(
                "pkg", "1.0.0", engines={"node": ">=18"}
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "pkg", "1.0.0"),
        ("runtime", "node", "20.99.0"),
    )

    assert result["reason"] == "release_not_found"
    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("counterpart_version_not_found", "22.17.0"),
        ("counterpart_newest_in_line", "20.0.0"),
    ]
    assert result["summary"].endswith(
        " nodejs.org lists 22.17.0 as the newest Node.js release."
        " Its newest release in the 20.x line is 20.0.0."
    )
    # The index that answered is the one pointed from: no second read.
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 1


def test_a_runtime_release_past_every_line_names_only_the_newest() -> None:
    result = _context(build_service(FakeFetcher()), ("runtime", "python", "3.99.0"))

    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("subject_version_not_found", "3.14.0")
    ]
    assert result["summary"].endswith(
        " python.org lists 3.14.0 as the newest Python release."
    )


def test_an_unread_runtime_index_points_nowhere() -> None:
    result = _context(
        build_service(FakeFetcher(failures={NODE_RELEASE_INDEX_URL: "status_503"})),
        ("runtime", "node", "20.99.0"),
    )

    assert result["notices"] == []


def test_a_missing_npm_package_and_version_are_told_apart() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_packument_url("express"): npm_packument(
                "express", {"4.21.2": "2024-12-05T00:00:00.000Z"}, latest="4.21.2"
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "express", "4.99.0"),
        ("npm", "expres-typo", "1.0.0"),
    )

    assert result["reason"] == "release_not_found"
    assert [(n["code"], n["detail"]) for n in result["notices"]] == [
        ("subject_version_not_found", "4.21.2"),
        ("counterpart_package_not_found", None),
    ]
    assert result["summary"].endswith(
        " The npm registry lists 4.21.2 as the latest release of express."
        " The npm registry has no package named expres-typo."
    )
    outcomes = {
        (row["target"]["name"], row["outcome"])
        for row in result["sources_checked"]
        if row["source"] == "npm_latest"
    }
    assert outcomes == {("express", "ok"), ("expres-typo", "not_found")}
    assert result["limitations"] == []


def test_a_failed_latest_lookup_only_leaves_the_pointer_out() -> None:
    fetcher = FakeFetcher(failures={pypi_project_url("django"): "status_503"})
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.1.99"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["reason"] == "release_not_found"
    assert result["notices"] == []
    assert result["summary"] == (
        "No release was found for pypi:django 5.1.99, so the pair was not evaluated."
    )
    assert [item["code"] for item in result["limitations"]] == ["source_unavailable"]


def test_a_reversed_pair_names_the_argument_the_caller_passed() -> None:
    """The notice speaks of the caller's subject, whichever side declares."""
    fetcher = FakeFetcher(
        payloads={pypi_project_url("django"): pypi_project("django", "5.1.4")}
    )
    result = _check(
        build_service(fetcher),
        ("runtime", "python", "3.13.0"),
        ("pypi", "django", "5.1.99"),
    )

    assert result["relation"]["direction"] == "reversed"
    assert [n["code"] for n in result["notices"]] == ["counterpart_version_not_found"]
    assert "lists 5.1.4 as the latest release of django." in result["summary"]


def test_a_dependency_declared_by_url_is_not_called_unrelated() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"lib": "github:example-org/lib#v2"}
            ),
            npm_url("lib", "2.0.0"): npm_manifest("lib", "2.0.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "lib", "2.0.0")
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert [cause["kind"] for cause in result["decision_causes"]] == [
        "declared_without_range"
    ]
    assert result["summary"] == (
        "npm:app 1.0.0 declares npm:lib 2.0.0's package by a URL, path, repository or "
        "tag rather than a version range, so that declaration neither admits nor "
        "excludes it."
    )
    (evidence,) = result["evidence"]
    assert evidence["expression"] == "github:example-org/lib#v2"


def test_pypi_python_that_is_not_found_points_at_the_runtime() -> None:
    fetcher = FakeFetcher(
        payloads={pypi_url("requests", "2.32.3"): pypi_release("requests", "2.32.3")}
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "requests", "2.32.3"),
        ("pypi", "python", "3.12.0"),
    )

    assert result["reason"] == "release_not_found"
    assert [n["code"] for n in result["notices"]] == [
        "runtime_named_as_package",
        "counterpart_package_not_found",
    ]
    assert 'pass namespace "runtime" with name "python"' in result["summary"]


def test_a_decided_verdict_on_the_node_package_gets_no_pointer() -> None:
    """A package that really depends on `npm:node` was asked about correctly."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"node": "^20.0.0"}
            ),
            npm_url("node", "20.1.0"): npm_manifest("node", "20.1.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "node", "20.1.0")
    )

    assert result["verdict"] == "supported"
    assert result["notices"] == []
    assert "runtime" not in result["summary"]


def test_a_missing_release_is_reported_apart_from_a_failed_lookup() -> None:
    service = build_service(FakeFetcher())
    missing = _check(
        service, ("pypi", "example-pkg", "9.9"), ("runtime", "python", "3.13.0")
    )
    assert missing["verdict"] == "unknown"
    assert missing["reason"] == "release_not_found"
    assert _outcome(missing, "pypi_json") == "not_found"

    failing = _check(
        build_service(
            FakeFetcher(failures={pypi_url("example-pkg", "9.9"): "timeout"})
        ),
        ("pypi", "example-pkg", "9.9"),
        ("runtime", "python", "3.13.0"),
    )
    assert failing["reason"] == "lookup_failed"
    assert _outcome(failing, "pypi_json") == "failed"
    assert failing["summary"].endswith(
        " The pypi_json lookup for pypi:example-pkg 9.9 failed: the request timed out."
    )


@pytest.mark.parametrize("tool", ["check", "context"])
@pytest.mark.parametrize(
    "identity",
    [
        {"name": "example-pkg", "version": "2.0"},
        {"name": "another-pkg", "version": "1.0"},
        {"version": "1.0"},
        {"name": "example-pkg"},
        {},
        {"name": None, "version": "1.0"},
        {"name": "example-pkg", "version": None},
        {"name": 7, "version": "1.0"},
        {"name": "example-pkg", "version": 7},
        {"name": "invalid name!", "version": "1.0"},
        {"name": "example-pkg", "version": "invalid"},
    ],
)
def test_invalid_pypi_identity_fails_both_tools_without_evidence(
    tool: str, identity: dict[str, object]
) -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): {
                "info": {
                    **identity,
                    "requires_python": ">=3.10,<4",
                    "requires_dist": ["helper>=1"],
                    "classifiers": ["Programming Language :: Python :: 3.13"],
                }
            }
        }
    )
    service = build_service(fetcher)
    target = ("pypi", "example-pkg", "1.0")
    if tool == "check":
        result = _check(service, target, ("runtime", "python", "3.13.0"))
        assert result["verdict"] == "unknown"
        assert "verdict_evidence_ids" not in result
    else:
        result = _context(service, target)
        assert result["availability"] == "unknown"
        assert result["constraints"] == []

    assert result["reason"] == "lookup_failed"
    assert result["evidence"] == []
    assert result["summary"].endswith(
        " The pypi_json lookup for pypi:example-pkg 1.0 failed: "
        "the document was not in the shape the source documents."
    )
    row = _row(result, "pypi_json")
    assert row["target"] == {
        "namespace": "pypi",
        "name": "example-pkg",
        "version": "1.0",
    }
    assert row["outcome"] == "failed"
    assert row["detail"] == "invalid_document"


@pytest.mark.parametrize("declared", ["v1.0", "1.0.0"])
def test_a_non_canonical_metadata_spelling_still_answers_the_question(
    declared: str,
) -> None:
    """A legacy spelling PyPI accepted at publish time must not cost the caller an answer.

    ``v1.0`` and ``1.0.0`` are both release 1.0 under PEP 440. The caller boundary would
    refuse either as input, but refusing them *here* would report a release the server
    successfully read as an unreadable document.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("example-pkg", "1.0"): {
                "info": {
                    "name": "example-pkg",
                    "version": declared,
                    "requires_python": ">=3.10,<4",
                }
            }
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "example-pkg", "1.0"),
        ("runtime", "python", "3.13.0"),
    )
    assert result["verdict"] == "supported"
    assert _outcome(result, "pypi_json") == "ok"


def test_a_pypi_context_404_remains_release_not_found() -> None:
    result = _context(build_service(FakeFetcher()), ("pypi", "example-pkg", "1.0"))
    assert result["availability"] == "unknown"
    assert result["reason"] == "release_not_found"
    assert _outcome(result, "pypi_json") == "not_found"
    assert result["constraints"] == []
    assert result["evidence"] == []


def test_context_for_a_missing_release_points_at_the_latest_one() -> None:
    fetcher = FakeFetcher(
        payloads={pypi_project_url("django"): pypi_project("django", "5.1.4")}
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.1.99"))

    assert result["reason"] == "release_not_found"
    assert result["notices"] == [
        {"code": "subject_version_not_found", "evidence_ids": [], "detail": "5.1.4"}
    ]
    assert result["summary"].endswith(
        " The pypi registry lists 5.1.4 as the latest release of django."
    )
    assert _outcome(result, "pypi_latest") == "ok"
    assert result["limitations"] == []


def test_context_for_a_missing_npm_package_says_the_name_is_unknown() -> None:
    result = _context(build_service(FakeFetcher()), ("npm", "no-such-pkg", "1.0.0"))

    assert result["reason"] == "release_not_found"
    assert [n["code"] for n in result["notices"]] == ["subject_package_not_found"]
    assert result["summary"].endswith(
        " The npm registry has no package named no-such-pkg."
    )
    assert _outcome(result, "npm_latest") == "not_found"


def test_a_capitalised_npm_name_points_at_its_registered_lowercase_spelling() -> None:
    """`React` is not registered; `react` is, and npm names are case-sensitive."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("react-dom", "18.3.1"): npm_manifest(
                "react-dom", "18.3.1", peer_dependencies={"react": "^18.3.1"}
            ),
            npm_packument_url("react"): npm_packument(
                "react", {"18.3.1": "2024-04-26T16:42:56.161Z"}, latest="18.3.1"
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react-dom", "18.3.1"),
        ("npm", "React", "18.3.1"),
    )

    assert result["reason"] == "release_not_found"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_package_not_found"
    assert notice["detail"] == "react"
    assert result["summary"].endswith(
        " The npm registry has no package named React. npm package names are "
        "case-sensitive, and a package named react exists."
    )
    assert _outcome(result, "npm_latest", "React") == "not_found"
    assert _outcome(result, "npm_latest", "react") == "ok"


def test_a_capitalised_npm_name_with_no_lowercase_match_suggests_nothing() -> None:
    result = _context(build_service(FakeFetcher()), ("npm", "NoSuchPkg", "1.0.0"))

    (notice,) = result["notices"]
    assert notice["code"] == "subject_package_not_found"
    assert notice.get("detail") is None
    assert result["summary"].endswith(
        " The npm registry has no package named NoSuchPkg."
    )
    assert _outcome(result, "npm_latest", "nosuchpkg") == "not_found"


def test_a_lowercase_npm_name_that_is_unknown_is_looked_up_once() -> None:
    result = _context(build_service(FakeFetcher()), ("npm", "no-such-pkg", "1.0.0"))

    rows = [c for c in result["sources_checked"] if c["source"] == "npm_latest"]
    assert len(rows) == 1


def test_context_that_failed_to_read_the_release_looks_nothing_else_up() -> None:
    """`lookup_failed` says nothing about existence, so there is nothing to point at."""
    fetcher = FakeFetcher(failures={pypi_url("django", "5.1.99"): "status_503"})
    result = _context(build_service(fetcher), ("pypi", "django", "5.1.99"))

    assert result["reason"] == "lookup_failed"
    assert result["notices"] == []
    assert pypi_project_url("django") not in fetcher.calls


def test_the_call_level_budget_cancels_owned_lookups_and_returns_unknown() -> None:
    fetcher = SlowFetcher()
    result = _check(
        build_service(fetcher, request_budget_seconds=0.01),
        ("pypi", "app", "1.0"),
        ("pypi", "dependency", "1.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "lookup_failed"
    assert _outcome(result, "pypi_json") == "failed"
    # Both release documents and both projects' status pages.
    assert fetcher.cancelled == 4


def test_ranges_split_by_python_version_name_their_markers() -> None:
    """pandas 2.2.3 writes one numpy range per span of Python versions."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("pandas", "2.2.3"): pypi_release(
                "pandas",
                "2.2.3",
                requires_dist=[
                    'numpy>=1.22.4; python_version < "3.11"',
                    'numpy>=1.23.2; python_version == "3.11"',
                    'numpy>=1.26.0; python_version >= "3.12"',
                ],
            ),
            pypi_url("numpy", "1.26.4"): pypi_release("numpy", "1.26.4"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "pandas", "2.2.3"), ("pypi", "numpy", "1.26.4")
    )

    assert result["verdict"] == "supported"
    assert result["summary"].endswith(
        ' Declared ranges: >=1.22.4 where python_version < "3.11"; >=1.23.2 where '
        'python_version == "3.11"; >=1.26.0 where python_version >= "3.12".'
    )


def test_a_marker_guarded_dependency_stays_undecided() -> None:
    """The server is never given the environment, so it does not assume one."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=['backport>=1.0; python_version < "3.11"']
            ),
            pypi_url("backport", "1.5"): pypi_release("backport", "1.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "backport", "1.5")
    )

    assert result["verdict"] == "unknown"
    assert "marker_guarded_claim" in _codes(result, "limitations")


def test_a_conditional_requirement_rejecting_the_release_withholds_supported() -> None:
    """The unconditional entry admits 2.5; the guarded one rejects it on older Pythons.

    Reading only the unconditional line would answer `supported`, which is false
    wherever `python_version < "3.9"` holds, and the request does not state the environment.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app",
                "1.0",
                requires_dist=["lib<3,>=1", 'lib<2; python_version < "3.9"'],
                uploaded="2025-01-01T00:00:00.000000Z",
            ),
            pypi_url("lib", "2.5"): pypi_release(
                "lib", "2.5", uploaded="2024-01-01T00:00:00.000000Z"
            ),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "lib", "2.5")
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    [cause] = result["decision_causes"]
    assert cause["kind"] == "conditional_claim"
    assert cause["condition"]["expression"] == 'python_version < "3.9"'
    assert "conditional on" in result["summary"]


def test_a_conditional_requirement_admitting_the_release_keeps_supported() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app",
                "1.0",
                requires_dist=["lib<3,>=1", 'lib>=2; python_version >= "3.12"'],
            ),
            pypi_url("lib", "2.5"): pypi_release("lib", "2.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "lib", "2.5")
    )

    assert result["verdict"] == "supported"
    assert "marker_guarded_claim" in _codes(result, "limitations")


def test_an_extra_guarded_dependency_stays_undecided() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=['extras-only>=1.0; extra == "dev"']
            ),
            pypi_url("extras-only", "1.5"): pypi_release("extras-only", "1.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "extras-only", "1.5")
    )

    assert "extra_guarded_claim" in _codes(result, "limitations")


def test_a_yanked_release_still_gets_a_verdict_plus_a_notice() -> None:
    """Yanking is a distribution state, not a compatibility judgement."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django",
                "5.2",
                requires_python=">=3.10,<3.14",
                yanked=True,
                yanked_reason="Broken sdist",
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.2"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "supported"
    assert "subject_yanked" in _codes(result, "notices")
    [notice] = result["notices"]
    assert notice["detail"] == "Broken sdist"
    assert result["summary"].endswith(
        " Declared range: >=3.10,<3.14. pypi:django 5.2 has been yanked from PyPI; pip "
        "installs it only when that exact version is pinned."
    )


def test_a_deprecated_npm_release_gets_a_notice_with_the_publisher_message() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"old-lib": "^2.0.0"}
            ),
            npm_url("old-lib", "2.1.0"): {
                **npm_manifest("old-lib", "2.1.0"),
                "deprecated": "old-lib is no longer maintained; use new-lib.",
            },
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "old-lib", "2.1.0")
    )

    assert result["verdict"] == "supported"
    assert result["notices"] == [
        {
            "code": "counterpart_deprecated",
            "evidence_ids": [],
            "detail": "old-lib is no longer maintained; use new-lib.",
        }
    ]
    # The publisher's message stays in the notice; the summary only says it exists.
    assert result["summary"].endswith(
        " npm:old-lib 2.1.0 is marked deprecated by its publisher, and npm warns when "
        "installing it."
    )
    assert "new-lib" not in result["summary"]


def test_context_reports_the_release_own_yank() -> None:
    """The context tool reads the same document, so it must not hide the withdrawal."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django",
                "5.2",
                requires_python=">=3.10,<3.14",
                yanked=True,
                yanked_reason="Broken sdist",
                requires_dist=[],
            )
        }
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.2"))

    assert result["availability"] == "available"
    assert result["notices"] == [
        {"code": "subject_yanked", "evidence_ids": [], "detail": "Broken sdist"}
    ]
    assert result["summary"] == (
        "pypi:django 5.2: 1 declared constraint(s) from registry metadata. "
        "It requires runtime:python >=3.10,<3.14. "
        "pypi:django 5.2 has been yanked from PyPI; pip installs it only when that "
        "exact version is pinned."
    )


def test_context_says_so_when_a_release_with_nothing_declared_is_deprecated() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("left-pad", "1.3.0"): {
                **npm_manifest("left-pad", "1.3.0"),
                "deprecated": "use String.prototype.padStart()",
            }
        }
    )
    result = _context(build_service(fetcher), ("npm", "left-pad", "1.3.0"))

    assert result["reason"] == "evidence_not_found"
    assert result["summary"] == (
        "No compatibility context was found for npm:left-pad 1.3.0. Its npm manifest "
        "lists no dependencies, peerDependencies, optionalDependencies or engines.node "
        "range. npm:left-pad 1.3.0 is marked deprecated by its publisher, and npm warns "
        "when installing it."
    )


def test_a_large_npm_package_uses_its_exact_version_manifest() -> None:
    """npm only warns on an engines mismatch unless `engine-strict` is set.

    The server is not told the caller's npm configuration, so it does not predict an
    install failure; it reports the publisher's stated range instead. A range closed above
    is a statement about every version it admits, so it carries the verdict on its own.
    """
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": "^18.0.0 || ^20.0.0 || ^22.0.0"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "supported"
    statement = next(
        e for e in result["evidence"] if e["id"] in result["verdict_evidence_ids"]
    )
    assert statement["scheme"] == "semver"
    assert statement["expression"] == "^18.0.0 || ^20.0.0 || ^22.0.0"
    assert "https://registry.npmjs.org/react/19.1.1" in fetcher.calls
    assert "https://registry.npmjs.org/react" not in fetcher.calls


def test_context_explains_that_npm_only_warns_on_engines_node() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18"}
            )
        }
    )
    context = _context(build_service(fetcher), ("npm", "react", "19.1.1"))

    (node,) = context["constraints"]
    assert node["relation"] == "supports"
    assert node["explanation"] == (
        "Declared in engines.node by the release metadata: npm warns on a Node.js "
        "outside the range but still installs unless engine-strict is set."
    )


def test_an_open_engines_node_range_is_not_read_as_support_for_every_later_node() -> (
    None
):
    """`engines.node: ">=18"` admits Node 22 but was never written about it.

    The ceiling rule applies to a tier B statement exactly as it does to a tier A gate.
    The exact-version manifest carries no publication date, so the cause is the missing
    order rather than a claim that Node 22 shipped later, and the statement is still
    named so the caller can read the range the publisher wrote.
    """
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert _kinds(result) == ["release_order_unavailable"]
    [cited] = result["decision_causes"][0]["evidence_ids"]
    statement = next(e for e in result["evidence"] if e["id"] == cited)
    assert statement["expression"] == ">=18"


@pytest.mark.parametrize(
    ("node", "verdict"),
    [("18.0.0", "supported"), ("22.17.0", "unknown")],
)
def test_a_closed_branch_of_an_engines_union_states_its_own_versions(
    node: str, verdict: str
) -> None:
    """In `^18.0.0 || >=20.0.0` the publisher closed the 18.x branch but not the rest."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("vite", "5.4.0"): npm_manifest(
                "vite", "5.4.0", engines={"node": "^18.0.0 || >=20.0.0"}
            )
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "vite", "5.4.0"), ("runtime", "node", node)
    )

    assert result["verdict"] == verdict
    # Both releases fall inside the range, so npm has nothing to warn about.
    assert all(n["code"] != "engines_node_mismatch" for n in result["notices"])


@pytest.mark.parametrize(
    ("engines", "node", "position"),
    [
        ("^20.0.0 || ^22.0.0", "18.0.0", "below"),
        ("^18.0.0 || ^20.0.0", "22.17.0", "above"),
        ("^18.0.0 || ^22.0.0", "20.0.0", "between"),
    ],
)
def test_an_engines_range_that_misses_node_names_the_side(
    engines: str, node: str, position: str
) -> None:
    """A stated floor is not an exclusion, but "older than all of it" is worth saying."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("lint", "9.0.0"): npm_manifest(
                "lint", "9.0.0", engines={"node": engines}
            )
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "lint", "9.0.0"), ("runtime", "node", node)
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    [cause] = result["decision_causes"]
    assert cause["kind"] == "claim_outside_range"
    assert cause["position"] == position
    (notice,) = [n for n in result["notices"] if n["code"] == "engines_node_mismatch"]
    assert notice["evidence_ids"] == cause["evidence_ids"]
    assert (
        f" npm warns (EBADENGINE) when installing npm:lint 9.0.0 on runtime:node {node}, "
        "which its engines.node range leaves out, and refuses when engine-strict is set."
    ) in result["summary"]
    if position == "below":
        assert result["summary"].startswith(
            f"runtime:node {node} is older than every version"
        )


def test_a_prerelease_node_gets_no_engines_mismatch_notice() -> None:
    """npm's engine check includes pre-releases, unlike its dependency ranges."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("lint", "9.0.0"): npm_manifest(
                "lint", "9.0.0", engines={"node": ">=18"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "lint", "9.0.0"),
        ("runtime", "node", "22.0.0-rc.1"),
    )

    assert all(n["code"] != "engines_node_mismatch" for n in result["notices"])
    assert "EBADENGINE" not in result["summary"]


@pytest.mark.parametrize("engines", [None, {"npm": ">=8"}])
def test_a_release_without_engines_node_says_npm_installs_it_anywhere(
    engines: dict[str, str] | None,
) -> None:
    """vue 3.5.13 declares no engines.node: the manifest was read and states no range."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("vue", "3.5.13"): npm_manifest("vue", "3.5.13", engines=engines)
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "vue", "3.5.13"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "evidence_not_found"
    (notice,) = result["notices"]
    assert notice["code"] == "engines_node_undeclared"
    assert notice["evidence_ids"] == []
    assert result["summary"] == (
        "No source relating npm:vue 3.5.13 to runtime:node 22.17.0 was found. "
        "npm:vue 3.5.13 declares no engines.node range, so npm checks no Node.js "
        "version when installing it; its publisher states nothing about which versions "
        "it runs on."
    )


def test_a_release_with_engines_node_gets_no_undeclared_notice() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("lint", "9.0.0"): npm_manifest(
                "lint", "9.0.0", engines={"node": ">=18"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "lint", "9.0.0"),
        ("runtime", "node", "16.0.0"),
    )

    assert all(n["code"] != "engines_node_undeclared" for n in result["notices"])


def test_a_closed_branch_of_a_dependency_union_is_supported() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"library": "^1.0.0 || >=3.0.0"}
            ),
            npm_url("library", "1.5.0"): npm_manifest("library", "1.5.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "app", "1.0.0"), ("npm", "library", "1.5.0")
    )

    assert result["verdict"] == "supported"


def test_an_open_npm_dependency_without_release_times_stays_unknown() -> None:
    """The exact-version manifest carries no publication date, so nothing can be ordered.

    The cause has to say that rather than claim the counterpart shipped later: npm never
    reports a release date, so the ordering the `open_upper_bound` sentence asserts is one
    this server can never have read on an npm pair.
    """
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"library": ">=2.0.0"}
            ),
            npm_url("library", "2.1.0"): npm_manifest("library", "2.1.0"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "app", "1.0.0"),
        ("npm", "library", "2.1.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert _kinds(result) == ["release_order_unavailable"]
    # No `next_actions`: re-asking about a newer declaring release returns this same cause.
    assert "next_actions" not in result["decision_causes"][0]
    assert "was released after it" not in result["summary"]


def test_an_exactly_pinned_npm_dependency_is_supported() -> None:
    """An exact pin closes the range on both sides, so no date is needed to decide it.

    node-semver spells a bare pin with the empty operator, which is why this reached the
    open-ceiling branch at all. A pin is the strongest statement a manifest can make about
    a counterpart, and reading it as an open ceiling turned it into a permanent unknown.
    """
    fetcher = FakeFetcher(
        payloads={
            npm_url("app", "1.0.0"): npm_manifest(
                "app", "1.0.0", dependencies={"library": "2.1.0"}
            ),
            npm_url("library", "2.1.0"): npm_manifest("library", "2.1.0"),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "app", "1.0.0"),
        ("npm", "library", "2.1.0"),
    )

    assert result["verdict"] == "supported"


# --------------------------------------------------------------------------------------
# get_compatibility_context
# --------------------------------------------------------------------------------------


def test_a_release_declaring_constraints_has_an_available_context() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django",
                "5.2",
                requires_python=">=3.10,<3.14",
                requires_dist=["asgiref>=3.8"],
            )
        }
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.2"))

    assert result["availability"] == "available"
    assert {c["counterpart"]["name"] for c in result["constraints"]} == {
        "python",
        "asgiref",
    }
    for constraint in result["constraints"]:
        assert constraint["evidence_ids"]
    (asgiref,) = [
        c for c in result["constraints"] if c["counterpart"]["name"] == "asgiref"
    ]
    assert asgiref["explanation"] == (
        "Declared as Requires-Dist by the release metadata: pip installs one copy for "
        "the whole environment, which must satisfy this range."
    )
    (python,) = [
        c for c in result["constraints"] if c["counterpart"]["name"] == "python"
    ]
    assert python["explanation"] == (
        "Declared as Requires-Python by the release metadata: pip does not install "
        "this release on a Python outside the range."
    )


def test_an_optional_dependency_gates_a_pair_and_is_explained_as_optional() -> None:
    """chokidar 3.6.0 lists fsevents only in optionalDependencies."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("chokidar", "3.6.0"): npm_manifest(
                "chokidar",
                "3.6.0",
                dependencies={"anymatch": "~3.1.2"},
                optional_dependencies={"fsevents": "~2.3.2"},
            ),
            npm_url("fsevents", "2.3.3"): npm_manifest("fsevents", "2.3.3"),
            npm_url("fsevents", "1.2.13"): npm_manifest("fsevents", "1.2.13"),
        }
    )
    service = build_service(fetcher)

    supported = _check(
        service, ("npm", "chokidar", "3.6.0"), ("npm", "fsevents", "2.3.3")
    )
    assert supported["verdict"] == "supported"
    (evidence,) = supported["evidence"]
    assert 'optionalDependencies["fsevents"] = "~2.3.2"' in evidence["substantiates"]
    excluded = _check(
        service, ("npm", "chokidar", "3.6.0"), ("npm", "fsevents", "1.2.13")
    )
    assert excluded["verdict"] == "unsupported"

    context = _context(service, ("npm", "chokidar", "3.6.0"))
    explanations = {
        c["counterpart"]["name"]: c["explanation"] for c in context["constraints"]
    }
    assert explanations["fsevents"].startswith("Declared as an optional dependency")
    assert explanations["anymatch"].startswith("Declared as a dependency")


def test_an_optional_dependency_overrides_the_same_name_in_dependencies() -> None:
    """npm reads the optional entry when a name appears in both sections."""
    fetcher = FakeFetcher(
        payloads={
            npm_url("pkg", "1.0.0"): npm_manifest(
                "pkg",
                "1.0.0",
                dependencies={"dep": "^1.0.0"},
                optional_dependencies={"dep": "^2.0.0"},
            ),
            npm_url("dep", "2.1.0"): npm_manifest("dep", "2.1.0"),
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "pkg", "1.0.0"), ("npm", "dep", "2.1.0")
    )

    assert result["verdict"] == "supported"
    (evidence,) = result["evidence"]
    assert evidence["substantiates"].startswith(
        'pkg 1.0.0 declares optionalDependencies["dep"]'
    )


def test_an_optional_peer_is_explained_as_optional_and_still_decides_a_pair() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("vite", "5.4.0"): npm_manifest(
                "vite",
                "5.4.0",
                peer_dependencies={"terser": "^5.4.0", "lightningcss": "^1.21.0"},
                optional_peers=("terser",),
            ),
            npm_url("terser", "4.8.1"): npm_manifest("terser", "4.8.1"),
        }
    )
    service = build_service(fetcher)
    context = _context(service, ("npm", "vite", "5.4.0"))
    explanations = {
        c["counterpart"]["name"]: c["explanation"] for c in context["constraints"]
    }
    assert explanations["terser"].startswith("Declared as an optional peer")
    assert explanations["lightningcss"].startswith("Declared as a peer")
    assert context["summary"].endswith(
        " Optional, so npm can leave them uninstalled: 1 of them."
    )

    # An installed copy outside the range is still a conflict npm reports.
    result = _check(service, ("npm", "vite", "5.4.0"), ("npm", "terser", "4.8.1"))
    assert result["verdict"] == "unsupported"


def test_a_context_lookup_failure_is_a_normal_unknown() -> None:
    fetcher = FakeFetcher(failures={pypi_url("example-framework", "5.2"): "timeout"})
    result = _context(build_service(fetcher), ("pypi", "example-framework", "5.2"))

    assert result["availability"] == "unknown"
    assert result["reason"] == "lookup_failed"
    assert result["constraints"] == []
    assert result["evidence"] == []


def test_a_runtime_context_reports_its_release_date_and_end_of_life() -> None:
    """A runtime declares nothing, so its own publisher's two facts are the material.

    Both official documents are read here, unlike on the verdict path's declaring side:
    the end-of-life date is what the response rests on rather than something bounding
    someone else's gate, so `sources_checked` names the schedule it came from.
    """
    fetcher = FakeFetcher()
    result = _context(build_service(fetcher), ("runtime", "python", "3.8.0"))

    assert result["availability"] == "available"
    assert result["constraints"] == []
    assert result["lifecycle"] == {
        "released_at": "2019-10-14",
        "end_of_life": {"status": "published", "at": "2024-10-07"},
    }
    # The schedule was read on 2026-08-12, after that date, so the sentence says so.
    assert result["summary"] == (
        "runtime:python 3.8.0 was released on 2019-10-14; "
        "its release line reached end of life on 2024-10-07."
    )
    assert PYTHON_RELEASE_CYCLE_URL in fetcher.calls
    assert {check["source"] for check in result["sources_checked"]} == {
        "python_release_index",
        "python_release_cycle",
    }


def test_a_month_precision_end_of_life_is_reported_as_unpublished() -> None:
    """Upstream states `2029-10` for a line still in support; a day is not invented."""
    result = _context(build_service(FakeFetcher()), ("runtime", "python", "3.13.0"))

    assert result["availability"] == "available"
    assert result["lifecycle"]["end_of_life"] == {"status": "unpublished"}


def test_an_unreadable_schedule_narrows_a_runtime_context_without_withdrawing_it() -> (
    None
):
    """The index is required and the schedule is not, on this path too."""
    fetcher = FakeFetcher(failures={PYTHON_RELEASE_CYCLE_URL: "timeout"})
    result = _context(build_service(fetcher), ("runtime", "python", "3.13.0"))

    assert result["availability"] == "available"
    assert result["lifecycle"]["released_at"] == "2024-10-07"
    assert result["lifecycle"]["end_of_life"] == {
        "status": "unavailable",
        "detail": "timeout",
    }
    assert _codes(result, "limitations") == ["source_unavailable"]


def test_a_node_context_answers_from_its_own_two_documents() -> None:
    """Same shape for the other runtime: neither namespace is answerable in one tool only."""
    result = _context(build_service(FakeFetcher()), ("runtime", "node", "22.17.0"))

    assert result["availability"] == "available"
    assert result["lifecycle"] == {
        "released_at": "2025-06-24",
        "end_of_life": {"status": "published", "at": "2027-04-30"},
    }
    assert result["summary"] == (
        "runtime:node 22.17.0 was released on 2025-06-24; "
        "its release line reaches end of life on 2027-04-30."
    )


def test_a_runtime_release_the_index_does_not_list_has_no_lifecycle() -> None:
    """`release_not_found` still outranks everything; a lifecycle cannot assert existence."""
    result = _context(build_service(FakeFetcher()), ("runtime", "python", "3.13.99"))

    assert result["availability"] == "unknown"
    assert result["reason"] == "release_not_found"
    assert result["lifecycle"] is None


def test_a_registry_context_carries_no_lifecycle() -> None:
    """A PyPI release has no support schedule, and `null` says so without a fourth status."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10"
            )
        }
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.2"))

    assert result["availability"] == "available"
    assert result["lifecycle"] is None


def test_context_collection_obeys_the_call_level_budget() -> None:
    fetcher = SlowFetcher()
    result = _context(
        build_service(fetcher, request_budget_seconds=0.01),
        ("pypi", "slow-package", "1.0"),
    )

    assert result["availability"] == "unknown"
    assert result["reason"] == "lookup_failed"
    assert _outcome(result, "pypi_json") == "failed"
    # The release document and the project's status page.
    assert fetcher.cancelled == 2


def test_a_release_with_no_material_is_unknown_rather_than_an_empty_available() -> None:
    fetcher = FakeFetcher(
        payloads={pypi_url("bare-pkg", "1.0"): pypi_release("bare-pkg", "1.0")}
    )
    result = _context(build_service(fetcher), ("pypi", "bare-pkg", "1.0"))

    assert result["availability"] == "unknown"
    assert result["reason"] == "evidence_not_found"
    assert result["constraints"] == []


def test_the_server_never_claims_anything_about_a_codebase() -> None:
    """02 refuses codebase input, so no response field may reference one."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10,<3.14"
            )
        }
    )
    result = _context(build_service(fetcher), ("pypi", "django", "5.2"))
    forbidden = {"repository_path", "project", "codebase", "lockfile", "manifest"}
    assert not forbidden & set(result)


# --------------------------------------------------------------------------------------
# Caching
# --------------------------------------------------------------------------------------


def test_a_repeated_lookup_is_served_from_cache() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10,<3.14"
            )
        }
    )
    service = build_service(fetcher)
    first = _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.13.0"))
    calls_after_first = len(fetcher.calls)
    second = _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.12.0"))

    assert len(fetcher.calls) == calls_after_first
    assert first["verdict"] == second["verdict"] == "supported"


def test_concurrent_requests_share_one_fetch_per_document() -> None:
    """A cold cache costs one request per document, however many callers arrive."""

    class YieldingFetcher(FakeFetcher):
        # A real fetch suspends while waiting on the network; without that, each caller
        # would finish before the next one started and nothing would overlap.
        @override
        async def get_json(
            self, url: str, *, keep: frozenset[str] | None = None
        ) -> HttpResult:
            await asyncio.sleep(0.01)
            return await super().get_json(url)

    fetcher = YieldingFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18 <23"}
            )
        }
    )
    service = build_service(fetcher)

    async def five_at_once() -> list[str]:
        results = await asyncio.gather(
            *(
                service.check_compatibility(
                    parse_target("npm", "react", "19.1.1"),
                    parse_target("runtime", "node", "22.17.0"),
                )
                for _ in range(5)
            )
        )
        return [result.model_dump(mode="json")["verdict"] for result in results]

    assert asyncio.run(five_at_once()) == ["supported"] * 5
    assert fetcher.calls.count(npm_url("react", "19.1.1")) == 1
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 1


def test_a_failed_registry_lookup_is_not_cached() -> None:
    """One timeout must not be replayed as `lookup_failed` for the whole TTL."""
    url = pypi_url("django", "5.2")
    fetcher = FakeFetcher(failures={url: "timeout"})
    service = build_service(fetcher)
    first = _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.13.0"))
    assert first["reason"] == "lookup_failed"

    fetcher.failures = {}
    fetcher.payloads = {
        url: pypi_release("Django", "5.2", requires_python=">=3.10,<3.14")
    }
    second = _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.13.0"))

    assert second["verdict"] == "supported"
    assert fetcher.calls.count(url) == 2


def test_a_missing_registry_release_is_cached() -> None:
    """A 404 is an answer the registry gave, so it is kept like a document."""
    url = pypi_url("django", "9.9")
    fetcher = FakeFetcher()
    service = build_service(fetcher)
    for _ in range(2):
        result = _check(
            service, ("pypi", "django", "9.9"), ("runtime", "python", "3.13.0")
        )
        assert result["reason"] == "release_not_found"
    assert fetcher.calls.count(url) == 1


@pytest.mark.parametrize(
    ("subject", "counterpart"),
    [
        (("pypi", "django", "5.2"), ("npm", "react", "19.1.1")),
        (("pypi", "django", "5.2"), ("runtime", "node", "22.17.0")),
        (("npm", "react", "19.1.1"), ("runtime", "python", "3.13.0")),
        (("runtime", "python", "3.13.0"), ("runtime", "python", "3.12.0")),
    ],
)
def test_every_unregistered_pair_ends_in_relation_not_supported(
    subject: tuple[str, str, str], counterpart: tuple[str, str, str]
) -> None:
    result = _check(build_service(FakeFetcher()), subject, counterpart)
    assert result["reason"] == "relation_not_supported"


# --------------------------------------------------------------------------------------
# Decision causes and per-target lookups
#
# These are the properties the response contract now rests on. Each one used to be
# derivable only by re-reading prose - a summary sentence, an `explanation` string, or a
# merged `sources_checked` row - and each is asserted here as structure instead.
# --------------------------------------------------------------------------------------


def _app_requiring(marker: str, dependency: str = "helper") -> FakeFetcher:
    return FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=[f"{dependency}>=1.0; {marker}"]
            ),
            pypi_url(dependency, "1.5"): pypi_release(dependency, "1.5"),
        }
    )


def test_an_environment_marker_reaches_the_response_verbatim() -> None:
    """The marker survives registry text -> claim -> cause -> response without a rewrite."""
    result = _check(
        build_service(_app_requiring('sys_platform == "win32"')),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    assert result["reason"] == "insufficient_evidence"
    (cause,) = result["decision_causes"]
    assert cause["kind"] == "conditional_claim"
    assert cause["condition"] == {
        "kind": "environment_marker",
        "expression": 'sys_platform == "win32"',
        "variables": ["sys_platform"],
    }
    # And the summary quotes that same string rather than paraphrasing the condition.
    assert 'sys_platform == "win32"' in result["summary"]


def test_an_extra_guard_is_reported_as_an_extra_not_an_environment() -> None:
    """`extra` is selected by the installing project, not read from the environment."""
    result = _check(
        build_service(_app_requiring('extra == "argon2"')),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    (cause,) = result["decision_causes"]
    assert cause["condition"]["kind"] == "extra_marker"
    assert cause["condition"]["expression"] == 'extra == "argon2"'
    assert "does not state its extras" in result["summary"]


@pytest.mark.parametrize(
    ("range_", "reading", "sentence"),
    [
        (
            ">=1.0,<2",
            "admits",
            " Where it applies, its declared range <2,>=1.0 admits pypi:helper 1.5.",
        ),
        (
            ">=1.0",
            "admits_without_upper_bound",
            " Where it applies, its declared range >=1.0 includes pypi:helper 1.5 but "
            "has no upper bound.",
        ),
        (
            "<1.2",
            "excludes",
            " Where it applies, its declared range <1.2 excludes pypi:helper 1.5.",
        ),
    ],
)
def test_a_conditional_cause_reports_what_its_range_says_where_it_applies(
    range_: str, reading: str, sentence: str
) -> None:
    """httpx 0.28.1 needs `h2>=3,<5` only under `extra == "http2"`."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=[f'helper{range_}; extra == "http2"']
            ),
            pypi_url("helper", "1.5"): pypi_release("helper", "1.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "helper", "1.5")
    )

    assert result["verdict"] == "unknown"
    (cause,) = result["decision_causes"]
    assert cause["range_reading"] == reading
    assert result["summary"].endswith(sentence)


def test_a_conditional_requirement_naming_no_range_adds_no_range_sentence() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=['helper; extra == "http2"']
            ),
            pypi_url("helper", "1.5"): pypi_release("helper", "1.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "helper", "1.5")
    )

    (cause,) = result["decision_causes"]
    assert cause["range_reading"] == "admits_without_upper_bound"
    assert "Where it applies" not in result["summary"]


def test_a_platform_marker_leads_the_summary_over_any_extra() -> None:
    """sqlalchemy 2.0.36 needs greenlet on common platforms and under six async extras."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app",
                "1.0",
                requires_dist=[
                    'helper!=0.4.17; python_version < "3.13" and '
                    'platform_machine == "x86_64"',
                    'helper!=0.4.17; extra == "asyncio"',
                    'helper!=0.4.17; extra == "aiomysql"',
                ],
            ),
            pypi_url("helper", "1.5"): pypi_release("helper", "1.5"),
        }
    )
    result = _check(
        build_service(fetcher), ("pypi", "app", "1.0"), ("pypi", "helper", "1.5")
    )

    first = result["decision_causes"][0]
    assert first["condition"]["kind"] == "environment_marker"
    assert "platform_machine" in result["summary"]
    assert "aiomysql" not in result["summary"]


def test_every_cause_cites_evidence_that_resolves_in_the_same_response() -> None:
    result = _check(
        build_service(_app_requiring('sys_platform == "win32"')),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    known = {item["id"] for item in result["evidence"]}
    cited = {i for cause in result["decision_causes"] for i in cause["evidence_ids"]}
    assert cited
    assert cited <= known


def test_a_decided_verdict_carries_no_decision_causes() -> None:
    """Only an `unknown` has a question left open, so only it can name a cause."""
    result = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=["helper>=1.0"]
                    ),
                    pypi_url("helper", "1.5"): pypi_release("helper", "1.5"),
                }
            )
        ),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    assert result["verdict"] == "supported"
    assert "decision_causes" not in result


def test_the_same_source_read_for_two_targets_stays_two_rows() -> None:
    """A merged row cannot say which release was actually confirmed to exist."""
    result = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=["helper>=1.0"]
                    ),
                    pypi_url("helper", "1.5"): pypi_release("helper", "1.5"),
                }
            )
        ),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    registry = [c for c in result["sources_checked"] if c["source"] == "pypi_json"]
    assert [(c["role"], c["target"]["name"], c["outcome"]) for c in registry] == [
        ("declaring", "app", "ok"),
        ("declared_about", "helper", "ok"),
    ]
    assert all(check["required"] for check in registry)


def test_one_side_failing_does_not_swallow_the_other_side_succeeding() -> None:
    result = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=["helper>=1.0"]
                    )
                },
                failures={pypi_url("helper", "1.5"): "timeout"},
            )
        ),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )

    assert _outcome(result, "pypi_json", "app") == "ok"
    assert _outcome(result, "pypi_json", "helper") == "failed"


def test_a_failed_counterpart_lookup_is_not_reported_as_a_missing_release() -> None:
    """The server never got an answer, so it must not assert that the release is absent.

    Both releases are premises of the verdict, so both lookups are required. Treating the
    counterpart as optional - as an earlier version did - let a timeout fall through to
    `release_not_found`, which states as fact something the server did not learn.
    """
    failing = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=["helper>=1.0"]
                    )
                },
                failures={pypi_url("helper", "1.5"): "timeout"},
            )
        ),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )
    assert failing["reason"] == "lookup_failed"

    # A confirmed 404 is a different answer and keeps its own reason.
    absent = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=["helper>=1.0"]
                    )
                }
            )
        ),
        ("pypi", "app", "1.0"),
        ("pypi", "helper", "1.5"),
    )
    assert absent["reason"] == "release_not_found"


def test_a_reversed_reading_labels_roles_by_the_declaration_not_the_arguments() -> None:
    """Under `direction: reversed` the roles must follow the declaring side, not input order."""
    result = _check(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_python=">=3.10,<3.14"
                    )
                }
            )
        ),
        ("runtime", "python", "3.13.0"),
        ("pypi", "app", "1.0"),
    )

    assert result["relation"]["direction"] == "reversed"
    roles = {
        (check["role"], check["target"]["namespace"])
        for check in result["sources_checked"]
    }
    assert ("declaring", "pypi") in roles
    assert ("declared_about", "runtime") in roles
    assert result["summary"].endswith(
        "The arguments were read in reverse: the declaration comes from pypi:app 1.0."
    )


def test_a_marker_that_cannot_be_settled_is_never_reported_as_decided() -> None:
    """A marker naming nothing PEP 508 defines is undecidable, not constant.

    `"a" == "a"` looks like a tautology, but `packaging` reads the right-hand side as an
    environment key, so evaluating it without an environment fails. The conservative
    reading is the correct one: the server does not know, and says so.
    """
    result = _context(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app", "1.0", requires_dist=['helper>=1.0; "a" == "a"']
                    )
                }
            )
        ),
        ("pypi", "app", "1.0"),
    )

    (constraint,) = result["constraints"]
    assert constraint["condition"]["kind"] == "environment_marker"
    assert constraint["condition"]["variables"] == []


def test_context_constraints_carry_a_structured_condition() -> None:
    result = _context(
        build_service(
            FakeFetcher(
                payloads={
                    pypi_url("app", "1.0"): pypi_release(
                        "app",
                        "1.0",
                        requires_dist=[
                            "plain>=1.0",
                            'guarded>=1.0; sys_platform == "win32"',
                            'optional>=1.0; extra == "fast"',
                        ],
                    )
                }
            )
        ),
        ("pypi", "app", "1.0"),
    )

    by_name = {c["counterpart"]["name"]: c["condition"] for c in result["constraints"]}
    assert by_name["plain"] == {"kind": "unconditional"}
    assert by_name["guarded"]["kind"] == "environment_marker"
    assert by_name["guarded"]["variables"] == ["sys_platform"]
    assert by_name["optional"]["kind"] == "extra_marker"


# --------------------------------------------------------------------------------------
# Runtime facts are fetched, not shipped
# --------------------------------------------------------------------------------------


def test_a_python_release_this_repository_never_heard_of_is_recognised() -> None:
    """The whole point of dropping the snapshot: no repository edit makes 3.99.0 exist.

    Nothing in this suite lists ``3.99.0``. It is answerable only because the official
    index, read for this request, lists it.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_python=">=3.10,<4.0"
            ),
            PYTHON_RELEASE_INDEX_URL: python_release_index({"3.99.0": "2031-10-07"}),
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.99.0"),
    )

    assert result["verdict"] == "supported"
    assert _outcome(result, "python_release_index") == "ok"


def test_a_version_absent_from_the_official_index_is_release_not_found() -> None:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_python=">=3.10")
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.13.99"),
    )

    assert result["reason"] == "release_not_found"
    assert _outcome(result, "python_release_index") == "not_found"


def test_an_unreadable_release_index_is_lookup_failed_not_release_not_found() -> None:
    """ "We could not look" must never be served as "it does not exist"."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_python=">=3.10")
        },
        failures={PYTHON_RELEASE_INDEX_URL: "timeout"},
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "lookup_failed"
    assert _outcome(result, "python_release_index") == "failed"
    assert (
        "The python_release_index lookup for runtime:python 3.13.0 failed"
        in (result["summary"])
    )
    assert "pypi_json lookup" not in result["summary"]


def test_an_unreadable_support_schedule_blocks_a_confident_verdict() -> None:
    """An optional failure does not fail the request, but it does not vanish either.

    The gate is satisfied and open-ended, so ``supported`` would rest entirely on the
    counterpart not having been end-of-life - the one thing the server could not check.
    """
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10"
            )
        },
        failures={PYTHON_RELEASE_CYCLE_URL: "transport_error"},
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.2"),
        ("runtime", "python", "3.12.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert [cause["kind"] for cause in result["decision_causes"]] == [
        "lifecycle_unavailable"
    ]
    assert "source_unavailable" in _codes(result, "limitations")
    schedule = _row(result, "python_release_cycle")
    assert (schedule["outcome"], schedule["required"], schedule["detail"]) == (
        "failed",
        False,
        "transport_error",
    )


def test_an_unpublished_end_of_life_is_not_reported_as_a_failure() -> None:
    """``3.12`` has only a month-precision date upstream; that is a fact, not a gap."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10"
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("pypi", "django", "5.2"),
        ("runtime", "python", "3.12.0"),
    )

    assert result["verdict"] == "supported"
    assert result["limitations"] == []
    assert _outcome(result, "python_release_cycle") == "ok"


def test_the_two_runtime_documents_are_reported_as_separate_rows() -> None:
    """One row each: merged, the caller could not tell which document failed."""
    fetcher = FakeFetcher(
        payloads={
            # Closed, so no publication date is needed and only these three are read.
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18 <23"}
            )
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    sources = {check["source"] for check in result["sources_checked"]}
    assert sources == {"npm_registry", "node_release_index", "node_release_schedule"}
    assert _row(result, "node_release_index")["required"] is True
    assert _row(result, "node_release_schedule")["required"] is False


def test_an_official_document_is_fetched_once_and_answers_every_version() -> None:
    """Keyed by source, not by release: one index serves every question about it."""
    fetcher = FakeFetcher(
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10,<3.14"
            )
        }
    )
    service = build_service(fetcher)
    _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.13.0"))
    _check(service, ("pypi", "django", "5.2"), ("runtime", "python", "3.12.0"))

    assert fetcher.calls.count(PYTHON_RELEASE_INDEX_URL) == 1
    assert fetcher.calls.count(PYTHON_RELEASE_CYCLE_URL) == 1


def test_a_failed_official_document_is_not_cached() -> None:
    """A source-keyed cache entry would replay one bad minute to every runtime question."""

    class FlakyFetcher(FakeFetcher):
        attempts: int = 0

        @override
        async def get_json(
            self, url: str, *, keep: frozenset[str] | None = None
        ) -> HttpResult:
            if url == NODE_RELEASE_INDEX_URL:
                self.attempts += 1
                if self.attempts == 1:
                    self.calls.append(url)
                    return HttpFailed(url=url, detail="transport_error")
            return await super().get_json(url)

    fetcher = FlakyFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18 <23"}
            )
        }
    )
    service = build_service(fetcher)

    first = _check(service, ("npm", "react", "19.1.1"), ("runtime", "node", "22.17.0"))
    second = _check(service, ("npm", "react", "19.1.1"), ("runtime", "node", "22.17.0"))

    assert first["reason"] == "lookup_failed"
    assert second["verdict"] == "supported"


def test_the_budget_cancels_both_runtime_documents_together() -> None:
    """The two runtime fetches share a scope, so neither outlives the response."""
    fetcher = SlowFetcher()
    result = _check(
        build_service(fetcher, request_budget_seconds=0.01),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "lookup_failed"
    assert _outcome(result, "python_release_index") == "failed"
    # The registry lookup, the project's status page and both official runtime
    # documents.
    assert fetcher.cancelled == 4


def test_a_stalled_schedule_does_not_withdraw_the_release_the_index_confirmed() -> None:
    """A budget spent on the optional document is an optional failure, not a required one.

    The release index answered; only the support schedule was still in flight when the
    budget expired. Reporting the index as ``failed`` would answer ``lookup_failed`` about
    a release whose existence and date the server had already read from python.org.
    """
    fetcher = StallingFetcher(
        {PYTHON_RELEASE_CYCLE_URL},
        payloads={
            pypi_url("django", "5.2"): pypi_release(
                "Django", "5.2", requires_python=">=3.10"
            )
        },
    )
    result = _check(
        build_service(fetcher, request_budget_seconds=0.05),
        ("pypi", "django", "5.2"),
        ("runtime", "python", "3.12.0"),
    )

    # The same answer an unreadable schedule produces for any other reason.
    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert [cause["kind"] for cause in result["decision_causes"]] == [
        "lifecycle_unavailable"
    ]
    assert "source_unavailable" in _codes(result, "limitations")
    assert _outcome(result, "python_release_index") == "ok"
    schedule = _row(result, "python_release_cycle")
    assert (schedule["outcome"], schedule["required"], schedule["detail"]) == (
        "failed",
        False,
        "timeout",
    )
    assert fetcher.cancelled == 1


def test_a_stalled_schedule_does_not_withdraw_a_confirmed_missing_release() -> None:
    """The other fact the index settles survives the same way.

    ``3.13.99`` was read and is not listed. That is ``release_not_found`` - a claim about
    a document that was read - and it must not decay into ``lookup_failed``.
    """
    fetcher = StallingFetcher(
        {PYTHON_RELEASE_CYCLE_URL},
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_python=">=3.10")
        },
    )
    result = _check(
        build_service(fetcher, request_budget_seconds=0.05),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.13.99"),
    )

    assert result["reason"] == "release_not_found"
    assert _row(result, "python_release_index")["outcome"] == "not_found"


def test_a_stalled_schedule_narrows_a_runtime_context_without_withdrawing_it() -> None:
    """The context tool reads the schedule too, and loses no more than the schedule."""
    fetcher = StallingFetcher({PYTHON_RELEASE_CYCLE_URL})
    result = _context(
        build_service(fetcher, request_budget_seconds=0.05),
        ("runtime", "python", "3.13.0"),
    )

    assert result["availability"] == "available"
    assert result["lifecycle"]["released_at"] == "2024-10-07"
    assert result["lifecycle"]["end_of_life"] == {
        "status": "unavailable",
        "detail": "timeout",
    }
    assert _codes(result, "limitations") == ["source_unavailable"]


def test_a_stalled_release_index_is_still_a_required_failure() -> None:
    """The asymmetry holds in the other direction: the required document decides.

    The schedule answering first buys nothing - without the index the server cannot say
    whether the release exists, and only the source it can prove it opened is reported.
    """
    fetcher = StallingFetcher(
        {PYTHON_RELEASE_INDEX_URL},
        payloads={
            pypi_url("app", "1.0"): pypi_release("app", "1.0", requires_python=">=3.10")
        },
    )
    result = _check(
        build_service(fetcher, request_budget_seconds=0.05),
        ("pypi", "app", "1.0"),
        ("runtime", "python", "3.13.0"),
    )

    assert result["reason"] == "lookup_failed"
    assert _outcome(result, "python_release_index") == "failed"
    assert [check["source"] for check in result["sources_checked"]] == [
        "pypi_json",
        "pypi_project_status",
        "python_release_index",
    ]


# --------------------------------------------------------------------------------------
# npm publication dates, read from the packument only when release order decides
# --------------------------------------------------------------------------------------


def _open_engines_fetcher(
    published: Mapping[str, str] | None, **extra: object
) -> FakeFetcher:
    payloads: dict[str, object] = {
        npm_url("react", "19.1.1"): npm_manifest(
            "react", "19.1.1", engines={"node": ">=18"}
        ),
        **extra,
    }
    if published is not None:
        payloads[npm_packument_url("react")] = npm_packument("react", published)
    return FakeFetcher(payloads=payloads)


def test_open_engines_is_supported_for_a_runtime_that_predates_the_release() -> None:
    """Node 22.17.0 (2025-06-24) existed when react 19.1.1 shipped, and was not EOL."""
    fetcher = _open_engines_fetcher({"19.1.1": "2025-07-28T17:00:00.000Z"})
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "supported"
    row = _row(result, "npm_publish_time")
    assert row["outcome"] == "ok"
    assert row["required"] is False
    assert row["role"] == "declaring"
    assert result["limitations"] == []


def test_open_engines_stays_open_for_a_runtime_newer_than_the_release() -> None:
    fetcher = _open_engines_fetcher({"19.1.1": "2024-12-05T00:00:00.000Z"})
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert _kinds(result) == ["open_upper_bound"]


@pytest.mark.parametrize(
    ("latest", "others", "next_actions"),
    [
        pytest.param("19.1.1", {}, [], id="latest"),
        pytest.param(
            "19.2.0",
            {"19.2.0": "2025-01-01T00:00:00.000Z"},
            ["check_newer_declaring_release"],
            id="newer",
        ),
        pytest.param(
            "19.1.1",
            {"20.0.0-rc.1": "2025-01-01T00:00:00.000Z"},
            ["check_newer_declaring_release"],
            id="newer-under-another-tag",
        ),
    ],
)
def test_open_engines_reads_latest_from_the_same_packument(
    latest: str, others: dict[str, str], next_actions: list[str]
) -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18"}
            ),
            npm_packument_url("react"): npm_packument(
                "react",
                {"19.1.1": "2024-12-05T00:00:00.000Z", **others},
                latest=latest,
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    cause = result["decision_causes"][0]
    assert cause["next_actions"] == next_actions
    assert cause["latest_declaring_version"] == latest
    assert _row(result, "npm_latest")["outcome"] == "ok"
    # One packument answers both the release date and the latest pointer.
    assert fetcher.calls.count(npm_packument_url("react")) == 1
    says_latest = "is the latest release its registry lists" in result["summary"]
    assert says_latest is (next_actions == [])


def test_open_engines_without_a_latest_tag_keeps_the_action() -> None:
    fetcher = _open_engines_fetcher({"19.1.1": "2024-12-05T00:00:00.000Z"})
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    cause = result["decision_causes"][0]
    assert cause["next_actions"] == ["check_newer_declaring_release"]
    row = _row(result, "npm_latest")
    assert (row["outcome"], row["detail"]) == ("failed", "invalid_document")


def test_open_engines_with_a_dead_runtime_line_is_a_stale_floor() -> None:
    """Node 18 reached end of life on 2025-04-30, before this release shipped."""
    fetcher = _open_engines_fetcher({"19.1.1": "2025-07-28T17:00:00.000Z"})
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "18.0.0"),
    )

    assert result["verdict"] == "unknown"
    assert _kinds(result) == ["stale_lower_bound"]


@pytest.mark.parametrize(
    ("published", "failures", "detail"),
    [
        pytest.param(None, {}, "not_found", id="no-packument"),
        pytest.param(
            None,
            {npm_packument_url("react"): "response_too_large"},
            "response_too_large",
            id="too-large",
        ),
        pytest.param({"19.0.0": "2024-12-05T00:00:00.000Z"}, {}, "version_missing"),
    ],
)
def test_an_unreadable_publication_date_leaves_release_order_unavailable(
    published: Mapping[str, str] | None, failures: dict[str, str], detail: str
) -> None:
    fetcher = _open_engines_fetcher(published)
    fetcher = FakeFetcher(payloads=fetcher.payloads, failures=failures)
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert result["reason"] == "insufficient_evidence"
    assert _kinds(result) == ["release_order_unavailable"]
    row = _row(result, "npm_publish_time")
    assert (row["outcome"], row["required"], row["detail"]) == ("failed", False, detail)
    assert {"code": "source_unavailable"} in result["limitations"]


def test_the_packument_is_not_read_when_release_order_cannot_matter() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react", "19.1.1"): npm_manifest(
                "react", "19.1.1", engines={"node": ">=18 <23"}
            ),
            npm_packument_url("react"): npm_packument(
                "react", {"19.1.1": "2025-07-28T17:00:00.000Z"}
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "supported"
    assert npm_packument_url("react") not in fetcher.calls


def test_both_npm_sides_are_dated_for_an_open_dependency_range() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("react-dom", "19.1.1"): npm_manifest(
                "react-dom", "19.1.1", peer_dependencies={"react": ">=18.0.0"}
            ),
            npm_url("react", "18.3.1"): npm_manifest("react", "18.3.1"),
            npm_packument_url("react-dom"): npm_packument(
                "react-dom", {"19.1.1": "2025-07-28T17:00:00.000Z"}
            ),
            npm_packument_url("react"): npm_packument(
                "react", {"18.3.1": "2024-04-26T16:42:00.000Z"}
            ),
        }
    )
    result = _check(
        build_service(fetcher),
        ("npm", "react-dom", "19.1.1"),
        ("npm", "react", "18.3.1"),
    )

    assert result["verdict"] == "supported"
    rows = [c for c in result["sources_checked"] if c["source"] == "npm_publish_time"]
    assert sorted(row["role"] for row in rows) == ["declared_about", "declaring"]


def test_publication_dates_share_one_packument_per_package() -> None:
    fetcher = _open_engines_fetcher({"19.1.1": "2025-07-28T17:00:00.000Z"})
    service = build_service(fetcher)

    async def scenario() -> list[str]:
        results = await asyncio.gather(
            *(
                service.check_compatibility(
                    parse_target("npm", "react", "19.1.1"),
                    parse_target("runtime", "node", version),
                )
                for version in ("22.17.0", "20.0.0", "22.17.0")
            )
        )
        await service.check_compatibility(
            parse_target("npm", "react", "19.1.1"),
            parse_target("runtime", "node", "20.0.0"),
        )
        return [result.model_dump(mode="json")["verdict"] for result in results]

    assert asyncio.run(scenario()) == ["supported"] * 3
    assert fetcher.calls.count(npm_packument_url("react")) == 1


def test_a_spent_budget_reports_the_publication_date_as_timed_out() -> None:
    class SlowPackument(FakeFetcher):
        @override
        async def get_json(
            self, url: str, *, keep: frozenset[str] | None = None
        ) -> HttpResult:
            if url == npm_packument_url("react"):
                await asyncio.sleep(10)
            return await super().get_json(url)

    base = _open_engines_fetcher({"19.1.1": "2025-07-28T17:00:00.000Z"})
    fetcher = SlowPackument(payloads=base.payloads)
    result = _check(
        build_service(fetcher, request_budget_seconds=0.2),
        ("npm", "react", "19.1.1"),
        ("runtime", "node", "22.17.0"),
    )

    assert result["verdict"] == "unknown"
    assert _kinds(result) == ["release_order_unavailable"]
    row = _row(result, "npm_publish_time")
    assert (row["outcome"], row["required"], row["detail"]) == (
        "failed",
        False,
        "timeout",
    )


# --------------------------------------------------------------------------------------
# Absence is re-checked: a release published a minute ago must not stay "not found"
# --------------------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_registry_404_is_replayed_only_briefly() -> None:
    clock = _Clock()
    payloads: dict[str, object] = {}
    fetcher = FakeFetcher(payloads=payloads)
    service = build_service(fetcher, clock=clock)
    question = (("npm", "fresh-pkg", "1.0.0"), ("runtime", "node", "22.17.0"))

    assert _check(service, *question)["reason"] == "release_not_found"
    payloads[npm_url("fresh-pkg", "1.0.0")] = npm_manifest(
        "fresh-pkg", "1.0.0", engines={"node": ">=18 <23"}
    )
    clock.now = 59.0
    assert _check(service, *question)["reason"] == "release_not_found"
    clock.now = 60.0
    assert _check(service, *question)["verdict"] == "supported"


def _node_index(*versions: str) -> object:
    releases = {"22.17.0": "2025-06-24", **dict.fromkeys(versions, "2025-07-31")}
    return node_release_index(releases)


def test_a_cached_runtime_index_is_read_again_for_a_release_it_lacks() -> None:
    payloads: dict[str, object] = {
        npm_url("pkg", "1.0.0"): npm_manifest("pkg", "1.0.0", engines={"node": "^22"}),
        NODE_RELEASE_INDEX_URL: _node_index(),
    }
    fetcher = FakeFetcher(payloads=payloads)
    service = build_service(fetcher, clock=_Clock())
    pkg = ("npm", "pkg", "1.0.0")

    assert (
        _check(service, pkg, ("runtime", "node", "22.17.0"))["verdict"] == "supported"
    )
    payloads[NODE_RELEASE_INDEX_URL] = _node_index("22.18.0")

    assert (
        _check(service, pkg, ("runtime", "node", "22.18.0"))["verdict"] == "supported"
    )
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 2


def test_absent_runtime_releases_cost_one_recheck_per_window() -> None:
    clock = _Clock()
    fetcher = FakeFetcher(
        payloads={
            npm_url("pkg", "1.0.0"): npm_manifest(
                "pkg", "1.0.0", engines={"node": "^22"}
            )
        }
    )
    service = build_service(fetcher, clock=clock)
    pkg = ("npm", "pkg", "1.0.0")
    _check(service, pkg, ("runtime", "node", "22.17.0"))

    for missing in ("22.90.0", "22.91.0", "22.92.0"):
        assert _check(service, pkg, ("runtime", "node", missing))["reason"] == (
            "release_not_found"
        )
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 2

    clock.now = 60.0
    _check(service, pkg, ("runtime", "node", "22.93.0"))
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 3


def test_a_cold_index_that_lacks_the_release_is_not_read_twice() -> None:
    fetcher = FakeFetcher(
        payloads={
            npm_url("pkg", "1.0.0"): npm_manifest(
                "pkg", "1.0.0", engines={"node": "^22"}
            )
        }
    )
    result = _check(
        build_service(fetcher), ("npm", "pkg", "1.0.0"), ("runtime", "node", "22.90.0")
    )

    assert result["reason"] == "release_not_found"
    assert fetcher.calls.count(NODE_RELEASE_INDEX_URL) == 1


def test_a_cached_packument_is_read_again_for_a_version_it_lacks() -> None:
    payloads: dict[str, object] = {
        npm_url("pkg", "1.0.0"): npm_manifest("pkg", "1.0.0", engines={"node": ">=18"}),
        npm_url("pkg", "1.1.0"): npm_manifest("pkg", "1.1.0", engines={"node": ">=18"}),
        npm_packument_url("pkg"): npm_packument(
            "pkg", {"1.0.0": "2025-07-01T00:00:00.000Z"}
        ),
    }
    fetcher = FakeFetcher(payloads=payloads)
    service = build_service(fetcher, clock=_Clock())
    node = ("runtime", "node", "22.17.0")

    assert _check(service, ("npm", "pkg", "1.0.0"), node)["verdict"] == "supported"
    payloads[npm_packument_url("pkg")] = npm_packument(
        "pkg",
        {"1.0.0": "2025-07-01T00:00:00.000Z", "1.1.0": "2025-08-01T00:00:00.000Z"},
    )

    assert _check(service, ("npm", "pkg", "1.1.0"), node)["verdict"] == "supported"
    assert fetcher.calls.count(npm_packument_url("pkg")) == 2


def _extras_service(requirement: str) -> tuple[FakeFetcher, CompatibilityService]:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app", "1.0", requires_dist=["base>=1", requirement]
            ),
            **{
                pypi_url("pysocks", version): pypi_release(
                    "pysocks", version, requires_dist=[]
                )
                for version in ("1.5.7", "1.7.1")
            },
        }
    )
    return fetcher, build_service(fetcher)


def _extras_check(
    service: CompatibilityService, extras: list[str] | None, version: str = "1.7.1"
) -> dict[str, Any]:
    return asyncio.run(
        service.check_compatibility(
            parse_target("pypi", "app", "1.0", extras),
            parse_target("pypi", "pysocks", version),
        )
    ).model_dump(mode="json")


def test_a_selected_extra_makes_its_requirement_decide() -> None:
    _, service = _extras_service('PySocks!=1.5.7,>=1.5.6,<2; extra == "socks"')

    allowed = _extras_check(service, ["Socks"])
    refused = _extras_check(service, ["socks"], version="1.5.7")

    assert allowed["verdict"] == "supported"
    assert allowed["subject"]["extras"] == ["socks"]
    assert refused["verdict"] == "unsupported"


def test_unstated_extras_leave_an_extra_guarded_requirement_open() -> None:
    _, service = _extras_service('PySocks!=1.5.7,>=1.5.6,<2; extra == "socks"')

    result = _extras_check(service, None)

    assert result["verdict"] == "unknown"
    (cause,) = result["decision_causes"]
    assert cause["condition"]["kind"] == "extra_marker"
    assert "the request does not state its extras" in result["summary"]
    assert "extras" not in result["subject"]


def test_a_plain_install_names_the_extra_that_would_bring_the_counterpart() -> None:
    _, service = _extras_service('PySocks!=1.5.7,>=1.5.6,<2; extra == "socks"')

    result = _extras_check(service, [])

    assert result["verdict"] == "unknown"
    assert result["reason"] == "no_declared_relationship"
    assert result["subject"]["extras"] == []
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_extra_not_selected"
    assert notice["detail"] == 'extra == "socks"'
    assert set(notice["evidence_ids"]) <= {item["id"] for item in result["evidence"]}
    assert result["summary"].endswith(
        ' pypi:app 1.0 requires pysocks only where extra == "socks"; the extras this '
        "install selects do not satisfy that, so pip does not install pysocks for it."
    )


def test_an_extra_with_an_environment_condition_stays_environment_dependent() -> None:
    _, service = _extras_service(
        'PySocks<2; extra == "socks" and sys_platform == "win32"'
    )

    result = _extras_check(service, ["socks"])

    assert result["verdict"] == "unknown"
    (cause,) = result["decision_causes"]
    assert cause["condition"] == {
        "kind": "environment_marker",
        "expression": 'extra == "socks" and sys_platform == "win32"',
        "variables": ["sys_platform"],
    }


def test_extras_do_not_split_the_release_cache() -> None:
    """The registry document is about the release; extras only change how it is read."""
    fetcher, service = _extras_service('PySocks<2; extra == "socks"')

    _extras_check(service, ["socks"])
    _extras_check(service, [])
    _extras_check(service, None)

    assert fetcher.calls.count(pypi_url("app", "1.0")) == 1
    result = _extras_check(service, ["socks"])
    assert all("extras" not in row["target"] for row in result["sources_checked"])


def test_context_reads_extra_guarded_constraints_with_the_stated_extras() -> None:
    _, service = _extras_service('PySocks<2; extra == "socks"')

    plain = asyncio.run(
        service.get_compatibility_context(parse_target("pypi", "app", "1.0", []))
    ).model_dump(mode="json")
    selected = asyncio.run(
        service.get_compatibility_context(parse_target("pypi", "app", "1.0", ["socks"]))
    ).model_dump(mode="json")

    def socks(result: dict[str, Any]) -> dict[str, Any]:
        return next(
            item["condition"]
            for item in result["constraints"]
            if item["counterpart"]["name"] == "pysocks"
        )

    assert socks(plain) == {
        "kind": "decided_marker",
        "expression": 'extra == "socks"',
        "holds": False,
    }
    assert socks(selected)["holds"] is True
    assert selected["target"]["extras"] == ["socks"]


def _environment_check(
    service: CompatibilityService,
    environment: dict[str, str] | None,
    extras: list[str] | None = None,
) -> dict[str, Any]:
    return asyncio.run(
        service.check_compatibility(
            parse_target("pypi", "app", "1.0", extras, environment),
            parse_target("pypi", "pysocks", "1.7.1"),
        )
    ).model_dump(mode="json")


def test_a_stated_environment_makes_a_marked_requirement_decide() -> None:
    _, service = _extras_service('PySocks<2; python_version < "3.11"')

    result = _environment_check(service, {"python_full_version": "3.10.14"})

    assert result["verdict"] == "supported"
    assert result["subject"]["environment"] == {
        "python_full_version": "3.10.14",
        "python_version": "3.10",
    }
    assert "extras" not in result["subject"]


def test_an_environment_outside_the_marker_names_the_condition() -> None:
    _, service = _extras_service('PySocks<2; python_version < "3.11"')

    result = _environment_check(service, {"python_version": "3.12"})

    assert result["verdict"] == "unknown"
    assert result["reason"] == "no_declared_relationship"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_environment_excluded"
    assert notice["detail"] == 'python_version < "3.11"'
    assert set(notice["evidence_ids"]) <= {item["id"] for item in result["evidence"]}
    assert result["summary"].endswith(
        ' pypi:app 1.0 requires pysocks only where python_version < "3.11"; that '
        "does not hold in the stated environment, so pip does not install pysocks "
        "for it."
    )


def test_an_unstated_environment_leaves_a_marked_requirement_open() -> None:
    _, service = _extras_service('PySocks<2; python_version < "3.11"')

    result = _environment_check(service, None)

    assert result["verdict"] == "unknown"
    assert "environment" not in result["subject"]
    (cause,) = result["decision_causes"]
    assert cause["condition"]["kind"] == "environment_marker"


def test_an_environment_that_leaves_a_variable_open_keeps_it_open() -> None:
    _, service = _extras_service(
        'PySocks<2; python_version < "3.11" and sys_platform == "win32"'
    )

    result = _environment_check(service, {"python_version": "3.10"})

    assert result["verdict"] == "unknown"
    (cause,) = result["decision_causes"]
    assert cause["condition"]["variables"] == ["sys_platform"]


def test_extras_and_environment_settle_one_marker_together() -> None:
    _, service = _extras_service('PySocks<2; extra == "socks" and os_name == "nt"')

    windows = _environment_check(service, {"os_name": "nt"}, ["socks"])
    posix = _environment_check(service, {"os_name": "posix"}, ["socks"])
    plain = _environment_check(service, {"os_name": "nt"}, [])

    assert windows["verdict"] == "supported"
    assert [notice["code"] for notice in posix["notices"]] == [
        "counterpart_environment_excluded"
    ]
    assert [notice["code"] for notice in plain["notices"]] == [
        "counterpart_extra_not_selected"
    ]


def test_an_environment_does_not_split_the_release_cache() -> None:
    fetcher, service = _extras_service('PySocks<2; python_version < "3.11"')

    _environment_check(service, {"python_version": "3.10"})
    _environment_check(service, {"python_version": "3.12"})
    result = _environment_check(service, None)

    assert fetcher.calls.count(pypi_url("app", "1.0")) == 1
    assert all("environment" not in row["target"] for row in result["sources_checked"])


def test_context_reads_marked_constraints_with_the_stated_environment() -> None:
    _, service = _extras_service('PySocks<2; python_version < "3.11"')

    result = asyncio.run(
        service.get_compatibility_context(
            parse_target("pypi", "app", "1.0", None, {"python_version": "3.12"})
        )
    ).model_dump(mode="json")

    assert result["target"]["environment"] == {"python_version": "3.12"}
    assert next(
        item["condition"]
        for item in result["constraints"]
        if item["counterpart"]["name"] == "pysocks"
    ) == {
        "kind": "decided_marker",
        "expression": 'python_version < "3.11"',
        "holds": False,
    }


def _python_service() -> CompatibilityService:
    return build_service(
        FakeFetcher(
            payloads={
                pypi_url("app", "1.0"): pypi_release(
                    "app", "1.0", requires_python=">=3.9", requires_dist=["lib>=2"]
                ),
                pypi_url("lib", "2.2"): pypi_release(
                    "lib", "2.2", requires_python=">=3.10", requires_dist=[]
                ),
            }
        )
    )


def _python_check(
    service: CompatibilityService, environment: dict[str, str] | None
) -> dict[str, Any]:
    return asyncio.run(
        service.check_compatibility(
            parse_target("pypi", "app", "1.0", None, environment),
            parse_target("pypi", "lib", "2.2"),
        )
    ).model_dump(mode="json")


def test_a_counterpart_whose_requires_python_excludes_the_environment_is_named() -> (
    None
):
    result = _python_check(_python_service(), {"python_version": "3.9"})

    assert result["verdict"] == "supported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_requires_python_excludes_environment"
    assert notice["detail"] == ">=3.10"
    (cited,) = [
        item for item in result["evidence"] if item["id"] in notice["evidence_ids"]
    ]
    assert "lib 2.2 declares Requires-Python >=3.10" in cited["substantiates"]
    assert result["summary"].endswith(
        " pypi:lib 2.2's Requires-Python >=3.10 excludes the stated Python 3.9, so pip "
        "does not install pypi:lib 2.2 in that environment."
    )


def test_a_subject_whose_requires_python_excludes_the_environment_is_named() -> None:
    result = _python_check(_python_service(), {"python_full_version": "3.8.18"})

    codes = [notice["code"] for notice in result["notices"]]
    assert codes == [
        "subject_requires_python_excludes_environment",
        "counterpart_requires_python_excludes_environment",
    ]
    ids = {item["id"] for item in result["evidence"]}
    assert all(set(notice["evidence_ids"]) <= ids for notice in result["notices"])
    assert len({tuple(notice["evidence_ids"]) for notice in result["notices"]}) == 2
    assert (
        "pypi:app 1.0's Requires-Python >=3.9 excludes the stated Python "
        in (result["summary"])
    )


@pytest.mark.parametrize(
    "environment", [None, {}, {"python_version": "3.12"}, {"sys_platform": "linux"}]
)
def test_no_requires_python_notice_without_an_excluded_interpreter(
    environment: dict[str, str] | None,
) -> None:
    result = _python_check(_python_service(), environment)

    assert result["verdict"] == "supported"
    assert result["notices"] == []


def test_context_names_a_requires_python_that_excludes_the_environment() -> None:
    result = asyncio.run(
        _python_service().get_compatibility_context(
            parse_target("pypi", "lib", "2.2", None, {"python_version": "3.9"})
        )
    ).model_dump(mode="json")

    (notice,) = [
        notice
        for notice in result["notices"]
        if notice["code"] == "requires_python_excludes_environment"
    ]
    assert notice["detail"] == ">=3.10"
    assert result["summary"].endswith(
        " Its Requires-Python >=3.10 excludes the stated Python 3.9, so pip does not "
        "install it in that environment."
    )


def _marker_context(
    extras: list[str] | None, environment: dict[str, str] | None
) -> dict[str, Any]:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app",
                "1.0",
                requires_dist=[
                    "six>=1",
                    'triton==3.1.0; platform_system == "Linux"',
                    'colorama>=0.4; sys_platform == "win32"',
                    'rich>=13; extra == "pretty"',
                ],
            )
        }
    )
    return asyncio.run(
        build_service(fetcher).get_compatibility_context(
            parse_target("pypi", "app", "1.0", extras, environment)
        )
    ).model_dump(mode="json")


def test_context_counts_the_requirements_a_stated_install_skips() -> None:
    result = _marker_context(None, {"sys_platform": "darwin"})

    assert result["summary"].endswith(
        " Conditional on an extra or environment marker: 1 of them. Skipped by pip in "
        "the stated install, because their marker does not hold there: 2 of them."
    )
    explanations = {
        item["counterpart"]["name"]: item["explanation"]
        for item in result["constraints"]
    }
    assert explanations["triton"].endswith(
        'Conditional on: platform_system == "Linux". It does not hold for this '
        "install, so pip skips this requirement."
    )
    assert explanations["rich"].endswith('Conditional on: extra == "pretty"')


def test_context_says_which_settled_requirements_apply() -> None:
    result = _marker_context(["pretty"], {"sys_platform": "win32"})

    assert result["summary"].endswith(
        " Skipped by pip in the stated install, because their marker does not hold "
        "there: 1 of them."
    )
    explanations = {
        item["counterpart"]["name"]: item["explanation"]
        for item in result["constraints"]
    }
    assert explanations["colorama"].endswith(
        "It holds for this install, so pip applies this requirement."
    )
    assert explanations["rich"].endswith(
        "It holds for this install, so pip applies this requirement."
    )


def test_context_without_a_stated_install_counts_nothing_as_skipped() -> None:
    assert "Skipped by pip" not in _marker_context(None, None)["summary"]


def _wheel_service(*, sdist: bool = True) -> CompatibilityService:
    files = [
        ("lib-2.2-cp311-cp311-manylinux_2_17_x86_64.whl", "bdist_wheel"),
        ("lib-2.2-cp312-cp312-manylinux_2_17_x86_64.whl", "bdist_wheel"),
    ]
    if sdist:
        files.append(("lib-2.2.tar.gz", "sdist"))
    return build_service(
        FakeFetcher(
            payloads={
                pypi_url("app", "1.0"): pypi_release(
                    "app",
                    "1.0",
                    requires_dist=["lib>=2"],
                    files=(("app-1.0-py3-none-any.whl", "bdist_wheel"),),
                ),
                pypi_url("lib", "2.2"): pypi_release(
                    "lib",
                    "2.2",
                    requires_python=">=3.11",
                    requires_dist=[],
                    files=tuple(files),
                ),
            }
        )
    )


def _wheel_check(
    service: CompatibilityService, environment: dict[str, str] | None
) -> dict[str, Any]:
    return asyncio.run(
        service.check_compatibility(
            parse_target("pypi", "app", "1.0", None, environment),
            parse_target("pypi", "lib", "2.2"),
        )
    ).model_dump(mode="json")


def test_a_counterpart_without_a_wheel_for_the_stated_cpython_is_named() -> None:
    result = _wheel_check(_wheel_service(), {"python_full_version": "3.13.1"})

    assert result["verdict"] == "supported"
    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_no_wheel_for_environment"
    (cited,) = [
        item for item in result["evidence"] if item["id"] in notice["evidence_ids"]
    ]
    assert "built for CPython 3.13" in cited["substantiates"]
    assert result["summary"].endswith(
        " None of pypi:lib 2.2's wheels is built for the stated CPython 3.13, so pip "
        "would build it from the source distribution there."
    )


def test_a_counterpart_with_nothing_for_the_stated_cpython_cannot_be_installed() -> (
    None
):
    result = _wheel_check(_wheel_service(sdist=False), {"python_version": "3.13"})

    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_no_distribution_for_environment"
    ]
    assert result["summary"].endswith("so pip cannot install it there.")


@pytest.mark.parametrize(
    "environment",
    [
        None,
        {"python_version": "3.12"},
        # Requires-Python >=3.11 already rules 3.10 out; that notice covers it.
        {"python_version": "3.10"},
        {"python_version": "3.13", "implementation_name": "pypy"},
        {"python_version": "3.13", "platform_python_implementation": "PyPy"},
        {"sys_platform": "linux"},
    ],
)
def test_no_environment_wheel_notice_where_it_would_add_nothing(
    environment: dict[str, str] | None,
) -> None:
    result = _wheel_check(_wheel_service(), environment)

    codes = [notice["code"] for notice in result["notices"]]
    assert not [code for code in codes if "wheel" in code or "distribution" in code]


def test_a_counterpart_without_a_wheel_for_the_stated_platform_is_named() -> None:
    result = _wheel_check(
        _wheel_service(sdist=False),
        {
            "python_version": "3.12",
            "sys_platform": "darwin",
            "platform_machine": "arm64",
        },
    )

    (notice,) = result["notices"]
    assert notice["code"] == "counterpart_no_distribution_for_environment"
    (cited,) = [
        item for item in result["evidence"] if item["id"] in notice["evidence_ids"]
    ]
    assert "built for CPython 3.12 on macOS arm64" in cited["substantiates"]
    assert result["summary"].endswith(
        " None of pypi:lib 2.2's wheels is built for the stated CPython 3.12 on macOS "
        "arm64, and no source distribution is published, so pip cannot install it there."
    )


@pytest.mark.parametrize(
    "environment",
    [
        {"python_version": "3.12", "sys_platform": "linux"},
        {"python_version": "3.12", "platform_system": "Linux"},
        {"python_version": "3.12", "sys_platform": "linux", "platform_machine": "mips"},
        # A platform whose wheel tags are not read narrows nothing.
        {"python_version": "3.12", "sys_platform": "freebsd14"},
    ],
)
def test_a_wheel_for_the_stated_platform_or_an_unread_one_adds_no_notice(
    environment: dict[str, str],
) -> None:
    result = _wheel_check(_wheel_service(), environment)

    assert result["notices"] == []


def test_a_wheel_for_another_architecture_does_not_count() -> None:
    result = _wheel_check(
        _wheel_service(),
        {
            "python_version": "3.12",
            "sys_platform": "linux",
            "platform_machine": "aarch64",
        },
    )

    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_no_wheel_for_environment"
    ]
    assert result["summary"].endswith(
        " None of pypi:lib 2.2's wheels is built for the stated CPython 3.12 on Linux "
        "aarch64, so pip would build it from the source distribution there."
    )


def test_a_counterpart_the_marker_leaves_out_gets_no_file_notices() -> None:
    service = build_service(
        FakeFetcher(
            payloads={
                pypi_url("app", "1.0"): pypi_release(
                    "app",
                    "1.0",
                    requires_dist=['lib>=2; sys_platform == "win32"'],
                    files=(("app-1.0-py3-none-any.whl", "bdist_wheel"),),
                ),
                pypi_url("lib", "2.2"): pypi_release(
                    "lib",
                    "2.2",
                    requires_python=">=3.13",
                    requires_dist=[],
                    files=(("lib-2.2-cp313-cp313-win_amd64.whl", "bdist_wheel"),),
                ),
            }
        )
    )
    result = _wheel_check(service, {"python_version": "3.12", "sys_platform": "linux"})

    # pip never installs lib here, so neither its Requires-Python nor its wheels matter.
    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_environment_excluded"
    ]


def _lib_context(environment: dict[str, str], *, sdist: bool = True) -> dict[str, Any]:
    return asyncio.run(
        _wheel_service(sdist=sdist).get_compatibility_context(
            parse_target("pypi", "lib", "2.2", None, environment)
        )
    ).model_dump(mode="json")


def test_context_names_a_missing_wheel_for_the_stated_environment() -> None:
    result = _lib_context(
        {"python_version": "3.12", "sys_platform": "win32"}, sdist=False
    )

    (notice,) = [
        notice
        for notice in result["notices"]
        if notice["code"] == "no_distribution_for_environment"
    ]
    (cited,) = [
        item for item in result["evidence"] if item["id"] in notice["evidence_ids"]
    ]
    assert "built for CPython 3.12 on Windows" in cited["substantiates"]
    assert result["summary"].endswith(
        " None of its wheels is built for the stated CPython 3.12 on Windows, and no "
        "source distribution is published, so pip cannot install it there."
    )


def test_context_names_a_source_build_for_the_stated_cpython() -> None:
    result = _lib_context({"python_version": "3.13"})

    codes = [notice["code"] for notice in result["notices"]]
    assert "no_wheel_for_environment" in codes
    assert result["summary"].endswith(
        " None of its wheels is built for the stated CPython 3.13, so pip would build "
        "it from the source distribution there."
    )


@pytest.mark.parametrize(
    "environment",
    [
        {"python_version": "3.12", "sys_platform": "linux"},
        {"sys_platform": "win32"},
        # Requires-Python >=3.11 already rules 3.10 out; that notice says so.
        {"python_version": "3.10"},
        {"python_version": "3.13", "implementation_name": "pypy"},
    ],
)
def test_context_adds_no_environment_wheel_notice_where_it_adds_nothing(
    environment: dict[str, str],
) -> None:
    codes = [notice["code"] for notice in _lib_context(environment)["notices"]]

    assert "no_wheel_for_environment" not in codes
    assert "no_distribution_for_environment" not in codes


def test_a_subject_without_a_wheel_for_the_stated_cpython_is_named() -> None:
    result = asyncio.run(
        _wheel_service().check_compatibility(
            parse_target("pypi", "lib", "2.2", None, {"python_version": "3.13"}),
            parse_target("pypi", "app", "1.0"),
        )
    ).model_dump(mode="json")

    assert [notice["code"] for notice in result["notices"]] == [
        "counterpart_declares_subject",
        "subject_no_wheel_for_environment",
    ]
    assert (
        " None of pypi:lib 2.2's wheels is built for the stated CPython 3.13"
        in (result["summary"])
    )


def _provides_service(provides: list[str] | None) -> CompatibilityService:
    fetcher = FakeFetcher(
        payloads={
            pypi_url("app", "1.0"): pypi_release(
                "app",
                "1.0",
                requires_dist=["pysocks<2", 'cryptography>=42; extra == "tls"'],
                provides_extra=provides,
            ),
            pypi_url("pysocks", "1.7.1"): pypi_release(
                "pysocks", "1.7.1", requires_dist=[]
            ),
        }
    )
    return build_service(fetcher)


def test_a_selected_extra_the_release_does_not_provide_is_named() -> None:
    service = _provides_service(["socks"])

    result = _extras_check(service, ["Sock", "socks", "tls", "zz"])

    assert result["verdict"] == "supported"
    (notice,) = (
        item
        for item in result["notices"]
        if item["code"] == "subject_extra_not_provided"
    )
    assert notice["detail"] == "sock, zz"
    assert set(notice["evidence_ids"]) <= {item["id"] for item in result["evidence"]}
    assert result["summary"].endswith(
        " pypi:app 1.0 provides no extra named 'sock' or 'zz'; pip warns and installs "
        "it without those extras."
    )


@pytest.mark.parametrize("provides", [None, []])
def test_an_unrecorded_provides_extra_names_no_missing_extra(
    provides: list[str] | None,
) -> None:
    result = _extras_check(_provides_service(provides), ["zz"])

    assert "subject_extra_not_provided" not in {
        item["code"] for item in result["notices"]
    }


def test_context_names_a_selected_extra_the_release_does_not_provide() -> None:
    service = _provides_service(["socks"])

    result = asyncio.run(
        service.get_compatibility_context(
            parse_target("pypi", "app", "1.0", ["standrad", "tls"])
        )
    ).model_dump(mode="json")
    plain = asyncio.run(
        service.get_compatibility_context(parse_target("pypi", "app", "1.0", ["tls"]))
    ).model_dump(mode="json")

    (notice,) = (
        item for item in result["notices"] if item["code"] == "extra_not_provided"
    )
    assert notice["detail"] == "standrad"
    assert (
        " It provides no extra named 'standrad'; pip warns and installs it without "
        "that extra." in result["summary"]
    )
    assert "extra_not_provided" not in {item["code"] for item in plain["notices"]}
