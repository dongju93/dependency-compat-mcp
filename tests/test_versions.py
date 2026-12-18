"""Version-expression analysis: membership, ceiling shape, and floor (03 step 5).

``bounded_above`` and ``lower_bound`` are not conveniences - the whole "installs is not
supports" rule of 03 hangs on them. A gate read as closed when it is open turns an
honest ``unknown`` into a fabricated ``supported``, so both are pinned case by case here
and then tied back to ``admits`` by a property.

Version values are constructed directly instead of via ``parse_target`` because the
subject here is the expression, not the input contract; ``tests/test_targets.py`` covers
the parsing side.
"""

import random
from typing import Final

import nodesemver
import pytest
from packaging.version import Version

from dependency_compat_mcp.domain.targets import (
    ExactVersion,
    Pep440Version,
    SemverVersion,
    VersionScheme,
)
from dependency_compat_mcp.domain.versions import (
    admits,
    admitted_under_ceiling,
    any_newer_semver,
    bounded_above,
    excluded_only_as_prerelease,
    excludes_stated_python,
    lower_bound,
    newest_admitted,
    newest_in_line,
    newest_release,
    position_outside,
    precedes,
    rejecting_clauses,
)


def _pep(raw: str) -> Pep440Version:
    return Pep440Version(raw=raw, parsed=Version(raw))


def _sem(raw: str) -> SemverVersion:
    return SemverVersion(raw=raw, parsed=nodesemver.make_semver(raw, loose=False))


# --------------------------------------------------------------------------------------
# admits
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        (">=3.10", "3.13", True),
        (">=3.10", "3.9", False),
        (">=3.10,<3.14", "3.13", True),
        (">=3.10,<3.14", "3.14", False),
        (">=3.10,<3.14", "3.10", True),
        ("~=2.2", "2.3", True),
        ("~=2.2", "3.0", False),
        ("==5.2.*", "5.2.1", True),
        ("==5.2.*", "5.3", False),
        ("!=3.9", "3.9", False),
        ("!=3.9", "3.10", True),
        # An explicitly named pre-release is admitted: the caller asked about this release.
        (">=1.0", "2.0.0a1", True),
    ],
)
def test_admits_pep440(expression: str, version: str, expected: bool) -> None:
    assert admits(expression, "pep440", _pep(version)) is expected


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        (">=18", "22.17.0", True),
        (">=18", "16.20.0", False),
        ("^22", "22.1.0", True),
        ("^22", "23.0.0", False),
        ("~22.17.0", "22.17.5", True),
        ("~22.17.0", "22.18.0", False),
        (">=18 || ^16.5.0", "16.9.0", True),
        (">=18 || ^16.5.0", "16.4.0", False),
        ("*", "1.0.0", True),
        (">=18 <20", "19.0.0", True),
        (">=18 <20", "20.0.0", False),
    ],
)
def test_admits_semver(expression: str, version: str, expected: bool) -> None:
    assert admits(expression, "semver", _sem(version)) is expected


@pytest.mark.parametrize(
    ("expression", "scheme", "version"),
    [
        # A PEP 440 range against a SemVer release, and the reverse: comparing across
        # ecosystems is not a near-miss to be coerced, it is undecidable here.
        (">=3.10", "pep440", _sem("22.17.0")),
        ("^22", "semver", _pep("3.13")),
        # A range that does not parse in the scheme it claims.
        ("^22", "pep440", _pep("3.13")),
        (">=3.10,<3.14", "semver", _sem("22.17.0")),
        ("not-a-range", "pep440", _pep("3.13")),
        ("not-a-range", "semver", _sem("22.17.0")),
    ],
)
def test_admits_returns_none_on_scheme_mismatch_or_unparseable_range(
    expression: str, scheme: VersionScheme, version: ExactVersion
) -> None:
    assert admits(expression, scheme, version) is None


# --------------------------------------------------------------------------------------
# bounded_above
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (">=3.10", False),
        (">=3.10,<3.14", True),
        # `~=2.2` is `>=2.2, ==2.*`: the compatible-release operator carries its own ceiling.
        ("~=2.2", True),
        ("==5.2.*", True),
        ("==5.2", True),
        # `!=` excludes a point; it never closes the set from above.
        ("!=3.9", False),
        (">=3.10,!=3.12", False),
        ("<=3.13", True),
        ("", False),
    ],
)
def test_bounded_above_pep440(expression: str, expected: bool) -> None:
    assert bounded_above(expression, "pep440") is expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (">=18", False),
        ("^22", True),
        ("~22.17.0", True),
        (">=18 <20", True),
        ("1.x", True),
        # A union is closed only if *every* branch is; the `>=18` branch is not.
        (">=18 || ^16.5.0", False),
        ("^22 || ^20", True),
        # An exact match closes the set from both sides, exactly as PEP 440's `==` does.
        # node-semver spells it two ways and neither uses a comparison operator: a bare
        # pin parses to the empty operator and `=1.20.1` to `=`.
        ("1.20.1", True),
        ("=1.20.1", True),
        ("1.20.1 || 2.0.0", True),
        ("1.20.1 || >=3", False),
        # The wildcard range must stay open in both directions. node-semver gives it the
        # operator `None` against an ANY sentinel, which is what keeps it out of the exact
        # -match set above - the three spellings below are the regression this guards.
        ("*", False),
        ("x", False),
        ("", False),
    ],
)
def test_bounded_above_semver(expression: str, expected: bool) -> None:
    assert bounded_above(expression, "semver") is expected


def test_bounded_above_returns_none_for_an_unparseable_expression() -> None:
    assert bounded_above("^22", "pep440") is None
    assert bounded_above(">=3.10,<3.14", "semver") is None


# --------------------------------------------------------------------------------------
# admitted_under_ceiling
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        # The closed `^18.0.0` branch states 18.x even though the union is open.
        ("^18.0.0 || >=20.0.0", "18.20.4", True),
        # 22.x is covered only by the open branch.
        ("^18.0.0 || >=20.0.0", "22.11.0", False),
        # Outside every branch: not admitted at all.
        ("^18.0.0 || >=20.0.0", "19.0.0", False),
        (">=18", "22.11.0", False),
        (">=18 <23", "22.11.0", True),
        ("2.1.0", "2.1.0", True),
        ("*", "22.11.0", False),
    ],
)
def test_admitted_under_ceiling_semver(
    expression: str, version: str, expected: bool
) -> None:
    assert admitted_under_ceiling(expression, "semver", _sem(version)) is expected


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        (">=3.10,<3.14", "3.13", True),
        (">=3.10", "3.13", False),
        (">=3.10,<3.13", "3.13", False),
    ],
)
def test_admitted_under_ceiling_pep440(
    expression: str, version: str, expected: bool
) -> None:
    assert admitted_under_ceiling(expression, "pep440", _pep(version)) is expected


def test_admitted_under_ceiling_is_none_when_it_cannot_be_read() -> None:
    assert admitted_under_ceiling("not a range", "semver", _sem("1.0.0")) is None
    assert admitted_under_ceiling(">=1.0.0", "semver", _pep("1.0")) is None


# --------------------------------------------------------------------------------------
# lower_bound
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "scheme", "expected"),
    [
        (">=3.10", "pep440", (3, 10)),
        (">=3.10,<3.14", "pep440", (3, 10)),
        ("~=2.2", "pep440", (2, 2)),
        ("==5.2.*", "pep440", (5, 2)),
        # Two floors in one conjunction: the tighter one wins.
        (">=3.9,>=3.11", "pep440", (3, 11)),
        (">=18", "semver", (18, 0, 0)),
        ("^22", "semver", (22, 0, 0)),
        ("~22.17.0", "semver", (22, 17, 0)),
        # A union's floor is its lowest branch, not its highest.
        (">=18 || ^16.5.0", "semver", (16, 5, 0)),
        # An exact match is a floor as well as a ceiling, in both of its spellings.
        ("1.20.1", "semver", (1, 20, 1)),
        ("=1.20.1", "semver", (1, 20, 1)),
    ],
)
def test_lower_bound_finds_the_floor(
    expression: str, scheme: VersionScheme, expected: tuple[int, ...]
) -> None:
    bound = lower_bound(expression, scheme)

    assert bound is not None
    assert bound.release == expected
    assert bound.scheme == scheme
    # The originating text is preserved so evidence can quote the constraint verbatim.
    assert bound.expression == expression


@pytest.mark.parametrize(
    ("expression", "scheme"),
    [
        # No floor at all.
        ("!=3.9", "pep440"),
        ("<3.14", "pep440"),
        ("", "pep440"),
        ("*", "semver"),
        ("x", "semver"),
        ("<20", "semver"),
        # One unbounded branch leaves the whole union unbounded below.
        ("^22 || *", "semver"),
        # Unparseable in the claimed scheme.
        ("^22", "pep440"),
        (">=3.10,<3.14", "semver"),
    ],
)
def test_lower_bound_is_none_when_a_branch_has_no_floor(
    expression: str, scheme: VersionScheme
) -> None:
    assert lower_bound(expression, scheme) is None


# --------------------------------------------------------------------------------------
# Properties. Deterministic generation with a fixed seed; hypothesis is not a dependency.
# --------------------------------------------------------------------------------------

_SEED: Final = 20260812
# Digits are restricted to 0-2 and the length is capped so no generated expression can
# name a ceiling anywhere near `_FAR_ABOVE`, which the boundary property below relies on.
_EXPRESSION_ALPHABET: Final = "012.*<>=~^!|,-+ xX "
_MAX_JUNK_LENGTH: Final = 8
# Above every ceiling any known or generated expression can express, and still far below
# SemVer's safe-integer limit.
_FAR_ABOVE: Final = "999999999.0.0"

_KNOWN_EXPRESSIONS: Final[tuple[str, ...]] = (
    ">=3.10",
    ">=3.10,<3.14",
    "~=2.2",
    "==5.2.*",
    "!=3.9",
    "<=3.13",
    "===weird",
    ">=18",
    "^22",
    "~22.17.0",
    ">=18 <20",
    ">=18 || ^16.5.0",
    "1.x",
    "*",
    "",
)

_PROBE_VERSIONS: Final[tuple[ExactVersion, ...]] = (
    _pep("3.13"),
    _pep("2.0.0a1"),
    _sem("22.17.0"),
    _sem("1.0.0-rc.1"),
)


def _generated_expressions(count: int) -> list[str]:
    rng = random.Random(_SEED)
    junk = [
        "".join(
            rng.choice(_EXPRESSION_ALPHABET)
            for _ in range(rng.randrange(0, _MAX_JUNK_LENGTH + 1))
        )
        for _ in range(count)
    ]
    return [*_KNOWN_EXPRESSIONS, *junk]


def test_property_the_three_functions_never_raise() -> None:
    """Garbage in the expression position is a *value* problem, not an exception.

    These run on registry metadata, where a malformed ``requires_dist`` is entirely
    possible; an exception here would abort a request that should have degraded to
    ``indeterminate``.
    """
    for expression in _generated_expressions(3000):
        for scheme in ("pep440", "semver"):
            for version in _PROBE_VERSIONS:
                try:
                    verdict = admits(expression, scheme, version)
                    ceiling = bounded_above(expression, scheme)
                    floor = lower_bound(expression, scheme)
                except Exception as exc:
                    pytest.fail(
                        f"{expression!r} in {scheme} raised {type(exc).__name__}: {exc}"
                    )
                assert verdict is None or isinstance(verdict, bool)
                assert ceiling is None or isinstance(ceiling, bool)
                assert floor is None or floor.scheme == scheme


def test_property_a_closed_ceiling_excludes_a_version_above_every_ceiling() -> None:
    """``bounded_above`` must agree with ``admits`` at the top of the range.

    If a range reports a closed ceiling, some version has to be outside it; a release far
    above anything the generated expressions can mention is the witness. Disagreement here
    would mean 03 step 5 reads "enumerated support" off a range that never enumerated it.
    """
    far_above: dict[VersionScheme, ExactVersion] = {
        "pep440": _pep(_FAR_ABOVE),
        "semver": _sem(_FAR_ABOVE),
    }
    checked = 0
    for expression in _generated_expressions(3000):
        for scheme in ("pep440", "semver"):
            if bounded_above(expression, scheme) is not True:
                continue
            # A parseable range with a ceiling always yields a decidable membership test.
            assert admits(expression, scheme, far_above[scheme]) is False, expression
            checked += 1

    assert checked > 0


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        pytest.param(["1.0.0", "0.9.0"], False, id="none-newer"),
        pytest.param(["1.0.1"], True, id="patch"),
        pytest.param(["2.0.0-rc.1"], True, id="pre-release-counts"),
        pytest.param(["1.0.0-rc.1"], False, id="earlier-pre-release"),
        pytest.param(["not a version", "1.0.0"], False, id="invalid-skipped"),
        pytest.param([], False, id="empty"),
    ],
)
def test_any_newer_semver(candidates: list[str], expected: bool) -> None:
    assert any_newer_semver(candidates, _sem("1.0.0")) is expected


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        # eslint 9.15.0's engines.node: below every branch, in a gap, admitted.
        ("^18.18.0 || ^20.9.0 || >=21.1.0", "18.17.0", "below"),
        ("^18.18.0 || ^20.9.0 || >=21.1.0", "19.0.0", "between"),
        ("^18.18.0 || ^20.9.0 || >=21.1.0", "20.8.0", "between"),
        ("^18.18.0 || ^20.9.0 || >=21.1.0", "22.0.0", None),
        ("^18.0.0 || ^20.0.0", "22.0.0", "above"),
        (">=14 <16", "17.0.0", "above"),
        ("16.x", "14.0.0", "below"),
        # An exact pin bounds both sides.
        ("18.17.0", "18.18.0", "above"),
        ("=18.17.0", "18.1.0", "below"),
        # A wildcard admits everything, so nothing is outside it.
        ("*", "14.0.0", None),
        # npm leaves a pre-release out by tag rule, not position.
        ("^18.0.0", "19.0.0-rc.1", None),
    ],
)
def test_position_outside_names_the_side_a_release_misses_on(
    expression: str, version: str, expected: str | None
) -> None:
    assert position_outside(expression, "semver", _sem(version)) == expected


def test_position_outside_is_none_when_it_cannot_be_read() -> None:
    assert position_outside("not a range", "semver", _sem("1.0.0")) is None
    assert position_outside(">=3.10", "pep440", _pep("3.9")) is None


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        # Inside by number, out only by npm's pre-release tag rule.
        (">=1.0.0", "2.0.0-beta.1", True),
        ("^18.0.0", "18.3.0-rc.1", True),
        ("", "2.0.0-beta.1", True),
        # Below the range by number too, so the tag rule is not the whole reason.
        ("^19.0.0", "19.0.0-rc.1", False),
        (">=6.0.0", "6.0.0-beta.10", False),
        # Outside by number as well.
        ("^18.0.0", "19.0.0-rc.1", False),
        # Admitted outright: the range names a pre-release of the same tuple.
        (">=2.0.0-beta.0", "2.0.0-beta.1", False),
        # npm's own opt-in widens these bounds to `-0`; this answer does not.
        ("^1.0.0", "2.0.0-rc.1", False),
        ("<2.0.0", "2.0.0-rc.1", False),
        # Inside one branch of a union.
        ("^16.0.0 || ^18.0.0", "18.2.0-next.1", True),
        # A release, not a pre-release.
        ("^18.0.0", "17.0.0", False),
        # Unreadable.
        ("not a range", "2.0.0-beta.1", False),
    ],
)
def test_excluded_only_as_prerelease_isolates_the_tag_rule(
    expression: str, version: str, expected: bool
) -> None:
    assert excluded_only_as_prerelease(expression, "semver", _sem(version)) is expected


def test_excluded_only_as_prerelease_never_holds_for_pep440() -> None:
    assert excluded_only_as_prerelease(">=3.0", "pep440", _pep("4.0b1")) is False


@pytest.mark.parametrize(
    ("expression", "version", "expected"),
    [
        # fastapi 0.115.0's pydantic requirement against the one 2.x it rules out.
        ("!=1.8,!=1.8.1,!=2.0.0,!=2.0.1,!=2.1.0,<3.0.0,>=1.7.4", "2.1.0", ("!=2.1.0",)),
        ("<2.3,>=1.23.5", "1.22.0", (">=1.23.5",)),
        ("!=2.0,!=2.0.0,<3,>=1", "2.0", ("!=2.0", "!=2.0.0")),
        # A pre-release is tested as admits() tests it: named explicitly, so allowed.
        (">=1.0,<3", "2.0b1", ()),
        (">=1.0,<3", "2.5", ()),
        ("not a range", "2.5", ()),
    ],
)
def test_rejecting_clauses_names_only_the_failing_ones(
    expression: str, version: str, expected: tuple[str, ...]
) -> None:
    assert rejecting_clauses(expression, "pep440", _pep(version)) == expected


def test_rejecting_clauses_is_empty_for_npm() -> None:
    assert rejecting_clauses(">=1.0.0 <2.0.0", "semver", _sem("2.1.0")) == ()


@pytest.mark.parametrize(
    ("requires_python", "environment", "expected"),
    [
        (">=3.9,<3.13", {"python_version": "3.13"}, True),
        (">=3.9,<3.13", {"python_version": "3.12"}, False),
        (">=3", {"python_version": "3.12"}, False),
        ("<3", {"python_version": "3.12"}, True),
        ("==3.12.*", {"python_version": "3.12"}, False),
        ("~=3.10", {"python_version": "3.9"}, True),
        # These split the 3.12 line: some patch releases pass, others do not.
        (">3.12", {"python_version": "3.12"}, None),
        ("!=3.12.1", {"python_version": "3.12"}, None),
        ("<=3.12", {"python_version": "3.12"}, None),
        # A full version answers exactly, the way pip compares it.
        (">3.12", {"python_full_version": "3.12.1"}, False),
        (">=3.9,<3.13", {"python_full_version": "3.13.0+"}, True),
        (">=3.12.1", {"python_full_version": "3.12.0"}, True),
        (">=3.12", {"python_full_version": "3.12.0rc1"}, False),
        (">=3.12.1", {"python_full_version": "3.12"}, True),
        ("==3.12.1.*", {"python_version": "3.12"}, None),
        ("!=3.12.0.*", {"python_version": "3.12"}, None),
        (">=3.9", {"sys_platform": "linux"}, None),
        ("not a specifier", {"python_version": "3.12"}, None),
    ],
)
def test_requires_python_is_read_against_the_stated_interpreter(
    requires_python: str, environment: dict[str, str], expected: bool | None
) -> None:
    assert excludes_stated_python(requires_python, environment) is expected


@pytest.mark.parametrize(
    ("published", "version", "expected"),
    [
        # The requested minor line comes first, pre-releases left out.
        (
            ("5.0", "5.1", "5.1.15", "5.1.3", "5.2a1", "6.0"),
            "5.1.99",
            ("5.1.x", "5.1.15"),
        ),
        # `5.1` and `5.1.0` are one line; a post release is a final release in it.
        (("5.1", "5.1.post1", "5.2"), "5.1.7", ("5.1.x", "5.1.post1")),
        # No release in 5.3, so the major line answers.
        (("5.0", "5.2.9", "6.0"), "5.3.0", ("5.x", "5.2.9")),
        # No release in the major line at all.
        (("4.2", "6.0"), "5.3.0", None),
        # The version itself is never offered, nor another epoch's release.
        (("2.0.0",), "2.0.0", None),
        (("2.0.5", "1!2.0"), "1!2.0.9", ("1!2.0.x", "1!2.0")),
        (("not a version", "3.1"), "3.1.4", ("3.1.x", "3.1")),
    ],
)
def test_the_newest_pep440_release_in_a_line(
    published: tuple[str, ...], version: str, expected: tuple[str, str] | None
) -> None:
    assert newest_in_line(published, _pep(version)) == expected


@pytest.mark.parametrize(
    ("published", "version", "expected"),
    [
        (
            ("19.0.0", "19.0.3", "19.1.0-rc.1", "19.1.0", "18.3.1", "bad"),
            "19.0.99",
            ("19.0.x", "19.0.3"),
        ),
        (("19.0.0", "19.1.0", "20.0.0-rc.1"), "19.7.0", ("19.x", "19.1.0")),
        (("18.3.1",), "19.0.0", None),
    ],
)
def test_the_newest_semver_release_in_a_line(
    published: tuple[str, ...], version: str, expected: tuple[str, str] | None
) -> None:
    assert newest_in_line(published, _sem(version)) == expected


def test_the_newest_final_release_skips_prereleases_and_the_version_itself() -> None:
    assert (
        newest_release(("3.13.1", "3.14.0rc1", "3.12.0"), _pep("3.13.99")) == "3.13.1"
    )
    assert newest_release(("22.17.0", "24.0.0-rc.1"), _sem("22.17.0")) is None
    assert newest_release((), _sem("1.0.0")) is None


def test_precedes_orders_within_one_scheme_only() -> None:
    assert precedes(_pep("2.31.0"), _pep("2.32.3"))
    assert not precedes(_pep("2.32.3"), _pep("2.31.0"))
    assert precedes(_sem("4.21.2"), _sem("5.0.0"))
    assert precedes(_sem("5.0.0-rc.1"), _sem("5.0.0"))
    assert not precedes(_pep("1.0"), _sem("2.0.0"))


def test_newest_admitted_takes_a_closed_range_at_its_word() -> None:
    assert (
        newest_admitted(
            ("3.6.0", "3.8.1", "3.9.0rc1", "4.0.0"),
            _pep("3.6.0"),
            (("<4,>=3.8.1", "pep440"),),
        )
        == "3.8.1"
    )
    assert newest_admitted(
        ("19.0.0", "18.3.1"), _sem("17.0.2"), (("^18", "semver"),)
    ) == ("18.3.1")


def test_newest_admitted_needs_a_date_before_an_open_range_covers_a_release() -> None:
    from datetime import UTC, datetime

    published = {
        "1.0.0": datetime(2020, 1, 1, tzinfo=UTC),
        "2.0.0": datetime(2024, 1, 1, tzinfo=UTC),
    }
    by = datetime(2022, 1, 1, tzinfo=UTC)
    ranges = ((">=1.0.0", "semver"),)

    assert newest_admitted(published, _sem("0.9.0"), ranges, published_by=by) == "1.0.0"
    assert newest_admitted(published, _sem("0.9.0"), ranges) is None
    assert (
        newest_admitted(tuple(published), _sem("0.9.0"), ranges, published_by=by)
        is None
    )


def test_newest_admitted_dates_an_undated_list_by_normalised_version() -> None:
    from datetime import UTC, datetime

    released_at = {
        "1.0": datetime(2020, 1, 1, tzinfo=UTC),
        "3.0": datetime(2024, 1, 1, tzinfo=UTC),
    }
    by = datetime(2022, 1, 1, tzinfo=UTC)
    ranges = ((">=1", "pep440"),)

    # `1.00` is spelled as the index lists it; its date is keyed by `1.0`. `2.0` has no
    # date, so the open range cannot cover it.
    assert (
        newest_admitted(
            ("1.00", "2.0", "3.0"),
            _pep("0.9"),
            ranges,
            published_by=by,
            released_at=released_at,
        )
        == "1.00"
    )


def test_newest_admitted_names_nothing_on_a_range_it_cannot_read() -> None:
    assert newest_admitted(("1.0",), _pep("0.9"), (("not a range", "pep440"),)) is None
    assert newest_admitted(("1.0",), _pep("0.9"), ()) is None


def test_newest_admitted_looks_across_epochs() -> None:
    assert (
        newest_admitted(("1.0", "1!1.0"), _pep("0.5"), ((">=1,<2!0", "pep440"),))
        == "1!1.0"
    )
